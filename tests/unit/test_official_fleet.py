import json
import subprocess
import zlib
from pathlib import Path

import pytest

from wayvia.provider.fleet import Fleet, FleetError, Inventory, main

EXAMPLE = Path(__file__).parents[2] / "deploy/provider/official-inventory.example.json"


def pid(name):
    return zlib.crc32(name.encode()) % 100000 + 2


def raw_inventory(tmp_path):
    raw = json.loads(EXAMPLE.read_text())
    raw.update(secrets=str(tmp_path / "secrets"), systemd_runtime=str(tmp_path / "run"))
    return raw


def logged_out():
    return {"logged_in": False, "running": False, "mode": "rule"}


def ready(selected, port=29080):
    nodes = [{"id": f"n{i}", "name": name, "selected": name == selected}
             for i, name in enumerate(["日本 01", "新加坡 01", "香港 01"])]  # fmt: skip
    return {
        "logged_in": True,
        "running": True,
        "mode": "global",
        "allow_lan": False,
        "transparent": False,
        "mixed_port": port,
        "groups": [{"name": "GLOBAL", "selectable": True, "nodes": nodes}],
    }


class FakeSlot:
    def __init__(self, host, number):
        self.host, self.number = host, number

    def action(self, action, payload=None):
        return self.host.client(f"slot{self.number}", action, payload)


class FakeHost:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.calls = []
        self.envs = []
        self.containers = {}
        self.networks = {}
        self.active = set()
        self.clients = {}
        self.exits = {}
        self.fail = {}
        self.sleeps = []

    # Docker / systemd -------------------------------------------------------
    def run(self, *args, check=True, **kwargs):
        self.calls.append(args)
        self.envs.append(kwargs.get("env"))
        code, out = 0, ""
        if args[:3] == ("docker", "network", "create"):
            self.networks[args[-1]] = args[args.index("--subnet") + 1]
        elif args[:2] == ("docker", "run"):
            name = args[args.index("--name") + 1]
            net, ip = args[args.index("--network") + 1], args[args.index("--ip") + 1]
            self.containers[name] = {"net": net, "ip": ip, "running": True, "ns": name}
        elif args[:2] == ("docker", "rm"):
            self.containers.pop(args[-1])
        elif args[:2] == ("docker", "start"):
            self.containers[args[-1]]["running"] = True
        elif args[:2] == ("systemctl", "is-active"):
            code = 0 if args[-1] in self.active else 3
        elif args[:2] in {("systemctl", "restart"), ("systemctl", "start")}:
            self.active.add(args[-1])
        elif args[:2] == ("systemctl", "stop"):
            self.active.discard(args[-1])
        elif args[0] == "nsenter":
            # One answer, or a list consumed one probe at a time; an exception is raised.
            out = self.exits[args[2]]
            if isinstance(out, list):
                out = out.pop(0)
            if isinstance(out, Exception):
                raise out
        key = next((k for k in self.fail if k == args[: len(k)]), None)
        if key:
            code = 1
        if code and check:
            raise subprocess.CalledProcessError(code, list(args), "", "boom")
        return subprocess.CompletedProcess(args, code, out, "")

    def inspect(self, kind, name):
        if kind == "network":
            subnet = self.networks.get(name)
            return subnet and {"IPAM": {"Config": [{"Subnet": subnet}]}}
        c = self.containers.get(name)
        if c is None:
            return None
        return {
            "State": {"Running": c["running"], "Pid": pid(name)},
            "NetworkSettings": {
                "Networks": {c["net"]: {"IPAddress": c["ip"]}},
                "SandboxKey": f"/run/docker/netns/{c['ns']}",
            },
        }

    def read(self, path):
        return Path(path).read_text()

    def exists(self, path):
        return str(path).startswith("/proc/") or Path(path).exists()

    def write(self, path, text, *, like=None, mode=0o644):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    # Official clients -------------------------------------------------------
    def pid_of(self, control):
        for name in self.containers:
            if f"/proc/{pid(name)}/" in str(control):
                return name
        raise OSError("no client")

    def operate(self, control, action, payload=None):
        return self.client(self.pid_of(control), action, payload)

    def client(self, key, action, payload):
        self.calls.append(("client", key, action, payload))
        state = self.clients.setdefault(key, logged_out())
        if action == "login":
            assert payload == {"email": "a@example.org", "password": "pw"}
            state.update(ready(None) | {"running": False, "mode": "rule"})
        elif action == "start":
            state["running"] = True
        elif action == "mode":
            state["mode"] = payload["mode"]
        elif action == "select":
            for node in state["groups"][0]["nodes"]:
                node["selected"] = node["id"] == payload["id"]
        return json.loads(json.dumps(state))

    def slot(self, relays, number):
        return FakeSlot(self, number)


@pytest.fixture
def setup(tmp_path):
    raw = raw_inventory(tmp_path)
    inv = Inventory.load(raw)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for item in inv.fixed:
        inbound = {"type": "shadowsocks", "listen": item.ip, "listen_port": 28842}
        (secrets / f"adapter-{item.id}.json").write_text(json.dumps({"inbounds": [inbound]}))
    host, lines = FakeHost(tmp_path), []
    return inv, host, lines, Fleet(inv, host, lines.append)


def probes(host, item):
    return [c for c in host.calls if c[0] == "nsenter" and c[2] == str(pid(item.container))]


def timeout():
    return subprocess.TimeoutExpired(["nsenter"], 25)


def test_inventory_rejects_addresses_outside_the_network(tmp_path):
    raw = raw_inventory(tmp_path)
    raw["fixed"][0]["ip"] = "172.17.0.2"
    with pytest.raises(FleetError, match="outside"):
        Inventory.load(raw)
    raw = raw_inventory(tmp_path)
    raw["probe_url"] = "http://api.ipify.org"
    with pytest.raises(FleetError, match="HTTPS"):
        Inventory.load(raw)


def test_inventory_requires_the_vendor_client_facts(tmp_path):
    # The binary name and work directory are deployment facts, not source constants.
    raw = raw_inventory(tmp_path)
    inv = Inventory.load(raw)
    assert (inv.brand, inv.work) == ("official-client", "/tmp/official-client")
    for client in [
        None,
        {"brand": "official-client"},
        {"brand": "../bin", "work": "/tmp/x"},
        {"brand": "official-client", "work": "relative"},
        {"brand": "official-client", "work": "/tmp/../etc"},
    ]:
        raw = raw_inventory(tmp_path)
        if client is None:
            del raw["client"]
        else:
            raw["client"] = client
        with pytest.raises(FleetError, match="invalid official inventory"):
            Inventory.load(raw)


def test_boot_hands_the_slot_script_only_inventory_facts(setup):
    inv, host, lines, fleet = setup
    assert fleet.boot() == 0
    envs = [
        env
        for call, env in zip(host.calls, host.envs, strict=True)
        if call[:2] == ("sh", inv.option("slot_script"))
    ]
    assert len(envs) == 2
    assert all(
        env
        == {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "WAYVIA_OFFICIAL_IMAGE": inv.image,
            "WAYVIA_OFFICIAL_BRAND": inv.brand,
            "WAYVIA_OFFICIAL_WORK": inv.work,
        }
        for env in envs
    )


def test_inventory_checks_the_probe_options(tmp_path):
    for key, bad in [
        ("probe_timeout", 0),
        ("probe_timeout", 301),
        ("probe_timeout", "20"),
        ("probe_timeout", True),
        ("probe_attempts", 0),
        ("probe_attempts", 11),
        ("probe_attempts", 2.5),
    ]:
        raw = raw_inventory(tmp_path)
        raw[key] = bad
        with pytest.raises(FleetError, match=key):
            Inventory.load(raw)
    raw = raw_inventory(tmp_path)
    del raw["probe_timeout"], raw["probe_attempts"]
    inv = Inventory.load(raw)
    assert (inv.option("probe_timeout"), inv.option("probe_attempts")) == (20, 3)


def test_boot_starts_everything_without_logging_in(setup, tmp_path):
    inv, host, lines, fleet = setup
    assert fleet.boot() == 0
    assert host.networks == {"wayvia-official": "10.89.64.0/24"}
    assert {n: (c["ip"], c["running"]) for n, c in host.containers.items()} == {
        "wayvia-official-fixed-a": ("10.89.64.11", True),
        "wayvia-official-fixed-b": ("10.89.64.12", True),
    }
    dropin = tmp_path / "run/wayvia-official-upstream@jp.service.d/netns.conf"
    assert dropin.read_text() == (
        "[Service]\nNetworkNamespacePath=/run/docker/netns/wayvia-official-fixed-a\n"
    )
    assert ("sh", inv.option("slot_script"), "1") in host.calls
    assert ("sh", inv.option("slot_script"), "2") in host.calls
    assert host.active == {
        "wayvia-official-upstream@jp.service",
        "wayvia-official-upstream@sg.service",
    }
    assert not [c for c in host.calls if c[0] == "client"]
    assert "--restart=no" in next(c for c in host.calls if c[:2] == ("docker", "run"))


def test_second_boot_restarts_only_when_the_namespace_changed(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    host.calls.clear()
    assert fleet.boot() == 0
    assert not [c for c in host.calls if c[:2] == ("systemctl", "restart")]
    host.containers["wayvia-official-fixed-b"]["ns"] = "fresh"
    host.calls.clear()
    fleet.boot()
    assert [c for c in host.calls if c[:2] == ("systemctl", "restart")] == [
        ("systemctl", "restart", "wayvia-official-upstream@sg.service")
    ]


def test_boot_recreates_a_stopped_misplaced_client_but_never_a_running_one(setup):
    inv, host, lines, fleet = setup
    host.containers["wayvia-official-fixed-a"] = {
        "net": "bridge", "ip": "172.17.0.3", "running": False, "ns": "old"
    }  # fmt: skip
    assert fleet.boot() == 0
    assert host.containers["wayvia-official-fixed-a"]["ip"] == "10.89.64.11"

    host.containers["wayvia-official-fixed-b"] = {
        "net": "bridge", "ip": "172.17.0.2", "running": True, "ns": "live"
    }  # fmt: skip
    assert fleet.boot() == 1
    assert host.containers["wayvia-official-fixed-b"]["ip"] == "172.17.0.2"
    assert "wayvia-official-upstream@sg.service" not in host.active
    assert any("--recreate" in line for line in lines)
    assert fleet.boot(recreate=True) == 0
    assert host.containers["wayvia-official-fixed-b"]["ip"] == "10.89.64.12"


def test_boot_keeps_other_clients_going_and_refuses_unmigrated_bindings(setup, tmp_path):
    inv, host, lines, fleet = setup
    adapter = tmp_path / "secrets/adapter-sg.json"
    adapter.write_text(json.dumps({"inbounds": [{"listen": "172.17.0.3"}]}))
    host.fail[("sh", inv.option("slot_script"), "1")] = True
    assert fleet.boot() == 1
    assert host.active == {"wayvia-official-upstream@jp.service"}
    assert ("sh", inv.option("slot_script"), "2") in host.calls
    assert any("sg" in line and "migrate" in line for line in lines)
    assert any(line.startswith("error slot 1") for line in lines)


def test_boot_rejects_a_namespace_outside_docker(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    host.containers["wayvia-official-fixed-a"]["ns"] = "../../../proc/1/ns/net"
    assert fleet.boot() == 1
    assert "wayvia-official-upstream@jp.service" not in host.active


def test_signin_asks_once_pins_nodes_and_verifies_exits(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    for item in inv.fixed:
        host.exits[str(pid(item.container))] = item.exit + "\n"
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 0
    for item in inv.fixed:
        assert fleet.pinned(host.clients[item.container], item.node)
    assert host.clients["slot1"]["logged_in"] and host.clients["slot2"]["mode"] == "global"
    assert ("systemctl", "restart", "wayvia-route-pool") in host.calls
    assert fleet.status() == 0


def test_signin_closes_a_fixed_route_whose_exit_moved(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = "198.51.100.1"
    host.exits[str(pid(sg.container))] = sg.exit
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 1
    assert "wayvia-official-upstream@jp.service" not in host.active
    assert "wayvia-official-upstream@sg.service" in host.active
    assert ("systemctl", "restart", "wayvia-route-pool") not in host.calls


def test_signin_retries_a_probe_that_timed_out(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = [timeout(), jp.exit + "\n"]
    host.exits[str(pid(sg.container))] = sg.exit
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 0
    assert len(probes(host, jp)) == 2 and len(probes(host, sg)) == 1
    assert host.sleeps == [2]
    assert "--max-time" in probes(host, jp)[0]
    assert probes(host, jp)[0][probes(host, jp)[0].index("--max-time") + 1] == "20"
    assert "wayvia-official-upstream@jp.service" in host.active
    assert "jp ready via 203.0.113.10" in lines


def test_signin_closes_a_fixed_route_when_every_probe_fails(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = [timeout(), timeout(), timeout(), jp.exit]
    host.exits[str(pid(sg.container))] = sg.exit
    host.fail[("nsenter", "-t", str(pid(sg.container)))] = True
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 1
    assert len(probes(host, jp)) == 3 and len(probes(host, sg)) == 3
    assert host.sleeps == [2, 2, 2, 2]
    assert host.active == set()
    assert any(line.startswith("error jp: exit probe failed 3 times") for line in lines)
    assert any(line.startswith("error sg: exit probe failed 3 times") for line in lines)
    assert ("systemctl", "restart", "wayvia-route-pool") not in host.calls


def test_a_different_exit_is_never_retried(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = ["198.51.100.1", jp.exit]
    host.exits[str(pid(sg.container))] = sg.exit
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 1
    assert len(probes(host, jp)) == 1 and host.sleeps == []
    assert "wayvia-official-upstream@jp.service" not in host.active
    assert "error jp: exit 198.51.100.1 is not the registered 203.0.113.10" in lines


def test_status_probe_shares_the_retry_and_fails_closed_on_a_moved_exit(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = jp.exit
    host.exits[str(pid(sg.container))] = sg.exit
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 0
    host.calls.clear()
    host.exits[str(pid(jp.container))] = [timeout(), jp.exit]
    host.exits[str(pid(sg.container))] = ["198.51.100.1", sg.exit]
    lines.clear()
    assert fleet.status(probe=True) == 1
    assert len(probes(host, jp)) == 2 and len(probes(host, sg)) == 1
    assert host.sleeps == [2]
    assert lines[:2] == [
        "jp: ready via 203.0.113.10",
        "sg: broken (exit 198.51.100.1 is not the registered 203.0.113.11)",
    ]
    # status stays read-only: the moved exit is reported, the unit is left alone.
    assert not [c for c in host.calls if c[:2] == ("systemctl", "stop")]
    assert "wayvia-official-upstream@sg.service" in host.active


def test_probe_options_from_the_inventory_drive_curl_and_the_retry_count(tmp_path):
    raw = raw_inventory(tmp_path)
    raw.update(probe_timeout=7, probe_attempts=2)
    inv = Inventory.load(raw)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for item in inv.fixed:
        inbound = {"type": "shadowsocks", "listen": item.ip, "listen_port": 28842}
        (secrets / f"adapter-{item.id}.json").write_text(json.dumps({"inbounds": [inbound]}))
    host, lines = FakeHost(tmp_path), []
    fleet = Fleet(inv, host, lines.append)
    fleet.boot()
    jp, sg = inv.fixed
    host.exits[str(pid(jp.container))] = [timeout(), timeout(), jp.exit]
    host.exits[str(pid(sg.container))] = sg.exit
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 1
    assert len(probes(host, jp)) == 2
    call = probes(host, jp)[0]
    assert call[call.index("--max-time") + 1] == "7"
    assert any(line.startswith("error jp: exit probe failed 2 times") for line in lines)


def test_status_reports_signin_needed_without_side_effects(setup):
    inv, host, lines, fleet = setup
    fleet.boot()
    host.calls.clear()
    assert fleet.status() == 3
    assert lines[-4:] == ["jp: needs signin", "sg: needs signin",
                          "slot 1: needs signin", "slot 2: needs signin"]  # fmt: skip
    mutating = {"login", "start", "mode", "select"}
    assert not [c for c in host.calls if c[0] == "client" and c[2] in mutating]
    assert not [c for c in host.calls if c[0] in {"docker"} or c[1:2] == ("restart",)]


def test_migrate_moves_bindings_and_rolls_back_on_failure(setup, tmp_path):
    inv, host, lines, fleet = setup
    secrets = tmp_path / "secrets"
    for name, item in zip(["172.17.0.2", "172.17.0.3"], inv.fixed, strict=True):
        (secrets / f"adapter-{item.id}.json").write_text(
            json.dumps({"inbounds": [{"type": "shadowsocks", "listen": name}]})
        )
    proxies = [{"name": "legacy", "type": "ss", "server": "127.0.0.1"},
               {"name": "jp", "type": "ss", "server": "172.17.0.2"},
               {"name": "sg", "type": "ss", "server": "172.17.0.3"}]  # fmt: skip
    for ref in inv.bindings:
        (secrets / ref).write_text(json.dumps({"proxies": proxies}))
    before = {p.name: p.read_text() for p in secrets.iterdir()}

    host.fail[("runuser",)] = True
    with pytest.raises(subprocess.CalledProcessError):
        fleet.migrate(tmp_path / "backup-1")
    assert {p.name: p.read_text() for p in secrets.iterdir()} == before

    host.fail.clear()
    assert fleet.migrate(tmp_path / "backup-2") == 0
    doc = json.loads((secrets / "local-lines").read_text())
    assert [p["server"] for p in doc["proxies"]] == ["127.0.0.1", "10.89.64.11", "10.89.64.12"]
    assert json.loads((secrets / "adapter-sg.json").read_text())["inbounds"][0]["listen"] == (
        "10.89.64.12"
    )
    assert len(list((tmp_path / "backup-2").iterdir())) == 4
    assert fleet.migrate(tmp_path / "backup-3") == 0
    assert not (tmp_path / "backup-3").exists()


def test_status_writes_an_owner_private_file_for_the_alert_evaluator(setup, tmp_path):
    inv, host, lines, fleet = setup
    fleet.boot()
    path = tmp_path / "official-status.json"
    assert fleet.status(write_status=path) == 3
    report = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert report["schema_version"] == 1 and report["code"] == 3
    assert report["items"] == [
        {"id": "jp", "state": "needs_signin"},
        {"id": "sg", "state": "needs_signin"},
        {"id": "slot-1", "state": "needs_signin"},
        {"id": "slot-2", "state": "needs_signin"},
    ]
    # Route names and their state only: no credentials, container names or exits.
    text = path.read_text()
    for secret in ("10.89.64", "wayvia-official-fixed", "example.org", str(inv.option("secrets"))):
        assert secret not in text


def test_a_signed_in_fleet_reports_every_route_ready(setup, tmp_path):
    inv, host, lines, fleet = setup
    fleet.boot()
    for item in inv.fixed:
        host.exits[str(pid(item.container))] = item.exit + "\n"
    answers = iter(["a@example.org", "pw"])
    assert fleet.signin(prompt=lambda _: next(answers)) == 0
    path = tmp_path / "official-status.json"
    assert fleet.status(write_status=path) == 0
    report = json.loads(path.read_text())
    assert {item["state"] for item in report["items"]} == {"ready"}
    assert len(report["items"]) == 4


def test_status_without_the_flag_writes_nothing(setup, tmp_path):
    inv, host, lines, fleet = setup
    fleet.boot()
    before = set(tmp_path.rglob("*"))
    assert fleet.status() == 3
    assert set(tmp_path.rglob("*")) == before


def test_cli_requires_root(monkeypatch, capsys):
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    with pytest.raises(SystemExit):
        main(["--inventory", str(EXAMPLE), "status"])
    assert "root" in capsys.readouterr().err
