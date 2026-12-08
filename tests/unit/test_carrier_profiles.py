"""ADR 017: paced carriers, a per-route congestion control and named profiles."""

import copy
import json
from types import SimpleNamespace

import pytest
import yaml

from wayvia.adapters.base import AdapterError
from wayvia.adapters.linux import LinuxExecutor
from wayvia.agent.models import Action, RouteSpec
from wayvia.agent.planner import build_plan
from wayvia.config import (
    WayviaConfig,
    describe_carrier_profiles,
    example_config,
    select_carrier_profile,
    validate_config,
)
from wayvia.errors import WayviaError
from wayvia.render import ServerRenderer

DEVICES = [{"id": "one", "password": "p" * 32}]
SECRETS = {"carrier-credential": "c" * 32}


def rendered(role, data):
    return ServerRenderer(validate_config(data)).render(role, DEVICES, SECRETS)


def profiles():
    """One fixed-quota TCP carrier and one shared-uplink Hysteria2 carrier."""
    data = example_config()
    tcp = {
        "label": "fixed quota exit",
        "carrier": {**copy.deepcopy(data["carrier"]), "route_congestion_control": "bbr"},
        "vpn": copy.deepcopy(data["vpn"]),
        "shaping": {"egress_kbit": 2000, "carrier_kbit": 1600},
    }
    shared = {
        "label": "shared uplink exit",
        "carrier": {
            **copy.deepcopy(data["carrier"]),
            "endpoint": "203.0.113.9:443",
            "protocol": "hysteria2",
        },
        "vpn": copy.deepcopy(data["vpn"]),
        "shaping": {"congestion_control": "bbr"},
    }
    data["carrier_profiles"] = {"tcp-fixed": tcp, "hy2-shared": shared}
    data["carrier_profile"] = "tcp-fixed"
    data["carrier"] = copy.deepcopy(tcp["carrier"])
    data["shaping"] = copy.deepcopy(tcp["shaping"])
    return data


def test_declared_rates_pace_the_hysteria2_carrier_on_both_sides():
    data = example_config()
    data["carrier"] = {**data["carrier"], "protocol": "hysteria2", "up_mbps": 2, "down_mbps": 20}
    outbound = json.loads(rendered("ingress", data)["carrier.json"])["outbounds"][0]
    assert (outbound["up_mbps"], outbound["down_mbps"]) == (2, 20)
    # Rates are declared from the ingress side, so the exit inbound mirrors them.
    inbound = json.loads(rendered("exit", data)["exit.json"])["inbounds"][0]
    assert (inbound["up_mbps"], inbound["down_mbps"]) == (20, 2)


def test_an_unpaced_carrier_declares_no_rates_and_keeps_reacting_to_loss():
    data = example_config()
    data["carrier"] = {**data["carrier"], "protocol": "hysteria2"}
    config = validate_config(data)
    assert config.carrier.paced is False
    outbound = json.loads(rendered("ingress", data)["carrier.json"])["outbounds"][0]
    inbound = json.loads(rendered("exit", data)["exit.json"])["inbounds"][0]
    assert not {"up_mbps", "down_mbps"} & set(outbound) | {"up_mbps", "down_mbps"} & set(inbound)


@pytest.mark.parametrize(
    "carrier",
    [
        {"up_mbps": 5},
        {"down_mbps": 5},
        {"up_mbps": 5, "down_mbps": 5},
        {"protocol": "hysteria2", "route_congestion_control": "bbr"},
    ],
)
def test_rates_need_both_directions_and_the_matching_carrier(carrier):
    with pytest.raises(ValueError):
        WayviaConfig.model_validate({**example_config(), "carrier": {**CARRIER, **carrier}})


CARRIER = example_config()["carrier"]


def test_the_ingress_pins_congestion_control_for_the_carrier_address_only():
    data = example_config()
    data["carrier"] = {
        **data["carrier"],
        "endpoint": "203.0.113.9:443",
        "route_congestion_control": "bbr",
    }
    files = rendered("ingress", data)
    assert json.loads(files["manifest.json"])["carrier_route"] == {
        "destination": "203.0.113.9",
        "congestion_control": "bbr",
    }
    plan = build_plan("ingress", "1", files, "b" * 8)
    action = next(a for a in plan.actions if a.kind == "carrier_route")
    assert action.route.destination == "203.0.113.9"
    # The exit never carries this action; it tunes its own outbound instead.
    assert "carrier_route" not in json.loads(rendered("exit", data)["manifest.json"])


def test_the_route_action_stays_present_so_removing_it_removes_the_route():
    plan = build_plan("ingress", "1", rendered("ingress", example_config()), "b" * 8)
    assert next(a for a in plan.actions if a.kind == "carrier_route").route is None


def test_a_hostname_carrier_cannot_pin_a_route():
    data = example_config()
    data["carrier"] = {**data["carrier"], "route_congestion_control": "bbr"}
    with pytest.raises(WayviaError) as error:
        rendered("ingress", data)
    assert error.value.code == "carrier_route_requires_ipv4_endpoint"


def test_route_parameters_belong_to_a_route_action():
    route = RouteSpec(destination="203.0.113.9", congestion_control="bbr")
    with pytest.raises(ValueError):
        Action(kind="shaping", resource="wayvia_shaping", interface="eth0", route=route)
    with pytest.raises(ValueError):
        Action(kind="carrier_route", resource="wayvia_carrier_route", interface="eth0", route=route)
    with pytest.raises(ValueError):
        RouteSpec(destination="2001:db8::1", congestion_control="bbr")


def test_profiles_describe_the_alternatives_and_name_the_active_one():
    summary = describe_carrier_profiles(validate_config(profiles()))
    assert summary["active"] == "tcp-fixed"
    assert [p["name"] for p in summary["profiles"]] == ["hy2-shared", "tcp-fixed"]
    assert [p["active"] for p in summary["profiles"]] == [False, True]
    assert summary["profiles"][0]["carrier_protocol"] == "hysteria2"
    assert summary["profiles"][1]["route_congestion_control"] == "bbr"


def test_selecting_a_profile_puts_its_carrier_vpn_and_shaping_in_force():
    updated = select_carrier_profile(profiles(), "hy2-shared")
    config = validate_config(updated)
    assert config.carrier_profile == "hy2-shared"
    assert config.carrier.protocol == "hysteria2"
    assert config.carrier.endpoint == "203.0.113.9:443"
    assert config.shaping.congestion_control == "bbr"
    assert config.shaping.egress_kbit is None
    # The alternatives travel with the file, so switching back needs no other copy.
    assert set(config.carrier_profiles) == {"tcp-fixed", "hy2-shared"}
    assert (
        validate_config(select_carrier_profile(updated, "tcp-fixed")).carrier.protocol == "trojan"
    )


def test_a_profile_without_shaping_removes_the_previous_shaping():
    data = profiles()
    data["carrier_profiles"]["hy2-shared"].pop("shaping")
    config = validate_config(select_carrier_profile(data, "hy2-shared"))
    assert config.shaping is None


def test_a_configuration_cannot_claim_a_profile_it_is_not_running():
    data = profiles()
    with pytest.raises(ValueError):
        WayviaConfig.model_validate({**data, "carrier_profile": "hy2-shared"})
    with pytest.raises(ValueError):
        WayviaConfig.model_validate({**data, "carrier_profile": "missing"})
    without_name = {k: v for k, v in data.items() if k != "carrier_profile"}
    with pytest.raises(ValueError):
        WayviaConfig.model_validate(without_name)


def test_an_unusable_profile_is_rejected_before_anything_is_written():
    data = profiles()
    data["carrier_profiles"]["broken"] = {
        "label": "udp without a quic carrier",
        "carrier": copy.deepcopy(CARRIER),
        "vpn": {**example_config()["vpn"], "transport": "udp"},
    }
    with pytest.raises(ValueError):
        WayviaConfig.model_validate(data)
    with pytest.raises(WayviaError) as error:
        select_carrier_profile(profiles(), "absent")
    assert error.value.code == "unknown_carrier_profile"


def test_a_single_gateway_deployment_declares_no_carrier_profiles():
    data = example_config(provider=True)
    data["carrier_profiles"] = profiles()["carrier_profiles"]
    data["carrier_profile"] = "tcp-fixed"
    with pytest.raises(ValueError):
        WayviaConfig.model_validate(data)


def test_the_cli_rewrites_only_the_carrier_fields(tmp_path):
    from typer.testing import CliRunner

    from wayvia.cli import app

    path = tmp_path / "config.yaml"
    data = profiles()
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    path.chmod(0o600)
    runner = CliRunner()
    arguments = ["--data-dir", str(tmp_path), "--config", str(path), "carrier"]
    result = runner.invoke(app, [*arguments, "use", "hy2-shared"])
    assert result.exit_code == 0, result.output
    written = yaml.safe_load(path.read_text())
    assert written["carrier_profile"] == "hy2-shared"
    assert written["carrier"]["protocol"] == "hysteria2"
    assert path.stat().st_mode & 0o777 == 0o600
    # Everything outside the carrier fields is left exactly as it was.
    untouched = {
        k: v for k, v in data.items() if k not in {"carrier", "shaping", "carrier_profile"}
    }
    assert {k: written[k] for k in untouched} == untouched
    listed = json.loads(runner.invoke(app, [*arguments, "list"]).output)
    assert listed["active"] == "hy2-shared"
    unknown = runner.invoke(app, [*arguments, "use", "absent"])
    assert unknown.exit_code != 0
    assert yaml.safe_load(path.read_text())["carrier_profile"] == "hy2-shared"


class FakeRunner:
    """Records `ip` invocations and answers route queries from a fixed table."""

    def __init__(self, show=None, get=None, fail_get=False):
        self.show, self.get, self.fail_get = show, get, fail_get
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        text = ""
        if argv[:4] == ["ip", "-j", "route", "show"]:
            text = json.dumps(self.show or [])
        elif argv[:4] == ["ip", "-j", "route", "get"]:
            if self.fail_get:
                return SimpleNamespace(stdout="", returncode=2)
            text = json.dumps(self.get or [])
        return SimpleNamespace(stdout=text, returncode=0)


def executor(tmp_path, runner):
    return LinuxExecutor(
        runner=runner,
        config_dir=tmp_path / "config",
        state_dir=tmp_path / "state",
        unit_dir=tmp_path / "units",
        enforce_environment=False,
    )


RESOLVED = [{"dst": "203.0.113.9", "gateway": "10.0.0.1", "dev": "eth0", "prefsrc": "10.0.0.5"}]
ACTION = Action(
    kind="carrier_route",
    resource="wayvia_carrier_route",
    route=RouteSpec(destination="203.0.113.9", congestion_control="bbr"),
)


def test_applying_the_route_keeps_the_path_the_host_already_resolves(tmp_path):
    runner = FakeRunner(get=RESOLVED)
    executor(tmp_path, runner).apply(ACTION)
    replace = next(c for c in runner.calls if c[:3] == ["ip", "route", "replace"])
    assert replace == [
        "ip",
        "route",
        "replace",
        "203.0.113.9/32",
        "via",
        "10.0.0.1",
        "dev",
        "eth0",
        "src",
        "10.0.0.5",
        "congctl",
        "bbr",
    ]
    assert ["modprobe", "tcp_bbr"] in runner.calls
    state = json.loads((tmp_path / "state" / "carrier-route.json").read_text())
    assert state["destination"] == "203.0.113.9" and state["previous"] is None


def test_an_unreachable_carrier_endpoint_fails_instead_of_guessing(tmp_path):
    with pytest.raises(AdapterError) as error:
        executor(tmp_path, FakeRunner(fail_get=True)).apply(ACTION)
    assert error.value.code == "ROUTE_UNRESOLVED"
    with pytest.raises(AdapterError):
        executor(tmp_path, FakeRunner(get=[{"dst": "203.0.113.9"}])).apply(ACTION)


def test_rollback_removes_a_route_wayvia_added(tmp_path):
    runner = FakeRunner(get=RESOLVED)
    agent = executor(tmp_path, runner)
    before = agent.capture(ACTION)
    assert before["exists"] is False
    agent.apply(ACTION)
    runner.show = [{"dst": "203.0.113.9", "dev": "eth0", "congctl": "bbr"}]
    agent.rollback(ACTION, before)
    assert ["ip", "route", "del", "203.0.113.9/32"] in runner.calls
    assert not (tmp_path / "state" / "carrier-route.json").exists()


def test_rollback_restores_the_route_that_was_there_before(tmp_path):
    existing = [
        {"dst": "203.0.113.9", "gateway": "10.0.0.9", "dev": "eth1", "metric": 50},
    ]
    runner = FakeRunner(show=existing, get=RESOLVED)
    agent = executor(tmp_path, runner)
    agent._claim(ACTION)  # An earlier generation owned this route.
    before = agent.capture(ACTION)
    assert before["exists"] is True and before["owned"] is True
    agent.apply(ACTION)
    agent.rollback(ACTION, before)
    assert runner.calls[-1] == [
        "ip",
        "route",
        "replace",
        "203.0.113.9/32",
        "via",
        "10.0.0.9",
        "dev",
        "eth1",
        "metric",
        "50",
    ]


def test_an_absent_route_action_leaves_an_unowned_route_alone(tmp_path):
    empty = Action(kind="carrier_route", resource="wayvia_carrier_route")
    runner = FakeRunner(show=[{"dst": "203.0.113.9", "dev": "eth0"}])
    agent = executor(tmp_path, runner)
    agent.apply(empty)
    assert not [c for c in runner.calls if c[:3] == ["ip", "route", "replace"]]
    assert not [c for c in runner.calls if c[:3] == ["ip", "route", "del"]]


def test_disabling_the_route_restores_what_preceded_it(tmp_path):
    runner = FakeRunner(show=[{"dst": "203.0.113.9", "dev": "eth1", "metric": 7}], get=RESOLVED)
    agent = executor(tmp_path, runner)
    agent.apply(ACTION)
    agent.apply(Action(kind="carrier_route", resource="wayvia_carrier_route"))
    assert runner.calls[-1] == [
        "ip",
        "route",
        "replace",
        "203.0.113.9/32",
        "dev",
        "eth1",
        "metric",
        "7",
    ]
    assert not (tmp_path / "state" / "carrier-route.json").exists()
