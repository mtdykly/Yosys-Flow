"""Input tracking and pre-simplification scope checks for stock Yosys."""
from pathlib import Path
import re

from yosys_flow.common import TraceError, require, require_combinational


# Match the source restrictions in provenance/native/ast_sources.inc. Checking
# the elaborated netlist alone misses e.g. a constant-folded initial block.
_STATE = {b'AST_POSEDGE', b'AST_NEGEDGE', b'AST_INITIAL'}
_UNSUPPORTED = {
    b'AST_CELLARRAY', b'AST_PRIMITIVE', b'AST_MEMORY', b'AST_FUNCTION',
    b'AST_TASK', b'AST_FCALL', b'AST_TCALL', b'AST_FOR', b'AST_WHILE',
    b'AST_REPEAT', b'AST_GENFOR', b'AST_GENIF', b'AST_GENCASE', b'AST_GENBLOCK',
}


def check_ast_log(stream, log):
    """Inspect -dump_ast1 in flight. Keep only ordinary diagnostics on disk."""
    in_dump = False
    saw_module = False
    violation = None
    for line in stream:
        if not in_dump:
            if line.startswith(b'Dumping AST before simplification:'):
                in_dump = True
            else:
                log.write(line)
            continue
        if line.startswith(b'--- END OF AST DUMP ---'):
            in_dump = False
            continue
        if violation:
            continue  # Keep draining the pipe until Yosys exits.
        node = line.lstrip()
        kind = node.partition(b' ')[0]
        if kind == b'AST_MODULE':
            saw_module = True
            continue
        elif kind in _STATE or node.startswith(b'ATTR \\init:'):
            violation = 'Combinational-only flow rejects clocked processes and initialization'
        elif kind in _UNSUPPORTED:
            violation = 'Combinational provenance does not support '+kind.decode()
        else:
            continue
        log.write(node)
    if violation:
        raise TraceError(violation)
    require(saw_module and not in_dump, 'missing or incomplete Yosys frontend AST')


def input_files(work, sources):
    """Read the pinned driver's -E rule. It escapes spaces, not shell syntax."""
    rule = (work/'new-frontend.d').read_text().removesuffix('\n')
    target, separator, dependencies = rule.partition(': ')
    require(target == 'new.frontend.il' and separator and '\n' not in dependencies,
            'invalid Yosys frontend dependency rule')
    paths = set()
    for item in re.split(r'(?<!\\) ', dependencies):
        require(item, 'empty Yosys frontend dependency')
        path = Path(item.replace('\\ ', ' '))
        paths.add((work/path).resolve(strict=True))
    script = (work/'new-frontend.ys').resolve()
    require(script in paths and set(sources) <= paths, 'incomplete Yosys frontend dependencies')
    return paths - {script}


def check_modules(modules):
    """Check resolved hierarchy and state after proc, before selecting a patch."""
    for name, module in modules.items():
        attributes = module.get('attributes', {})
        for attr in ('blackbox', 'whitebox'):
            require('1' not in str(attributes.get(attr, '0')), 'opaque module: '+name)
        require(all(p['direction'] in ('input', 'output') for p in module['ports'].values()),
                'hierarchical inout ports are not supported')
        require_combinational(module, modules)
