import functools
import http.server
import json
import os
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import yaml

from wayvia.config import WayviaConfig, example_config
from wayvia.render import ProfileRenderer

if os.environ.get("WAYVIA_DISPOSABLE") != "yes" or not Path("/.dockerenv").exists():
    raise SystemExit("Requires a disposable Linux container")


class Files(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        super().do_GET()


def start_core(home, document, expected, *, tun=False):
    path = home / "config.yaml"
    path.write_text(document)
    with (home / "core.log").open("w") as log:
        proc = subprocess.Popen(
            ["mihomo", "-d", str(home), "-f", str(path)], stdout=log, stderr=subprocess.STDOUT
        )
        try:
            for _ in range(200):
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(
                        "http://127.0.0.1:19090/providers/rules", timeout=1
                    ) as res:
                        providers = json.load(res)["providers"]
                    counts = {k: v["ruleCount"] for k, v in providers.items()}
                    tun_exists = Path("/sys/class/net/wv-ios-test/tun_flags").exists()
                    if counts == expected and (not tun or tun_exists):
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError((home / "core.log").read_text()[-2000:])
            if proc.poll() is not None:
                raise RuntimeError((home / "core.log").read_text()[-2000:])
            hwm = next(
                row.split()[1]
                for row in Path(f"/proc/{proc.pid}/status").read_text().splitlines()
                if row.startswith("VmHWM")
            )
            return {
                "yaml_bytes": len(document.encode()),
                "peak_rss_kib": int(hwm),
                "loaded": counts,
                "tun_interface_observed": tun_exists,
            }
        finally:
            proc.terminate()
            proc.wait(timeout=5)


with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    cert, key = home / "cert.pem", home / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key,
            "-out",
            cert,
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    os.environ["SSL_CERT_FILE"] = str(cert)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Files, directory="/out/rules")
    )
    server.requests = []
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    base = f"https://127.0.0.1:{server.server_port}"
    config = example_config(provider=True)
    config["entry"]["endpoint"] = "192.0.2.1:9443"
    config["provider"]["routes"] = [
        {
            "id": f"r{i}",
            "label": f"sample-{i}",
            "node": f"sample-{i}",
            "expected_exit_ip": f"192.0.2.{i}",
        }
        for i in range(1, 77)
    ]
    renderer = ProfileRenderer(WayviaConfig.model_validate(config))

    def profile(url):
        raw = renderer.render({"id": "sample"}, "test-only", "mihomo", rules_url=url)
        # Limit this probe to startup, cache and HTTPS bootstrap. No device routing.
        return (
            raw.replace("  enable: true\n  stack: mixed", "  enable: false\n  stack: mixed")
            + "\nexternal-controller: 127.0.0.1:19090\n"
        )

    full, compact = profile(None), profile(base)
    assert not yaml.load(compact, Loader=yaml.CSafeLoader)["tun"]["enable"]
    expected = {"domestic-ip": 7511, "domestic-library-domain": 110185}
    result = {
        "nodes": 77,
        "full": start_core(home, full, {}),
        "cold": start_core(home, compact, expected),
    }
    assert len(server.requests) == 2 and len(set(server.requests)) == 2
    result["cold_https_fetches"] = len(server.requests)
    # Start from a second empty home so a warm cache cannot mask failed TUN bootstrap.
    tun_home = home / "tun-check"
    tun_home.mkdir()
    tun_doc = yaml.load(compact, Loader=yaml.CSafeLoader)
    tun_doc["tun"].update(enable=True, device="wv-ios-test")
    server.requests.clear()
    result["cold_linux_tun"] = start_core(
        tun_home, yaml.safe_dump(tun_doc, sort_keys=False), expected, tun=True
    )
    assert len(server.requests) == 2 and len(set(server.requests)) == 2
    server.shutdown()
    server.server_close()
    result["warm_without_server"] = start_core(home, compact, expected)
    print(json.dumps(result, indent=2))
