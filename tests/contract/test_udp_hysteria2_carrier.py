"""ADR 016: OpenVPN UDP carried as Hysteria2 datagrams between ingress and exit."""

import json

import pytest
from pydantic import ValidationError
from test_topology import probes

from wayvia.adapters.base import AdapterError
from wayvia.adapters.linux import guard_rules, unit_content
from wayvia.agent.models import Probe
from wayvia.agent.planner import build_plan
from wayvia.agent.validation import validate_plan_topology, validate_server_artifact
from wayvia.config import WayviaConfig, example_config
from wayvia.render import ServerRenderer


def udp_config(**carrier):
    data = example_config()
    data["carrier"] = {**data["carrier"], "protocol": "hysteria2", **carrier}
    data["vpn"] = {**data["vpn"], "transport": "udp"}
    return WayviaConfig.model_validate(data)


def render(role, config=None):
    return ServerRenderer(config or udp_config()).render(
        role, [{"id": "one", "password": "p" * 32}], {"carrier-credential": "c" * 32}
    )


def options(text):
    return {line.split()[0]: line.split()[1:] for line in text.splitlines() if line.strip()}


def udp_probes():
    rows = list(probes())
    rows[1] = Probe(
        layer="carrier",
        kind="vpn_handshake",
        target="10.89.0.1",
        port=11940,
        namespace="wayvia-egress",
    )
    return tuple(rows)


def exit_probes():
    return (
        Probe(layer="access", kind="udp_listener", target="127.0.0.1", port=443),
        Probe(layer="carrier", kind="vpn_handshake", target="127.0.0.1", port=1194),
        Probe(layer="vpn", kind="vpn_session", target="10.77.0.2", expected="tun0"),
        Probe(
            layer="egress", kind="http", target="https://example.test/ip", expected="203.0.113.2"
        ),
        Probe(layer="dns", kind="dns", target="1.1.1.1", port=53, expected="example.test"),
        Probe(layer="ipv6", kind="ipv6_guard"),
        Probe(layer="return", kind="route", target="198.51.100.2", expected="eth0"),
    )


def test_ingress_renders_a_udp_vpn_and_a_hysteria2_carrier():
    files = render("ingress")
    for name, content in files.items():
        validate_server_artifact(name, content)
    client = options(files["vpn-client.conf"])
    assert client["proto"] == ["udp"] and client["remote"] == ["10.89.0.1", "11940"]
    assert "socks-proxy" not in client and "socket-flags" not in client
    assert client["mssfix"] == ["1100"]
    carrier = json.loads(files["carrier.json"])
    inbound, outbound = carrier["inbounds"][0], carrier["outbounds"][0]
    assert (inbound["type"], inbound["listen"], inbound["listen_port"]) == (
        "direct",
        "10.89.0.1",
        11940,
    )
    assert (inbound["override_address"], inbound["override_port"]) == ("127.0.0.1", 1194)
    assert outbound["type"] == "hysteria2" and outbound["tls"]["insecure"] is False
    assert outbound["obfs"]["type"] == "salamander" and len(outbound["obfs"]["password"]) == 32
    assert carrier["route"]["rules"][0]["network"] == "udp"


def test_exit_renders_a_hysteria2_inbound_restricted_to_the_local_vpn():
    files = render("exit")
    for name, content in files.items():
        validate_server_artifact(name, content)
    server = options(files["vpn-server.conf"])
    assert server["proto"] == ["udp"] and server["local"] == ["127.0.0.1"]
    exit_config = json.loads(files["exit.json"])
    inbound = exit_config["inbounds"][0]
    assert inbound["type"] == "hysteria2" and inbound["tls"]["alpn"] == ["h3"]
    rule = exit_config["route"]["rules"][0]
    assert (rule["network"], rule["port"], rule["override_port"]) == ("udp", 1194, 1194)
    ingress_obfs = json.loads(render("ingress")["carrier.json"])["outbounds"][0]["obfs"]
    assert inbound["obfs"] == ingress_obfs  # Both ends derive the same key.


def test_udp_plans_pass_topology_with_udp_probes():
    validate_plan_topology(build_plan("ingress", "1", render("ingress"), "b", probes=udp_probes()))
    validate_plan_topology(
        build_plan("exit", "1", render("exit"), "b", probes=exit_probes(), exit_interface="eth0")
    )


def test_udp_plans_reject_tcp_probe_shapes():
    with pytest.raises(AdapterError):
        validate_plan_topology(build_plan("ingress", "1", render("ingress"), "b", probes=probes()))
    tcp_access = (
        Probe(layer="access", kind="trojan_vpn", target="127.0.0.1", port=443),
        *exit_probes()[1:],
    )
    with pytest.raises(AdapterError):
        validate_plan_topology(
            build_plan("exit", "1", render("exit"), "b", probes=tcp_access, exit_interface="eth0")
        )


def test_carrier_and_transport_must_match():
    for carrier, transport in (("trojan", "udp"),):
        data = example_config()
        data["carrier"] = {**data["carrier"], "protocol": carrier}
        data["vpn"] = {**data["vpn"], "transport": transport}
        with pytest.raises(ValidationError):
            WayviaConfig.model_validate(data)


def test_tcp_deployments_are_unchanged(tmp_path):
    data = example_config()
    files = ServerRenderer(WayviaConfig.model_validate(data)).render(
        "ingress", [{"id": "one", "password": "p" * 32}], {"carrier-credential": "c" * 32}
    )
    assert options(files["vpn-client.conf"])["proto"] == ["tcp-client"]
    (tmp_path / "carrier.json").write_text(files["carrier.json"])
    assert "v2raya" in unit_content("wayvia-carrier.service", tmp_path)


def test_udp_carrier_runs_sing_box_and_the_namespace_may_reach_it(tmp_path):
    (tmp_path / "carrier.json").write_text(render("ingress")["carrier.json"])
    unit = unit_content("wayvia-carrier.service", tmp_path)
    assert f"sing-box run -c {tmp_path}/carrier.json" in unit and "v2raya" not in unit
    assert "ip daddr 10.89.0.1 udp dport 11940 accept" in guard_rules(namespace=True)


def stream_config():
    return udp_config_tcp()


def udp_config_tcp():
    data = example_config()
    data["carrier"] = {**data["carrier"], "protocol": "hysteria2"}
    return WayviaConfig.model_validate(data)


def test_hysteria2_stream_mode_keeps_the_openvpn_tcp_hop():
    files = render("ingress", stream_config())
    for name, content in files.items():
        validate_server_artifact(name, content)
    client = options(files["vpn-client.conf"])
    assert client["proto"] == ["tcp-client"] and client["socks-proxy"] == ["10.89.0.1", "1080"]
    carrier = json.loads(files["carrier.json"])
    assert carrier["inbounds"][0]["type"] == "socks"
    assert carrier["inbounds"][0]["listen_port"] == 1080
    assert carrier["outbounds"][0]["type"] == "hysteria2"
    assert carrier["route"]["rules"][0]["network"] == "tcp"
    exit_files = render("exit", stream_config())
    for name, content in exit_files.items():
        validate_server_artifact(name, content)
    exit_config = json.loads(exit_files["exit.json"])
    assert exit_config["inbounds"][0]["type"] == "hysteria2"
    assert exit_config["route"]["rules"][0]["network"] == "tcp"
    assert options(exit_files["vpn-server.conf"])["proto"] == ["tcp-server"]
    validate_plan_topology(
        build_plan("ingress", "1", render("ingress", stream_config()), "b", probes=probes())
    )
    validate_plan_topology(
        build_plan("exit", "1", exit_files, "b", probes=exit_probes(), exit_interface="eth0")
    )
