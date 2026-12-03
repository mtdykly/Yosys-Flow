"""Run Table I's FS, IS and maximum ISS measurements on a versioned case."""

import argparse
import csv
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from time import perf_counter

from verify import verify

BASE = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(path.read_text())


def record(path, data):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    pending.replace(path)


def benchmark(case_file, out, binary, yosys="yosys", timeout=120):
    spec = read_json(case_file)
    case_root = (case_file.parent / spec["root"]).resolve()
    out.mkdir(parents=True)
    rtl, work = out / "rtl", out / "flow"
    files = list(dict.fromkeys(spec["sources"] + spec.get("support", [])))
    for name in files:
        target = (rtl / name).resolve()
        if not target.is_relative_to(rtl.resolve()):
            raise ValueError(f"Case input escapes the RTL directory: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(case_root / name, target)
    shutil.copyfile(case_file, out / "case.json")
    opts = ["--top", spec["top"], "--work", str(work), "--yosys", yosys]
    for name in spec.get("include_dirs", []):
        opts.extend(["-I", str(rtl / name)])
    for flag in spec.get("defines", []):
        opts.extend(["-D", flag])
    for name in spec.get("deps", []):
        opts.extend(["--dep", str(rtl / name)])
    sources = [rtl / name for name in spec["sources"]]
    blocks = spec.get("partition_blocks")
    if blocks and len(sources) != 1:
        raise ValueError("partition_blocks expects a single RTL source")

    def run(mode):
        split = ["--blocks", str(blocks)] if mode != "fs" and blocks is not None else []
        start = perf_counter()
        subprocess.run([str(binary), mode, *opts, *split, *sources], check=True)
        elapsed = perf_counter() - start
        run_dir = (work / ("full" if mode == "fs" else "current")).resolve()
        row = read_json(run_dir / "report.json")
        return {"seconds": elapsed, "flow_seconds": row["seconds"],
                "cells": read_json(run_dir / "stat.json")["design"]["num_cells"],
                "run": str(run_dir.relative_to(out)), "built": row["synthesized_files"],
                "reused": row["reused_files"], "yosys": row["yosys"],
                "prepartition": row["prepartition"]}

    def measure(label, mode, n):
        full, incremental = run("fs"), run(mode)
        preparation = incremental["prepartition"] or {}
        try:
            proof = verify(out / full["run"] / "netlist.v", out / incremental["run"] / "netlist.v",
                           spec["top"], out / f"check-{n}", yosys, timeout, spec.get("match_state", False),
                           spec.get("proof_engine", "eqy"))
            error = None
        except (RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            proof, error = "UNPROVEN", str(exc)
        return {"revision": label, "fs": full, mode: incremental, "equivalence": proof,
                "proof_error": error, "blocks": preparation.get("groups"),
                "block_sha256": preparation.get("sha256"),
                "sha256": {name: hashlib.sha256((rtl / name).read_bytes()).hexdigest() for name in files}}

    rows = [measure("base", "is", 0)]
    record(out / "measurements.json", rows)
    for n, revision in enumerate(spec["revisions"], 1):
        for change in revision["changes"]:
            name = change["file"]
            if name not in files:
                raise ValueError(f"Edit does not identify a declared case input: {name}")
            path = rtl / name
            if "from" in change:
                path.write_bytes((case_file.parent / change["from"]).read_bytes())
            else:
                source = path.read_text()
                if source.count(change["old"]) != 1:
                    raise ValueError(f"Edit in {name} must match exactly once")
                path.write_text(source.replace(change["old"], change["new"]))
        rows.append(measure(revision["name"], "iss", n))
        record(out / "measurements.json", rows)
    if len(rows) < 2:
        raise ValueError("Table I requires at least one RTL revision")
    if any(r["equivalence"] != "PASS" for r in rows):
        raise RuntimeError(f"Unproved revision(s). See {out / 'measurements.json'} and check-*/.")
    base_fs, initial = rows[0]["fs"], rows[0]["is"]
    diff = (100 * (initial["cells"] - base_fs["cells"]) / base_fs["cells"]
            if base_fs["cells"] else None)
    table = {"project": spec["name"], "FS_s": base_fs["seconds"], "IS_s": initial["seconds"],
             "ISS_max_s": max(r["iss"]["seconds"] for r in rows[1:]),
             "cells_FS": base_fs["cells"], "cells_IS": initial["cells"], "cell_diff_pct": diff}
    with (out / "table.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=table)
        writer.writeheader()
        writer.writerow(table)
    print(json.dumps(table, indent=2))
    return table


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("case", type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--binary", type=Path, default=BASE / "build/topoflow")
    p.add_argument("--yosys", default="yosys")
    p.add_argument("--proof-timeout", type=int, default=120)
    args = p.parse_args()
    yosys = str(Path(args.yosys).resolve()) if "/" in args.yosys else args.yosys
    benchmark(args.case.resolve(), args.out.resolve(), args.binary.resolve(), yosys,
              args.proof_timeout)
