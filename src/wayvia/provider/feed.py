"""Import explicitly selected outbounds and bind them to domestic device credentials."""

import gzip
import hmac
import io
import ipaddress
import json
import re
import ssl
import time
import zlib
from urllib.parse import urlsplit

import httpx
import yaml

from wayvia.config import _UniqueLoader, normalize_domain
from wayvia.errors import WayviaError

LIMIT = 2 * 1024 * 1024
COMMON = {"name", "type", "server", "port", "udp"}
TLS = {"sni", "servername", "skip-cert-verify", "alpn", "client-fingerprint"}
TRANSPORT = {"network", "ws-opts", "grpc-opts"}
FIELDS = {
    "socks5": {"username", "password"},
    "ss": {"cipher", "password"},
    "trojan": TLS | TRANSPORT | {"password"},
    "vless": TLS | TRANSPORT | {"uuid", "tls", "flow", "reality-opts"},
    "vmess": TLS | TRANSPORT | {"uuid", "tls", "alterId", "cipher"},
}


def fetch(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.fragment:
            raise ValueError
        deadline = time.monotonic() + 15
        with (
            httpx.Client(
                verify=ssl.create_default_context(),
                trust_env=False,
                timeout=5,
                follow_redirects=False,
            ) as client,
            client.stream(
                "GET", url, headers={"User-Agent": "mihomo/1.19.32", "Accept-Encoding": "identity"}
            ) as response,
        ):
            response.raise_for_status()
            encoding = response.headers.get("content-encoding", "identity").lower()
            if encoding not in {"identity", "gzip"}:
                raise ValueError
            body = bytearray()
            for part in response.iter_raw():
                if len(body) + len(part) > LIMIT or time.monotonic() > deadline:
                    raise ValueError
                body.extend(part)
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                    body = stream.read(LIMIT + 1)
                if len(body) > LIMIT:
                    raise ValueError
            return bytes(body)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, EOFError, zlib.error):
        raise WayviaError(
            "provider_fetch_failed", "Could not read the bounded HTTPS feed"
        ) from None


def validate_node(raw):
    # Feed rules, listeners, scripts, proxy groups and paths never become core configuration.
    try:
        kind = raw["type"]
        if kind not in FIELDS or set(raw) - (COMMON | FIELDS[kind]):
            raise ValueError
        node = dict(raw, name="provider-exit")
        host, port = node["server"], node["port"]
        if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not isinstance(host, str) or normalize_domain(host) != host.lower():
                raise ValueError from None
        credential = node["password" if kind in {"trojan", "ss", "socks5"} else "uuid"]
        if not isinstance(credential, str) or not credential:
            raise ValueError
        if kind == "socks5" and (
            host != "127.0.0.1"
            or len(credential.encode()) > 255
            or node.get("udp", False)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", node.get("username", ""))
        ):
            raise ValueError
        if kind == "ss" and node.get("cipher") not in {
            "aes-128-gcm",
            "aes-256-gcm",
            "chacha20-ietf-poly1305",
            "xchacha20-ietf-poly1305",
            "2022-blake3-aes-128-gcm",
            "2022-blake3-aes-256-gcm",
            "2022-blake3-chacha20-poly1305",
        }:
            raise ValueError
        if node.get("skip-cert-verify", False) is not False:
            raise ValueError
        if kind in {"vless", "vmess"} and node.get("tls") is not True:
            raise ValueError
        if type(node.get("udp", False)) is not bool:
            raise ValueError
        if node.get("network", "tcp") not in {"tcp", "ws", "grpc"}:
            raise ValueError
        allowed_options = {
            "ws-opts": {"path", "headers", "max-early-data", "early-data-header-name"},
            "grpc-opts": {"grpc-service-name"},
            "reality-opts": {"public-key", "short-id"},
        }
        for key, allowed in allowed_options.items():
            if key in node and (not isinstance(node[key], dict) or set(node[key]) - allowed):
                raise ValueError
        # YAML dates, binary scalars and non-finite numbers cannot enter a core document.
        json.dumps(node, allow_nan=False)
        return node
    except (ValueError, KeyError, TypeError, AttributeError):
        raise WayviaError("provider_node_invalid", "Unsupported or invalid selected node") from None


def parse_nodes(body):
    try:
        if len(body) > LIMIT:
            raise ValueError
        # Disallow references and merge keys in externally supplied YAML.
        depth = 0
        for event in yaml.parse(body, Loader=_UniqueLoader):
            if getattr(event, "anchor", None):
                raise ValueError
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > 24:
                    raise ValueError
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        document = yaml.load(body, Loader=_UniqueLoader)
        nodes = document["proxies"]
        if not isinstance(nodes, list):
            raise ValueError
        return nodes
    except (KeyError, ValueError, TypeError, yaml.YAMLError, RecursionError):
        raise WayviaError("provider_format_invalid", "Expected a Clash YAML proxies list") from None


def named_node(nodes, name):
    matches = [node for node in nodes if isinstance(node, dict) and node.get("name") == name]
    if len(matches) != 1:
        raise WayviaError("provider_selection_failed", "Expected exactly one matching node")
    return validate_node(matches[0])


def select_node(body, name):
    return named_node(parse_nodes(body), name)


def route_password(password, route_id):
    if route_id is None:
        return password
    return hmac.digest(password.encode(), b"wayvia-route-v1\0" + route_id.encode(), "sha256").hex()


def core_config(config, nodes, users, certificate, key):
    from wayvia.config import split_endpoint

    if config.policy.udp == "allow" and not all(node.get("udp", False) for node in nodes):
        raise WayviaError(
            "provider_udp_unavailable", "Selected node must enable UDP for this policy"
        )
    rules = ["IP-CIDR6,::/0,REJECT,no-resolve"]
    if config.policy.udp == "block":
        rules.append("NETWORK,udp,REJECT")
    route_ids = [None, *(r.id for r in config.provider.routes)]
    credentials, proxies = [], []
    for route_id, node in zip(route_ids, nodes, strict=True):
        tag = "provider-exit" if route_id is None else "route-" + route_id
        proxies.append(dict(node, name=tag))
        for user in users:
            scoped = "route_id" in user
            if scoped and user["route_id"] != route_id:
                continue
            password = user["password"] if scoped else route_password(user["password"], route_id)
            username = user["username"] if route_id is None else user["username"] + "." + route_id
            credentials.append({"username": username, "password": password})
            if len(nodes) > 1:
                rules.append(f"IN-USER,{username},{tag}")
    rules.append("MATCH,REJECT" if len(nodes) > 1 else "MATCH,provider-exit")
    ws = config.provider.websocket
    raw_listener = {
        "name": "wayvia-entry",
        "type": "trojan",
        "listen": config.entry.listen,
        "port": ws.probe_port if ws else split_endpoint(config.entry.endpoint)[1],
        "users": credentials,
        "certificate": str(certificate),
        "private-key": str(key),
    }
    listeners = [raw_listener]
    if ws:
        listeners.append(
            {
                "name": "wayvia-websocket",
                "type": "trojan",
                "listen": "127.0.0.1",
                "port": ws.listen_port,
                "users": credentials,
                "ws-path": ws.path,
                # TLS terminates at the same host's HTTPS reverse proxy.
                "allow-insecure": True,
            }
        )
    return {
        "mode": "rule",
        "log-level": "silent",
        "allow-lan": False,
        "ipv6": False,
        "listeners": listeners,
        "proxies": proxies,
        "rules": rules,
    }
