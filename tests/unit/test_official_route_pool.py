import asyncio
import contextlib
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from wayvia.client.profiles import inspect
from wayvia.config import WayviaConfig, example_config
from wayvia.errors import WayviaError
from wayvia.provider.feed import validate_node
from wayvia.provider.route_pool import RoutePool, address, close
from wayvia.render import ProfileRenderer


def test_alternate_observer_keeps_the_official_exit_pin():
    primary, alternate = "https://primary.invalid", "https://alternate.invalid"
    pool = RoutePool({"routes": {}, "probe_url": primary, "alternate_probe_url": alternate}, [])
    entry = {"label": "A", "exits": ["192.0.2.4"]}
    client = Mock()
    client.observe.side_effect = [subprocess.CalledProcessError(28, "curl"), "192.0.2.4"]
    pool.verify(client, entry)
    assert [call.args for call in client.observe.call_args_list] == [(primary,), (alternate,)]
    client.observe.reset_mock()
    client.observe.side_effect = ["192.0.2.99"]
    with pytest.raises(OSError, match="exit changed"):
        pool.verify(client, entry)
    client.observe.assert_called_once_with(primary)
    client.observe.reset_mock()
    client.observe.side_effect = [subprocess.CalledProcessError(60, "curl")]
    with pytest.raises(subprocess.CalledProcessError):
        pool.verify(client, entry)
    client.observe.assert_called_once_with(primary)
    client.observe.reset_mock()
    client.observe.side_effect = [subprocess.TimeoutExpired("curl", 12), "192.0.2.99"]
    with pytest.raises(OSError, match="exit changed"):
        pool.verify(client, entry | {"probe_url": alternate})
    assert [call.args for call in client.observe.call_args_list] == [(alternate,), (primary,)]


def test_all_77_nodes_render_and_follow_the_selected_global_route():
    config = example_config(provider=True)
    config["rulesets"]["domestic-domains"] = {"source": "lab", "version": "1", "domains": ["cn"]}
    config["provider"]["routes"] = [
        {
            "id": f"route-{i}",
            "node": f"upstream-{i}",
            "label": f"line {i}",
            "expected_exit_ip": f"192.0.2.{i}",
            "on_demand": i > 2,
        }
        for i in range(1, 77)
    ]
    renderer = ProfileRenderer(WayviaConfig.model_validate(config))
    doc = yaml.safe_load(renderer.render({"id": "phone"}, "device-secret", "mihomo"))
    assert len(doc["proxies"]) == len({n["password"] for n in doc["proxies"]}) == 77
    assert doc["proxy-groups"][0]["proxies"] == [n["name"] for n in doc["proxies"]]
    assert doc["tun"]["enable"] and doc["proxy-groups"][1]["proxies"] == ["Wayvia"]
    assert inspect(doc, doc)["status"] == "compatible"


@pytest.mark.parametrize(
    "change",
    [{"server": "192.0.2.1"}, {"udp": True}, {"username": "other.user"}, {"password": "x" * 256}],
)
def test_pool_outbound_accepts_only_authenticated_loopback_tcp(change):
    node = {
        "type": "socks5",
        "server": "127.0.0.1",
        "port": 28846,
        "username": "route-1",
        "password": "secret",
    }
    assert validate_node(node)["username"] == "route-1"
    with pytest.raises(WayviaError):
        validate_node(node | change)


def test_independent_live_socks_connections_and_fail_closed_reselection():
    class Slot:
        def __init__(self, number):
            self.data = tmp_path / str(number)
            self.label = None

        def select(self, label):
            self.label = label

        def observe(self, url):
            return {"A": "192.0.2.10", "B": "192.0.2.20", "bad": "192.0.2.30"}[self.label]

        async def backend(self, reader, writer):
            try:
                assert await reader.readexactly(3) == b"\x05\x01\x00"
                writer.write(b"\x05\x00")
                assert await reader.readexactly(3) == b"\x05\x01\x00"
                assert await address(reader, (await reader.readexactly(1))[0]) == b"\x04demo"
                assert await reader.readexactly(2) == b"\x00\x50"
                writer.write(b"\x05\x00\x00\x01" + bytes(6))
                await writer.drain()
                while await reader.read(1):
                    writer.write(self.label.encode())
                    await writer.drain()
            finally:
                await close(writer)

    async def open_route(port, name, password=b"p"):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"\x05\x01\x02")
        await w.drain()
        assert await r.readexactly(2) == b"\x05\x02"
        w.write(b"\x01" + bytes([len(name)]) + name + bytes([len(password)]) + password)
        await w.drain()
        auth = await r.readexactly(2)
        if auth[1]:
            return r, w, False
        w.write(b"\x05\x01\x00\x03\x04demo\x00\x50")
        await w.drain()
        resp = await r.read(10)
        return r, w, resp.startswith(b"\x05\x00")

    async def run():
        slots = [Slot(i) for i in range(2)]
        routes = {
            k: {"label": k, "password": "p", "exits": [ip]}
            for k, ip in [("A", "192.0.2.10"), ("B", "192.0.2.20"), ("bad", "192.0.2.99")]
        }
        pool = RoutePool({"routes": routes, "probe_url": "https://probe.invalid"}, slots)
        async with contextlib.AsyncExitStack() as stack:
            for slot in slots:
                await stack.enter_async_context(
                    await asyncio.start_unix_server(slot.backend, slot.data)
                )
            srv = await stack.enter_async_context(
                await asyncio.start_server(pool.serve, "127.0.0.1", 0)
            )
            port = srv.sockets[0].getsockname()[1]
            _, denied, ok = await open_route(port, b"A", b"wrong")
            assert not ok
            await close(denied)
            ar, aw, a = await open_route(port, b"A")
            br, bw, b = await open_route(port, b"B")
            assert a and b
            for _ in range(2):
                aw.write(b"?")
                bw.write(b"?")
                assert (await ar.readexactly(1), await br.readexactly(1)) == (b"A", b"B")
            await close(aw)
            await close(bw)
            _, mismatch, ok = await open_route(port, b"bad")
            assert not ok
            await close(mismatch)

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        tmp_path = Path(directory)
        asyncio.run(asyncio.wait_for(run(), 5))
