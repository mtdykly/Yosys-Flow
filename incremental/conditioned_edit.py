"""Edit-dependent discharge of original-input-domain region conditions.

Only the automatic complete-source slicer issues this evidence. Old function
classes alone never authorize a hand-written patch or edited boundary driver.
"""
import hashlib
import hmac
import time
from pathlib import Path
from yosys_flow.common import require, digest, unescape
from yosys_flow.contracts import fingerprint
from yosys_flow.proof_store import signature
from yosys_flow.conditioned_regions import preserved_cone


def check_inputs(context, contract, aliases):
    bridge=context.proof_evidence.source_bridge
    rows=[]
    for port in contract['boundary']:
        if port['direction']!='input':continue
        bit=port['original_bit']
        proven={(r['instance'],unescape(r['wire']),r['offset'],r['inverted']) for r in bridge.aliases(bit)}
        available=[r for r in aliases.get(bit,[]) if
                   (r['instance'],unescape(r['wire']),r['offset'],r['old_inverted']) in proven]
        stable=[r for r in available if r['old_function_fingerprint']==r['new_function_fingerprint']
                and r['unchanged_full_definition']]
        require(stable,'conditional boundary input changed or has no complete new-source definition: '+port['port'])
        anchor=min(stable,key=lambda r:(r['instance'],r['wire'],r['offset'],r['old_inverted']))
        rows.append(dict(port=port['port'],bit=bit,source=anchor))
    selected={unescape(r['name']) for r in contract['region']['cells']}
    preserved=preserved_cone(context.module,selected,[r['bit'] for r in rows])
    return dict(rule='unchanged_full_source_functions_and_retained_drivers_v1',
        inputs=rows,retained_driver_cells=preserved,
        retained_driver_sha256=fingerprint({n:context.module['cells'][n] for n in preserved}),
        input_relations_preserved=True,new_dependencies_checked=True,
        scope='this_complete_new_frontend_and_generated_patch_only')


def authorize(context, contract, aliases, patch, bindings, frontend):
    start=time.perf_counter()
    try:proof=check_inputs(context,contract,aliases)
    finally:
        timings=context.__dict__.setdefault('proof_timings',{})
        key='conditional_input_preservation_seconds'
        timings[key]=timings.get(key,0.0)+time.perf_counter()-start
    row=dict(baseline=context.baseline['manifest_sha256'],contract_id=contract['contract_id'],
        patch_sha256=hashlib.sha256(patch.encode()).hexdigest(),new_frontend_sha256=digest(frontend),
        bindings_sha256=fingerprint(bindings),conditions=proof)
    row['authentication']=signature(row)
    context.__dict__.setdefault('_conditioned_edits',{})[contract['contract_id']]=row
    return row


def verify_handoff(context, contract, patch, bindings, frontend):
    if not contract['conditions'].get('requires_edit_input_preservation'):return None
    row=getattr(context,'_conditioned_edits',{}).get(contract['contract_id'])
    require(row is not None,'conditional region requires automatic complete-source edit verification; standalone patch rejected')
    payload={k:v for k,v in row.items() if k!='authentication'}
    require(hmac.compare_digest(signature(payload),row['authentication']),'conditional edit authentication mismatch')
    require(payload['baseline']==context.baseline['manifest_sha256'] and payload['contract_id']==contract['contract_id'] and
            payload['patch_sha256']==digest(patch) and payload['new_frontend_sha256']==digest(frontend) and
            payload['bindings_sha256']==fingerprint(bindings),'conditional edit inputs changed after verification')
    conditions=payload['conditions'];selected={unescape(r['name']) for r in contract['region']['cells']}
    names=preserved_cone(context.module,selected,[r['bit'] for r in conditions['inputs']])
    require(names==conditions['retained_driver_cells'] and
            fingerprint({n:context.module['cells'][n] for n in names})==conditions['retained_driver_sha256'],
            'conditional input driver relations changed')
    return row


def verify_splice_authorization(row, module, contract, patch, bindings):
    payload={k:v for k,v in row.items() if k!='authentication'}
    require(hmac.compare_digest(signature(payload),row.get('authentication','')),'conditional splice authentication mismatch')
    require(row.get('mapped_patch_sha256')==fingerprint(patch),'conditional mapped patch changed')
    require(row['baseline']==contract['baseline']['manifest_sha256'] and row['contract_id']==contract['contract_id'] and
            row['bindings_sha256']==fingerprint(bindings),'conditional splice identity mismatch')
    conditions=row['conditions'];selected={unescape(r['name']) for r in contract['region']['cells']}
    names=preserved_cone(module,selected,[r['bit'] for r in conditions['inputs']])
    require(names==conditions['retained_driver_cells'] and
            fingerprint({n:module['cells'][n] for n in names})==conditions['retained_driver_sha256'],
            'conditional splice retained drivers changed')


def bind_mapped_patch(row, patch):
    payload={k:v for k,v in row.items() if k!='authentication'}
    require(hmac.compare_digest(signature(payload),row.get('authentication','')),'conditional edit authentication mismatch')
    payload['mapped_patch_sha256']=fingerprint(patch)
    return {**payload,'authentication':signature(payload)}


def cut_policy(module, selected):
    """Exclude every signal depending on a replaced driver, in one traversal."""
    users={};driven=set()
    for name,cell in module['cells'].items():
        outputs=[b for p,bs in cell['connections'].items() if cell['port_directions'][p]=='output' for b in bs]
        if name in selected:driven.update(outputs)
        for p,bs in cell['connections'].items():
            if cell['port_directions'][p]=='input':
                for b in bs:users.setdefault(b,set()).update(outputs)
    forbidden=set();stack=list(driven)
    while stack:
        b=stack.pop()
        if b in forbidden:continue
        forbidden.add(b);stack.extend(users.get(b,()))
    primary={b for p in module['ports'].values() if p['direction']=='input' for b in p['bits']}
    return forbidden,primary


def choose_cut(options, policy):
    """All options carry authenticated equal functions and unchanged source IR."""
    forbidden,primary=policy
    available=[(b,phase) for b,phase in options if b not in forbidden]
    return min(available,key=lambda r:(r[0] not in primary,r[1],r[0])) if available else None
