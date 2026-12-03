"""Prepare balanced synthesis files, extracting submodules when RTL is flat."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from logic_partition import logic_blocks


TOKEN = re.compile(
    r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\\[^\s]+|'
    r'\(\*(?!\s*\))(?:"(?:\\.|[^"\\])*"|[^"*]|\*(?!\)))*\*\)|'
    r'\x60[^\n]*|[A-Za-z_$][\w$]*|\S', re.S)
IDENT = re.compile(r'(?:\\\S+|[a-zA-Z_$][\w$]*)\Z')


class NeedsElaboration(ValueError):
    """Compilation-unit constructs cannot be copied into independent modules verbatim."""


def memory_paths(text, directories, dependencies):
    # Moving a module otherwise changes how the Verilog frontend resolves
    # a relative memory image. Only rewrite string literals in readmem calls.
    if "$readmem" not in text:
        return text
    tokens = iter(m for m in TOKEN.finditer(text) if not m[0].startswith(("//", "/*")))
    pieces, last = [], 0
    for token in tokens:
        if token[0] not in ("$readmemh", "$readmemb"):
            continue
        paren, arg = next(tokens, None), next(tokens, None)
        if not paren or paren[0] != "(" or not arg or not arg[0].startswith('"'):
            continue
        image = Path(json.loads(arg[0]))
        if image.is_absolute():
            dependencies.add(image)
            continue
        found = {(d / image).resolve() for d in directories if (d / image).is_file()}
        if len(found) != 1:
            raise ValueError(f"Use an unambiguous memory image path for {image} before partitioning")
        resolved = found.pop()
        dependencies.add(resolved)
        pieces.extend([text[last:arg.start()], json.dumps(str(resolved), ensure_ascii=False)])
        last = arg.end()
    return "".join(pieces) + text[last:]


def modules(text):
    tokens = (m for m in TOKEN.finditer(text) if not m[0].startswith(("//", "/*")))
    found, start, attributes = [], None, None
    token = next(tokens, None)
    while token is not None:
        word = token[0]
        if start is None and word.startswith("(*"):
            if attributes is None:
                attributes = token.start()
            token = next(tokens, None)
            continue
        if word in ("module", "macromodule"):
            if start is not None:
                raise ValueError("Nested module declarations are unsupported")
            start = attributes if attributes is not None else token.start()
            decl = next(tokens, None)
            if decl and decl[0] in ("static", "automatic"):
                decl = next(tokens, None)
            name = decl[0] if decl else ""
            if not IDENT.fullmatch(name):
                raise ValueError("Could not identify a module declaration")
        elif start is not None and word == "endmodule":
            end = token.end()
            token = next(tokens, None)
            if token and token[0] == ":":
                label = next(tokens, None)
                if not label or label[0] != name:
                    raise ValueError("Mismatched endmodule label")
                end = label.end()
                token = next(tokens, None)
            found.append((name, start, end))
            start, attributes = None, None
            continue
        elif start is None and word in ("package", "interface", "bind", "primitive"):
            raise NeedsElaboration(f"Design contains a compilation-unit {word}")
        attributes = None
        token = next(tokens, None)
    if start is not None or not found or len({m[0] for m in found}) != len(found):
        raise ValueError("Expected complete modules with unique names")
    return found


def balanced(spans, count):
    if not 1 <= count <= len(spans):
        raise ValueError(f"Choose 1..{len(spans)} blocks; each module must stay whole")
    remaining = sum(end - start for _, start, end in spans)
    groups, i = [], 0
    for left in range(count, 0, -1):
        goal = remaining / left
        group, size = [], 0
        while len(spans) - i >= left:
            name, start, end = spans[i]
            added = end - start
            if left > 1 and group and abs(size - goal) <= abs(size + added - goal):
                break
            group.append(name)
            size += added
            i += 1
        groups.append(group)
        remaining -= size
    return groups


def cached_logic(prior, signature, stamps, out):
    if signature != prior.get("lowering_signature") or not prior.get("sha256"):
        return False
    previous = prior["inputs_mtime_ns"]
    if not stamps.items() <= previous.items():
        return False
    if any(not Path(p).is_file() or Path(p).stat().st_mtime_ns != t for p, t in previous.items()):
        return False
    return all((out / name).is_file() and hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
               for name, digest in prior["sha256"].items())


def prepare(source, out, count, includes=(), defines=(), top=None, yosys="yosys", extra_deps=()):
    source, out = source.resolve(), out.resolve()
    if "/" in yosys:
        yosys = str(Path(yosys).resolve())
    if count < 1:
        raise ValueError("The partition count must be positive")
    out.mkdir(exist_ok=True, parents=True)
    fd = os.open(out, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        manifest = out / "partition.json"
        prior = json.loads(manifest.read_text()) if manifest.exists() else {}
        if prior and prior.get("count", len(prior["groups"])) != count:
            raise ValueError("Choose a fresh directory to change the partition count")
        if not prior and any(out.iterdir()):
            raise ValueError("Select an empty directory for the initial partition")
        stamp = source.stat().st_mtime_ns
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            deps, expanded = tmp / "includes", tmp / "expanded.v"
            cmd = ["iverilog", "-E", "-g2012", "-grelative-include", "-DYOSYS=1", "-DSYNTHESIS=1",
                   f"-Minclude={deps}"]
            cmd.extend(f"-I{Path(p).resolve()}" for p in includes)
            cmd.extend(f"-D{flag}" for flag in defines)
            subprocess.run([*cmd, "-o", str(expanded), str(source)], check=True)
            inputs = {source, *(Path(p).resolve() for p in deps.read_text().splitlines())}
            text = memory_paths(expanded.read_text(), {p.parent for p in inputs}, inputs)
            inputs.update(Path(p).resolve() for p in extra_deps)
            stamps = {str(p): p.stat().st_mtime_ns for p in inputs}
            try:
                spans = modules(text)
            except NeedsElaboration:
                spans = []
            module_bytes = [end - start for _, start, end in spans]
            # Existing hierarchy is preferable if it can supply enough comparable files.
            # A large datapath surrounded by tiny helpers may itself need real cuts.
            oversized = max(module_bytes, default=0) > 2 * sum(module_bytes) / count
            strategy = "modules" if len(spans) >= count and (not oversized or top is None) else "logic"
            if prior.get("strategy") == "modules" and len(spans) >= count:
                strategy = "modules"
            elif prior.get("strategy") == "logic":
                strategy = "logic"
            if strategy == "modules":
                data, groups = module_blocks(text, spans, count, prior.get("groups"))
                details = {}
            else:
                if len(spans) > 1 and not top:
                    raise ValueError("Provide --top to elaborate a multi-module input before cutting its logic")
                here = Path(__file__).resolve()
                version = subprocess.check_output([yosys, "-V"])
                signature = hashlib.sha256(text.encode())
                for field in (str(source.parent).encode(), str(top).encode(), yosys.encode(), version,
                              here.read_bytes(), here.with_name("logic_partition.py").read_bytes()):
                    signature.update(b"\x00" + field)
                # Re-resolve includes before this check; a newly shadowing header can
                # change the expanded RTL without touching an old prerequisite.
                if stamps[str(source)] == stamp and cached_logic(prior, signature.hexdigest(), stamps, out):
                    return {k: v for k, v in prior.items() if k != "unit_groups"} | {"cached": True}
                data, groups, details, external = logic_blocks(
                    tmp, text, top, count, prior.get("unit_groups"), yosys, source.parent)
                for path in external:
                    stamps.setdefault(str(path), path.stat().st_mtime_ns)
                details["lowering_signature"] = signature.hexdigest()
        if stamps[str(source)] != stamp or any(Path(p).stat().st_mtime_ns != t for p, t in stamps.items()):
            raise ValueError("A partition input changed during preparation; retry")
        layout = {"source": str(source), "count": count, "strategy": strategy, "groups": groups,
                  "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                  "inputs_mtime_ns": stamps, **details}
        publish(out, manifest, data, layout, prior.get("sha256", {}))
        return {k: v for k, v in layout.items() if k != "unit_groups"} | {"cached": False}
    finally:
        os.close(fd)


def partition(source, out, count, includes=(), defines=(), top=None, yosys="yosys"):
    return prepare(source, out, count, includes, defines, top, yosys)["groups"]


def module_blocks(text, spans, count, previous):
    if previous is not None:
        sizes = {name: end - start for name, start, end in spans}
        groups = [[name for name in group if name in sizes] for group in previous]
        assigned = {name for group in groups for name in group}
        weights = [sum(sizes[name] for name in group) for group in groups]
        for name in (n for n in sizes if n not in assigned):
            i = min(range(count), key=weights.__getitem__)
            groups[i].append(name)
            weights[i] += sizes[name]
    else:
        groups = balanced(spans, count)
    blocks = {}
    for i, group in enumerate(groups):
        parts, pos = [], 0
        for name, start, end in spans:
            gap = text[pos:start].strip()
            if gap:
                parts.append(gap)  # shared compilation-unit directives and declarations
            if name in group:
                parts.append(text[start:end])
            pos = end
        if text[pos:].strip():
            parts.append(text[pos:].strip())
        blocks[f"block_{i:03d}.v"] = ("\n".join(parts) + "\n").encode()
    return blocks, groups


def publish(out, manifest, blocks, layout, previous_hashes):
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in blocks.items()}
    journal = out / "partition-update.json"
    accepted = json.loads(journal.read_text()) if journal.exists() else {}
    for name, digest in previous_hashes.items():
        accepted.setdefault(name, []).append(digest)
    if any(not re.fullmatch(r"block_(top|\d+)\.v", name) for name in accepted):
        raise ValueError(f"Invalid generated filename in {out}")
    changed = {}
    for name, data in blocks.items():
        dest = out / name
        current = hashlib.sha256(dest.read_bytes()).hexdigest() if dest.exists() else None
        if current != digests[dest.name]:
            if current is not None and current not in accepted.get(dest.name, ()):
                raise ValueError(f"Generated file {dest} has local edits; preserve it before regenerating")
            changed[dest] = data

    def replace(path, data):
        pending = path.with_suffix(path.suffix + ".pending")
        pending.write_bytes(data)
        pending.replace(path)

    stale = [out / name for name in accepted.keys() - blocks.keys()]
    for path in stale:
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() not in accepted[path.name]:
            raise ValueError(f"Generated file {path} has local edits")

    def manifest_bytes(hashes):
        return (json.dumps({**layout, "sha256": hashes}, separators=(",", ":")) + "\n").encode()

    # The initial manifest identifies this directory even if the first run is
    # interrupted. A retry accepts either the previous or the desired block.
    if not manifest.exists():
        replace(manifest, manifest_bytes({}))
    if changed or stale:
        for name, digest in digests.items():
            accepted.setdefault(name, []).append(digest)
        replace(journal, json.dumps(accepted).encode())
    for dest, data in changed.items():
        replace(dest, data)
    for path in stale:
        path.unlink(missing_ok=True)
    replace(manifest, manifest_bytes(digests))
    journal.unlink(missing_ok=True)
    layout["sha256"] = digests


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("--blocks", type=int, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--top", help="top module for an intra-module partition")
    p.add_argument("--yosys", default="yosys")
    p.add_argument("--list", type=Path, help=argparse.SUPPRESS)
    p.add_argument("--dep", dest="extra_deps", type=Path, action="append", default=[])
    p.add_argument("-I", dest="includes", action="append", default=[])
    p.add_argument("-D", dest="defines", action="append", default=[])
    args = p.parse_args()
    result = prepare(args.source, args.out, args.blocks, args.includes, args.defines,
                     args.top, args.yosys, args.extra_deps)
    if args.list:
        args.list.write_text("".join(str(args.out.resolve() / f) + "\n" for f in sorted(result["sha256"])))
        args.list.with_suffix(".deps").write_text("".join(
            f"{t} {p}\n" for p, t in result["inputs_mtime_ns"].items()))
        args.list.with_suffix(".json").write_text(json.dumps(result) + "\n")
    print(json.dumps(result if args.list else result["groups"]))
