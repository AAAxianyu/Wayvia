"""Talk to a logged-in official OpenWrt client through its local operator socket."""

import http.client
import ipaddress
import json
import socket
import subprocess
import time
from pathlib import Path


class OperatorConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=15)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def operate(control, action, payload=None):
    """Run one official operator action and wait for its pending job to finish."""
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        conn = OperatorConnection(control)
        try:
            conn.request(
                "POST",
                "/" + action,
                json.dumps(payload or {}).encode(),
                {"Content-Type": "application/json", "Connection": "close"},
            )
            response = conn.getresponse()
            body = response.read(2 * 1024 * 1024 + 1)
            if response.status != 200 or len(body) > 2 * 1024 * 1024:
                raise OSError("official control request failed")
            data = json.loads(body)
        finally:
            conn.close()
        if not data.get("ok"):
            raise OSError("official client rejected " + action)
        if not data.get("pending"):
            return data["state"]
        action, payload = "state", {"job": data["job"]}
        time.sleep(0.25)
    raise TimeoutError("official control operation timed out")


class OfficialSlot:
    def __init__(self, directory, number):
        self.control = Path(directory) / f"{number}-control.sock"
        self.data = Path(directory) / f"{number}-data.sock"

    def action(self, action, payload=None):
        return operate(self.control, action, payload)

    @staticmethod
    def choices(state):
        if not (
            state["logged_in"]
            and state["running"]
            and state["mode"] == "global"
            and state["allow_lan"] is False
            and state["transparent"] is False
        ):
            raise OSError("official client is not ready in global explicit-proxy mode")
        for group in state["groups"]:
            if group["name"] == "GLOBAL" and group["selectable"]:
                return group["nodes"]
        raise OSError("official global selector unavailable")

    def select(self, label):
        nodes = self.choices(self.action("state"))
        matches = [n for n in nodes if n["name"] == label]
        if len(matches) != 1:
            raise ValueError("official route is missing or ambiguous")
        if not matches[0]["selected"]:
            nodes = self.choices(self.action("select", {"id": matches[0]["id"]}))
        if [n["name"] for n in nodes if n["selected"]] != [label]:
            raise OSError("official selector does not match requested node")

    def observe(self, url):
        result = subprocess.run(
            [
                "curl",
                "--disable",
                "-fsS",
                "--noproxy",
                "",
                "--proxy",
                "socks5h://localhost" + str(self.data),
                "--max-time",
                "12",
                "--max-filesize",
                "128",
                url,
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
        return str(ipaddress.IPv4Address(result.stdout.decode().strip()))
