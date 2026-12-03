"""Check every top port of two exported Verilog netlists using EQY/SBY."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

from logic_partition import run_yosys


def bind_aiger_ports(directory, reference, candidate):
    """Bind primary pins by (port name, bit) even when the frontend numbers them differently."""
    if reference == candidate:
        return "gate.aig"
    if any(set(reference[d]) != set(candidate[d]) for d in reference):
        raise ValueError("AIG port bit names differ")
    subprocess.run(["aigtoaig", "gate.aig", "gate-order.aag"], cwd=directory, check=True)
    # In ASCII AIGER a primary input is its declared literal. Reorder the pin
    # declarations, retaining every internal AND and its original connections.
    # The AIGER tool renumbers the variables when it encodes the result as binary.
    with (directory / "gate-order.aag").open() as src, (directory / "aligned.aag").open("w") as dst:
        header = src.readline()
        dst.write(header)
        for direction in ("input", "output"):
            pins = {key: src.readline() for key in candidate[direction]}
            dst.writelines(pins[key] for key in reference[direction])
        for _ in range(int(header.split()[5])):
            dst.write(src.readline())
    subprocess.run(["aigtoaig", "aligned.aag", "aligned.aig"], cwd=directory, check=True)
    return "aligned.aig"


def combinational_proof(gold, gate, top, directory, yosys, timeout):
    """Prove all outputs of a fully defined combinational design, with fixed port binding."""
    directory.mkdir(parents=True)
    signatures, hashes, sides = [], {}, {}
    for side, sources in (("gold", gold), ("gate", gate)):
        paths = sources if isinstance(sources, (list, tuple)) else [sources]
        sides[side] = [str(Path(p).resolve()) for p in paths]
        for name in sides[side]:
            hashes[name] = hashlib.sha256(Path(name).read_bytes()).hexdigest()
        run_yosys(directory, side, [
            ["read_verilog", "-sv", *sides[side]],
            ["hierarchy", "-simcheck", "-top", top], ["proc"], ["flatten", "-noscopeinfo"],
            ["techmap"], ["opt_clean"], ["aigmap"], ["opt_clean"], ["check", "-assert", "-nolatches"],
            ["setundef", "-anyseq"], ["select", "-assert-none", "t:$anyseq", "t:$anyconst"],
            ["write_aiger", "-symbols", "-map", side + ".map", side + ".aig"],
            ["blackbox"], ["write_json", side + "-ports.json"],
        ], yosys)
        with (directory / (side + ".aig")).open("rb") as stream:
            header = stream.readline().split()
        _, inputs, latches, outputs, _, *properties = map(int, header[1:])
        ports = json.loads((directory / (side + "-ports.json")).read_text())["modules"][top]["ports"]
        shape = {name: (p["direction"], len(p["bits"]), p.get("offset", 0),
                        p.get("upto", 0), p.get("signed", 0)) for name, p in ports.items()}
        counts = {d: sum(p[1] for p in shape.values() if p[0] == d) for d in ("input", "output")}
        if (latches or any(properties) or not outputs or {p[0] for p in shape.values()} - counts.keys()
                or inputs != counts["input"] or outputs != counts["output"]):
            raise ValueError("CEC expects a fully defined combinational circuit with all top ports preserved")
        pins = [line.split(maxsplit=3) for line in (directory / (side + ".map")).read_text().splitlines()]
        mapping = {}
        for direction, width in counts.items():
            ordered = sorted((int(idx), name, int(bit)) for d, idx, bit, name in pins if d == direction)
            mapping[direction] = [(name, bit) for _, name, bit in ordered]
            if [idx for idx, _, _ in ordered] != list(range(width)) or len(set(mapping[direction])) != width:
                raise ValueError(f"Incomplete AIG {direction} bit mapping")
        signatures.append((shape, mapping))
    if signatures[0][0] != signatures[1][0]:
        raise ValueError("Top port shapes differ")
    candidate = bind_aiger_ports(directory, signatures[0][1], signatures[1][1])
    binary = Path(shutil.which(yosys) or yosys).with_name("yosys-abc")
    abc = str(binary) if binary.is_file() else "yosys-abc"
    with (directory / "cec.log").open("w") as log:
        try:
            process = subprocess.run([abc, "-c", f"&cec -T {int(timeout)} gold.aig {candidate}"],
                                     cwd=directory, stdout=log, stderr=subprocess.STDOUT,
                                     timeout=timeout + 5)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"CEC timed out. See {directory / 'cec.log'}") from exc
    output = (directory / "cec.log").read_text()
    if (process.returncode or not re.search(r"^Networks are equivalent(?: after structural hashing)?\.", output, re.M)
            or re.search(r"NOT EQUIVALENT|ERROR|Verification UNDECIDED|timed out", output, re.I)):
        raise RuntimeError(f"Equivalence was not proved. See {directory / 'cec.log'}")
    if any(hashlib.sha256(Path(p).read_bytes()).hexdigest() != h for p, h in hashes.items()):
        raise RuntimeError("A proof input changed during verification")
    result = {"status": "PASS", "inputs": inputs, "outputs": outputs, **sides, "sha256": hashes}
    (directory / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    return "PASS"

def inspect(directory, side, top, yosys):
    # Both inputs are flat Verilog emitted by write_verilog, including FFs.
    script = f"read_verilog {side}.v\nhierarchy -simcheck -top {top}\nproc\nwrite_json {side}.json\n"
    (directory / f"{side}.ys").write_text(script)
    subprocess.run([yosys, "-Q", "-q", "-l", f"{side}.log", "-s", f"{side}.ys"],
                   check=True, cwd=directory)
    module = json.loads((directory / f"{side}.json").read_text())["modules"][top]
    ports = {name: (port["direction"], len(port["bits"]), port.get("offset", 0),
                    port.get("upto", 0), port.get("signed", 0))
             for name, port in module["ports"].items()}
    clocks, state = set(), set()
    for cell in module["cells"].values():
        if "dff" in cell["type"]:
            conn = cell["connections"]
            clocks.add((tuple(conn["CLK"]), int(cell["parameters"]["CLK_POLARITY"], 2)))
            state.update(conn["Q"])
    registers = {n: len(w["bits"]) for n, w in module["netnames"].items()
                 if not w["hide_name"] and n not in ports and not re.fullmatch(r"_\d+_", n)
                 and w["bits"] and set(w["bits"]).issubset(state)}
    return ports, registers, len(clocks)


def verify(gold, gate, top, directory, yosys="yosys", timeout=120, match_state=False, engine="eqy"):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_$]*", top):
        raise ValueError("The verification driver expects a plain Verilog top identifier")
    if engine == "cec":
        return combinational_proof(gold, gate, top, directory, yosys, timeout)
    if engine != "eqy":
        raise ValueError(f"Unknown equivalence engine: {engine}")
    directory.mkdir(parents=True)
    for source, side in [(gold, "gold"), (gate, "gate")]:
        shutil.copyfile(source, directory / f"{side}.v")
    interface, gold_state, gold_clocks = inspect(directory, "gold", top, yosys)
    gate_interface, gate_state, gate_clocks = inspect(directory, "gate", top, yosys)
    if gate_interface != interface:
        raise ValueError("Top-level port names, directions, widths or ranges differ")
    if not any(port[0] == "output" for port in interface.values()):
        raise ValueError("No top-level output to prove")
    # EQY proves the matched state points as well as the outputs. Group the
    # bits of each named word to keep CPU proofs manageable.
    names = list(interface)
    if match_state:
        names.extend(n for n, w in gold_state.items() if gate_state.get(n) == w)
    patterns = ["/^" + re.escape(name).replace("/", r"\/") + "$/" for name in names]
    matches = "\n".join(f"gold-match {pattern}" for pattern in patterns)
    groups = "\n".join(f"group {pattern}" for pattern in patterns) if match_state else "group *"
    design = f"prep -flatten -top {top}"
    if max(gold_clocks, gate_clocks) > 1:
        design += "\nclk2fflogic\nopt_clean"
    config = (f"[gold]\nread_verilog gold.v\n{design}\n\n"
              f"[gate]\nread_verilog gate.v\n{design}\n\n"
              f"[match {top}]\nnodefault\n{matches}\n\n"
              f"[collect {top}]\n{groups}\n\n"
              f"[strategy proof]\nuse sby\nengine abc pdr\ntimeout {timeout}\n")
    (directory / "check.eqy").write_text(config)
    with (directory / "console.log").open("w") as log:
        process = subprocess.run(["eqy", "--yosys", yosys, "-d", "proof", "check.eqy"],
                                 cwd=directory, stdout=log, stderr=subprocess.STDOUT)
    if process.returncode or not (directory / "proof" / "PASS").is_file():
        raise RuntimeError(f"Equivalence was not proved. See {directory / 'console.log'}")
    return "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--gate", type=Path, required=True)
    parser.add_argument("--top", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--yosys", default="yosys")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--match-state", action="store_true")
    parser.add_argument("--engine", choices=("eqy", "cec"), default="eqy")
    args = parser.parse_args()
    print(verify(args.gold, args.gate, args.top, args.out, args.yosys, args.timeout, args.match_state, args.engine))
