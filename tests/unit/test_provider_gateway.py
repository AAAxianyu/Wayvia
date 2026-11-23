import json

import pytest
import yaml
from pydantic import ValidationError

from wayvia.config import WayviaConfig, example_config
from wayvia.errors import WayviaError
from wayvia.provider.feed import core_config, select_node
from wayvia.render import ProfileRenderer

NODE = {
    "name": "Japan",
    "type": "trojan",
    "server": "jp.example",
    "port": 443,
    "password": "upstream-only",
}


def selected(*nodes):
    return select_node(json.dumps({"proxies": nodes, "rules": ["MATCH,DIRECT"]}).encode(), "Japan")


@pytest.fixture(scope="module")
def config():
    data = example_config(provider=True)
    data["rulesets"]["domestic-domains"] = {"source": "lab", "version": "1", "domains": ["cn"]}
    return WayviaConfig.model_validate(data)


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "direct"},
        {"dialer-proxy": "DIRECT"},
        {"skip-cert-verify": True},
        {"ws-opts": {"unknown": "file"}},
        {"port": False},
        {"type": "ss", "cipher": "none"},
    ],
)
def test_feed_cannot_introduce_an_insecure_outbound(changes):
    with pytest.raises(WayviaError):
        selected(NODE | changes)


@pytest.mark.parametrize(
    "body",
    [
        b"proxies: []",
        b"proxies: &a [*a]",
        b"proxies: []\nproxies: []",
        b"proxies: not-a-list",
    ],
)
def test_invalid_feed_fails_without_echoing_it(body):
    with pytest.raises(WayviaError) as exc:
        select_node(body, "Japan")
    assert body.decode() not in str(exc.value)


def test_selects_exactly_one_node_and_only_imports_its_fields():
    with pytest.raises(WayviaError, match="exactly one"):
        selected(NODE, NODE)
    assert selected(NODE, {"name": "Other", "type": "direct"}) == dict(NODE, name="provider-exit")
    document = yaml.safe_dump({"proxies": [NODE | {"alpn": [b"binary"]}]})
    with pytest.raises(WayviaError, match="invalid selected node"):
        select_node(document.encode(), "Japan")


def test_provider_and_self_hosted_require_their_own_fields(config):
    assert config.provider.node == "Japan 01"
    assert config.carrier is None and config.vpn is None
    data = config.model_dump()
    for changes in ({"provider": None}, {"vpn": example_config()["vpn"]}):
        with pytest.raises(ValidationError):
            WayviaConfig.model_validate(data | changes)


def test_gateway_uses_one_upstream_and_requires_udp_support(config):
    node = selected(NODE)
    doc = core_config(config, node, [], "/cert", "/key")
    assert doc["proxies"] == [node]
    assert doc["rules"] == [
        "IP-CIDR6,::/0,REJECT,no-resolve",
        "NETWORK,udp,REJECT",
        "MATCH,provider-exit",
    ]
    cfg = config.model_copy(update={"policy": config.policy.model_copy(update={"udp": "allow"})})
    with pytest.raises(WayviaError, match="UDP"):
        core_config(cfg, node, [], "/cert", "/key")


@pytest.mark.parametrize("format", ["sing-box", "mihomo"])
def test_device_subscription_only_contains_its_entry(config, format):
    text = ProfileRenderer(config).render({"id": "phone"}, "device-only", format)
    doc = yaml.safe_load(text)
    nodes = doc.get("proxies") or [n for n in doc["outbounds"] if n["type"] == "trojan"]
    assert len(nodes) == 1
    assert nodes[0]["server"] == "entry.wayvia.example"
    assert nodes[0]["password"] == "device-only"
    assert not any(value in text for value in ("provider-url", "Japan 01", "probe.wayvia.example"))
