"""Bring the operator's official clients back after a reboot.

``boot`` needs no credentials. It starts the containers, reattaches the fixed
adapters to the fresh Docker network namespaces and rebuilds the slot relays.
The clients stay logged out until ``signin``, so every official route stays
closed until then. ``status`` is read-only. ``migrate`` moves the fixed adapters
once to the stable addresses in the inventory.

The inventory is a root-only JSON file, by default ``/etc/wayvia-official.json``.
Login credentials are never written anywhere.
"""

import argparse
import getpass
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from wayvia.provider.official import OfficialSlot, operate

# The vendor binary name and its working directory are deployment facts that live in
# the inventory (`client.brand`, `client.work`), never in the public source tree.
NETNS_DIRS = (Path("/run/docker/netns"), Path("/var/run/docker/netns"))
UNIT = "wayvia-official-upstream@{}.service"
DEFAULTS = {
    "inventory": "/etc/wayvia-official.json",
    "secrets": "/var/lib/wayvia-provider/secrets",
    "relays": "/run/wayvia-route-relays",
    "systemd_runtime": "/run/systemd/system",
    "slot_script": "/opt/wayvia-provider/deploy/provider/official-slot.sh",
    "sing_box": "/usr/local/bin/sing-box",
    "service_user": "wayvia-provider",
    "fixed_memory": "208m",
    "probe_timeout": 20,
    "probe_attempts": 3,
}
PROBE_LIMITS = {"probe_timeout": (1, 300), "probe_attempts": (1, 10)}
PROBE_RETRY_DELAY = 2


class FleetError(Exception):
    pass


@dataclass(frozen=True)
class Fixed:
    id: str
    container: str
    ip: str
    node: str
    exit: str


@dataclass
class Inventory:
    image: str
    brand: str
    work: str
    network: str
    subnet: str
    fixed: list[Fixed]
    slots: list[int]
    probe_url: str
    bindings: list[str] = field(default_factory=list)
    options: dict = field(default_factory=dict)

    def option(self, key):
        return self.options.get(key, DEFAULTS[key])

    @classmethod
    def load(cls, raw):
        try:
            net = ipaddress.ip_network(raw["network"]["subnet"])
            fixed = [Fixed(**item) for item in raw["fixed"]]
            slots = [int(n) for n in raw.get("slots", [])]
            probe = raw["probe_url"]
            client = raw["client"]
            brand, work = client["brand"], client["work"]
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", brand):
                raise ValueError("client.brand is a plain binary name")
            if not re.fullmatch(r"/[A-Za-z0-9_./-]{1,200}", work) or ".." in work:
                raise ValueError("client.work is an absolute path inside the container")
            ids = [f.id for f in fixed]
            if len(set(ids)) != len(ids) or len({f.container for f in fixed}) != len(fixed):
                raise ValueError("duplicate fixed client")
            for item in fixed:
                if not item.id.isascii() or not item.id.isalnum() or not item.id.islower():
                    raise ValueError("fixed ids are lowercase letters and digits")
                address = ipaddress.ip_address(item.ip)
                if address not in net or address in (net.network_address, net.broadcast_address):
                    raise ValueError("fixed address outside the official network")
                ipaddress.IPv4Address(item.exit)
            if len({f.ip for f in fixed}) != len(fixed):
                raise ValueError("duplicate fixed address")
            if any(not 1 <= n <= 5 for n in slots) or len(set(slots)) != len(slots):
                raise ValueError("slots are distinct numbers from 1 to 5")
            if not probe.startswith("https://"):
                raise ValueError("an HTTPS exit probe is required")
            options = {k: v for k, v in raw.items() if k in DEFAULTS}
            for key, (low, high) in PROBE_LIMITS.items():
                value = options.get(key, DEFAULTS[key])
                if (
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or not low <= value <= high
                ):
                    raise ValueError(f"{key} is a whole number from {low} to {high}")
            return cls(
                image=raw["image"],
                brand=brand,
                work=work,
                network=raw["network"]["name"],
                subnet=str(net),
                fixed=fixed,
                slots=slots,
                probe_url=probe,
                bindings=list(raw.get("bindings", [])),
                options=options,
            )
        except (KeyError, TypeError, ValueError) as error:
            raise FleetError(f"invalid official inventory: {error}") from None


class Host:
    """The only place that touches Docker, systemd and the filesystem."""

    def run(self, *args, check=True, **kwargs):
        return subprocess.run(args, check=check, text=True, capture_output=True, **kwargs)

    def inspect(self, kind, name):
        result = self.run("docker", kind, "inspect", name, check=False)
        if result.returncode:
            return None
        return json.loads(result.stdout)[0]

    def read(self, path):
        return Path(path).read_text()

    def exists(self, path):
        return Path(path).exists()

    def write(self, path, text, *, like=None, mode=0o644):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        stat = Path(like).stat() if like else None
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            f.write(text)
            f.flush()
            if stat:
                os.fchown(f.fileno(), stat.st_uid, stat.st_gid)
            os.fchmod(f.fileno(), stat.st_mode & 0o777 if stat else mode)
            os.fsync(f.fileno())
        os.replace(f.name, path)

    def operate(self, control, action, payload=None):
        return operate(control, action, payload)

    def slot(self, relays, number):
        return OfficialSlot(relays, number)

    def sleep(self, seconds):
        time.sleep(seconds)


def resolve_netns(path):
    resolved = Path(path).resolve()
    if resolved.parent not in NETNS_DIRS or not resolved.name:
        raise FleetError("Docker returned an unexpected network namespace path")
    return resolved


class Fleet:
    def __init__(self, inventory, host=None, out=print):
        self.inv = inventory
        self.host = host or Host()
        self.out = out

    # ----- boot ---------------------------------------------------------------

    def ensure_network(self):
        info = self.host.inspect("network", self.inv.network)
        if info is None:
            self.host.run(
                "docker", "network", "create", "--driver", "bridge",
                "--subnet", self.inv.subnet,
                "--label", "org.wayvia.official-network=1",
                self.inv.network,
            )  # fmt: skip
            return
        subnets = [c.get("Subnet") for c in (info.get("IPAM") or {}).get("Config") or []]
        if subnets != [self.inv.subnet]:
            raise FleetError(f"Docker network {self.inv.network} has a different subnet")

    def placed(self, info, item):
        nets = info["NetworkSettings"]["Networks"] or {}
        return list(nets) == [self.inv.network] and nets[self.inv.network]["IPAddress"] == item.ip

    def create(self, item):
        self.host.run(
            "docker", "run", "-d", "--name", item.container,
            "--label", f"org.wayvia.official-fixed={item.id}", "--restart=no",
            "--network", self.inv.network, "--ip", item.ip,
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "96",
            "--memory", self.inv.option("fixed_memory"),
            "--memory-swap", self.inv.option("fixed_memory"),
            "--cpus", "0.4", "--ulimit", "core=0:0",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=48m,mode=1777",
            "--tmpfs", f"/etc/{self.inv.brand}:rw,nosuid,nodev,noexec,size=1m,mode=0700",
            self.inv.image, "/bin/sh", "-ec",
            f"umask 077; mkdir -p {self.inv.work}; "
            f"exec /usr/bin/{self.inv.brand} -apex-openwrt -d {self.inv.work}",
        )  # fmt: skip

    def ensure_container(self, item, recreate):
        info = self.host.inspect("container", item.container)
        if info is not None and not self.placed(info, item):
            if info["State"]["Running"] and not recreate:
                raise FleetError(
                    f"{item.container} runs outside {self.inv.network}/{item.ip}; "
                    "rerun boot with --recreate in a maintenance window"
                )
            self.host.run("docker", "rm", "-f", item.container)
            info = None
        if info is None:
            self.create(item)
        elif not info["State"]["Running"]:
            self.host.run("docker", "start", item.container)
        self.host.run("docker", "exec", item.container, "mkdir", "-p", "/var/lock", "/var/run")
        info = self.host.inspect("container", item.container)
        if not info or not info["State"]["Running"] or not self.placed(info, item):
            raise FleetError(f"{item.container} did not start at {item.ip}")
        return info

    def adapter(self, item):
        return Path(self.inv.option("secrets")) / f"adapter-{item.id}.json"

    def check_binding(self, item):
        try:
            inbound, *rest = json.loads(self.host.read(self.adapter(item)))["inbounds"]
        except (OSError, ValueError, KeyError) as error:
            raise FleetError(f"{item.id}: adapter configuration unreadable ({error})") from None
        if rest or inbound.get("listen") != item.ip:
            raise FleetError(f"{item.id}: adapter does not listen on {item.ip}; run migrate")

    def attach(self, item, info):
        netns = resolve_netns(info["NetworkSettings"]["SandboxKey"])
        unit = UNIT.format(item.id)
        dropin = Path(self.inv.option("systemd_runtime")) / f"{unit}.d" / "netns.conf"
        text = f"[Service]\nNetworkNamespacePath={netns}\n"
        changed = not self.host.exists(dropin) or self.host.read(dropin) != text
        if changed:
            self.host.write(dropin, text)
        return unit, changed

    def boot(self, recreate=False):
        errors = []
        try:
            self.ensure_network()
        except (FleetError, subprocess.CalledProcessError) as error:
            # Without the network no fixed client can start; slots are independent.
            errors.append(f"network: {describe(error)}")
        units = []
        if not errors:
            for item in self.inv.fixed:
                try:
                    info = self.ensure_container(item, recreate)
                    self.check_binding(item)
                    units.append(self.attach(item, info))
                except (FleetError, subprocess.CalledProcessError, OSError) as error:
                    errors.append(f"{item.id}: {describe(error)}")
                    self.stop_unit(UNIT.format(item.id))
        for number in self.inv.slots:
            try:
                self.host.run(
                    "sh", self.inv.option("slot_script"), str(number),
                    env={
                        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                        "WAYVIA_OFFICIAL_IMAGE": self.inv.image,
                        "WAYVIA_OFFICIAL_BRAND": self.inv.brand,
                        "WAYVIA_OFFICIAL_WORK": self.inv.work,
                    },
                )  # fmt: skip
            except (subprocess.CalledProcessError, OSError) as error:
                errors.append(f"slot {number}: {describe(error)}")
        if units:
            self.host.run("systemctl", "daemon-reload")
        for unit, changed in units:
            active = self.host.run("systemctl", "is-active", "--quiet", unit, check=False)
            if changed or active.returncode:
                try:
                    self.host.run("systemctl", "restart", unit)
                except subprocess.CalledProcessError as error:
                    errors.append(f"{unit}: {describe(error)}")
        for line in errors:
            self.out(f"error {line}")
        if not errors:
            self.out("boot complete; official routes stay closed until signin")
        return 1 if errors else 0

    def stop_unit(self, unit):
        self.host.run("systemctl", "stop", unit, check=False)

    # ----- clients ------------------------------------------------------------

    def fixed_control(self, item):
        info = self.host.inspect("container", item.container)
        if not info or not info["State"]["Running"] or not info["State"]["Pid"]:
            raise FleetError(f"{item.container} is not running; run boot first")
        pid = info["State"]["Pid"]
        return pid, f"/proc/{pid}/root{self.inv.work}/control.sock"

    def wait_control(self, item):
        for _ in range(40):
            pid, control = self.fixed_control(item)
            if self.host.exists(control):
                return pid, control
            self.host.sleep(0.25)
        raise FleetError(f"{item.id}: official client control socket did not appear")

    def observe(self, pid, port):
        timeout = self.inv.option("probe_timeout")
        result = self.host.run(
            "nsenter", "-t", str(pid), "-n", "curl", "--disable", "-4fsS",
            "--max-time", str(timeout), "--max-filesize", "128", "--noproxy", "",
            "--proxy", f"socks5h://127.0.0.1:{int(port)}", self.inv.probe_url,
            timeout=timeout + 5,
        )  # fmt: skip
        return str(ipaddress.IPv4Address(result.stdout.strip()))

    def verify_exit(self, item, pid, port):
        """Return the exit IPv4 seen through this client, or raise FleetError.

        A probe that times out or exits non-zero is retried a fixed number of
        times: a tight host and official node jitter make single probes flaky.
        A different exit is final and closes the route at once.
        """
        attempts = self.inv.option("probe_attempts")
        for attempt in range(1, attempts + 1):
            try:
                seen = self.observe(pid, port)
            except (subprocess.SubprocessError, OSError) as error:
                if attempt == attempts:
                    raise FleetError(
                        f"exit probe failed {attempts} times ({describe(error)})"
                    ) from None
                self.host.sleep(PROBE_RETRY_DELAY)
                continue
            if seen != item.exit:
                raise FleetError(f"exit {seen} is not the registered {item.exit}")
            return seen

    def pinned(self, state, node):
        OfficialSlot.choices(state)
        group = next(g for g in state["groups"] if g["name"] == "GLOBAL")
        return [n["name"] for n in group["nodes"] if n.get("selected")] == [node]

    def start_session(self, act, state, ask):
        if not state.get("logged_in"):
            state = act("login", ask())
        if not state.get("running"):
            for attempt in range(3):
                try:
                    state = act("start")
                    break
                except OSError:
                    if attempt == 2:
                        raise
                    self.host.sleep(3)
        if state.get("mode") != "global":
            state = act("mode", {"mode": "global"})
        return state

    def signin(self, prompt=getpass.getpass):
        credentials = {}

        def ask():
            if not credentials:
                credentials["email"] = prompt("Official provider account: ")
                credentials["password"] = prompt("Official provider password: ")
            return dict(credentials)

        errors = []
        try:
            for item in self.inv.fixed:
                unit = UNIT.format(item.id)
                try:
                    pid, control = self.wait_control(item)

                    def act(action, payload=None, control=control):
                        return self.host.operate(control, action, payload)

                    state = self.start_session(act, act("state"), ask)
                    nodes = OfficialSlot.choices(state)
                    matches = [n for n in nodes if n["name"] == item.node]
                    if len(matches) != 1:
                        raise FleetError(f"{item.id}: official node {item.node} missing")
                    if not matches[0].get("selected"):
                        state = act("select", {"id": matches[0]["id"]})
                    state = act("mode", {"mode": "global"})
                    if not self.pinned(state, item.node):
                        raise FleetError(f"{item.id}: official selector did not pin {item.node}")
                    self.verify_exit(item, pid, state["mixed_port"])
                    self.host.run("systemctl", "start", unit)
                    self.out(f"{item.id} ready via {item.exit}")
                except (
                    FleetError,
                    OSError,
                    ValueError,
                    KeyError,
                    subprocess.SubprocessError,
                ) as error:
                    # The adapter only forwards to this client; stopping it keeps the route closed.
                    self.stop_unit(unit)
                    errors.append(f"{item.id}: {describe(error)}")
            for number in self.inv.slots:
                try:
                    slot = self.host.slot(self.inv.option("relays"), number)
                    state = self.start_session(slot.action, slot.action("state"), ask)
                    OfficialSlot.choices(state)
                    self.out(f"slot {number} ready")
                except (FleetError, OSError, ValueError) as error:
                    errors.append(f"slot {number}: {describe(error)}")
        finally:
            credentials.clear()
        if self.inv.slots and not errors:
            self.host.run("systemctl", "restart", "wayvia-route-pool", check=False)
        for line in errors:
            self.out(f"error {line}")
        return 1 if errors else 0

    def status(self, probe=False, write_status=None):
        """Read-only. 0 all ready, 3 something needs signin, 1 something is broken."""
        code = 0
        states = {}
        for item in self.inv.fixed:
            unit = UNIT.format(item.id)
            try:
                pid, control = self.fixed_control(item)
                state = self.host.operate(control, "state")
                if not state.get("logged_in"):
                    self.out(f"{item.id}: needs signin")
                    states[item.id] = "needs_signin"
                    code = max(code, 3)
                    continue
                if not self.pinned(state, item.node):
                    raise FleetError(f"not pinned to {item.node}")
                if self.host.run("systemctl", "is-active", "--quiet", unit, check=False).returncode:
                    raise FleetError(f"{unit} inactive")
                note = ""
                if probe:
                    note = f" via {self.verify_exit(item, pid, state['mixed_port'])}"
                self.out(f"{item.id}: ready{note}")
                states[item.id] = "ready"
            except (FleetError, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
                self.out(f"{item.id}: broken ({describe(e)})")
                states[item.id] = "broken"
                code = 1
        for number in self.inv.slots:
            try:
                state = self.host.slot(self.inv.option("relays"), number).action("state")
                if not state.get("logged_in"):
                    self.out(f"slot {number}: needs signin")
                    states[f"slot-{number}"] = "needs_signin"
                    code = max(code, 3)
                    continue
                OfficialSlot.choices(state)
                self.out(f"slot {number}: ready")
                states[f"slot-{number}"] = "ready"
            except (OSError, ValueError) as error:
                self.out(f"slot {number}: broken ({describe(error)})")
                states[f"slot-{number}"] = "broken"
                code = 1
        if write_status:
            self.report_status(write_status, code, states)
        return code

    def report_status(self, path, code, states):
        """Write an owner-private status file for the independent alert evaluator.

        Only route names and their state: no credentials, node names or exits.
        """
        report = {
            "schema_version": 1,
            "observed_at": datetime.now(UTC).isoformat(),
            "code": code,
            "items": [{"id": name, "state": states[name]} for name in sorted(states)],
        }
        path = Path(path)
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, delete=False, encoding="utf-8"
        ) as handle:
            json.dump(report, handle)
            os.fchmod(handle.fileno(), 0o600)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
        return report

    # ----- one-time move to stable addresses ----------------------------------

    def migrate(self, backup_dir):
        secrets = Path(self.inv.option("secrets"))
        staged = []
        for item in self.inv.fixed:
            path = self.adapter(item)
            doc = json.loads(self.host.read(path))
            (inbound,) = doc["inbounds"]
            if inbound.get("type") != "shadowsocks":
                raise FleetError(f"{item.id}: unexpected adapter inbound")
            if inbound["listen"] != item.ip:
                inbound["listen"] = item.ip
                staged.append((path, json.dumps(doc)))
        for name in self.inv.bindings:
            path = secrets / name
            doc = json.loads(self.host.read(path))
            changed = False
            for item in self.inv.fixed:
                (proxy,) = [p for p in doc["proxies"] if p.get("name") == item.id]
                if proxy.get("type") != "ss":
                    raise FleetError(f"{name}: {item.id} is not a shadowsocks binding")
                if proxy["server"] != item.ip:
                    proxy["server"] = item.ip
                    changed = True
            if changed:
                staged.append((path, json.dumps(doc, ensure_ascii=False)))
        if not staged:
            self.out("bindings already use the inventory addresses")
            return 0
        backup = Path(backup_dir)
        backup.mkdir(mode=0o700, parents=True, exist_ok=False)
        originals = []
        for index, (path, _) in enumerate(staged):
            shutil.copy2(path, backup / f"{index}-{Path(path).name}")
            originals.append((path, self.host.read(path)))
        try:
            for path, text in staged:
                self.host.write(path, text, like=path)
            user, sing_box = self.inv.option("service_user"), self.inv.option("sing_box")
            for item in self.inv.fixed:
                self.host.run("runuser", "-u", user, "--", sing_box, "check", "-c",
                              str(self.adapter(item)))  # fmt: skip
        except BaseException:
            for path, text in reversed(originals):
                self.host.write(path, text, like=path)
            raise
        self.out(f"{len(staged)} binding files moved; originals in {backup}")
        return 0


def describe(error):
    if isinstance(error, subprocess.CalledProcessError):
        detail = (error.stderr or "").strip().splitlines()[-1:] or [f"exit {error.returncode}"]
        return f"{error.cmd[0]} {error.cmd[1] if len(error.cmd) > 1 else ''}: {detail[0]}"[:200]
    return str(error)[:200] or type(error).__name__


def main(argv=None):
    parser = argparse.ArgumentParser(prog="wayvia-official", description=__doc__.split("\n")[0])
    parser.add_argument("--inventory", default=DEFAULTS["inventory"])
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("boot", help="start clients and relays without credentials")
    boot.add_argument("--recreate", action="store_true", help="replace misplaced fixed clients")
    sub.add_parser("signin", help="log in, pin and verify every official client")
    status = sub.add_parser("status", help="read-only readiness report")
    status.add_argument("--probe", action="store_true", help="also check fixed exit IPv4")
    status.add_argument(
        "--write-status",
        help="also write an owner-private JSON report for the alert evaluator",
    )
    migrate = sub.add_parser("migrate", help="move fixed adapters to inventory addresses")
    migrate.add_argument("--backup-dir", required=True)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error("run as root")
    try:
        inventory = Inventory.load(json.loads(Path(args.inventory).read_text()))
        fleet = Fleet(inventory, out=lambda line: print(line, flush=True))
        if args.command == "boot":
            return fleet.boot(args.recreate)
        if args.command == "signin":
            return fleet.signin()
        if args.command == "status":
            return fleet.status(args.probe, args.write_status)
        return fleet.migrate(args.backup_dir)
    except (FleetError, OSError, ValueError) as error:
        print(f"error {describe(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
