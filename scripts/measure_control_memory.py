#!/usr/bin/env python3
"""Measure what each control-plane process pays for at import time.

The consolidation plan (`.scratch/ops-simplification/spec.md`, S3) refuses to
merge processes on a guess: the subscription API still held about 111 MiB after
the 2026-11-24 optimization and nobody knew what for. This reads that cost per
entry point, with no server started, no socket opened and no configuration
loaded:

- `python -X importtime` in a fresh interpreter per target, so one target's
  imports never hide another's. Reported as the cumulative self time of the
  slowest module trees.
- `tracemalloc` around the same import in that same fresh interpreter, so the
  blocks that stay allocated after the import are attributed to the file that
  allocated them.
- Peak resident size of that interpreter, from `resource.getrusage`.

Import cost is a floor, not the whole story: a process that loads 117,709 rules
at request time pays that on top. The numbers are one sample on one machine and
one Python; compare runs on the same host, not across hosts.

    uv run --locked python scripts/measure_control_memory.py
    uv run --locked python scripts/measure_control_memory.py --output PRIVATE/import-cost.json
"""

import argparse
import json
import platform
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

# One entry per resident process the plan would merge, named as its unit runs it.
TARGETS = {
    "subscription_api": ["wayvia.api", "uvicorn"],
    "usage_collector": ["wayvia.services.usage"],
    "route_pool": ["wayvia.provider.route_pool"],
    "official_fleet": ["wayvia.provider.fleet"],
    "agent": ["wayvia.agent"],
    "recovery_monitor": ["wayvia.agent.recovery"],
    "log_collector": ["wayvia.telemetry.collector"],
    "cli": ["wayvia.cli"],
}

# Runs in a fresh interpreter: {} is the module list, printed as one JSON line.
CHILD = """
import json, resource, sys, tracemalloc

tracemalloc.start(1)
before = tracemalloc.take_snapshot()
for name in {modules!r}:
    __import__(name)
after = tracemalloc.take_snapshot()
peak_blocks = tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
groups = {{}}
for entry in after.compare_to(before, "filename"):
    if entry.size_diff > 0:
        groups[entry.traceback[0].filename] = entry.size_diff
maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
# Linux reports kilobytes, macOS and the BSDs report bytes.
scale = 1 if sys.platform == "darwin" else 1024
print(json.dumps({{
    "resident_after_import_bytes": sum(groups.values()),
    "traced_peak_bytes": peak_blocks,
    "max_rss_bytes": maxrss * scale,
    "module_count": len(sys.modules),
    "by_file": sorted(groups.items(), key=lambda item: -item[1])[:12],
}}))
"""


def importtime(modules, top):
    """Cumulative time per module tree, as `-X importtime` reports it."""
    source = "\n".join(f"__import__({name!r})" for name in modules)
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", source],
        capture_output=True,
        text=True,
        check=True,
    )
    rows = []
    for line in result.stderr.splitlines():
        if not line.startswith("import time:"):
            continue
        fields = line[len("import time:") :].split("|")
        if len(fields) != 3 or "cumulative" in fields[1]:
            continue
        try:
            cumulative = int(fields[1].strip())
        except ValueError:
            continue
        name = fields[2].strip()
        # Nested imports are indented; only top-level trees are comparable.
        if not fields[2].startswith("   " * 2) or name.count("."):
            continue
        rows.append({"module": name, "cumulative_ms": round(cumulative / 1000, 1)})
    rows.sort(key=lambda row: -row["cumulative_ms"])
    total = sum(row["cumulative_ms"] for row in rows)
    return {"total_ms": round(total, 1), "slowest": rows[:top]}


def measure(name, modules, *, root, top):
    child = subprocess.run(
        [sys.executable, "-c", CHILD.format(modules=modules)],
        capture_output=True,
        text=True,
        check=True,
    )
    memory = json.loads(child.stdout)
    for entry in memory.pop("by_file"):
        memory.setdefault("largest_files", []).append(
            {
                "file": relative(entry[0], root),
                "bytes": entry[1],
                "mib": round(entry[1] / 1048576, 2),
            }
        )
    memory["largest_files"] = memory["largest_files"][:top]
    return {
        "target": name,
        "modules": modules,
        "resident_after_import_mib": round(memory["resident_after_import_bytes"] / 1048576, 2),
        "max_rss_mib": round(memory["max_rss_bytes"] / 1048576, 2),
        **memory,
        "import_time": importtime(modules, top),
    }


def relative(path, root):
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        # Site packages and the standard library stay absolute but lose the prefix.
        parts = Path(path).parts
        for marker in ("site-packages", "lib"):
            if marker in parts:
                return str(Path(*parts[parts.index(marker) + 1 :]))
        return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--output", type=Path, help="write the JSON record here as well")
    parser.add_argument("--target", action="append", choices=sorted(TARGETS), help="repeatable")
    parser.add_argument("--top", type=int, default=8, help="entries per ranking")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    chosen = args.target or sorted(TARGETS)
    record = {
        "schema_version": 1,
        "measured_at_utc": datetime.now(UTC).isoformat(),
        "scope": "import cost only; no server started, no socket opened, no configuration loaded",
        "caveat": "one sample on one machine; request-time rule loading is not included",
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
        "targets": [measure(name, TARGETS[name], root=root, top=args.top) for name in chosen],
    }
    record["totals"] = {
        "resident_after_import_mib": round(
            sum(t["resident_after_import_mib"] for t in record["targets"]), 2
        ),
        "note": "a sum across processes, not the memory one merged process would use",
    }
    text = json.dumps(record, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
        args.output.chmod(0o600)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
