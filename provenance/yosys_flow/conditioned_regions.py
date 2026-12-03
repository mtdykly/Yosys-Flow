"""Conditional old-region correspondence, never an independent-cut theorem.

Whole original-input functions authorize point pairs. Actual replacement also
requires unchanged new-source input functions and retained physical drivers;
that edit-dependent check belongs to incremental.conditioned_edit.
"""
from .common import require, unescape
from .abc_partition import ProofBudgetExceeded

RULE='all_external_outputs_original_input_domain_v1'


def region(engine, seeds, limit=4096):
    bridge=engine.store.source_bridge
    require(bridge is not None,'original-input source function bridge unavailable')
    affected=set();stack=list(seeds)
    while stack:
        node=stack.pop()
        if node in affected:continue
        affected.add(node);stack.extend(engine.first.users[node])
        if len(affected)>limit:raise ProofBudgetExceeded('conditioned_source_impact_limit')
    outputs=sorted(affected & set(engine.first.pos))
    require(outputs,'source target has no captured observable outputs')
    # Old optimizations may share an affected function with source paths
    # outside its source TFO. Close the ACTUAL final fanout as well: replacing
    # an observable bit can otherwise alter unrelated source outputs.
    final_affected=set();stack=list(outputs)
    while stack:
        node=stack.pop()
        if node in final_affected:continue
        final_affected.add(node);stack.extend(engine.final.users[node])
        if len(final_affected)>limit:raise ProofBudgetExceeded('conditioned_shared_fanout_limit')
    targets=sorted(set(outputs)|(final_affected & set(engine.final.pos)))
    excluded={engine.a[n]//2 for n in affected}
    excluded.update(engine.b[n]//2 for n in final_affected)
    class Eligible:
        def __contains__(self,node):
            literal=engine.b[node]
            return literal//2 not in excluded and bool(bridge.source_matches(engine.inv,literal))
    members,boundary=engine.final.window(targets,Eligible(),limit=limit,side='conditioned_export')
    selected=set(members)
    external=sorted(n for n in members if n in engine.final.pos or engine.final.users[n]-selected)
    pairs=[]
    for node in external:
        matches=[r for r in bridge.source_matches(engine.inv,engine.b[node]) if r[4]==engine.b[node]]
        require(matches,'no old-source function proof for external output: '+node)
        if node in outputs:
            require(any(r[0]==node for r in matches),'captured output source function unproved: '+node)
            entry=node
        else:entry=matches[0][0]
        pairs.append(dict(entry=entry,export=node))
    cuts=[]
    for node in sorted(boundary):
        matches=bridge.source_matches(engine.inv,engine.b[node])
        require(matches,'unproved original-input boundary function: '+node)
        normal=[r[0] for r in matches if r[4]==engine.b[node]]
        cuts.append(dict(export_node=node,entry_nodes=normal or [r[0] for r in matches],inverted=not bool(normal)))
    require(set(outputs)<=set(r['export'] for r in pairs),'affected captured output omitted')
    return dict(status='verified',rule=RULE,complete_causal_history=False,
        inputs_are_independent=False,input_domain='original_primary_inputs',
        seeds=sorted(seeds),captured_outputs=targets,source_affected_outputs=outputs,
        final_shared_fanout_nodes=len(final_affected),entry_nodes=sorted(affected),export_nodes=members,
        boundary=cuts,outputs=pairs,all_external_outputs=True,
        backend='authenticated_source_and_abc_function_classes',
        requires_edit_input_preservation=True,source_bridge_sha256=bridge.document['sha256'])


def certificate(context, document, partition):
    """Bind each actual region port to a source function in the old PI domain."""
    bridge=context.proof_evidence.source_bridge
    require(bridge is not None and partition['proof']['rule']==RULE,'missing conditional function library')
    require(partition['proof']['source_bridge_sha256']==bridge.document['sha256'],'source function library changed')
    require({r['ref'] for r in document['region']['cells']}==set(partition['final_cell_refs']),
            'conditional gate group changed')
    ports=[]
    for row in document['boundary']:
        aliases=bridge.aliases(row['original_bit'])
        require(aliases,'missing old-source function at region port '+row['port'])
        ports.append(dict(port=row['port'],direction=row['direction'],bit=row['original_bit'],functions=aliases))
    require(any(p['direction']=='output' for p in ports),'conditional group has no output')
    return dict(status='verified',all_outputs=True,method='authenticated_original_input_functions',
        frontend_sha256=context.baseline['artifacts']['frontend.il']['sha256'],
        input_domain='original_primary_inputs',inputs_are_independent=False,
        source_bridge_sha256=bridge.document['sha256'],ports=ports,
        requires_edit_input_preservation=True,
        scope='old_source_to_all_region_outputs_in_original_design',
        proves_safe_replacement_for_new_rtl=False)


def preserved_cone(module, selected, inputs):
    """Check joint input relations are sustained by untouched physical logic.

    One memoized traversal for all inputs. A retained path through a selected
    driver is a circular assumption, even if a stored function class is equal.
    """
    drivers={}
    for name,cell in module['cells'].items():
        for port,direction in cell['port_directions'].items():
            if direction!='output':continue
            for bit in cell['connections'][port]:
                require(bit not in drivers,'multiple retained signal drivers');drivers[bit]=name
    primary={b for p in module['ports'].values() if p['direction']=='input' for b in p['bits']}
    cells=set();done=set();active=set();stack=[(b,False) for b in inputs]
    while stack:
        bit,finish=stack.pop()
        if bit in ('0','1') or bit in done:continue
        require(isinstance(bit,int),'undefined retained input')
        if finish:active.remove(bit);done.add(bit);continue
        require(bit not in active,'cycle in retained input relation')
        if bit in primary:done.add(bit);continue
        require(bit in drivers,'undriven retained input')
        name=drivers[bit]
        require(name not in selected,'input relation depends on replaced logic: '+name)
        cell=module['cells'][name];cells.add(name);active.add(bit);stack.append((bit,True))
        stack.extend((b,False) for p,bs in cell['connections'].items() if cell['port_directions'][p]=='input' for b in bs)
    return sorted(cells)
