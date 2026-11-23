"""Offline, disposable Linux acceptance of the single-host provider gateway."""

import contextlib
import json
import os
import platform
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import yaml
from mihomo_dns_probe import DNSHandler, query

from wayvia.agent.client import AgentClient
from wayvia.config import WayviaConfig, example_config
from wayvia.errors import WayviaError
from wayvia.provider.runtime import stop
from wayvia.secrets import SecretStore
from wayvia.services.control import AgentDataplane, ControlService


def wait_for(check):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    raise RuntimeError("Disposable service did not become ready")


def open_port(port):
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def main(root, stack):
    interfaces = sorted(path.name for path in Path("/sys/class/net").iterdir())
    caps = next(
        line.split()[1]
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("CapEff:")
    )
    assert os.getuid() == 65534 and interfaces == ["lo"] and int(caps, 16) == 0
    base = [sys.executable, "-c", "from wayvia.cli import app; app()", "--data-dir", str(root)]

    def cli(*args):
        return json.loads(subprocess.check_output([*base, *args], timeout=40))

    assert cli("init")["status"] == "initialized"
    assert "provider" in yaml.safe_load((root / "config.yaml").read_text())
    secret_dir = root / "secrets"
    store = SecretStore(secret_dir)
    cert, key = secret_dir / "entry-tls.crt", secret_dir / "entry-tls.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=provider-lab",
            "-addext",
            "subjectAltName=IP:127.0.0.1,IP:127.0.0.2,IP:127.0.0.3,IP:::1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    os.environ.update(SSL_CERT_FILE=str(cert), CURL_CA_BUNDLE=str(cert))
    node = {
        "name": "Lab egress",
        "type": "ss",
        "server": "127.0.0.1",
        "port": 19838,
        "password": secrets.token_urlsafe(32),
        "cipher": "aes-128-gcm",
        "udp": True,
    }
    provider_path = "/feed/" + secrets.token_hex(16)
    feed = {"proxies": [node]}
    peers = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == provider_path:
                body = json.dumps(feed).encode()
            elif self.path == "/ip":
                peers.append(self.client_address[0])
                body = self.client_address[0].encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 19880), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.server_close)
    stack.callback(server.shutdown)

    class IPv6Target(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    ipv6 = IPv6Target(("::1", 19880), Handler)
    ipv6.socket = tls.wrap_socket(ipv6.socket, server_side=True)
    threading.Thread(target=ipv6.serve_forever, daemon=True).start()
    stack.callback(ipv6.server_close)
    stack.callback(ipv6.shutdown)

    dns_peers = []

    class RecordDNS(DNSHandler):
        def handle(self):
            dns_peers.append(self.client_address[0])
            super().handle()

    dns = socketserver.ThreadingUDPServer(("127.0.0.2", 19853), RecordDNS)
    dns.answer = socket.inet_aton("198.51.100.1")
    dns.queries = []
    threading.Thread(target=dns.serve_forever, daemon=True).start()
    stack.callback(dns.server_close)
    stack.callback(dns.shutdown)
    upstream = {
        "inbounds": [
            {
                "type": "shadowsocks",
                "listen": "127.0.0.1",
                "listen_port": node["port"],
                "method": node["cipher"],
                "password": node["password"],
            }
        ],
        "outbounds": [{"type": "direct", "inet4_bind_address": "127.0.0.8"}],
    }
    path = root / "upstream.json"
    path.write_text(json.dumps(upstream))
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    upstream_process = subprocess.Popen(["sing-box", "run", "-c", str(path)], **quiet)
    stack.callback(stop, upstream_process)
    wait_for(lambda: open_port(node["port"]))
    alternate = dict(
        node, name="Existing private node", port=19841, password=secrets.token_urlsafe(32)
    )
    alt_in = dict(
        upstream["inbounds"][0], listen_port=alternate["port"], password=alternate["password"]
    )
    alternate_path = root / "extra.json"
    alternate_path.write_text(
        json.dumps(
            {
                "inbounds": [alt_in],
                "outbounds": [{"type": "direct", "inet4_bind_address": "127.0.0.9"}],
            }
        )
    )
    alternate_process = subprocess.Popen(["sing-box", "run", "-c", str(alternate_path)], **quiet)
    stack.callback(stop, alternate_process)
    wait_for(lambda: open_port(alternate["port"]))
    store.write("private-node", json.dumps({"proxies": [alternate]}))
    data = example_config(provider=True)
    data["entry"].update(endpoint="127.0.0.1:18443", listen="127.0.0.1", server_name="127.0.0.1")
    data["provider"].update(
        node=node["name"], probe_url="https://127.0.0.2:19880/ip", expected_exit_ip="127.0.0.8"
    )
    data["policy"].update(domestic_domain_rules_ref=None, udp="allow")
    data["provider"]["routes"] = [
        {
            "id": "alternate",
            "label": "备用",
            "subscription_ref": "private-node",
            "node": alternate["name"],
            "expected_exit_ip": "127.0.0.9",
        }
    ]
    data["dns"]["resolvers"]["exit-dns"] = {
        "protocol": "udp",
        "address": "127.0.0.2",
        "port": 19853,
    }
    data["rulesets"] = {
        "local-rules": {"source": "lab", "version": "1", "domains": ["localhost"]},
        "domestic-rules": {"source": "lab", "version": "1", "cidrs": ["127.0.0.3/32"]},
    }
    config = WayviaConfig.model_validate(data)
    (root / "config.yaml").write_text(yaml.safe_dump(data))
    store.write("provider-url", "https://127.0.0.1:19880" + provider_path)

    def start_gateway():
        daemon = subprocess.Popen([*base, "provider", "run"])
        stack.callback(stop, daemon)
        wait_for(lambda: (root / "provider.sock").is_socket() or daemon.poll() is not None)
        assert daemon.poll() is None, "gateway exited before binding"
        return daemon

    daemon = start_gateway()
    rpc = AgentClient(root / "provider.sock")
    service = ControlService(root, config, dataplane=AgentDataplane(root / "provider.sock"))
    state = rpc.request({"operation": "status"})
    if state["status"] != "healthy":
        raise RuntimeError(
            "Gateway failed initial acceptance: " + str(state.get("last_refresh_error"))
        )
    device = cli("device", "add", "lab-phone", "--platform", "android")
    assert device["status"] == "active"
    assert set(cli("config", "publish")["confirmations"]) == {"provider"}
    sub = cli("subscription", "issue", device["id"], "--format", "mihomo")
    api = subprocess.Popen([*base, "serve", "--subscriptions-only", "--port", "19887"])
    stack.callback(stop, api)
    wait_for(lambda: open_port(19887))
    with httpx.Client(base_url="http://127.0.0.1:19887", trust_env=False) as http:
        delivered = http.get(sub["path"])
        assert delivered.status_code == 200 and http.get("/api/v1/status").status_code == 404

    exported = service.fetch_document(sub["token"], "mihomo")["text"]
    assert delivered.text == exported
    assert all(secret not in exported for secret in (node["password"], provider_path, node["name"]))
    profile = yaml.safe_load(exported)
    assert len(profile["proxies"]) == 2 and all(
        p["server"] == "127.0.0.1" for p in profile["proxies"]
    )
    assert alternate["name"] not in exported and alternate["password"] not in exported
    # Exercise the exported rules and entry credentials using a real client mixed port.
    profile.update({"mixed-port": 19889, "log-level": "silent"})
    profile["external-controller"] = "127.0.0.1:19890"
    profile["tun"]["enable"] = False
    client_dir = root / "client"
    client_dir.mkdir()
    client_path = client_dir / "profile.json"
    client_path.write_text(json.dumps(profile))
    client = subprocess.Popen(["mihomo", "-d", str(client_dir), "-f", str(client_path)], **quiet)
    stack.callback(stop, client)
    wait_for(lambda: open_port(19889))

    def request(ip):
        return subprocess.run(
            [
                "curl",
                "-q",
                "-fsS",
                "--max-time",
                "4",
                "--noproxy",
                "",
                "--socks5-hostname",
                "127.0.0.1:19889",
                f"https://{ip}:19880/ip",
            ],
            capture_output=True,
            text=True,
        )

    def choose(index):
        with httpx.Client(trust_env=False) as controller:
            controller.put(
                "http://127.0.0.1:19890/proxies/Wayvia",
                json={"name": profile["proxies"][index]["name"]},
            ).raise_for_status()

    choose(1)
    assert request("127.0.0.2").stdout == "127.0.0.9", "second route selected by the device"
    choose(0)
    assert query(1053, "foreign.test") == "198.51.100.1"
    assert dns.queries == ["foreign.test"] and dns_peers == ["127.0.0.8"], "protected DNS/UDP"
    direct6 = subprocess.run(
        ["curl", "-q", "-fsS", "--noproxy", "*", "https://[::1]:19880/ip"],
        capture_output=True,
        text=True,
    )
    assert direct6.stdout == "::1"
    before = len(peers)
    assert request("[::1]").returncode and len(peers) == before, "protected IPv6 reached target"
    assert request("127.0.0.2").stdout == "127.0.0.8", "foreign route"
    assert request("127.0.0.3").stdout == "127.0.0.1", "domestic route"
    feed["proxies"] = [{**node, "port": 19839}]
    try:
        rpc.request({"operation": "provider_refresh"})
    except WayviaError:
        pass
    else:
        raise AssertionError("unreachable candidate accepted")
    assert request("127.0.0.2").stdout == "127.0.0.8", "previous good node lost"
    stop(upstream_process)
    before = len(peers)
    assert request("127.0.0.2").returncode and len(peers) == before, "direct fallback"
    assert request("127.0.0.3").stdout == "127.0.0.1", "domestic route after outage"
    try:
        service.publish()
    except WayviaError:
        pass
    else:
        raise AssertionError("published an unavailable path")
    replacement = subprocess.Popen(["sing-box", "run", "-c", str(path)], **quiet)
    stack.callback(stop, replacement)
    wait_for(lambda: open_port(node["port"]))
    assert request("127.0.0.2").stdout == "127.0.0.8", "recovery"
    # Rotate the provider credential while retaining the same access subscription.
    upstream["inbounds"][0].update(listen_port=19839, password=secrets.token_urlsafe(32))
    feed["proxies"] = [dict(node, port=19839, password=upstream["inbounds"][0]["password"])]
    path.write_text(json.dumps(upstream))
    rotated = subprocess.Popen(["sing-box", "run", "-c", str(path)], **quiet)
    stack.callback(stop, rotated)
    wait_for(lambda: open_port(19839))
    try:
        refreshed = rpc.request({"operation": "provider_refresh"})
    except WayviaError as exc:
        raise RuntimeError(
            f"valid rotation failed: {exc.code} {exc.details} peers={peers[-4:]}"
        ) from None
    assert refreshed["status"] == "active"
    stop(replacement)
    assert request("127.0.0.2").stdout == "127.0.0.8", "credential update"
    # An unusable feed after a restart must not replace the last validated node.
    feed["proxies"] = []
    stop(daemon)
    daemon = start_gateway()
    assert rpc.request({"operation": "status"})["status"] == "healthy", "cached restart"
    assert request("127.0.0.2").stdout == "127.0.0.8"
    assert service.revoke_device(device["id"])["status"] == "revoked"
    before = len(peers)
    assert request("127.0.0.2").returncode and len(peers) == before, "revoked credential accepted"
    stop(daemon)
    start_gateway()
    assert rpc.request({"operation": "status"})["status"] == "healthy"
    before = len(peers)
    assert request("127.0.0.2").returncode and len(peers) == before, "revocation after restart"
    choose(1)
    assert request("127.0.0.2").returncode and len(peers) == before, "revoked alternate credential"
    return {
        "status": "passed",
        "scope": "disposable Linux, offline TLS feed and source-address echo, client mixed port",
        "architecture": platform.machine(),
        "uid": os.getuid(),
        "interfaces": interfaces,
        "effective_capabilities": caps,
        "upstream": "sing-box 1.14.3 Shadowsocks AEAD",
        "gateway_and_client": "Mihomo 1.19.32",
        "checks": [
            "https_subscription",
            "cli_default_init_and_device_add",
            "private_http_subscription_delivery",
            "provider_only_publication",
            "private_device_profile",
            "authenticated_egress_ip",
            "domestic_direct",
            "foreign_dns_udp_from_provider",
            "protected_ipv6_blocked",
            "unreachable_update_rollback",
            "upstream_outage_blocks_protected_traffic",
            "domestic_during_outage",
            "outage_refuses_publication",
            "upstream_recovery",
            "validated_node_rotation",
            "last_good_cache_after_restart",
            "revoked_device_blocked",
            "revocation_survives_restart",
            "published_selector_switches_verified_egress",
            "revocation_removes_alternate_route",
        ],
    }


if __name__ == "__main__":
    if os.environ.get("WAYVIA_LAB_DISPOSABLE") != "1" or not Path("/.dockerenv").exists():
        raise SystemExit(4)
    with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack:
        print(json.dumps(main(Path(temporary), stack)))
