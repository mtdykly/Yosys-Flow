"""Derive concrete patches from an archived baseline and complete new RTL.

Changed pre-proc assignments seed local regions; missing boundaries can expand
them and module instances remain a fallback. Candidate provenance never becomes
exact by planning. New full synthesis is only the final validation oracle.
"""
import json
from pathlib import Path
import shutil
import subprocess
import time
import tempfile
import traceback
from types import SimpleNamespace
from urllib.parse import quote
import uuid

from yosys_flow.common import PIN, digest, require, require_combinational, token, unescape, write_json
from yosys_flow.contracts import ContractContext
from yosys_flow.online_evidence import Budget, EvidenceBlocked
from yosys_flow.traversal import evaluate_stack
from . import rtlil, replace, equivalence
from .failures import classify


class PlanningBlocked(Exception):
    def __init__(self, code, detail): self.code,self.detail=code,detail;super().__init__(detail)


def needed(condition,code,detail):
    if not condition: raise PlanningBlocked(code,detail)


def prepare(context, args, work):
    """Elaborate and check scope, without synth/techmap/ABC on the new design."""
    config=context.manifest['configuration'];top=config['top']
    native=shutil.which(args.native_yosys);stock=shutil.which(args.yosys)
    require(native and stock,'automatic mode requires the pinned stock and native Yosys')
    require(all(PIN in subprocess.check_output([tool,'-V'],text=True) for tool in (native,stock)), 'automatic mode requires pinned Yosys')
    sources=[Path(s).resolve(strict=True) for s in args.new_source]
    options=['-D'+s for s in config['defines']]+['-I'+s for s in config['include_dirs']]
    parameters=[]
    for parameter in config['parameters']:
        name,value=parameter.split('=',1);parameters+=['-chparam',name,value]
    # Options were validated when the recorded run was created. Recheck that
    # none can become an extra Yosys command in this invocation.
    for value in [*options,*parameters]: token(value)
    frontend='read_verilog -sv -defer '+' '.join([*options,*map(token,sources)])
    frontend+='\nhierarchy -check -top '+top+' '+' '.join(parameters)
    started_ns=time.time_ns()
    replace.run_yosys(native,work,'new-frontend',
        'flow_start new-frontend.jsonl '+uuid.uuid4().hex+'\n'+frontend+
        '\nflow_hierarchy\nwrite_rtlil new.frontend.il\nflow_stop')
    rows=[json.loads(s) for s in (work/'new-frontend.jsonl').read_text().splitlines()]
    files=set(sources)|{(Path(p) if Path(p).is_absolute() else work/p).resolve() for p in rows[-1]['input_files']}
    files.discard((work/'new-frontend.ys').resolve())
    require(all(p.stat().st_mtime_ns<=started_ns for p in files),'new input changed during frontend elaboration')
    inputs={str(p):digest(p) for p in sorted(files)}
    replace.run_yosys(stock,work,'new-combinational-check',
        'read_rtlil new.frontend.il\nproc\ncheck -assert\nwrite_json new.coarse.json')
    coarse=json.loads((work/'new.coarse.json').read_text())['modules']
    for module in coarse.values():require_combinational(module,coarse)
    return rtlil.parse((work/'new.frontend.il').read_text()),coarse,inputs


from yosys_flow.source_endpoints import Endpoints


def input_support(modules, name):
    """Conservative coarse-IR dependencies, including hierarchical pin bindings.

    Builtin multi-bit cells conservatively depend on all input bits. This may
    enlarge a patch but cannot classify a genuinely used input as unused.
    """
    completed={};active_modules=set()

    def module_steps(name):
        if name in completed:return completed[name]
        require(name not in active_modules,'recursive coarse IR hierarchy')
        active_modules.add(name)
        try:
            module=modules[name];drivers={};memo={};active=set()
            for cell in module['cells'].values():
                for p,d in cell['port_directions'].items():
                    if d=='output':
                        for i,b in enumerate(cell['connections'][p]):
                            if isinstance(b,int):
                                require(b not in drivers,'multiple coarse IR drivers');drivers[b]=(cell,p,i)
            inputs={b for p in module['ports'].values() if p['direction']=='input' for b in p['bits']}

            def bit_steps(bit):
                if isinstance(bit,str):return set()
                if bit in inputs:return {bit}
                if bit in memo:return memo[bit]
                require(bit not in active,'cycle in new coarse IR');active.add(bit)
                try:
                    require(bit in drivers,'undriven output in new coarse IR')
                    cell,port,index=drivers[bit]
                    if cell['type'] in modules:
                        child=yield module_steps(cell['type'])
                        dependencies=[cell['connections'][p][i] for p,i in child[port,index]]
                    else:
                        dependencies=[b for p,bs in cell['connections'].items()
                                      if cell['port_directions'][p]=='input' for b in bs]
                    result=set()
                    for b in dependencies:result.update((yield bit_steps(b)))
                    memo[bit]=result
                    return result
                finally:active.remove(bit)

            by_bit={}
            for p,info in module['ports'].items():
                if info['direction']=='input':
                    for i,b in enumerate(info['bits']):by_bit.setdefault(b,set()).add((p,i))
            result={}
            for p,info in module['ports'].items():
                if info['direction']!='output':continue
                for i,bit in enumerate(info['bits']):
                    support=yield bit_steps(bit)
                    result[p,i]=set().union(*(by_bit[b] for b in support))
            completed[name]=result
            return result
        finally:active_modules.remove(name)

    return evaluate_stack(module_steps(name))


def contract_for(context,old,catalog,scopes):
    parents=[];selections=[]
    for path,module in sorted(catalog.items()):
        if not any(path==s or path.startswith(s+'/') for s in scopes):continue
        selector=rtlil.source_selector(old[module],path)
        query=context.query(selector)
        selections.append({'selector':selector,'cell_count':len(query['final_cells']),
                           'connection_count':len(query['final_connections'])})
        if query['final_cells'] or query['final_connections']:
            doc=context.build({'kind':'source_cells' if query['final_cells'] else 'selection','selector':selector})
            if all(p['contract_id']!=doc['contract_id'] for p in parents):parents.append(doc)
    needed(parents,'no_recorded_region','No recorded final objects for changed instance scopes')
    while len(parents)>1:
        parents=[context.build({'kind':'union','parents':parents[i:i+32]}) if len(parents[i:i+32])>1 else parents[i]
                 for i in range(0,len(parents),32)]
    return parents[0],selections


def prove_unselected_outputs(context,old,new,a,b,ports):
    """Parent fallback must preserve every output omitted from the gate cut.

    Compare complete old/new source cones at the unchanged module interface.
    Only the requested OUTPUT observations are filtered; inputs are all free.
    No internal-name or old-constant assumption is made about the new circuit.
    """
    from yosys_flow.source_regions import command, prove_design
    from yosys_flow.contracts import fingerprint
    binary=context.manifest['tool']['stock_executable']
    with tempfile.TemporaryDirectory(prefix='unselected-outputs-') as tmp:
        directory=Path(tmp);design={'modules':{}}
        for label,modules,module in (('gold',old,a),('gate',new,b)):
            name=module.name
            require(name and not any(c.isspace() or c in ';"' for c in name),'unsupported proof module name')
            (directory/(label+'.il')).write_text(rtlil.extract(modules,[name]))
            command(binary,directory,'read_rtlil '+label+'.il; hierarchy -check -top '+name+
                    '; proc; flatten; opt_expr; opt_clean; check -assert; write_json '+label+'.json')
            result=json.loads((directory/(label+'.json')).read_text())['modules'][name]
            original_ports=result['ports']
            result['ports']={n:p for n,p in original_ports.items() if p['direction']=='input'}
            for i,(port,offset) in enumerate(ports):
                observed='__observed_'+str(i)
                while observed in result['ports']:observed='_'+observed
                result['ports'][observed]={'direction':'output','bits':[original_ports[port]['bits'][offset]]}
                result['netnames'][observed]={'hide_name':0,'bits':result['ports'][observed]['bits'],'attributes':{}}
            design['modules'][label]=result
        prove_design(binary,directory,design)
        return {'rule':'all_unselected_source_outputs_equal_and_defined_SAT',
                'outputs':[[p,i] for p,i in ports],'cut_sha256':fingerprint(design)}


def patch_for(context,old,new,oc,nc,coarse,scopes,contract):
    from . import ir_graph
    endpoint=Endpoints(context);outputs={};units=[];extra=set();unused=[]
    unchanged_unselected=[]
    boundary_inputs={b['original_bit'] for b in contract['boundary'] if b['direction']=='input'}
    old_driven={b for c in contract['region']['cells'] for p,bs in context.module['cells'][unescape(c['name'])]['connections'].items()
                if context.module['cells'][unescape(c['name'])]['port_directions'][p]=='output' for b in bs}
    for index,path in enumerate(scopes):
        a,b=old[oc[path]],new[nc[path]]
        needed(a.ports()==b.ports(),'changed_local_interface','Module interface changed at '+path)
        # Gate selection omits source-only padding observations. Every module
        # output not driven by the selected gates still needs an independent
        # unchanged-function check, including constants and direct wires.
        graphs=None;unselected=[]
        for port,info in a.ports().items():
            if info['direction']!='output':continue
            for offset in range(info['width']):
                bit=endpoint.bit(path,port,offset)
                if bit in old_driven:continue
                unselected.append((port,offset,bit))
        if a.children(old) or b.children(new):
            if unselected:
                try:proof=prove_unselected_outputs(context,old,new,a,b,[(p,i) for p,i,_ in unselected])
                except (TraceError,subprocess.SubprocessError,OSError) as exc:
                    raise PlanningBlocked('unselected_output_not_proven',str(exc)) from exc
                unchanged_unselected.append({'instance':path,**proof})
        else:
            for port,offset,bit in unselected:
                try:
                    if graphs is None:graphs=ir_graph.Graph(a,old),ir_graph.Graph(b,new)
                    key=('\\'+port,offset)
                    same=graphs[0].value(key,root=True)==graphs[1].value(key,root=True)
                except ir_graph.Unsupported as exc:
                    raise PlanningBlocked('unselected_output_not_proven',str(exc)) from exc
                needed(same,'changed_connection_requires_rebinding',
                       f'Unselected module output changed: {path}.{port}[{offset}]')
                unchanged_unselected.append({'instance':path,'port':port,'offset':offset,
                    'final_bit':bit,'rule':'unchanged_complete_pre_proc_function'})
        support=set().union(*input_support(coarse,b.name).values())
        unit={'module':b,'instance':path,'ports':b.ports(),'inputs':{},'outputs':{}}
        for number,(port,info) in enumerate(b.ports().items()):
            needed(info['direction'] in {'input','output'},'unsupported_interface','Inout port at '+path)
            if info['direction']!='output':continue
            wire='\\__auto_out_'+str(index)+'_'+str(number)
            unit['outputs'][port]=wire
            for i in range(info['width']):
                bit=endpoint.bit(path,port,i)
                if isinstance(bit,int):outputs.setdefault(bit,[]).append(f'{wire} [{i}]')
        units.append(unit)
        for port,info in b.ports().items():
            if info['direction']!='input':continue
            values=[]
            for i in range(info['width']):
                bit=endpoint.bit(path,port,i)
                if (port,i) not in support:
                    values.append(('constant','0'));unused.append({'instance':path,'port':port,'offset':i})
                else:
                    needed(bit is not None,'boundary_identity_unavailable',f'No recorded endpoint for {path}.{port}[{i}]')
                    needed(bit not in {'x','z'},'non_binary_boundary',f'Undefined boundary for {path}.{port}[{i}]')
                    values.append(('bit',bit))
                    if isinstance(bit,int) and bit not in boundary_inputs and bit not in old_driven:extra.add(bit)
            unit['inputs'][port]=values
    if extra:contract=context.build({'kind':'extend_inputs','parent':contract,'input_bits':sorted(extra)})
    by_bit={b['original_bit']:b['port'] for b in contract['boundary'] if b['direction']=='input'}
    def expression(bit):
        if isinstance(bit,str):return "1'"+bit
        if bit in by_bit:return '\\'+by_bit[bit]
        needed(len(outputs.get(bit,[]))==1,'boundary_identity_unavailable','Input is neither external boundary nor unique selected output: '+str(bit))
        return outputs[bit][0]
    lines=['module \\__auto_patch']
    for i,row in enumerate(contract['boundary'],1):lines.append(f"  wire {row['direction']} {i} \\{row['port']}")
    for index,unit in enumerate(units):
        for port,wire in unit['outputs'].items():lines.append(f"  wire width {unit['ports'][port]['width']} {wire}")
        # Derived parameter modules use a $paramod identifier, not an escaped
        # user identifier. Preserve the actual writer token for both forms.
        kind=rtlil.tokens(unit['module'].lines[0])[1]
        lines.append(f"  cell {kind} \\__auto_instance_{index}")
        for port,values in unit['inputs'].items():
            bits=["1'0" if kind=='constant' else expression(bit) for kind,bit in values]
            lines.append('    connect \\'+port+' { '+' '.join(reversed(bits))+' }')
        for port,wire in unit['outputs'].items():lines.append('    connect \\'+port+' '+wire)
        lines.append('  end')
    for row in contract['boundary']:
        if row['direction']!='output':continue
        bit=row['original_bit']
        if row['reason']=='selected_source_connection' and not row['external_users'] and bit not in old_driven:
            value=expression(bit)
        else:
            needed(len(outputs.get(bit,[]))==1,'output_requires_region_expansion_or_consumer_split',
                   'No unique new interface output for old boundary '+row['port'])
            value=outputs[bit][0]
        lines.append('  connect \\'+row['port']+' '+value)
    lines.append('end')
    needed('__auto_patch' not in new,'reserved_module_collision','New RTL uses reserved __auto_patch name')
    text=rtlil.extract(new,[u['module'].name for u in units])+'\n'+'\n'.join(lines)+'\n'
    bindings={'schema_version':1,'contract_id':contract['contract_id'],
        'inputs':{b['port']:[b['port']] for b in contract['boundary'] if b['direction']=='input'},
        'outputs':{b['port']:[b['port']] for b in contract['boundary'] if b['direction']=='output'}}
    return contract,text,bindings,{'endpoint_evidence':endpoint.evidence,'additional_input_bits':sorted(extra),
        'unchanged_unselected_outputs':unchanged_unselected,
        'unused_inputs_tied_zero':unused,'unused_input_proof':'conservative_new_coarse_IR_support',
        'local_modules':[u['module'].name for u in units],'scopes':scopes}


def expanded(scopes,top):
    parents={s.rsplit('/',1)[0] if '/' in s else quote(top,safe='') for s in scopes}
    return sorted(s for s in parents if not any(s.startswith(p+'/') for p in parents if p!=s))


def reuse_archived(context,args,out,report,frozen_inputs,had_changes):
    """All changes have universal leaf proofs in unchanged instance contexts.

    Reuse the original hierarchy and bytes. The saved baseline validation and
    compositional proof replace a fresh full synth; no internal signal match is
    assumed and no source precision is upgraded.
    """
    require(all(digest(p)==h for p,h in frozen_inputs.items()),'new input or frontend changed during automatic run')
    if had_changes:
        precheck=report['equivalence_precheck']
        require(precheck.get('whole_reuse_context',{}).get('verified') is True,
                'whole-netlist reuse requires a defined binary context')
        require(sorted(r['instance'] for r in precheck['checks'])==sorted(r['instance'] for r in report['changes']),
                'whole-netlist reuse is missing a changed instance proof')
    for row in report['equivalence_precheck']['checks']:
        require(row['status']=='equivalent','reuse requires every changed leaf to be proven equivalent')
        directory=Path(row['proof_directory'])
        require(digest(directory/'report.json')==row['proof_report_sha256'],'precheck report changed')
        proof=json.loads((directory/'report.json').read_text())
        require(all(digest(directory/n)==h for n,h in proof['artifacts'].items()),'precheck evidence changed')
    require(ContractContext(args.base_run).baseline==context.baseline,'baseline changed during automatic run')
    validation=json.loads((context.directory/'validation.json').read_text())
    require(all(validation.get('checks',{}).get(k) is True for k in
                ('stock_flow_exact_match','stock_to_traced_equivalence','inputs_unchanged')),
            'whole-netlist reuse requires validated original synthesis')
    for suffix in ('json','v'):
        name='after.'+suffix;target=out/'work'/('reused.'+suffix)
        shutil.copyfile(context.directory/name,target)
        require(digest(target)==context.baseline['artifacts'][name]['sha256'],'reused netlist differs from archive')
    require(all(digest(p)==h for p,h in frozen_inputs.items()),'new input or frontend changed during automatic run')
    for suffix in ('json','v'):(out/'work'/('reused.'+suffix)).replace(out/('incremental.'+suffix))
    report.update(status='reused_equivalent' if had_changes else 'unchanged',selected_scopes=[],
        selection_strategy='equivalent_leaf_reuse' if had_changes else 'structural_reuse',
        new_full_synthesis_executed=False,local_synthesis_executed=False,
        reuse={'cell_count':len(context.module['cells']),'netlist_view':'original_archived_hierarchy',
               'proof_basis':'structural_context_and_all_output_leaf_SAT' if had_changes else 'structural_identity',
               'copied_artifacts':['after.json','after.v']},
        checks={'all_changes_accounted_for':True,'all_old_cells_reused':True,
                'archived_netlist_bytes_identical':True,'baseline_reference_validation':True,
                'baseline_unchanged':True,'new_inputs_unchanged':True})


def run(args):
    with replace.yosys_timeout(getattr(args, 'yosys_timeout', 120.0)):
        return _run(args)


def _run(args):
    out=Path(args.out).resolve();require(not out.exists(),'refusing to overwrite '+str(out));out.mkdir(parents=True)
    work=out/'work';work.mkdir();started=time.perf_counter();stage='baseline'
    selection_mode=getattr(args,'selection_mode','fine')
    report={'schema_version':1,'status':'running','automatic_RTL_diff':True,'automatic_patch_and_bindings':True,
        'granularity':('changed_assignments_with_boundary_closure_and_module_fallback' if selection_mode=='fine'
                       else 'changed_module_instances_with_boundary_closure'),
        'selection_mode':selection_mode,'minimal_region_claimed':False,
        'resource_policy':{'yosys_call_timeout_seconds':float(getattr(args,'yosys_timeout',120.0)),
                           'whole_equivalence_timeout_seconds':float(getattr(args,'whole_equivalence_timeout',1200.0)),
                           'old_region_proof_budget_seconds':float(getattr(args,'region_proof_budget',60)),
                           'old_region_node_limit':getattr(args,'region_node_limit',4096)},
        'new_full_synthesis_used_only_as_validation_oracle':True,'timings':{},'attempts':[],
        'timing_scope':{
            'baseline_replay_seconds':'legacy field name: archive hash checks, verified-index restore or raw replay, and archived frontend parsing; see baseline_load for the actual path',
            'selection_contract_binding_seconds':'source selection, replacement-plan verification and patch/binding construction',
            'patch_export_seconds':'write patch/plan/bindings and export reviewable Verilog',
            'region_contract_patch_binding_seconds':'sum of selection and patch export; do not add these twice',
            'netlist_generation_seconds':'all automatic preparation plus local synthesis, binding, splice and complete JSON/IL/Verilog export; includes selection evidence, excludes post-generation validation',
            'post_generation_validation_seconds':'post-export correctness validation only; excluded from generation time',
            'incremental_candidate_ready_seconds':'online preparation and checked candidate construction; excludes new full synthesis and its validation oracle'}}
    def checkpoint(detail=None, **details):
        # A killed worker cannot publish its final report. Keep completed phase
        # timings separate from the currently running (possibly timed-out) phase.
        write_json(out/'progress.json',{'stage':stage,'elapsed_seconds':time.perf_counter()-started,
            'completed_timings':report['timings'],'baseline_load':report.get('baseline_load'),
            'selection_strategy':report.get('selection_strategy'),
            **({'detail':detail,**details} if detail else {})})
    checkpoint()
    context=None
    try:
        require(selection_mode in {'fine','module'},'selection_mode must be fine or module')
        context=ContractContext(args.base_run,compact=True,proof_evidence=getattr(args,'proof_evidence',None));top=context.baseline['module']
        context.progress = checkpoint
        context.evidence_budget=Budget(getattr(args,'region_proof_budget',60),getattr(args,'region_node_limit',4096))
        report['baseline_load']=context.load_timings
        require('frontend.il' in context.manifest['artifacts'],'automatic mode requires archived pre-proc frontend.il')
        old=rtlil.parse((context.directory/'frontend.il').read_text())
        report['base_run']=str(context.directory);report['old_frontend_sha256']=digest(context.directory/'frontend.il')
        report['changed_or_missing_old_files']=context.input_changes()
        report['timings']['baseline_replay_seconds']=time.perf_counter()-started
        stage='new_frontend';step=time.perf_counter()
        checkpoint()
        new,coarse,new_inputs=prepare(context,args,work)
        report['new_inputs_sha256']=new_inputs;report['new_frontend_sha256']=digest(work/'new.frontend.il')
        report['new_coarse_sha256']=digest(work/'new.coarse.json')
        frozen_inputs={**new_inputs,str(work/'new.frontend.il'):report['new_frontend_sha256'],
                       str(work/'new.coarse.json'):report['new_coarse_sha256']}
        report['timings']['new_frontend_and_scope_check_seconds']=time.perf_counter()-step
        stage='difference';step=time.perf_counter()
        checkpoint()
        difference,oc,nc=rtlil.compare(old,new,top);write_json(out/'difference.json',difference)
        report['changes']=difference['changes'];report['timings']['IR_difference_seconds']=time.perf_counter()-step
        stage='equivalence_precheck'
        checkpoint()
        report['equivalence_precheck']=equivalence.precheck(old,new,difference,oc,nc,work,args,coarse)
        report['timings']['equivalence_precheck_seconds']=report['equivalence_precheck']['elapsed_seconds']
        scopes=sorted(report['equivalence_precheck']['remaining_scopes'])
        report['remaining_changes']=[r for r in difference['changes'] if r['instance'] in scopes]
        if not scopes:
            stage='reuse_verification';step=time.perf_counter()
            reuse_archived(context,args,out,report,frozen_inputs,bool(difference['changes']))
            report['timings']['reuse_verification_seconds']=time.perf_counter()-step
            report['timings']['incremental_candidate_ready_seconds']=time.perf_counter()-started
        else:
            stage='region_and_binding';step=time.perf_counter()
            checkpoint()
            from . import statements
            report['statement_plan']={}
            if selection_mode=='fine':
                planned=statements.plan(context,old,new,oc,nc,coarse,scopes,report['statement_plan'],work,args.yosys)
            else:
                # P-module is an ablation of source selection only. Retain
                # provenance, contract proofs, boundary expansion and every
                # replacement check used by the default fine-grained path.
                planned=None
                report['statement_plan']={'status':'disabled','reason':'module_selection_ablation'}
            if planned:
                contract,patch,bindings,spec=planned
                report['selection_strategy']='statement_dependency_slice'
            else:
                report['selection_strategy']='module_fallback' if selection_mode=='fine' else 'module_scope_ablation'
                checkpoint()
                for attempt in range(65):
                    row={'scopes':scopes};report['attempts'].append(row)
                    try:
                        contract,selections=contract_for(context,old,oc,scopes)
                        row['selections']=selections;row['contract_status']=contract['verification']
                        contract,patch,bindings,spec=patch_for(context,old,new,oc,nc,coarse,scopes,contract)
                        contract=context.certify_source_cut(contract)
                        row['contract_status']=contract['verification']
                        needed(contract['verification']['status']=='verified_old_region','old_region_not_proven',str(contract['verification']))
                        bindings['contract_id']=contract['contract_id']
                        context.validate(contract)
                        row['status']='ready';break
                    except PlanningBlocked as exc:
                        row.update(status='blocked',reason=exc.code,detail=exc.detail)
                        next_scopes=expanded(scopes,top)
                        if scopes==next_scopes:raise
                        scopes=next_scopes
                else:raise PlanningBlocked('expansion_budget','Region expansion limit reached')
            report['timings']['selection_contract_binding_seconds']=time.perf_counter()-step
            stage='patch_export'
            checkpoint()
            export_started=time.perf_counter()
            plan_path=out/'replacement-plan.json'
            write_json(plan_path,contract);write_json(out/'bindings.json',bindings)
            report['replacement_plan']={'path':plan_path.name,'sha256':digest(plan_path),
                'contract_id':contract['contract_id'],'schema_version':contract['schema_version'],
                'bytes':plan_path.stat().st_size}
            write_json(out/'patch-specification.json',spec);(out/'patch.il').write_text(patch)
            # Verilog is a reviewable form of the local semantics, not a text
            # slice of incomplete always blocks.
            replace.run_yosys(args.yosys,work,'patch-export',
                'read_rtlil '+token(out/'patch.il')+'\nhierarchy -check -top __auto_patch\nproc\nwrite_verilog -noattr '+token(out/'patch.v'))
            report['timings']['patch_export_seconds']=time.perf_counter()-export_started
            report['timings']['region_contract_patch_binding_seconds']=time.perf_counter()-step
            stage='replacement'
            report['timings']['automatic_preparation_seconds']=time.perf_counter()-started
            checkpoint()
            result=replace._run(SimpleNamespace(base_run=args.base_run,contract=str(plan_path),
                bindings=str(out/'bindings.json'),patch_rtl=str(out/'patch.il'),patch_top='__auto_patch',
                patch_is_rtlil=True,new_frontend=str(work/'new.frontend.il'),baseline_from_archive=True,
                new_source=args.new_source,out=str(out/'replacement'),yosys=args.yosys,
                whole_equivalence_timeout=getattr(args,'whole_equivalence_timeout',1200.0),
                expected_plan_sha256=report['replacement_plan']['sha256'],
                additional_input_hashes=frozen_inputs),validated_context=context)
            report.update(status='passed',selected_scopes=scopes,checks=result['checks'],splice=result['splice'])
            report.update(new_full_synthesis_executed=True,local_synthesis_executed=True)
            report['timings']['replacement']=result['timings']
            report['timings']['netlist_generation_seconds']=report['timings']['automatic_preparation_seconds']+result['timings']['netlist_generation_seconds']
            report['timings']['post_generation_validation_seconds']=result['timings']['post_generation_validation_seconds']
            report['timings']['incremental_candidate_ready_seconds']=report['timings']['automatic_preparation_seconds']+result['timings']['replacement_ready_seconds']
            for suffix in ('json','il','v'):shutil.copyfile(out/'replacement'/('incremental.'+suffix),out/('incremental.'+suffix))
        report['artifacts']={str(p.relative_to(out)):digest(p) for p in sorted(out.rglob('*')) if p.is_file() and p.name!='report.json'}
    except EvidenceBlocked as exc:
        report.update(status='blocked',failure={'stage':stage,'code':exc.code,'detail':exc.detail},published_incremental_netlist=False)
    except PlanningBlocked as exc:
        report.update(status='blocked',failure={'stage':stage,'code':exc.code,'detail':exc.detail},published_incremental_netlist=False)
    except Exception as exc:
        report.update(status='failed',failure=classify(stage,exc),published_incremental_netlist=False)
        (out/'failure-traceback.txt').write_text(traceback.format_exc())
        report['failure']['traceback']='failure-traceback.txt'
    if context is not None:
        report['dependency_preparation']=getattr(context,'dependency_metrics',{})
        if hasattr(context,'evidence_budget'):
            report['old_region_budget']={'used_seconds':context.evidence_budget.used,
                'stages':context.evidence_budget.stages,'limit_seconds':context.evidence_budget.seconds,
                'node_limit':context.evidence_budget.node_limit}
        proof_timings=dict(context.proof_timings)
        store=getattr(context,'proof_evidence',None)
        if store:
            report['proof_evidence']={'directory':str(store.directory), 'metrics':dict(store.metrics),
                'preparation_scope':store.document['preparation_scope'],
                'library_sha256':store.document['sha256'], 'complete_causal_history':False}
            report['proof_evidence']['timing_scope']={
                'phase_seconds':'disjoint phases inside region_preparation_seconds; includes required proof and certificate publication',
                'source_representation':'authenticated offline lowering; cells/drivers/aliases read on demand, not a proof verdict'}
            proof_timings['boundary_function_proof_seconds']=store.metrics['boundary_function_proof_seconds']
        report['proof_timings']=proof_timings
        required=sum(proof_timings.get(k,0.0) for k in ('old_source_cut_proof_seconds','boundary_function_proof_seconds','conditional_input_preservation_seconds'))
        report['timings']['required_old_region_proof_seconds']=required
        report['timing_scope']['required_old_region_proof_seconds']=(
            'subset of online selection/generation, not an additional stage; includes old source cut preparation and solving; '
            'includes edit-specific conditional input preservation; never subtract it from reported online time')
        report['timing_scope']['proof_timings']=(
            'old source certificate lookup is authenticated reuse; boundary/source proofs are required region evidence; '
            'old_source_representation_seconds, old_source_cut_assembly_seconds and old_source_miter_and_sat_seconds '
            'are contained in old_source_cut_proof_seconds, not additional costs; '
            'post_generation_validation_seconds remains the separate correctness audit; equivalence precheck is separately reported')
    report['timings']['total_seconds']=time.perf_counter()-started
    write_json(out/'report.json',report)
    if context is not None and getattr(context,'proof_evidence',None): context.proof_evidence.close()
    if context is not None and getattr(context,'_old_dependency_reader',None):context._old_dependency_reader.close()
    return report
