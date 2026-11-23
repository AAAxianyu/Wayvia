import json
import sqlite3

import yaml

from wayvia.client.profiles import inspect
from wayvia.config import WayviaConfig, example_config
from wayvia.legacy_selector import snapshot
from wayvia.provider.feed import core_config
from wayvia.render import ProfileRenderer
from wayvia.secrets import SecretStore


def test_enrolled_legacy_profile_keeps_primary_and_scopes_access_per_route(tmp_path, monkeypatch):
    config = {
        "devices": ["phone"],
        "routes": {"jp": "日本", "sg": "新加坡"},
        "port": 9443,
        "path": "/provider-connect",
    }
    path = tmp_path / "selector.json"
    path.write_text(json.dumps(config))
    data = example_config()
    data["rulesets"]["domestic-domains"] = {"source": "lab", "version": "1", "domains": ["cn"]}
    renderer = ProfileRenderer(WayviaConfig.model_validate(data))

    def profile(device="phone"):
        return yaml.safe_load(renderer.render({"id": device}, "original", "mihomo"))

    old = profile()
    monkeypatch.setenv("WAYVIA_LEGACY_SELECTOR", str(path))
    new = profile()
    assert new["proxy-groups"][1:] == [{"name": "GLOBAL", "type": "select", "proxies": ["Wayvia"]}]
    assert profile("other") == old
    assert inspect(new, new)["status"] == "compatible"
    assert new["proxies"][0] == old["proxies"][0]
    assert new["proxy-groups"][0]["proxies"] == [node["name"] for node in new["proxies"]]
    added = new["rules"].pop(0)
    assert added == "AND,((DOMAIN,entry.wayvia.example),(DST-PORT,9443)),DIRECT"
    assert {k: v for k, v in new.items() if k not in ("proxies", "proxy-groups")} == {
        k: v for k, v in old.items() if k not in ("proxies", "proxy-groups")
    }
    store = SecretStore(tmp_path / "secrets")
    store.write("v1", "original")
    store.write("v2", "rotated")
    with sqlite3.connect(tmp_path / "metadata.db") as conn:
        conn.execute("CREATE TABLE devices(id, secret_ref, status, desired_action)")
        conn.executemany(
            "INSERT INTO devices VALUES(?, 'v1', 'active', NULL)", [("phone",), ("other",)]
        )
        conn.commit()
        users = snapshot(tmp_path, config)
        assert [u["password"] for u in users] == [n["password"] for n in new["proxies"][1:]]
        data = example_config(provider=True)
        data["provider"]["routes"] = [
            {"id": rid, "label": rid, "node": rid, "expected_exit_ip": f"192.0.2.{i}"}
            for i, rid in enumerate(config["routes"], start=36)
        ]
        gateway = core_config(
            WayviaConfig.model_validate(data), [{"udp": True}] * 3, users, "/cert", "/key"
        )
        assert gateway["listeners"][0]["users"] == [
            {"username": "legacy-phone." + u["route_id"], "password": u["password"]} for u in users
        ]
        conn.execute("UPDATE devices SET secret_ref='v2' WHERE id='phone'")
        conn.commit()
        assert not {u["password"] for u in users} & {
            u["password"] for u in snapshot(tmp_path, config)
        }
        conn.execute("UPDATE devices SET desired_action='revoke' WHERE id='phone'")
        conn.commit()
        assert snapshot(tmp_path, config) == []
        conn.execute("UPDATE devices SET desired_action=NULL, status='revoked' WHERE id='phone'")
        conn.commit()
        assert snapshot(tmp_path, config) == []
    new["proxies"][1]["ws-opts"] = {"path": "/provider-connect", "headers": {"Host": "other"}}
    assert inspect(new)["status"] == "rejected"


def test_gateway_withdraws_only_legacy_access_if_credential_service_is_unavailable(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from wayvia.provider.runtime import ProviderRuntime

    monkeypatch.setenv("WAYVIA_LEGACY_USERS_SOCKET", str(tmp_path / "socket"))
    data = example_config(provider=True)
    data["provider"]["routes"] = [
        {"id": "jp", "label": "Japan", "node": "Japan", "expected_exit_ip": "192.0.2.23"}
    ]
    runtime = ProviderRuntime(tmp_path, WayviaConfig.model_validate(data))
    runtime.store.write("native-v1", "native-password")
    with runtime.db.connect() as conn:
        conn.execute(
            "INSERT INTO devices VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "native",
                "native",
                "linux",
                "active",
                1,
                "native-v1",
                None,
                1,
                0,
                0,
                "{}",
            ),
        )
    users = [{"username": "legacy-phone", "route_id": "jp", "password": "scoped-password"}]
    monkeypatch.setattr(
        "wayvia.provider.runtime.read_users",
        Mock(
            side_effect=[
                users,
                ConnectionRefusedError(),
                users,
                ValueError("incomplete"),
            ]
        ),
    )
    monkeypatch.setattr(runtime, "spawn", lambda document: Mock(**{"poll.return_value": None}))
    runtime.nodes = [{"udp": True}] * 2
    runtime.next_refresh = float("inf")
    for expected in (True, False, True):
        runtime.next_retry = 0
        runtime.maintain()
        names = [u["username"] for u in runtime.document["listeners"][0]["users"]]
        assert runtime.legacy_available is expected
        assert ("legacy-phone.jp" in names) is expected
        assert "native" in names and "native.jp" in names
    active = runtime.process
    monkeypatch.setattr(runtime, "document_for", Mock(side_effect=ValueError("rebuild failed")))
    runtime.next_retry = 0
    runtime.maintain()
    active.terminate.assert_called_once()
    assert runtime.process is None
