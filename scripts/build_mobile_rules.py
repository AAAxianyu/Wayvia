"""Build the two immutable public MRS files with the repository's pinned Mihomo."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from importlib.resources import files
from pathlib import Path

from wayvia.client.mobile_rules import STOCK_RULES


def build(output, mihomo):
    output.mkdir(parents=True, exist_ok=True)
    sources = {"domestic-library-domain": "domestic-domains.json", "domestic-ip": "cn-apnic.json"}
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        source = Path(tmp) / "payload.txt"
        compiled = Path(tmp) / "result.mrs"
        for name, filename in sources.items():
            behavior, digest = STOCK_RULES[name]
            data = json.loads(files("wayvia.config").joinpath("data", filename).read_text())
            body = json.dumps({k: data[k] for k in ("domains", "cidrs")}, sort_keys=True)
            if hashlib.sha256(body.encode()).hexdigest() != digest:
                raise ValueError(f"Bundled source differs from the pinned {name} rules")
            lines = ["+." + d for d in data["domains"]] if behavior == "domain" else data["cidrs"]
            source.write_text("\n".join(lines) + "\n")
            subprocess.run(
                [mihomo, "convert-ruleset", behavior, "text", str(source), str(compiled)],
                check=True,
            )
            if not compiled.stat().st_size:
                raise ValueError(f"Empty {name} rule set")
            compiled.chmod(0o644)
            os.replace(compiled, output / (digest + ".mrs"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--mihomo", default="mihomo")
    args = parser.parse_args()
    build(args.output.resolve(), args.mihomo)
