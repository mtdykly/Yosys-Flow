"""Run the paper baseline and this checkout's fine-grained flow on identical RTL blocks."""

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

from benchmark import BASE, benchmark, read_json, record
from partition import partition
from verify import verify


def compare(out):
    repo = BASE.parent
    source = repo / "incremental/examples/four_lanes"
    paper = out / "paper"
    benchmark(BASE / "cases/four-lanes.json", paper, BASE / "build/topoflow")
    base, new = read_json(paper / "measurements.json")

    def stage(filename, row, flag):
        target = out / "blocks"
        partition(source / filename, target, 3)
        files = sorted(target.glob("block_*.v"))
        hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        if hashes != row["block_sha256"]:
            raise ValueError("The two flows received different RTL blocks")
        return [arg for path in files for arg in (flag, str(path))]

    archive, fine = out / "provenance", out / "fine"
    subprocess.run([sys.executable, "-m", "yosys_flow", "run", "--top", "chip", "--flatten",
                    "--out", archive, *stage("base.v", base, "--source")], cwd=repo, check=True)
    subprocess.run([sys.executable, "-m", "incremental", "auto", "--selection-mode", "fine",
                    "--base-run", archive, "--out", fine, *stage("new.v", new, "--new-source")],
                   cwd=repo, check=True)
    delivery = read_json(fine / "report.json")
    if delivery["status"] != "passed":
        raise RuntimeError(f"Fine-grained flow did not deliver a verified netlist: {fine}")
    proof = verify(paper / new["iss"]["run"] / "netlist.v", fine / "incremental.v", "chip",
                   out / "between-flows")
    result = {"case": "four_lanes", "equivalence_between_exports": proof,
              "identical_input_block_sha256": {"base": base["block_sha256"], "new": new["block_sha256"]},
              "paper_iss_generation_s": new["iss"]["flow_seconds"]["after_prepartition"],
              "paper_prepartition_s": new["iss"]["flow_seconds"]["prepartition"],
              "paper_iss_from_original_s": new["iss"]["flow_seconds"]["total"],
              "fine_generation_s": delivery["timings"]["netlist_generation_seconds"],
              "paper_iss_process_wall_s": new["iss"]["seconds"]}
    record(out / "comparison.json", result)
    print(out / "comparison.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    destination = args.out.resolve()
    destination.mkdir(parents=True)
    compare(destination)
