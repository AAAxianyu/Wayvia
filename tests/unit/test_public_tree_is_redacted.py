"""The repository is public. Tracked text must not name real hosts, people or machines.

Structural rules live here; the literal values they protect never do. A local
denylist in ``private/`` (ignored by git) adds exact strings on the maintainer's
machine; CI runs the structural rules alone.
"""

import ipaddress
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DENYLIST = ROOT / "private/redaction-denylist.txt"

# Data snapshots and vendored licence texts legitimately contain public addresses.
SKIP_PREFIXES = (
    "src/wayvia/config/data/",
    "examples/wayvia.yaml",
    "docs/licenses/",
    "uv.lock",
    "deploy/lab/",
)
SKIP_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".whl", ".tgz", ".gz", ".lock")

# Addresses that may appear in public text: documentation ranges, well-known
# resolvers, link-local and shared address space, and cloud metadata endpoints.
ALLOWED_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/3",
        "1.0.0.0/21",  # APNIC sample rows used by the rules tests
        "1.1.1.0/24",
        "8.8.4.0/24",
        "8.8.8.0/24",
        "9.9.9.0/24",
        "114.114.114.0/24",
        "119.29.29.0/24",
        "223.5.5.0/24",
        "223.6.6.0/24",
        "100.100.100.0/24",
    )
]
# Third-party destinations recorded by client captures (CDN, GitHub, search engines).
ALLOWED_HOSTS = {
    "153.3.238.127",
    "180.101.49.44",
    "20.27.177.113",
    "142.251.152.119",
    "142.251.154.4",
    "142.251.155.4",
    "142.251.157.119",
    "142.251.153.119",
    "103.102.166.224",
    "58.217.183.232",
}
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\w.])(?:/(\d{1,2}))?")
VERSIONISH = re.compile(r"\d+\.\d+\.\d+\.\d+-[a-z]")  # kernel strings like 6.6.87.2-microsoft
HOME_PATH = re.compile(r"/(?:Users|home)/(?!runner\b)[A-Za-z0-9_.-]+")  # CI runners are fine
ROOT_BACKUP = re.compile(r"/root/wayvia-[A-Za-z0-9]")


def tracked_text_files():
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode()
    for name in filter(None, out.split("\0")):
        if name.startswith(SKIP_PREFIXES) or name.endswith(SKIP_SUFFIXES):
            continue
        path = ROOT / name
        try:
            yield name, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue


def public_addresses(text):
    for match in IPV4.finditer(text):
        raw = match.group(1)
        window = text[match.start() : match.end() + 3]
        if VERSIONISH.match(window):
            continue
        if match.group(2) is not None and int(match.group(2)) <= 24:
            continue  # a routing prefix, not a host
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if raw in ALLOWED_HOSTS or any(address in net for net in ALLOWED_NETWORKS):
            continue
        yield raw


def test_tracked_text_has_no_real_hosts_or_machines():
    offenders = {}
    for name, text in tracked_text_files():
        found = sorted(set(public_addresses(text)))
        found += sorted(set(HOME_PATH.findall(text)))
        found += sorted(set(ROOT_BACKUP.findall(text)))
        if found:
            offenders[name] = found[:5]
    assert not offenders, f"redact before committing: {offenders}"


def test_tracked_text_avoids_the_local_denylist():
    if not DENYLIST.is_file():
        return  # CI has no private denylist; the structural rules above still run.
    words = [
        line.strip()
        for line in DENYLIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    offenders = {
        name: [w for w in words if w in text]
        for name, text in tracked_text_files()
        if any(w in text for w in words)
    }
    assert not offenders, f"redact before committing: {offenders}"
