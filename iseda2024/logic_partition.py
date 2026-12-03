"""Create real module boundaries inside an elaborated Verilog design with Yosys."""

from collections import Counter
from hashlib import sha256
import re
import shlex
import subprocess


SOURCE = re.compile(r'\bdesign\.v:(\d+)\.(\d+)')
ASSIGN = re.compile(r'\s*assign\s+(\\\S+|[\w$]+)\s*(\[[^;=]+?\])?\s*=(?!=)')
MODULE = re.compile(r'^module\s+(\\\S+|[\w$]+)')


def run_yosys(tmp, name, commands, yosys, *, dependencies=False):
    def word(arg):
        return '"' + re.sub(r'([\\"$\[\]])', r'\\\1', arg) + '"'

    script = tmp / (name + ".tcl")
    script.write_text("".join("yosys " + " ".join(map(word, cmd)) + "\n" for cmd in commands))
    flags = ["-E", name + ".d"] if dependencies else []
    result = subprocess.run([yosys, "-Q", "-T", "-q", *flags, "-c", script.name], cwd=tmp,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise ValueError(f"Yosys {name} failed:\n{result.stdout[-3000:]}")
    if dependencies:
        prerequisites = (tmp / (name + ".d")).read_text().split(":", 1)[1]
        files = [(tmp / p).resolve() for p in shlex.split(prerequisites)]
        return [p for p in files if not p.is_relative_to(tmp)]


def source_units(il, source_lines):
    """Keep a continuous assignment together, including its unnamed intermediates.

    Other cells use their public instance/output, then their source expression.
    Line numbers order the initial partition but are not the stored identity.
    """
    cells, weights, positions = {}, Counter(), {}
    location = (0, 0)
    line_keys = {}
    with il.open() as stream:
        for line in stream:
            if line.startswith("  attribute \\src "):
                loc = SOURCE.search(line)
                location = (int(loc[1]), int(loc[2])) if loc else (0, 0)
            elif line.startswith("  cell "):
                _, typ, name = line.split(maxsplit=2)
                name = name.rstrip()
                lineno, col = location
                src = source_lines[lineno - 1] if 0 < lineno <= len(source_lines) else ""
                if lineno not in line_keys:
                    match = ASSIGN.match(src) if src.count(";") == 1 else None
                    line_keys[lineno] = ("assign " + match[1] + (match[2] or "") if match else None)
                public_output = None
                for body in stream:
                    if body == "  end\n":
                        break
                    if body.startswith(("    connect \\Y \\", "    connect \\Q \\")):
                        public_output = body.split(None, 2)[2].strip()
                key = line_keys[lineno]
                if not key:
                    if name.startswith("\\"):
                        key = "instance " + name
                    elif public_output:
                        key = "driver " + public_output
                    elif src:
                        tag = sha256(src.strip().encode()).hexdigest()[:24]
                        key = f"expression {tag} {col - len(src) + len(src.lstrip())} {typ}"
                    else:
                        key = "cell " + name
                cells[name] = key
                weights[key] += 1
                pos = (lineno, col)
                if key not in positions or pos < positions[key]:
                    positions[key] = pos
                location = (0, 0)
            elif not line.startswith("  attribute "):
                location = (0, 0)
    return cells, weights, sorted(weights, key=lambda k: (positions[k], k))


def assign_groups(order, weights, count, previous):
    if previous is None or len(previous) < min(count, len(order)):
        # Contiguous source regions minimize the number of intermediate signals
        # exposed in typical hand-written RTL and topologically emitted netlists.
        groups = [[] for _ in range(min(count, len(order)))]
        remaining, pos = sum(weights.values()), 0
        for i, group in enumerate(groups):
            left = len(groups) - i
            target, size = remaining / left, 0
            while len(order) - pos >= left:
                key = order[pos]
                added = weights[key]
                if left > 1 and group and abs(size - target) <= abs(size + added - target):
                    break
                group.append(key)
                size += added
                pos += 1
            remaining -= size
        return groups
    # Preserve every surviving unit. Insert new units beside surviving source
    # neighbours. A wholesale replacement with no common anchors starts anew.
    owners = {key: i for i, group in enumerate(previous) for key in group if key in weights}
    if not owners:
        return assign_groups(order, weights, count, None)
    groups = [[] for _ in previous]
    current = next(owners[k] for k in order if k in owners)
    for key in order:
        current = owners.get(key, current)
        groups[current].append(key)
    return groups


def emitted_modules(path):
    """Split the canonical output of write_verilog at its module records."""
    modules = {}
    with path.open() as stream:
        attributes = []
        for line in stream:
            if line.startswith("(*"):
                attributes.append(line)
            match = MODULE.match(line)
            if match:
                body = [*attributes, line]
                attributes.clear()
                for line in stream:
                    body.append(line)
                    if line.rstrip() == "endmodule":
                        break
                else:
                    raise ValueError("Incomplete module in Yosys export")
                modules[match[1].lstrip("\\")] = "".join(body).encode()
    return modules


def logic_blocks(tmp, text, top, count, previous, yosys, source_dir):
    # Yosys also resolves parameter-valued readmem filenames against the source location.
    origin = ""
    if "$readmem" in text:
        (tmp / "origin").symlink_to(source_dir, target_is_directory=True)
        origin = '`line 1 "origin/design.v" 0\n'
    (tmp / "design.v").write_text(origin + text)
    hierarchy = ["hierarchy", "-simcheck", "-top", top] if top else ["hierarchy", "-auto-top", "-check"]
    dependencies = run_yosys(tmp, "lower", [
        ["read_verilog", "-sv", "design.v"], hierarchy, ["proc"],
        ["setattr", "-mod", "-unset", "keep_hierarchy"], ["setattr", "-unset", "keep_hierarchy"],
        ["flatten", "-noscopeinfo"],
        ["memory_collect"], ["opt_clean"], ["check", "-assert"], ["setattr", "-unset", "submod"],
        ["write_rtlil", "lowered.il"],
    ], yosys, dependencies=True)
    il = tmp / "lowered.il"
    names, reserved = [], set()
    with il.open() as stream:
        for line in stream:
            if line.startswith("module "):
                names.append(line.split(maxsplit=1)[1].strip().lstrip("\\"))
            elif "iseda_block_" in line and line.startswith(("  wire ", "  cell ")):
                reserved.add(line.split()[-1].lstrip("\\"))
    if len(names) != 1 or (top and names != [top]):
        raise ValueError(f"Expected one elaborated top for logic partitioning, found {names}")
    top = names[0]
    cells, weights, order = source_units(il, text.splitlines())
    if 0 < len(order) < min(len(cells), count):
        # Many generated cells can share a single source statement.
        order_index = {key: i for i, key in enumerate(order)}
        order = sorted(cells, key=lambda name: (order_index[cells[name]], name))
        cells = {name: "operator " + name for name in order}
        order = list(cells.values())
        weights = dict.fromkeys(order, 1)
    groups = assign_groups(order, weights, count, previous)
    owners = {key: i for i, group in enumerate(groups) for key in group}
    prefix = "iseda_block_"
    while any(f"{top}_{prefix}{i:03d}" in reserved or f"{prefix}{i:03d}" in reserved
              for i in range(len(groups))):
        prefix = "_" + prefix
    with il.open() as src, (tmp / "marked.il").open("w") as dst:
        for line in src:
            if line.startswith("  cell "):
                key = cells[line.split(maxsplit=2)[2].rstrip()]
                dst.write(f'  attribute \\submod "{prefix}{owners[key]:03d}"\n')
            dst.write(line)
    run_yosys(tmp, "extract", [
        ["read_rtlil", "marked.il"], ["submod"], ["check", "-assert"],
        ["setattr", "-unset", "src"], ["setattr", "-mod", "-unset", "src"],
        ["write_verilog", "blocks.v"],
    ], yosys)
    modules = emitted_modules(tmp / "blocks.v")
    data = {"block_top.v": modules.pop(top)}
    layout = [[top]]
    for i, group in enumerate(groups):
        if group:
            module = f"{top}_{prefix}{i:03d}"
            if module not in modules:
                raise ValueError(f"Yosys did not emit expected block {module}")
            data[f"block_{i:03d}.v"] = modules.pop(module)
            layout.append([module])
    if modules:
        raise ValueError(f"Unexpected extracted modules: {sorted(modules)}")
    return data, layout, {"top": top, "unit_groups": groups, "cell_counts": [
        sum(weights[k] for k in group) for group in groups]}, dependencies
