"""Local synthesis and checked splicing using an explicit old-region contract.

No automatic RTL diff or dependency discovery: callers supply a local RTL spec,
all port bindings and the complete new RTL as an independent validation oracle.
"""
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import time

from yosys_flow.common import PIN, TraceError, digest, identifier, require, require_combinational, token, unescape, write_json
from yosys_flow.contracts import ContractContext
from yosys_flow.hierarchy import electrical_design
from yosys_flow.region_functions import Circuit, LogicDAG, UnsupportedFunction, ordered_inputs
from yosys_flow.boolean import BDD, ProofBudgetExceeded
from .failures import classify
from .netlist_equivalence import verify as verify_netlists, Options as EquivalenceOptions, require_equivalent


_YOSYS_TIMEOUT = ContextVar('incremental_yosys_timeout', default=120.0)


@contextmanager
def yosys_timeout(seconds):
    """Scope the child-tool limit to one invocation, including nested stages."""
    seconds = float(seconds)
    require(math.isfinite(seconds) and seconds > 0, 'Yosys timeout must be positive finite seconds')
    marker = _YOSYS_TIMEOUT.set(seconds)
    try:
        yield
    finally:
        _YOSYS_TIMEOUT.reset(marker)


def all_bits(module):
    for port in module['ports'].values(): yield from port['bits']
    for net in module['netnames'].values(): yield from net['bits']
    for cell in module['cells'].values():
        for bits in cell['connections'].values(): yield from bits


def check_network(module):
    """Fail closed on state, unknown semantics, undriven pins and cycles."""
    require_combinational(module)
    live_bits=[b for p in module['ports'].values() for b in p['bits']]
    live_bits.extend(b for c in module['cells'].values() for bs in c['connections'].values() for b in bs)
    # Unused debugging aliases can retain X padding after proc/opt. They do
    # not drive logic. Actual cell pins and top ports must remain two-state.
    require(all(isinstance(b, int) or b in {'0', '1'} for b in live_bits),
            'replacement requires fully defined two-state signals')
    driven = {}
    for name, port in module['ports'].items():
        require(port['direction'] in {'input', 'output'}, 'inout is not supported')
        if port['direction'] == 'input':
            for bit in port['bits']:
                require(isinstance(bit, int) and bit not in driven, 'aliased input or duplicate driver')
                driven[bit] = None
    dependencies = {}
    for name, cell in module['cells'].items():
        require(set(cell['port_directions']) == set(cell['connections']), 'missing pin direction')
        require(all(d in {'input', 'output'} for d in cell['port_directions'].values()), 'inout cell')
        # Verify supported gate shape independently of the selected region.
        require(not cell['parameters'] and all(len(bs) == 1 for bs in cell['connections'].values())
                and {p for p,d in cell['port_directions'].items() if d == 'output'} == {'Y'},
                'replacement expects generic one-bit combinational gates')
        for p, bs in cell['connections'].items():
            if cell['port_directions'][p] != 'output': continue
            for bit in bs:
                require(isinstance(bit, int) and bit not in driven, 'duplicate or constant output driver')
                driven[bit] = name
        dependencies[name] = [b for p,bs in cell['connections'].items()
                              if cell['port_directions'][p] == 'input' for b in bs if isinstance(b,int)]
    for bits in dependencies.values():
        require(all(b in driven for b in bits), 'undriven input in replacement network')
    for port in module['ports'].values():
        if port['direction'] == 'output':
            require(all(not isinstance(b,int) or b in driven for b in port['bits']), 'undriven module output')
    # Kahn's algorithm also checks disconnected loops, without recursion limits.
    pending = {n:{driven[b] for b in bs if driven[b] is not None} for n,bs in dependencies.items()}
    users = {n:[] for n in pending}
    for n, ds in pending.items():
        for d in ds: users[d].append(n)
    ready = [n for n,ds in pending.items() if not ds]; count = 0
    while ready:
        n = ready.pop(); count += 1
        for user in users[n]:
            pending[user].remove(n)
            if not pending[user]: ready.append(user)
    require(count == len(pending), 'replacement introduces a combinational cycle')


def validate_bindings(contract, patch, bindings):
    require(bindings.get('schema_version') == 1 and bindings.get('contract_id') == contract['contract_id'],
            'bindings must name this exact region contract')
    require(set(bindings) == {'schema_version','contract_id','inputs','outputs'}, 'unknown binding fields')
    boundary = {b['port']:b for b in contract['boundary']}
    result = {}
    for direction, key in [('input','inputs'), ('output','outputs')]:
        ports = {n:p for n,p in patch['ports'].items() if p['direction'] == direction}
        mapping = bindings[key]
        require(set(mapping) == set(ports), f'{direction} local RTL ports do not match bindings')
        seen = []
        for name, port in ports.items():
            labels = mapping[name]
            require(isinstance(labels, list) and len(labels) == len(port['bits']), 'binding width mismatch: '+name)
            for offset, binding in enumerate(labels):
                if isinstance(binding, str): binding = {'port':binding,'inverted':False}
                require(isinstance(binding,dict) and set(binding)=={'port','inverted'}
                        and isinstance(binding['inverted'],bool), 'invalid bit binding')
                label = binding['port']
                require(label in boundary and boundary[label]['direction'] == direction, 'unknown or wrong-direction boundary port')
                require(direction=='input' or not binding['inverted'], 'output inversion must be part of the explicit local RTL')
                seen.append(label)
                result[name,offset] = (boundary[label]['original_bit'],binding['inverted'])
        required = {n for n,b in boundary.items() if b['direction'] == direction}
        require(set(seen) == required and len(seen) == len(set(seen)),
                f'every contract {direction} must be bound exactly once')
    return result


def splice(module, contract, patch, bindings, *, conditional_edit=None):
    """Keep every outside gate and pin unchanged; only replace selected drivers.

    Buffers bind local outputs to old wires, including constant, passthrough and
    shared local outputs. Never globally alias an old wire to a new input.
    """
    require(contract['verification']['status'] == 'verified_old_region',
            'experiment requires a verified old region; candidate evidence must be resolved first')
    if contract.get('conditions',{}).get('requires_edit_input_preservation'):
        require(conditional_edit is not None and conditional_edit.get('contract_id')==contract['contract_id'],
                'conditional region requires edit-specific preservation evidence')
        from .conditioned_edit import verify_splice_authorization
        verify_splice_authorization(conditional_edit,module,contract,patch,bindings)
    selected = {unescape(c['name']) for c in contract['region']['cells']}
    require(selected and selected <= module['cells'].keys(), 'replacement requires selected final gates')
    check_network(module); check_network(patch)
    bound = validate_bindings(contract, patch, bindings)
    old_driven = {b for n in selected for p,bs in module['cells'][n]['connections'].items()
                  if module['cells'][n]['port_directions'][p] == 'output' for b in bs}
    all_outputs = [b for b in contract['boundary'] if b['direction'] == 'output']
    observers = [b for b in all_outputs if b['reason']=='selected_source_connection'
                 and not b['external_users'] and b['original_bit'] not in old_driven]
    outputs = [b for b in all_outputs if b not in observers]
    require(all(isinstance(b['original_bit'],int) and b['original_bit'] in old_driven for b in outputs),
            'connection-only outputs require a separate consumer-rebinding implementation')
    require(len({b['original_bit'] for b in outputs}) == len(outputs), 'ambiguous output identities')
    result = deepcopy(module)
    for n in selected: del result['cells'][n]
    next_bit = max(b for b in all_bits(module) if isinstance(b,int)) + 1
    bit_map = {}; input_inverters = []
    for name, port in patch['ports'].items():
        if port['direction'] != 'input': continue
        for i,b in enumerate(port['bits']):
            old_bit,inverted = bound[name,i]
            require(b not in bit_map, 'aliased local inputs have different bindings')
            bit_map[b] = next_bit if inverted else old_bit
            if inverted:
                input_inverters.append((old_bit,next_bit)); next_bit += 1
    for b in sorted({b for b in all_bits(patch) if isinstance(b,int)} - bit_map.keys()):
        bit_map[b] = next_bit; next_bit += 1
    def mapped(b): return bit_map[b] if isinstance(b,int) else b
    new_names = []; mapping = {}
    def insert(cell, hint):
        name = '$incremental$'+hint
        require(name not in module['cells'] and name not in result['cells'], 'incremental cell name collision')
        result['cells'][name] = cell; new_names.append(name)
        return name
    for i,(name,cell) in enumerate(sorted(patch['cells'].items())):
        cell = deepcopy(cell)
        cell['connections'] = {p:[mapped(b) for b in bs] for p,bs in cell['connections'].items()}
        mapping[name] = insert(cell, str(i))
    for i,(a,y) in enumerate(input_inverters):
        insert({'hide_name':1,'type':'$_NOT_','parameters':{},'attributes':{},
                'port_directions':{'A':'input','Y':'output'},'connections':{'A':[a],'Y':[y]}},f'input${i}')
    for name,port in patch['ports'].items():
        if port['direction'] != 'output': continue
        for i,b in enumerate(port['bits']):
            label = bindings['outputs'][name][i]
            if isinstance(label,dict): label=label['port']
            if label in {o['port'] for o in observers}: continue
            insert({'hide_name':1,'type':'$_BUF_','parameters':{},'attributes':{},
                    'port_directions':{'A':'input','Y':'output'},
                    'connections':{'A':[mapped(b)],'Y':[bound[name,i][0]]}}, f'output${name}${i}')
    internal_removed = old_driven - {b['original_bit'] for b in outputs}
    removed_aliases = [n for n,net in result['netnames'].items() if internal_removed.intersection(net['bits'])]
    for n in removed_aliases: del result['netnames'][n]
    for b in bit_map.values():
        name = f'$incremental$net${b}'
        require(name not in result['netnames'], 'incremental net name collision')
        result['netnames'][name] = {'hide_name':1,'bits':[b],'attributes':{}}
    check_network(result)
    outside = set(module['cells']) - selected
    require(all(module['cells'][n] == result['cells'][n] for n in outside), 'outside cell was modified')
    require(module['ports'] == result['ports'], 'outside module port was modified')
    # Check every external obligation explicitly, including secondary exits.
    for row in outputs:
        for user in row['external_users']:
            if user['kind'] == 'module_port': actual = result['ports'][user['name']]['bits'][user['offset']]
            else: actual = result['cells'][user['name']]['connections'][user['port']][user['offset']]
            require(actual == row['original_bit'], 'external consumer binding changed')
    return result, {'base_cells':len(module['cells']), 'removed_cells':len(selected),
        'reused_cells':len(outside), 'local_synthesized_cells':len(patch['cells']),
        'output_binding_buffers':len(outputs), 'input_polarity_inverters':len(input_inverters), 'result_cells':len(result['cells']),
        'removed_names':sorted(selected), 'reused_names':sorted(outside), 'added_names':new_names,
        'local_cell_map':mapping, 'removed_internal_aliases':removed_aliases,
        'preserved_observer_outputs':[b['port'] for b in observers],
        'outside_cells_identical':True, 'all_external_consumers_preserved':True,
        'shared_consumer_policy':'all_consumers_follow_the_bound_output; consumer splitting is unsupported'}


def _stream_yosys(command, out, log, consume):
    """Drain verbose tool output while the caller enforces the usual wall timeout."""
    with ThreadPoolExecutor(max_workers=1) as reader, log.open('wb') as sink:
        with subprocess.Popen(command, cwd=out, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
            task = reader.submit(consume, child.stdout, sink)
            try:
                status = child.wait(timeout=_YOSYS_TIMEOUT.get())
            except BaseException:
                child.kill()
                child.wait()
                raise
            finally:
                # Drain diagnostics before Popen closes stdout. An incomplete
                # AST on timeout or parse failure must not mask the tool error.
                wait([task])
            if status == 0:
                task.result()
    return status


def run_yosys(binary, out, name, script, *, extra_args=(), stream_log=None):
    # Resolve against the caller's working directory before subprocess changes
    # cwd. which() can return a relative path, including relative PATH entries.
    executable = shutil.which(str(binary))
    require(executable is not None, 'Yosys executable not found: '+str(binary))
    binary = str(Path(executable).absolute())
    (out/(name+'.ys')).write_text(script+'\n')
    start = time.perf_counter()
    command = [binary, '-Q', '-T', *extra_args, '-s', name+'.ys']
    if stream_log is not None:
        log = out/(name+'.log')
        status = _stream_yosys(command, out, log, stream_log)
        require(status == 0, f'{name} failed; see {log}')
        return time.perf_counter()-start
    try:
        result = subprocess.run(command,cwd=out,capture_output=True,text=True,
                                timeout=_YOSYS_TIMEOUT.get())
    except subprocess.TimeoutExpired as exc:
        def decoded(value):
            return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
        (out/(name+'.log')).write_text(str(exc)+'\n'+decoded(exc.stdout)+decoded(exc.stderr))
        raise
    (out/(name+'.log')).write_text(result.stdout+result.stderr)
    require(result.returncode == 0, f'{name} failed; see {out/(name+".log")}')
    return time.perf_counter()-start


def equivalence_script(gold_path, gate_path, top):
    """One top-output SAT miter, without matched internal-name assumptions."""
    commands = []
    for path,name in [(gold_path,'gold'),(gate_path,'gate')]:
        commands.extend([f'read_json {token(path)}',f'hierarchy -check -top {top}',
            'setattr -mod -unset keep_hierarchy', 'setattr -unset keep_hierarchy',
            'flatten', 'check -assert', f'rename {top} {name}', f'design -stash {name}'])
    commands.extend(['design -copy-from gold -as gold gold','design -copy-from gate -as gate gate',
        'miter -equiv -flatten gold gate miter', 'hierarchy -check -top miter',
        'sat -verify -prove trigger 0 -set-def-inputs -show-inputs -show-outputs'])
    return '\n'.join(commands)


def prove_local_outputs(stitched, contract, patch, bindings, added_names):
    """Independent boundary proof: every spliced output implements the patch."""
    bound = validate_bindings(contract,patch,bindings)
    manager = LogicDAG()
    boundary = ordered_inputs(contract['boundary'])
    inputs = dict(zip([b['original_bit'] for b in boundary],manager.variables(len(boundary))))
    local_inputs = {b:inputs[bound[n,i][0]] ^ int(bound[n,i][1]) for n,p in patch['ports'].items() if p['direction']=='input'
                    for i,b in enumerate(p['bits'])}
    expected = Circuit(patch['cells'],local_inputs,manager)
    actual = Circuit({n:stitched['cells'][n] for n in added_names},inputs,manager)
    checked = []
    try:
        for n,p in patch['ports'].items():
            if p['direction'] != 'output': continue
            for i,b in enumerate(p['bits']):
                require(expected.value(b) == actual.value(bound[n,i][0]), 'spliced output differs from local specification')
                checked.append(bindings['outputs'][n][i])
    except (UnsupportedFunction,ProofBudgetExceeded,RecursionError) as exc:
        raise TraceError('local output proof not completed: '+str(exc)) from exc
    return {'all_outputs_verified':True, 'ports':checked, 'domain':'two_state_independent_boundary',
            'reference':'synthesized_explicit_new_local_RTL', 'resources':manager.statistics()}


def run(args):
    """Standalone replacement independently validates its supplied archive."""
    with yosys_timeout(getattr(args, 'yosys_timeout', _YOSYS_TIMEOUT.get())):
        return _run(args)


def _recheck_context_archive(context, directory):
    """Recheck bytes before reusing one automatic call's replayed context.

    This reuses only this call's context. Entry and final archive loads may
    restore a verified persistent index; both still check all archived bytes.
    """
    require(context.directory == Path(directory).resolve(),
            'validated context belongs to a different baseline directory')
    manifest = context.directory/'manifest.json'
    expected = context.baseline['manifest_sha256']
    require(digest(manifest) == expected, 'baseline manifest hash mismatch during context handoff')
    from yosys_flow.persistent_index import INDEX_NAMES
    for name, meta in context.baseline['artifacts'].items():
        require(Path(name).name == name, 'invalid native artifact path')
        path = context.directory/name
        if name in INDEX_NAMES and not path.is_file():
            continue  # optional acceleration; the raw archive was replayed
        require(path.is_file() and digest(path) == meta['sha256'], 'artifact hash mismatch: '+name)
    require(digest(manifest) == expected, 'baseline manifest hash mismatch during context handoff')


def _revalidate_baseline(context, contract):
    """Fresh final audit using the same evidence selection as the initial load.

    Rediscovering <base>.proofs here can switch to a stale, unrelated library
    after an automatic call explicitly selected another one. False also keeps
    evidence disabled when the initial context had no library attached.
    """
    store = getattr(context, 'proof_evidence', None)
    checked = ContractContext(context.directory, compact=context.compact,
                              proof_evidence=store.directory if store is not None else False)
    try:
        return checked.validate(contract)
    finally:
        reader = getattr(checked, 'proof_evidence', None)
        if reader is not None:
            reader.close()


def _run(args, *, validated_context=None):
    """Private handoff for a validated context in this automatic call."""
    started = time.perf_counter()
    timings = {}
    out = Path(args.out).resolve()
    require(not out.exists(), 'refusing to overwrite experiment directory: '+str(out))
    if validated_context is None:
        context = ContractContext(args.base_run)
        timings['baseline_load_and_evidence_replay_seconds'] = time.perf_counter()-started
        context_source = 'fresh_archive_load'
    else:
        context = validated_context
        _recheck_context_archive(context,args.base_run)
        timings['baseline_load_and_evidence_replay_seconds'] = 0.0
        timings['baseline_artifact_recheck_seconds'] = time.perf_counter()-started
        context_source = 'same_automatic_call'
    step = time.perf_counter()
    plan_bytes = Path(args.contract).read_bytes()
    plan_hash = hashlib.sha256(plan_bytes).hexdigest()
    require(getattr(args,'expected_plan_sha256',plan_hash)==plan_hash,
            'replacement plan changed since automatic selection')
    contract = context.validate(json.loads(plan_bytes))
    timings['contract_validation_seconds'] = time.perf_counter()-step
    archived=getattr(args,'baseline_from_archive',False)
    if archived:
        require('frontend.il' in context.manifest['artifacts'], 'automatic replacement requires an archived frontend')
        require(getattr(args,'new_frontend',None), 'archived replacement requires a frozen new frontend')
    else:
        require(not context.input_changes(), 'base inputs changed or missing; use a frozen baseline for this experiment')
    bindings = json.loads(Path(args.bindings).read_text())
    top = identifier(contract['baseline']['module']); local_top = identifier(args.patch_top)
    binary = shutil.which(args.yosys)
    require(binary is not None, 'Yosys executable not found')
    version = subprocess.check_output([binary,'-V'],text=True)
    require(PIN in version, 'experiment requires the pinned stock Yosys')
    patch_source = Path(args.patch_rtl).resolve()
    new_sources = [Path(s).resolve() for s in args.new_source]
    source_hashes = {str(p):digest(p) for p in [patch_source,*new_sources]}
    new_frontend=getattr(args,'new_frontend',None)
    if new_frontend:source_hashes[str(Path(new_frontend).resolve())]=digest(new_frontend)
    additional_hashes=getattr(args,'additional_input_hashes',{})
    require(all(digest(p)==h for p,h in additional_hashes.items()),'new input changed since frontend elaboration')
    source_hashes.update(additional_hashes)
    from .conditioned_edit import verify_handoff
    conditional_edit=verify_handoff(context,contract,patch_source,bindings,new_frontend)
    out.mkdir(parents=True)
    work = out/'work'; work.mkdir()
    report = {'schema_version':1, 'status':'running', 'base_run':str(context.directory),
        'baseline_context_source':context_source,
        'baseline_load':context.load_timings,
        'contract_id':contract['contract_id'], 'baseline':contract['baseline'],
        'input_sha256':source_hashes, 'bindings':bindings, 'yosys':version.strip(),
        'yosys_sha256':digest(binary), 'semantic_domain':'two_state_combinational',
        'source_selection':('old_recorded_replacement_plan' if contract['schema_version']==2
                            else 'old_recorded_region_contract'), 'automatic_RTL_diff':False,
        'base_netlist_view':context.trace.view_rule, 'output_representation':'flat_generic_gate_netlist',
        'complete_causal_history':False, 'safe_for_arbitrary_future_edits':False,
        'new_design_synthesis_used_only_as_validation_oracle':True, 'timings':timings}
    if conditional_edit:report['conditional_input_verification']=conditional_edit
    if archived:
        report['baseline_input_policy']='archived_hashed_frontend_and_netlist'
        report['changed_or_missing_old_files']=context.input_changes()
    if validated_context is None:
        write_json(out/('replacement-plan.json' if contract['schema_version']==2 else 'contract.json'),contract)
    else:
        # The automatic run owns the plan. Reference its frozen bytes instead
        # of writing the same evidence a second time in this subdirectory.
        report['selection_document']={'path':str(Path(args.contract).resolve()),
            'sha256':plan_hash,'schema_version':contract['schema_version']}
    write_json(out/'bindings.json',bindings)
    stage = 'local_synthesis'
    try:
        base = electrical_design(context.trace,top)
        write_json(work/'base-view.json',base)
        read_patch='read_rtlil' if getattr(args,'patch_is_rtlil',False) else 'read_verilog -sv'
        report['timings']['local_synth_seconds'] = run_yosys(binary,work,'local-synth',
            f'{read_patch} {token(patch_source)}\nsynth -top {local_top} -flatten\ncheck -assert\nwrite_json local.json\nwrite_verilog -noattr local.v')
        patch_design = json.loads((work/'local.json').read_text())
        require(set(patch_design['modules']) == {local_top}, 'local spec must synthesize to one module')
        patch = patch_design['modules'][local_top]
        metadata = {n:c for n,c in patch['cells'].items() if c['type']=='$scopeinfo'}
        require(all(not c['connections'] for c in metadata.values()), 'scope metadata unexpectedly has electrical pins')
        patch = deepcopy(patch)
        patch['cells'] = {n:c for n,c in patch['cells'].items() if n not in metadata}
        report['local_non_electrical_scopeinfo'] = sorted(metadata)
        if conditional_edit:
            from .conditioned_edit import bind_mapped_patch
            conditional_edit=bind_mapped_patch(conditional_edit,patch)
            report['conditional_input_verification']=conditional_edit
        stage = 'binding_and_splice'; step = time.perf_counter()
        module, stats = splice(base['modules'][top],contract,patch,bindings,conditional_edit=conditional_edit)
        timings['binding_validation_and_splice_seconds'] = time.perf_counter()-step
        report['splice'] = stats
        # Measure a complete stitched netlist, before post-generation proofs.
        # It remains a candidate until all existing checks below have passed.
        stage = 'candidate_export'
        write_json(work/'candidate.json',{'modules':{top:module}})
        timings['candidate_export_seconds'] = run_yosys(binary,work,'candidate-export',
            f'read_json candidate.json\nhierarchy -top {top}\nwrite_rtlil candidate.il\nwrite_verilog -noattr candidate.v')
        timings['netlist_generation_seconds'] = time.perf_counter()-started
        validation_started = time.perf_counter()
        # Keep the measured generation cutoff even if an external job deadline
        # later interrupts validation. This never publishes a checked netlist.
        write_json(out/'generation.json',{
            'status':'candidate_generated', 'validated':False,
            'netlist_generation_seconds':timings['netlist_generation_seconds'],
            'caller_preparation_included':False,
            'timings':dict(timings),
            'yosys_call_timeout_seconds':_YOSYS_TIMEOUT.get(),
            'whole_equivalence_timeout_seconds':float(getattr(args,'whole_equivalence_timeout',1200.0)),
            'cells':{k:stats[k] for k in ('base_cells','removed_cells','reused_cells','result_cells')},
            'candidate_files':['work/candidate.json','work/candidate.il','work/candidate.v']})
        stage = 'local_output_proof'; step = time.perf_counter()
        report['local_output_proof'] = prove_local_outputs(module,contract,patch,bindings,stats['added_names'])
        timings['local_output_proof_seconds'] = time.perf_counter()-step
        stage = 'candidate_checks'
        timings['candidate_check_seconds'] = run_yosys(binary,work,'candidate-check',
            f'read_json candidate.json\nhierarchy -check -top {top}\ncheck -assert\nscc -expect 0')
        timings['replacement_ready_seconds'] = time.perf_counter()-started
        # Build the reference only AFTER the candidate has been produced. It is
        # never read by splice(), and no new full-netlist gates are copied.
        frontend = 'read_rtlil '+token(new_frontend) if new_frontend else '\n'.join(f'read_verilog -sv {token(p)}' for p in new_sources)
        flatten = ' -flatten' if context.manifest.get('flatten',False) or '-flatten' in context.manifest['endpoint'] else ''
        stage = 'new_full_reference'
        report['timings']['new_full_synth_seconds'] = run_yosys(binary,work,'new-reference',
            f'{frontend}\nsynth -top {top}{flatten}\ncheck -assert\nwrite_json new-reference.json')
        reference = json.loads((work/'new-reference.json').read_text())
        for m in reference['modules'].values():
            require_combinational(m,reference['modules'])
            require(all(isinstance(b,int) or b in {'0','1'} for b in all_bits(m)), 'new reference contains undefined signals')
        require(reference['modules'][top]['ports'].keys() == module['ports'].keys(), 'new top interface changed')
        for n,p in module['ports'].items():
            q = reference['modules'][top]['ports'][n]
            require(p['direction']==q['direction'] and len(p['bits'])==len(q['bits']), 'new top interface changed')
        stage = 'whole_design_equivalence'
        whole = verify_netlists(work/'new-reference.json',work/'candidate.json',top,
            work/'whole-equivalence',yosys=binary,
            options=EquivalenceOptions(timeout=getattr(args,'whole_equivalence_timeout',1200.0)))
        report['whole_equivalence'] = whole
        report['timings']['whole_equivalence_seconds'] = whole['total_seconds']
        (work/'whole-equivalence.log').write_text(json.dumps(whole,indent=2)+'\n')
        require_equivalent('whole-equivalence',whole,work/'whole-equivalence/report.json')
        # Check the deliverable Verilog, not just the in-memory JSON candidate.
        stage = 'deliverable_validation'; step = time.perf_counter()
        run_yosys(binary,work,'verilog-readback',
            f'read_verilog candidate.v\nhierarchy -check -top {top}\nproc\ntechmap\ncheck -assert\nwrite_json readback.json')
        roundtrip = verify_netlists(work/'candidate.json',work/'readback.json',top,
            work/'verilog-equivalence',yosys=binary,
            options=EquivalenceOptions(timeout=getattr(args,'whole_equivalence_timeout',1200.0)))
        report['verilog_equivalence'] = roundtrip
        (work/'verilog-equivalence.log').write_text(json.dumps(roundtrip,indent=2)+'\n')
        require_equivalent('verilog-equivalence',roundtrip,work/'verilog-equivalence/report.json')
        timings['verilog_roundtrip_seconds'] = time.perf_counter()-step
        require(all(digest(p) == h for p,h in source_hashes.items()), 'experiment source changed while running')
        require(digest(args.contract)==plan_hash,'replacement plan changed while running')
        require(digest(context.directory/'manifest.json') == contract['baseline']['manifest_sha256'], 'baseline changed')
        # Revalidate every archived artifact; never mutate the baseline run.
        stage = 'baseline_revalidation'; step = time.perf_counter()
        _revalidate_baseline(context, contract)
        timings['final_baseline_revalidation_seconds'] = time.perf_counter()-step
        timings['post_generation_validation_seconds'] = time.perf_counter()-validation_started
        for extension in ('json','il','v'):
            shutil.copyfile(work/('candidate.'+extension),out/('incremental.'+extension))
        report.update(status='passed', checks={'contract_replayed':True,'outside_cells_identical':True,
            'all_boundary_outputs_implement_local_RTL':True,'all_external_consumers_preserved':True,
            'single_drivers_and_no_cycles':True,'all_top_outputs_match_new_full_synthesis':True,
            'emitted_Verilog_equivalent':True,'baseline_unchanged':True})
        report['artifacts'] = {str(p.relative_to(out)):digest(p) for p in sorted(out.rglob('*')) if p.is_file()}
        timings['total_checked_experiment_seconds'] = time.perf_counter()-started
        report['timing_scope'] = {'baseline_load_and_evidence_replay_seconds':'legacy field name: fresh archive load via verified index or raw replay; zero for a context passed by this automatic call',
            'netlist_generation_seconds':'archive load, region/plan decisions, local synthesis, binding, splice and complete JSON/IL/Verilog export; excludes caller preparation and all subsequent validation',
            'post_generation_validation_seconds':'local output proof, candidate checks, independent full reference, whole equivalence, roundtrip and final archive audit; excluded from generation time',
            'replacement_ready_seconds':'generation plus local output proof and candidate checks; excludes caller query/contract generation',
            'total_checked_experiment_seconds':'includes independent new full synthesis and all validation; not an incremental speedup claim'}
        write_json(out/'report.json',report)
        return report
    except Exception as exc:
        timings['failed_elapsed_seconds'] = time.perf_counter()-started
        report.update(status='failed', error=str(exc), failure=classify(stage,exc), published_incremental_netlist=False)
        write_json(out/'report.json',report)
        raise
