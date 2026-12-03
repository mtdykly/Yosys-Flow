"""Plan a submodule region from changed assignments and recorded boundaries."""
from collections import defaultdict
from copy import deepcopy
import json
import time
from types import SimpleNamespace
from urllib.parse import quote

from yosys_flow.common import unescape, write_json
from yosys_flow.contracts import SELECTOR_KEYS, fingerprint
from yosys_flow.diagnostics import group_closure
from yosys_flow.extract import slice_module
from . import ir_graph, rtlil


def proof_failure_summary(verification):
    proof=verification.get('source_region_function_proof',{})
    return json.dumps({'status':verification.get('status'),
        'blockers':verification.get('blockers',[]),
        'candidate_count':len(verification.get('candidate_refs',[])),
        'source_proof':{k:(str(v)[:1500] if k=='reason' else v) for k,v in proof.items()
                        if k in {'status','reason','all_outputs','command_timeout_seconds','solver_timeout_seconds'}},
        'details':'full evidence is retained in the run artifacts'},ensure_ascii=False)


def selector(location,path):
    return rtlil.source_selector(SimpleNamespace(source=location,name=path),path)


def merge(context,parents):
    # Expansion is a set union, not a history of nested contracts. Replaying
    # every previous union recursively hit the parent-depth limit on control
    # cones. Retain the original selectors and added dependencies once; the
    # combined region and any source certificate are always reverified.
    stack=list(parents);leaves=[];extra_inputs=set()
    while stack:
        parent=stack.pop();recipe=parent['derivation'];kind=recipe['kind']
        if kind=='union':
            stack.extend(context._parent(p,0) for p in recipe['parents'])
        elif kind in {'extend_inputs','source_cut'}:
            if kind=='extend_inputs':extra_inputs.update(recipe['input_bits'])
            stack.append(context._parent(recipe['parent'],0))
        else:leaves.append(parent)
    parents=leaves
    unique={p['contract_id']:p for p in parents};parents=list(unique.values())
    ir_graph.check(parents,'no mapped old source objects for changed assignment')
    # Source queries often overlap after group closure. Their selectors remain
    # in statement-plan.json; embedding identical/subset regions as parents only
    # duplicates entire ABC evidence histories without enlarging the region.
    retained=[];covered=[]
    for parent in sorted(parents,key=lambda p:-(len(p['region']['cells'])+len(p['region']['connections']))):
        refs={r['ref'] for r in parent['region']['cells']+parent['region']['connections']}
        if any(refs<=other for other in covered):continue
        retained.append(parent);covered.append(refs)
    parents=retained
    while len(parents)>1:
        parents=[context.build({'kind':'union','parents':parents[i:i+32]}) if len(parents[i:i+32])>1 else parents[i]
                 for i in range(0,len(parents),32)]
    result=parents[0]
    driven={b for row in result['region']['cells'] for p,bs in context.module['cells'][unescape(row['name'])]['connections'].items()
            if context.module['cells'][unescape(row['name'])]['port_directions'][p]=='output' for b in bs}
    extra_inputs-=driven
    if extra_inputs:result=context.build({'kind':'extend_inputs','parent':result,'input_bits':sorted(extra_inputs)})
    return result


def source_selectors(context,graph,change,path):
    bit=(change['wire'],change['offset']);kind,obj,_=graph.definition(bit)
    if kind=='cell':
        ir_graph.check(ir_graph.source(obj),'expression has no recorded source range')
        return [selector(ir_graph.source(obj),path)]
    ids=set()
    if kind=='process':
        for action in context.trace.process_actions.values():
            if action['process']!=obj['name']:continue
            if 'instance' in action and path not in action.get('instance_aliases',[action['instance']]):continue
            if any(isinstance(t,dict) and t['wire']==bit[0] and t['offset']==bit[1] for t in action['target']):
                ids.update(action['origins'])
    else:
        names={unescape(bit[0]),path+'/'+quote(unescape(bit[0]),safe='')}
        for row in context.trace.assignments.values():
            if any(isinstance(t,dict) and unescape(t['wire']) in names and t['offset']==bit[1]
                   for t in row['original_lhs']):ids.update(row['origins'])
    result=[]
    for sid in sorted(ids):
        row=context.trace.sources[sid]
        if row['kind'] not in {'AST_ASSIGN','AST_ASSIGN_EQ','AST_ASSIGN_LE'}:continue
        item=dict.fromkeys(SELECTOR_KEYS)
        item.update(source=row['file'],line=row['line'],column=row['column'],
                    end_line=row['end_line'],end_column=row['end_column'],instance=path)
        result.append(item)
    ir_graph.check(result,'no recorded assignment action for '+str(bit))
    return result


class Slice:
    def __init__(self,context,units,coarse,endpoints):
        self.context=context;self.units=units;self.coarse=coarse;self.endpoints=endpoints
        self.aliases=defaultdict(list);self.by_new=defaultdict(list);self.drivers={};self.constants={}
        self.output_polarities={}
        from yosys_flow.partition_store import certificates
        conditional=any(c['proof'].get('requires_edit_input_preservation') for c in certificates(context))
        bridge=getattr(getattr(context,'proof_evidence',None),'source_bridge',None) if conditional else None
        self.conditional=conditional
        self.bridge=bridge;self.pending=defaultdict(list);self.loaded=set();self.loaded_final=set()
        for path,(old,new) in units.items():
            module=coarse[new.module.name]
            for name,wire in old.wires.items():
                if not wire['public'] or name not in new.wires or wire['width']!=new.wires[name]['width']:continue
                net=module['netnames'].get(unescape(name))
                if not net or len(net['bits'])!=wire['width']:continue
                for offset,bit in enumerate(net['bits']):
                    if bridge is not None:
                        self.pending[path,bit].append((name,offset))
                        continue
                    signals=bridge.signals(path,name,offset) if bridge is not None else endpoints.signals(path,name,offset)
                    for original,inverted in signals:
                        if original in {'0','1'} and (name,offset) in old.inputs and (name,offset) in new.inputs:
                            self.constants[path,bit]=original
                        if not isinstance(original,int):continue
                        # Several certified electrical signals may implement
                        # this source function, including its complement.
                        old_hash=old.value((name,offset),root=True)
                        new_hash=new.value((name,offset),root=True)
                        row={'instance':path,'wire':name,'offset':offset,'old_bit':original,'new_bit':bit,
                             'old_inverted':inverted,
                             'old_function_fingerprint':old_hash,'new_function_fingerprint':new_hash,
                             'unchanged_full_definition':old_hash==new_hash}
                        self.aliases[original].append(row);self.by_new[path,bit].append(row)
            for name,cell in module['cells'].items():
                ir_graph.check(cell['type'] not in coarse,'hierarchical coarse cell in local slice')
                for port,bits in cell['connections'].items():
                    if cell['port_directions'][port]!='output':continue
                    for bit in bits:
                        if isinstance(bit,int):
                            key=(path,bit)
                            ir_graph.check(key not in self.drivers,'multiple drivers in coarse module')
                            self.drivers[key]=(path,name)

    def ensure_new(self,key):
        """Resolve only source anchors reached by this patch's dependency walk."""
        if not getattr(self,'bridge',None) or key in self.loaded:return
        self.loaded.add(key)
        path,bit=key;old,new=self.units[path]
        for name,offset in self.pending.get(key,[]):
            signals=self.bridge.signals(path,name,offset)
            if not signals:continue
            old_hash=new_hash=None
            for original,inverted in signals:
                if original in {'0','1'} and (name,offset) in old.inputs and (name,offset) in new.inputs:
                    self.constants[key]=original
                if not isinstance(original,int):continue
                if old_hash is None:
                    old_hash=old.value((name,offset),root=True)
                    new_hash=new.value((name,offset),root=True)
                row={'instance':path,'wire':name,'offset':offset,'old_bit':original,'new_bit':bit,
                     'old_inverted':inverted,'old_function_fingerprint':old_hash,'new_function_fingerprint':new_hash,
                     'unchanged_full_definition':old_hash==new_hash}
                self.aliases[original].append(row);self.by_new[key].append(row)

    def ensure_final(self,bit):
        if not getattr(self,'bridge',None) or bit in self.loaded_final:return
        self.loaded_final.add(bit)
        for row in self.bridge.aliases(bit):
            path=row['instance']
            if path not in self.units:continue
            module=self.coarse[self.units[path][1].module.name]
            net=module['netnames'].get(unescape(row['wire']))
            if net and row['offset']<len(net['bits']):self.ensure_new((path,net['bits'][row['offset']]))

    def output(self,row):
        self.ensure_final(row['original_bit'])
        candidates=self.aliases.get(row['original_bit'],[])
        if not candidates:return None
        # A conditional group closes physical fanout. At top-only outputs the
        # actual port identities, not every globally equal old expression, are
        # the obligations. Other expressions are rebuilt inside this patch.
        users=row.get('external_users',[])
        if self.conditional and users and all(u['kind']=='module_port' for u in users):
            ports={(u['name'],u['offset']) for u in users}
            observed=[c for c in candidates if c['instance']==self.context.baseline['module'] and
                      (unescape(c['wire']),c['offset']) in ports]
            ir_graph.check({(unescape(c['wire']),c['offset']) for c in observed}==ports,
                           'missing source identity for physical output consumers: '+row['port'])
            candidates=observed
        # An old shared wire cannot be rebound to two different new functions.
        ir_graph.check(len({(c['new_function_fingerprint'],c['old_inverted']) for c in candidates})==1 or
                       all(c['unchanged_full_definition'] for c in candidates),
                       'old shared signal has divergent new consumers: '+row['port'])
        candidate=min(candidates,key=lambda c:c['old_inverted'])
        self.output_polarities[row['port']]=candidate['old_inverted']
        return candidate['instance'],candidate['new_bit']

    def build(self,contract):
        context=self.context
        selected={unescape(c['name']) for c in contract['region']['cells']}
        old_driven={b for n in selected for p,bs in context.module['cells'][n]['connections'].items()
                    if context.module['cells'][n]['port_directions'][p]=='output' for b in bs}
        outputs={};observers={};missing=[];binding_evidence=[]
        for row in contract['boundary']:
            if row['direction']!='output':continue
            bit=row['original_bit']
            if row['reason']=='selected_source_connection' and not row['external_users'] and bit not in old_driven:
                observers[row['port']]=bit;continue
            value=self.output(row)
            if value is None:missing.append(row)
            else:outputs[row['port']]=value;binding_evidence.extend(self.aliases[bit])
        if missing:return None,missing

        cuts={};used_cuts={};chosen=set();active=set();visited=set()
        from .conditioned_edit import cut_policy,choose_cut
        policy=cut_policy(context.module,selected) if self.conditional else None
        def find_cut(key):
            self.ensure_new(key)
            rows=self.by_new.get(key,[])
            options={(r['old_bit'],r['old_inverted']) for r in rows if r['unchanged_full_definition'] and r['old_bit'] not in old_driven}
            if not isinstance(key[1],int):return
            if policy is not None:
                chosen_cut=choose_cut(options,policy)
                if chosen_cut is not None:cuts[key]=chosen_cut
            elif len(options)==1:cuts[key]=next(iter(options))
        stack=[(value,False) for value in reversed(list(outputs.values()))]
        while stack:
            key,done=stack.pop()
            if done:
                active.remove(key);visited.add(key);continue
            if isinstance(key[1],str):continue
            find_cut(key)
            if key in self.constants:continue
            if key in cuts:
                used_cuts[key]=cuts[key];continue
            if key in visited:continue
            ir_graph.check(key not in active,'cycle in new local dependency cone');active.add(key)
            ir_graph.check(key in self.drivers,'new dependency has no unchanged recorded input cut: '+str(key))
            cell_key=self.drivers[key];path,name=cell_key
            cell=self.coarse[self.units[path][1].module.name]['cells'][name]
            chosen.add(cell_key)
            dependencies=[(path,bit) for port,bits in cell['connections'].items()
                          if cell['port_directions'][port]=='input' for bit in bits]
            stack.append((key,True))
            stack.extend((child,False) for child in reversed(dependencies))
        # Copy whole coarse cells. Another output of a copied vector cell may
        # have initially been chosen as an input cut. Internalize that cut and
        # rebuild dependencies; never create an extra driver on an input port.
        for key in list(used_cuts):
            if self.drivers.get(key) in chosen:del used_cuts[key]
        needed_inputs={b for b,_ in used_cuts.values()}|{b for b in observers.values() if isinstance(b,int)}
        boundary_inputs={b['original_bit'] for b in contract['boundary'] if b['direction']=='input'}
        extra=sorted(needed_inputs-boundary_inputs)
        if extra:contract=context.build({'kind':'extend_inputs','parent':contract,'input_bits':extra})
        input_rows={b['original_bit']:b for b in contract['boundary'] if b['direction']=='input'}
        module={'attributes':{},'ports':{},'cells':{},'netnames':{}};next_bit=2;signals={};external={}
        def allocate():
            nonlocal next_bit
            value=next_bit;next_bit+=1
            module['netnames']['__slice_'+str(value)]={'hide_name':1,'bits':[value],'attributes':{}}
            return value
        inverted_values={}
        def invert(value):
            if isinstance(value,str):return {'0':'1','1':'0','x':'x','z':'x'}[value]
            if value not in inverted_values:
                target=allocate();inverted_values[value]=target
                module['cells']['__anchor_not_'+str(target)]={'type':'$_NOT_','parameters':{},'attributes':{},
                    'hide_name':1,'port_directions':{'A':'input','Y':'output'},'connections':{'A':[value],'Y':[target]}}
            return inverted_values[value]
        for bit,row in input_rows.items():
            external[bit]=allocate()
            module['ports'][row['port']]={'direction':'input','bits':[external[bit]]}
        for key,(bit,inverted) in used_cuts.items():
            signals[key]=invert(external[bit]) if inverted else external[bit]
            binding_evidence.extend(r for r in self.by_new[key] if r['old_bit']==bit and
                                    r['old_inverted']==inverted and r['unchanged_full_definition'])
        def signal(key):
            if isinstance(key[1],str):return key[1]
            if key in self.constants:return self.constants[key]
            if key not in signals:signals[key]=allocate()
            return signals[key]
        for i,(path,name) in enumerate(sorted(chosen)):
            cell=deepcopy(self.coarse[self.units[path][1].module.name]['cells'][name])
            cell['connections']={p:[signal((path,b)) for b in bits] for p,bits in cell['connections'].items()}
            module['cells']['__slice_cell_'+str(i)]=cell
        for row in contract['boundary']:
            port=row['port']
            if row['direction']=='output':
                bit=observers.get(port)
                value=(external[bit] if isinstance(bit,int) else bit) if port in observers else signal(outputs[port])
                if port not in observers and self.output_polarities.get(port):value=invert(value)
                module['ports'][port]={'direction':'output','bits':[value]}
            module['netnames'][port]={'hide_name':0,'bits':module['ports'][port]['bits'],'attributes':{}}
        bindings={'schema_version':1,'contract_id':contract['contract_id'],
            'inputs':{b['port']:[b['port']] for b in contract['boundary'] if b['direction']=='input'},
            'outputs':{b['port']:[b['port']] for b in contract['boundary'] if b['direction']=='output'}}
        spec={'selection_strategy':'statement_dependency_slice','scopes':sorted(self.units),
              'additional_input_bits':extra,'endpoint_evidence':self.endpoints.evidence,
              'semantic_anchor_bindings':binding_evidence,'reused_input_cut_count':len(used_cuts),
              'recorded_constant_inputs':[{'instance':p,'new_bit':b,'value':v} for (p,b),v in self.constants.items()],
              'local_coarse_cells':[{'instance':p,'name':n} for p,n in sorted(chosen)],
              'local_coarse_cell_count':len(chosen),
              'whole_changed_modules_coarse_cell_count':sum(len(self.coarse[n.module.name]['cells']) for _,n in self.units.values()),
              'process_semantics':'Yosys proc output cone; conditions, priority and data dependencies retained',
              'minimal_region_claimed':False}
        return (contract,{'modules':{'__auto_patch':module}},bindings,spec),[]


def close_missing_outputs(context, slicer, contract, missing, refs, report):
    """Preview electrical closure before spending time on rejected contracts.

    Intermediate cuts are NOT certificates. Only actual external consumers and
    recorded joint groups are added, using the same 32-expansion limit. A
    bindable final selection still goes through ordinary contract construction,
    source proof, patch binding and validation. A nonconverging preview falls
    back without constructing proofs for every intermediate region.
    """
    selected = {c['ref'] for c in contract['region']['cells']}
    requested = set()
    names_by_ref = {ref:name for name,ref in refs.items()}
    while missing:
        ir_graph.check(len(report['expansions']) < 32, 'statement region expansion budget exceeded')
        added = {refs[u['name']] for row in missing for u in row['external_users']
                 if u['kind']=='cell' and u['name'] in refs} - selected
        ir_graph.check(added, 'unavailable old output identity cannot be closed within the statement scope')
        requested.update(added)
        following = set(group_closure(context.trace, selected | added)['required_final_cell_refs'])
        report['expansions'].append({'reason':'old_output_cut_disappeared',
            'ports':[r['port'] for r in missing], 'added_cell_refs':sorted(added),
            'selected_cell_count_before':len(selected), 'selected_cell_count_after':len(following),
            'evidence_construction_deferred':True})
        selected = following
        # Preserve the old budget policy: no 33rd slice/proof attempt.
        ir_graph.check(len(report['expansions']) < 32, 'statement region expansion budget exceeded')
        names = [names_by_ref[ref] for ref in sorted(selected)]
        _, boundary = slice_module(context.module, names, 'preview', contract['region']['connections'])
        driven = {b for name in names for p,bs in context.module['cells'][name]['connections'].items()
                  if context.module['cells'][name]['port_directions'][p]=='output' for b in bs}
        missing = [r for r in boundary if r['direction']=='output'
                   and not (r['reason']=='selected_source_connection' and not r.get('external_users')
                            and r['original_bit'] not in driven)
                   and slicer.output(r) is None]
    extra = []
    for ref in sorted(requested):
        item = dict.fromkeys(SELECTOR_KEYS); item['object'] = ref
        extra.append(context.build({'kind':'selection','selector':item}))
    result = merge(context, [contract, *extra])
    ir_graph.check({c['ref'] for c in result['region']['cells']} == selected,
                   'preview and certified output closure differ')
    return result


def plan(context,old,new,oc,nc,coarse,scopes,report,work,yosys):
    # Import at call time: automatic owns the public fallback policy.
    from .automatic import Endpoints
    from .replace import run_yosys
    units={};parents=[];mapped_selectors={}
    report.update(rule='changed_pre_proc_assignments_v1',seeds=[],expansions=[])
    try:
        endpoints=Endpoints(context)
        from .graph_cache import old_graph
        for path in scopes:
            started=time.perf_counter()
            a=old_graph(context,old[oc[path]],old)
            timing=report.setdefault('timings_seconds',{})
            timing['old_graph_load_or_build']=timing.get('old_graph_load_or_build',0)+time.perf_counter()-started
            module=new[nc[path]]
            started=time.perf_counter()
            if not hasattr(module,'_dependency_graph'):
                module._dependency_graph=ir_graph.Graph(module,new)
                context.dependency_metrics['new_graph_builds']+=1
            b=module._dependency_graph
            timing['new_graph_build']=timing.get('new_graph_build',0)+time.perf_counter()-started
            ir_graph.check(a.module.ports()==b.module.ports(),'local interface changed')
            units[path]=(a,b)
            started=time.perf_counter();changes=ir_graph.differences(a,b)
            timing['statement_difference']=timing.get('statement_difference',0)+time.perf_counter()-started
            for change in changes:
                endpoint=endpoints.bit(path,change['wire'],change['offset'])
                ir_graph.check(endpoint not in {'0','1','x','z'},
                               'changed constant assignment requires consumer rebinding')
                selectors=source_selectors(context,a,change,path)
                report['seeds'].append({**change,'instance':path,'selectors':selectors})
                seed=report['seeds'][-1]
                kind,operator,_=a.definition((change['wire'],change['offset']))
                seed['impact_selection']=[]
                mapped=False
                for item in selectors:
                    recipe={'kind':'source_cells','selector':item}
                    if kind=='cell':
                        roots=context.operation_roots(item,operator['name'])
                        if len(roots)==1 and context.operation_cells(roots):
                            recipe.update(kind='source_operation',cell_name=operator['name'])
                            seed['impact_selection'].append({'rule':'captured_operator_creation', 'roots':roots,
                                'unchanged_operand_sources_removed':False,
                                'operand_binding_must_be_verified':True})
                    key=fingerprint(recipe)
                    if key not in mapped_selectors:
                        if recipe['kind']=='source_operation':
                            mapped_selectors[key]=bool(context.operation_cells(roots))
                        else:
                            query=context.query(item)
                            mapped_selectors[key]=bool(query['final_cells'])
                        if mapped_selectors[key]:
                            parents.append(context.build(recipe))
                    mapped |= mapped_selectors[key]
                ir_graph.check(mapped,'changed assignment has no mapped final gates; consumer rebinding or module fallback required')
        contract=merge(context,parents);report['seed_cell_count']=len(contract['region']['cells'])
        progress=getattr(context,'progress',None) or (lambda *args,**kwargs:None)
        progress('source_anchor_fingerprints',instances=len(units))
        slicer=Slice(context,units,coarse,endpoints)
        refs=context.final_names()
        drivers={b:refs[n] for b,(n,c) in context.final_drivers().items()}
        while len(report['expansions']) < 32:
            progress('local_dependency_slice',expansions=len(report['expansions']))
            result,missing=slicer.build(contract)
            if result:
                contract,design,bindings,spec=result
                progress('source_cut_verification',coarse_cells=spec['local_coarse_cell_count'])
                certified=context.certify_source_cut(contract)
                proof=certified['verification'].get('source_region_function_proof',{})
                missing_inputs=proof.get('missing_input_bits',[])
                if missing_inputs:
                    selected={c['ref'] for c in contract['region']['cells']}
                    added={drivers[b] for b in missing_inputs if b in drivers}-selected
                    ir_graph.check(added,'missing source cut cannot be closed by recorded upstream drivers')
                    extra=[]
                    for ref in sorted(added):
                        item=dict.fromkeys(SELECTOR_KEYS);item['object']=ref
                        extra.append(context.build({'kind':'source_cells','selector':item}))
                    report['expansions'].append({'reason':'source_input_cut_unproven',
                        'input_bits':missing_inputs,'added_cell_refs':sorted(added)})
                    contract=merge(context,[contract,*extra]);continue
                contract=certified
                ir_graph.check(contract['verification']['status']=='verified_old_region',
                               'old statement region is not proven: '+proof_failure_summary(contract['verification']))
                bindings['contract_id']=contract['contract_id']
                context.validate(contract)
                write_json(work/'statement-slice.json',design)
                run_yosys(yosys,work,'statement-slice',
                    'read_json statement-slice.json\nhierarchy -check -top __auto_patch\ncheck -assert\nwrite_rtlil statement-slice.il')
                report.update(status='ready',selected_cell_count=len(contract['region']['cells']),
                              copied_coarse_cell_count=spec['local_coarse_cell_count'])
                patch=(work/'statement-slice.il').read_text()
                if contract['conditions'].get('requires_edit_input_preservation'):
                    from .conditioned_edit import authorize
                    for row in contract['boundary']:
                        if row['direction']=='input':slicer.ensure_final(row['original_bit'])
                    spec['conditional_input_verification']=authorize(context,contract,slicer.aliases,patch,bindings,work/'new.frontend.il')
                report['anchor_queries']={'on_demand':slicer.bridge is not None,
                    'available_new_bits':len(slicer.pending),'visited_new_bits':len(slicer.loaded),
                    'resolved_source_rows':sum(map(len,slicer.by_new.values()))}
                return contract,patch,bindings,spec
            contract=close_missing_outputs(context,slicer,contract,missing,refs,report)
        raise ir_graph.Unsupported('statement region expansion budget exceeded')
    except ir_graph.Unsupported as exc:
        report.update(status='module_fallback',reason=str(exc))
        return None
    finally:
        # Token sharing is scoped to this difference/selection, not the later
        # full-reference synthesis and solver. Do not pin huge frontend graphs.
        for modules in (old,new):
            for module in modules.values():
                module.__dict__.pop('_dependency_graph',None)
                module.__dict__.pop('_tokens',None)
        write_json(work.parent/'statement-plan.json',report)
