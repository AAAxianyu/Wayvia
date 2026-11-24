"""Run only in a disposable, network-disabled Linux container."""

import ast
import gc
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

assert Path("/.dockerenv").exists() and os.environ.get("WAYVIA_DISPOSABLE") == "yes"


def measure(stage, **extra):
    fields = {}
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        if line.startswith(("Rss:", "Pss:")):
            fields[line.split(":")[0].lower() + "_kib"] = int(line.split()[1])
    peak = next(
        line
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("VmHWM:")
    )
    print(
        json.dumps(dict(stage=stage, peak_rss_kib=int(peak.split()[1]), **fields, **extra)),
        flush=True,
    )


if len(sys.argv) == 1:
    import yaml

    from wayvia.config import example_config

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.yaml"
        p.write_text(yaml.dump(example_config(), Dumper=yaml.CSafeDumper, sort_keys=False))
        for kind in ("profile", "usage", "equivalence"):
            subprocess.run([sys.executable, __file__, kind, str(p)], check=True)
else:
    import yaml

    from wayvia.config import load_config
    from wayvia.services.control import AgentDataplane, ControlService, SimulatedDataplane

    with tempfile.TemporaryDirectory() as td:
        started = time.monotonic()
        if sys.argv[1] == "usage":
            # Execute the unchanged CLI loop body without optional CLI UI imports.
            import wayvia

            source = Path(wayvia.__file__).parent / "cli.py"
            fn = next(
                n
                for n in ast.parse(source.read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == "usage_collect"
            )
            fn.decorator_list = []
            fn.returns = None
            for arg in fn.args.args:
                arg.annotation = None

            def usage(self):
                measure("usage-first-collection", elapsed_seconds=time.monotonic() - started)
                return dict(
                    observed_at=time.time(),
                    connections=[],
                    generation="memory-lab",
                    closed_buffer_full=False,
                    oldest_closed_at=None,
                )

            AgentDataplane.usage = usage

            def service(ctx):
                return ControlService(Path(td), load_config(sys.argv[2]))

            def output(value):
                assert value["status"] == "observed", value

            scope = dict(service=service, output=output)
            exec(compile(ast.Module(body=[fn], type_ignores=[]), str(source), "exec"), scope)
            scope["usage_collect"](None, once=True)
        else:
            control = ControlService(
                Path(td), load_config(sys.argv[2]), mode="test", dataplane=SimulatedDataplane()
            )
            device = control.add("memory-lab", "desktop")
            sub = control.issue(device["id"], "mihomo")
            with control.db.connect() as connection:
                connection.execute(
                    "INSERT INTO config_publications VALUES(?,?,?,?)",
                    (control.config.revision, control.config.model_dump_json(), "{}", time.time()),
                )
                connection.execute(
                    "INSERT INTO settings(key,value) VALUES('published_revision',?)",
                    (control.config.revision,),
                )
            measure("service-loaded", elapsed_seconds=time.monotonic() - started)
            for attempt in range(3 if sys.argv[1] == "profile" else 1):
                start = time.monotonic()
                profile = control.fetch(sub["token"], "mihomo")
                measure(
                    "subscription-generated",
                    attempt=attempt,
                    elapsed_seconds=time.monotonic() - start,
                    profile_bytes=len(profile.encode()),
                )
                if sys.argv[1] == "equivalence":
                    doc = yaml.load(profile, Loader=yaml.CSafeLoader)
                    # Normalize the independently generated synthetic device credential.
                    for proxy in doc["proxies"]:
                        proxy["password"] = "synthetic-normalized-password"
                    canonical = json.dumps(
                        doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    )
                    print(
                        json.dumps(
                            dict(
                                stage="semantic-digest",
                                sha256=hashlib.sha256(canonical.encode()).hexdigest(),
                                rules=len(doc["rules"]),
                            )
                        ),
                        flush=True,
                    )
                del profile
                gc.collect()
                measure("response-released", attempt=attempt)
