"""Unprivileged single-host data plane. Only validated outbounds are cached."""

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from wayvia.adapters.linux import atomic_write
from wayvia.agent.http_probe import observe_http
from wayvia.agent.probe_runtime import PROBE_USER, RelayOptions, trojan_relay
from wayvia.agent.server import serve_socket
from wayvia.errors import ExitCode, WayviaError
from wayvia.legacy_selector import read_users
from wayvia.provider.feed import (
    core_config,
    fetch,
    named_node,
    parse_nodes,
    route_password,
    validate_node,
)
from wayvia.secrets import SecretStore
from wayvia.storage import Database


def failed(code):
    return WayviaError(code, "Provider gateway operation failed", exit_code=ExitCode.RUNTIME)


def pool_accepts(node):
    # Authenticate without issuing CONNECT: no slot is borrowed from a live user.
    credentials = [node[k].encode() for k in ("username", "password")]
    packet = b"\x01" + b"".join(bytes([len(v)]) + v for v in credentials)
    try:
        with socket.create_connection((node["server"], node["port"]), timeout=1) as sock:
            with sock.makefile("rb") as stream:
                sock.sendall(b"\x05\x01\x02")
                if stream.read(2) != b"\x05\x02":
                    return False
                sock.sendall(packet)
                return stream.read(2) == b"\x01\x00"
    except OSError:
        return False


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class ProviderRuntime:
    def __init__(self, root, config):
        self.root = Path(root).resolve()
        self.state = self.root / "provider"
        self.state.mkdir(mode=0o700, exist_ok=True)
        self.store = SecretStore(self.root / "secrets")
        self.db = Database(self.root / "metadata.db")
        self.config = config
        self.revision = config.revision
        self.process = self.document = self.nodes = self.generation = None
        self.probe_password = secrets.token_urlsafe(32)
        self.next_refresh = self.next_retry = 0
        self.device_revision = -1
        self.legacy_socket = os.environ.get("WAYVIA_LEGACY_USERS_SOCKET")
        self.legacy_users = self.applied_legacy_users = []
        self.legacy_available = None
        self.last_error = self.probe_error = None
        self.blocked = self.state / "blocked"
        self.cache = self.state / "node.json"

    def credentials(self):
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM devices").fetchall()
        revision = max((row["revision"] for row in rows), default=0)
        users = [
            {"username": row["id"], "password": self.store.read(row["secret_ref"])}
            for row in rows
            if row["status"] != "revoked" and row["desired_action"] != "revoke"
        ]
        users.append({"username": PROBE_USER, "password": self.probe_password})
        return users + self.legacy_users, revision

    def document_for(self, nodes):
        for route, node in zip(self.config.provider.routes, nodes[1:], strict=True):
            if route.on_demand and (node["type"] != "socks5" or node["username"] != route.id):
                raise failed("provider_pool_binding_invalid")
        users, revision = self.credentials()
        ref = self.config.entry.tls_certificate_ref
        return core_config(
            self.config,
            nodes,
            users,
            self.store.root / (ref + ".crt"),
            self.store.root / (ref + ".key"),
        ), revision

    def spawn(self, document, *, candidate=False):
        endpoints = [(item["listen"], item["port"]) for item in document["listeners"]]
        # Mihomo can stay alive after a bind failure. Refuse an already occupied listener.
        for endpoint in endpoints:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as test:
                test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                test.bind(endpoint)
        with tempfile.NamedTemporaryFile(dir=self.state, suffix=".json") as file:
            file.write(json.dumps(document).encode())
            file.flush()
            home = self.state / ("candidate" if candidate else "active")
            home.mkdir(mode=0o700, exist_ok=True)
            cmd = ["mihomo", "-d", str(home), "-f", file.name]
            quiet = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": {**os.environ, "SAFE_PATHS": str(self.store.root)},
            }
            if subprocess.run([*cmd, "-t"], timeout=10, **quiet).returncode:
                raise failed("provider_config_rejected")
            process = subprocess.Popen(cmd, **quiet)
            try:
                until = time.monotonic() + 5
                while process.poll() is None and time.monotonic() < until:
                    try:
                        for address, port in endpoints:
                            host = "127.0.0.1" if address == "0.0.0.0" else address
                            with socket.create_connection((host, port), timeout=0.15):
                                pass
                        return process
                    except OSError:
                        time.sleep(0.05)
                raise failed("provider_listener_failed")
            except BaseException:
                stop(process)
                raise

    def probe_route(self, document, route):
        listener = document["listeners"][0]
        address = listener["listen"] if listener["listen"] != "0.0.0.0" else "127.0.0.1"
        # Reuse the actual TLS/Trojan relay used by the two-host ingress probe.
        password = route_password(self.probe_password, getattr(route, "id", None))
        inbound = {
            "type": "trojan",
            "users": [{"name": PROBE_USER, "password": password}],
            "tls": {"certificate_path": listener["certificate"]},
        }
        payload = {
            "kind": "trojan_http",
            "target": address,
            "port": listener["port"],
            "timeout": 8,
            "url": self.config.provider.probe_url,
            "expected": route.expected_exit_ip,
        }
        manifest = {"role": "ingress", "entry_server_name": self.config.entry.server_name}

        @contextlib.contextmanager
        def connect(timeout):
            observation = {}
            with trojan_relay(
                {**payload, "timeout": timeout}, {"inbounds": [inbound]}, manifest, observation
            ) as port:
                yield RelayOptions(port, observation)

        return observe_http(payload, connect=connect)

    def probe(self, document):
        provider = self.config.provider
        # The local pool verifies both the official selector and the exit when it
        # leases a slot. Bulk background probes must not occupy user-owned slots.
        for route, node in zip(provider.routes, document["proxies"][1:], strict=True):
            if route.on_demand and not pool_accepts(node):
                self.probe_error = "official_pool_unavailable"
                return False
        eager = [provider, *(r for r in provider.routes if not r.on_demand)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = pool.map(lambda route: self.probe_route(document, route), eager)
            failure = next((r for r in results if not r["healthy"]), None)
        self.probe_error = failure.get("error") if failure else None
        return failure is None

    def activate(self, nodes):
        document, revision = self.document_for(nodes)
        stop(self.process)
        self.process = self.document = None
        self.process = self.spawn(document)
        self.document, self.nodes = document, nodes
        self.device_revision, self.generation = revision, uuid.uuid4().hex
        self.applied_legacy_users = self.legacy_users

    def refresh(self):
        provider = self.config.provider
        routes = [provider, *provider.routes]
        refs = [r.subscription_ref or provider.subscription_ref for r in routes]
        sources = {ref: self.store.read(ref).strip() for ref in dict.fromkeys(refs)}
        # Preserve the binding of deployed single-node caches.
        source_key = (
            next(iter(sources.values()))
            if len(sources) == 1
            else json.dumps(sources, sort_keys=True)
        )
        binding = hashlib.sha256((self.revision + source_key).encode()).hexdigest()
        if self.nodes is None and self.cache.exists():
            try:
                saved = json.loads(self.cache.read_text())
                raw = (
                    saved.get("nodes", [saved.get("node")])
                    if isinstance(saved, dict) and saved.get("binding") == binding
                    else []
                )
                cached = (
                    [validate_node(n) for n in raw]
                    if isinstance(raw, list) and len(raw) == len(routes)
                    else []
                )
            except (ValueError, WayviaError):
                cached = []
            if cached:
                self.activate(cached)

        def load_source(source):
            # A private proxies object can carry a registered Wayvia device's single node.
            return parse_nodes(source.encode() if source.startswith("{") else fetch(source))

        with ThreadPoolExecutor(max_workers=8) as pool:
            feeds = dict(zip(sources, pool.map(load_source, sources.values()), strict=True))
        candidate = [
            named_node(feeds[ref], route.node) for ref, route in zip(refs, routes, strict=True)
        ]
        for node, route, ref in zip(candidate, routes, refs, strict=True):
            if node["type"] == "socks5" and (
                not getattr(route, "on_demand", False) or not sources[ref].startswith("{")
            ):
                raise failed("provider_pool_requires_local_binding")
        if candidate != self.nodes or self.process is None or self.process.poll() is not None:
            document, _ = self.document_for(candidate)
            listener = document["listeners"][0]
            # Candidate probes only need the raw TLS endpoint. The active WS port stays live.
            document["listeners"] = [listener]
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                listener.update(listen="127.0.0.1", port=sock.getsockname()[1])
            process = self.spawn(document, candidate=True)
            try:
                if not self.probe(document):
                    raise WayviaError(
                        "provider_exit_mismatch_or_unreachable",
                        "Candidate exit verification failed",
                        details={"reason": self.probe_error},
                        exit_code=ExitCode.RUNTIME,
                    )
            finally:
                stop(process)
            old = self.nodes
            try:
                self.activate(candidate)
                if not self.probe(self.document):
                    raise failed("provider_ingress_probe_failed")
                atomic_write(self.cache, json.dumps({"binding": binding, "nodes": candidate}))
            except Exception:
                stop(self.process)
                self.process = self.document = self.nodes = None
                if old is not None:
                    self.activate(old)
                raise
        elif not self.probe(self.document):
            raise failed("provider_ingress_probe_failed")
        self.last_error = None
        return {"status": "active", "revision": self.revision}

    def maintain(self):
        if self.blocked.exists():
            return
        now = time.monotonic()
        if now < self.next_retry:
            return
        self.next_retry = now + 2
        if self.legacy_socket:
            try:
                self.legacy_users = read_users(self.legacy_socket)
                self.legacy_available = True
            except (OSError, ValueError):
                self.legacy_users = []
                self.legacy_available = False
        try:
            if self.nodes and self.applied_legacy_users != self.legacy_users:
                self.activate(self.nodes)
            if now >= self.next_refresh:
                self.next_refresh = now + self.config.provider.refresh_seconds
                self.refresh()
            if self.nodes:
                with self.db.connect() as conn:
                    revision = conn.execute(
                        "SELECT coalesce(max(revision), 0) FROM devices"
                    ).fetchone()[0]
                if (
                    self.process is None
                    or self.process.poll() is not None
                    or revision != self.device_revision
                ):
                    self.activate(self.nodes)
        except (OSError, ValueError, subprocess.SubprocessError, WayviaError) as exc:
            self.last_error = getattr(exc, "code", "provider_unavailable")
            self.next_refresh = min(self.next_refresh, now + 60)
            # Fail closed if the credential snapshot could not be rebuilt.
            with self.db.connect() as conn:
                latest = conn.execute("SELECT coalesce(max(revision), 0) FROM devices").fetchone()[
                    0
                ]
            if latest != self.device_revision or self.applied_legacy_users != self.legacy_users:
                stop(self.process)
                self.process = None

    def dispatch(self, request):
        op = request.get("operation")
        if op == "sync_devices" and set(request) == {"operation", "revision", "devices"}:
            # Read the committed desired credentials, including pending revocations.
            try:
                if self.nodes is None:
                    self.refresh()
                if (
                    not self.process
                    or self.process.poll() is not None
                    or self.device_revision != request["revision"]
                    or self.blocked.exists()
                ):
                    self.activate(self.nodes)
                if self.device_revision != request["revision"]:
                    raise failed("provider_credential_revision_mismatch")
                self.blocked.unlink(missing_ok=True)
                return {"status": "active", "revision": self.device_revision}
            except Exception:
                self.block()
                raise
        if set(request) != {"operation"}:
            raise failed("provider_request_invalid")
        if op == "block_ingress":
            return self.block()
        if op == "provider_refresh" and not self.blocked.exists():
            return self.refresh()
        if op == "status":
            healthy = (
                self.process is not None
                and self.process.poll() is None
                and not self.blocked.exists()
                and self.probe(self.document)
            )
            return {
                "role": "provider",
                "id": self.generation,
                "generation": self.generation,
                "revision": self.revision,
                "status": "healthy" if healthy else "unavailable",
                "check": "authenticated_ingress_exit_ip",
                "observed_at": time.time(),
                "last_refresh_error": self.last_error,
                "legacy_credentials_available": self.legacy_available,
            }
        raise failed("provider_operation_unavailable")

    def block(self):
        stop(self.process)
        self.process = self.document = None
        atomic_write(self.blocked, "blocked\n")
        return {"status": "blocked"}


def run(root, config):
    if config.provider is None or ipaddress.ip_address(config.entry.listen).version != 4:
        raise WayviaError(
            "provider_config_required", "Expected a provider configuration with IPv4 ingress"
        )
    version = subprocess.check_output(["mihomo", "-v"], text=True, timeout=5)
    if not re.search(r"\bv1\.19\.32\b", version):
        raise failed("VERSION_MISMATCH")
    runtime = ProviderRuntime(root, config)

    def terminate(_signum, _frame):
        raise SystemExit(0)

    previous_handler = signal.signal(signal.SIGTERM, terminate)
    try:
        serve_socket(
            runtime.root / "provider.sock", os.getuid(), runtime.dispatch, maintain=runtime.maintain
        )
    finally:
        stop(runtime.process)
        signal.signal(signal.SIGTERM, previous_handler)
