"""Optional selector for previously issued Mihomo subscriptions on a shared ingress."""

import contextlib
import hmac
import ipaddress
import json
import os
import socket
import sqlite3
from pathlib import Path

from wayvia.secrets import SecretStore


def settings():
    path = os.environ.get("WAYVIA_LEGACY_SELECTOR")
    return json.loads(Path(path).read_text()) if path else None


def legacy_password(password, route):
    message = b"wayvia-legacy-route-v1\0" + route.encode()
    return hmac.digest(password.encode(), message, "sha256").hex()


def extend_profile(document, device_id, password):
    config = settings()
    if not config or device_id not in config["devices"]:
        return
    (primary,) = document["proxies"]
    group = document["proxy-groups"][0]
    if primary["port"] != config["port"]:
        host = primary["server"]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            destination = f"DOMAIN,{host}"
        else:
            kind = "IP-CIDR6" if ip.version == 6 else "IP-CIDR"
            destination = f"{kind},{host}/{ip.max_prefixlen}"
        bootstrap = f"AND,(({destination}),(DST-PORT,{config['port']})),DIRECT"
        document["rules"].insert(0, bootstrap)
    for route, label in config["routes"].items():
        node = {
            **primary,
            "name": "Wayvia · " + label,
            "port": config["port"],
            "network": "ws",
            "ws-opts": {"path": config["path"]},
            "udp": False,
            "password": legacy_password(password, route),
        }
        document["proxies"].append(node)
        group["proxies"].append(node["name"])


def snapshot(root, config):
    """Export only route-scoped credentials for enrolled and currently active devices."""
    store = SecretStore(root / "secrets")
    uri = (root / "metadata.db").as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
        rows = conn.execute(
            "SELECT id, secret_ref FROM devices WHERE status='active' "
            "AND desired_action IS NULL ORDER BY id"
        )
        users = []
        for device_id, ref in rows:
            if device_id in config["devices"]:
                secret = store.read(ref)
                for route in config["routes"]:
                    users.append(
                        {
                            "username": "legacy-" + device_id,
                            "route_id": route,
                            "password": legacy_password(secret, route),
                        }
                    )
        return users


def read_users(path):
    if not path:
        return []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1.5)
        client.connect(path)
        with client.makefile("rb") as stream:
            line = stream.readline(1024 * 1024)
    if not line.endswith(b"\n"):
        raise ValueError("Incomplete legacy credential snapshot")
    users = json.loads(line)
    if not isinstance(users, list) or any(
        not isinstance(u, dict)
        or set(u) != {"username", "password", "route_id"}
        or not all(isinstance(v, str) and v for v in u.values())
        for u in users
    ):
        raise ValueError("Invalid legacy credential snapshot")
    return users


def serve():
    root = Path("/var/lib/wayvia/control")
    with socket.socket(fileno=3) as listener:
        while True:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(1)
                try:
                    users = snapshot(root, settings())
                    connection.sendall(json.dumps(users).encode() + b"\n")
                except (OSError, ValueError, sqlite3.Error):
                    # An incomplete response makes the gateway discard its legacy credentials.
                    continue


if __name__ == "__main__":
    serve()
