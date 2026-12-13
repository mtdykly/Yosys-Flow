"""Version-bound region contracts derived from one validated provenance run.

Contracts expose recorded evidence; they do not promote functional witnesses to
complete causal history. Union changes the boundary and rechecks every output.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

from .common import digest, require, unescape
from .diagnostics import endpoints, group_closure, audit_cut
from .extract import slice_module, extend_inputs
from .native import resolve_bit
from .region_functions import verify_outputs
from .runner import load_run, query_loaded
from .graph_index import walk, incoming, has_path, has_paths, supporting_nodes
from .origin_sets import OriginSets, pack_plan_sources, cell_origins
from .sqlite_index import selected as indexed_rows

SELECTOR_KEYS = ('source','line','end_line','column','end_column','object','instance')
EXACT_PRECISIONS = {'cell','bit_range','process_action','abc_internal_cut','abc_internal_joint_cut'}
RULE = 'recorded_region_contract_v1'
PLAN_RULE = 'recorded_replacement_plan_v2'


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def seal(document):
    body = {k:v for k,v in document.items() if k!='contract_id'}
    return {**body, 'contract_id':'sha256:'+fingerprint(body)}


def connection_identity(row):
    if row.get('reason') == 'selected_source_connection':
        return ('connection',row['connection_ref'],row['connection_offset'])
    return ('bit',row['original_bit'])


def boundary_identities(row):
    identities = {connection_identity(row)}
    identities.update(('connection',s['ref'],s['offset']) for s in row.get('source_connections',[]))
    return identities


def output_associations(edges, associations, seeds):
    """Run the ordered reverse evidence scan for all outputs simultaneously.

    Each bit is one output's reachability set. The edge order and duplicate
    association order match the former independent per-output scans exactly;
    this is not unrestricted graph reachability or a new provenance rule.
    """
    masks = {}
    for i, refs in enumerate(seeds):
        for ref in refs:
            masks[ref] = masks.get(ref, 0) | (1 << i)
    for edge in reversed(edges):
        mask = masks.get(edge['to'], 0)
        if mask:
            parent = edge['from']
            masks[parent] = masks.get(parent, 0) | mask
    result = [[] for _ in seeds]
    for association in associations:
        ref = association['ref']
        mask = masks.get(ref, 0)
        while mask:
            bit = mask & -mask
            result[bit.bit_length()-1].append(ref)
            mask ^= bit
    return result


def outside_paths(module, names, boundary):
    """Expose paths leaving and returning to a non-convex region."""
    _,users = endpoints(module)
    selected = set(names)
    inputs = {b['original_bit']:b['port'] for b in boundary if b['direction']=='input'}
    paths = []
    for out in (b for b in boundary if b['direction']=='output' and isinstance(b['original_bit'],int)):
        queue,seen = [(out['original_bit'],[])],set()
        while queue:
            bit,path = queue.pop()
            if bit in seen: continue
            seen.add(bit)
            if bit in inputs and path:
                paths.append({'output_port':out['port'],'returning_input_port':inputs[bit],'outside_cells':path})
            for user in users[bit]:
                if user['kind']!='cell' or user['name'] in selected: continue
                cell = module['cells'][user['name']]
                for port,direction in cell['port_directions'].items():
                    if direction=='output':
                        queue.extend((b,[*path,user['name']]) for b in cell['connections'][port] if isinstance(b,int))
    return sorted(paths,key=lambda r:(r['output_port'],r['returning_input_port']))


class ContractContext:
    def __init__(self, directory, *, compact=False, proof_evidence=None):
        self.compact = compact
        self.directory = Path(directory).resolve()
        manifest_hash = digest(self.directory/'manifest.json')
        self.load_timings = {}
        self.manifest,self.trace,_ = load_run(self.directory,timings=self.load_timings)
        require(self.manifest['flow']=='synth', 'region contracts require the default synth endpoint')
        netlist = (self.directory/'after.json').read_bytes()
        require(hashlib.sha256(netlist).hexdigest()==self.manifest['artifacts']['after.json']['sha256'],
                'after.json changed during contract creation')
        require(manifest_hash==digest(self.directory/'manifest.json'), 'manifest changed during contract creation')
        self._initialize(manifest_hash, proof_evidence)

    @classmethod
    def from_validated(cls, directory, manifest, trace):
        """Internal handoff after run_native has verified and published this run."""
        context=cls.__new__(cls)
        context.compact=True;context.directory=Path(directory).resolve()
        data=(context.directory/'manifest.json').read_bytes()
        require(json.loads(data)==manifest and manifest['status']=='complete',
                'validated archive changed before evidence handoff')
        context.manifest,context.trace=manifest,trace
        context.load_timings={'validated_context_reused':True}
        context._initialize(hashlib.sha256(data).hexdigest(), False)
        return context

    def _initialize(self, manifest_hash, proof_evidence):
        self.module = self.trace.design
        self.baseline = {'run_id':self.manifest['run_id'], 'endpoint':self.manifest['endpoint'],
                         'module':self.manifest['configuration']['top'],
                         'manifest_sha256':manifest_hash,
                         'artifacts':self.manifest['artifacts'], 'inputs':self.manifest['inputs']}
        self.validated, self.queries = {}, {}
        # Encoded copies keep callers from mutating a cached, trusted recipe.
        # Only compact plans are cached: legacy expanded evidence can be huge.
        self.plans = {}
        self._users = None
        self._share_plan_sources = True
        self._source_encoding = 'shared_source_sets_v2'
        self._origin_pool = OriginSets()
        self.progress = None
        self._operation_descendants = {}
        self.proof_timings = {}
        from .proof_regions import attach
        attach(self, proof_evidence)

    def notify(self, step, **details):
        callback = getattr(self, 'progress', None)
        if callback: callback(step, **details)

    def final_names(self):
        """One name/ref projection per immutable baseline context."""
        if not hasattr(self, '_final_names'):
            objects = self.trace.objects
            project = getattr(objects, 'project', None)
            self._final_names = {unescape(project(r, 'state', 'name') if project else
                                          objects[r]['state']['name']):r for r in self.trace.final}
            require(len(self._final_names)==len(self.trace.final), 'duplicate final object name')
        return self._final_names

    def final_drivers(self):
        if not hasattr(self, '_final_drivers'):
            rows = {}
            for name, cell in self.module['cells'].items():
                for port, direction in cell['port_directions'].items():
                    if direction != 'output':continue
                    for bit in cell['connections'][port]:
                        if isinstance(bit,int):
                            require(bit not in rows, 'multiple final drivers')
                            rows[bit] = (name,cell)
            self._final_drivers = rows
        return self._final_drivers

    def input_changes(self):
        return [r['path'] for r in self.manifest['inputs'] if not Path(r['path']).is_file() or digest(r['path'])!=r['sha256']]

    def query(self, selector):
        require(set(selector)==set(SELECTOR_KEYS), 'invalid contract selector fields')
        key = (self.compact,fingerprint(selector))
        if key not in self.queries:
            self.notify('source_query')
            args = SimpleNamespace(directory=str(self.directory),**selector)
            self.queries[key] = query_loaded(args,self.manifest,self.trace,compact=self.compact)
            self.notify('source_query_complete', cells=len(self.queries[key]['final_cells']))
        return self.queries[key]

    def operation_roots(self, selector, cell_name):
        """Bind a changed frontend operator to its captured creation objects.

        Containing AST sources remain intact. Only this edit-impact recipe
        starts at the operator rather than at all objects in its source scope.
        Hierarchical projections keep the conservative existing path until
        their definition/instance creation bindings are supported explicitly.
        """
        from .partition_store import operation_roots
        certified=operation_roots(self,selector,cell_name)
        if certified:return certified
        if len(self.trace.instance_catalog)!=1: return []
        if selector.get('instance') not in (None,self.manifest['configuration']['top']): return []
        # A creation lookup does not need to materialize every final candidate
        # sharing the enclosing AST source. Walk the indexed source edges only.
        from .partition_store import source_seeds
        seeds=source_seeds(self,selector)
        from .graph_index import EdgeList
        edges=self.trace.edges
        if not hasattr(edges,'adjacent'): edges=EdgeList(edges)
        roots=set()
        for sid in seeds:
            for _,edge in edges.adjacent(sid):
                if edge.get('capture')!='ast_generation_scope': continue
                row=self.trace.objects.get(edge['to'],{})
                state=row.get('state') or {}
                if row.get('record_type')=='cell_create' and \
                   unescape(row.get('name',state.get('name','')))==unescape(cell_name) and \
                   unescape(row.get('module',state.get('module','')))==self.manifest['configuration']['top']:
                    roots.add(edge['to'])
        roots=sorted(roots)
        from .proof_regions import derive
        derive(self, roots)
        return roots

    def operation_cells(self, roots):
        key=tuple(sorted(roots))
        if key not in self._operation_descendants:
            from .partition_store import operation_certificate
            certificate=operation_certificate(self,roots)
            if certificate:
                self._operation_descendants[key]=set(certificate['final_cell_refs'])
            else:
                policy=getattr(self,'evidence_budget',None)
                if policy:
                    from .online_evidence import bounded_walk
                    reached=bounded_walk(self,roots)
                else:reached,_=walk(self.trace.edges,roots)
                self._operation_descendants[key]=reached & set(self.trace.final)
        return set(self._operation_descendants[key])

    def cell(self, ref):
        require(ref in self.trace.final, 'contract cell is not live in this baseline')
        row = self.trace.objects[ref]
        state = row['state']
        # Closure may add cells not present in the initial query. Validate their
        # continuous path, but do not build and discard a whole reverse-query
        # report (events, proofs and retired objects) for each final cell.
        require(has_path(self.trace.edges,row['origins'],ref), 'selected object has no continuous source evidence path')
        return self._cell(ref, row)

    def cells(self, refs):
        """Check every cell, sharing work only for equal source sets."""
        pool, groups, rows = OriginSets(), {}, []
        for ref in sorted(refs):
            require(ref in self.trace.final, 'contract cell is not live in this baseline')
            row = self.trace.objects[ref]
            rows.append((ref,row))
            groups.setdefault(pool.group(row['origins']), []).append(ref)
        self.notify('cell_source_paths', cells=len(rows), origin_groups=len(groups))
        for group, targets in groups.items():
            require(has_paths(self.trace.edges,pool.groups[group],targets),
                    'selected object has no continuous source evidence path')
        return [self._cell(ref,row) for ref,row in rows]

    def _cell(self, ref, row):
        from .optimization import coverage_fields
        state = row['state']
        result = {k:state[k] for k in ('module','name','type')}
        result.update(ref=ref, precision=row['precision'], origin_ids=row['origins'])
        result.update(coverage_fields(row))
        result.update({k:row[k] for k in ('definition_ref','definition_module','definition_name',
                                         'instance','instance_aliases') if k in row})
        cell = self.module['cells'][unescape(state['name'])]
        bits = {b for p,bs in cell['connections'].items() if cell['port_directions'][p]=='output'
                for b in bs if isinstance(b,int)}
        if self.compact:
            if self._users is None: _,self._users = endpoints(self.module)
            result['consumers'] = [u for b in sorted(bits) for u in self._users[b]]
            return result
        result['all_origins'] = [self.trace.sources[s] for s in row['origins']]
        lookup = self.trace.lookup_index
        result['consumers'] = [lookup['consumer_rows'][i] for i in sorted({i for bit in bits
                              for i in lookup['consumers'].get(bit,[])})]
        return result

    def connection(self, ref):
        from .optimization import coverage_fields
        require(ref in self.trace.assignments and self.trace.assignments[ref]['lhs'], 'contract connection is not live')
        row = self.trace.assignments[ref]
        return {**row,**coverage_fields(row),'lhs_bits':[resolve_bit(b,self.module) for b in row['lhs']],
                'rhs_bits':[resolve_bit(b,self.module) for b in row['rhs']]}

    def validate(self, document, depth=0):
        require(depth<=16, 'contract parent nesting limit exceeded')
        schema = document.get('schema_version')
        require((schema,document.get('proof_rule')) in {(1,RULE),(2,PLAN_RULE)},
                'unsupported region contract schema or proof rule')
        require(document.get('contract_id')==seal(document)['contract_id'], 'contract content hash mismatch')
        require(document.get('baseline')==self.baseline, 'contract baseline differs from this run')
        key = document['contract_id']
        if key not in self.validated:
            expected = self._build_mode(document['derivation'],depth,compact=schema==2,
                                        shared_origins='source_sets' in document,
                                        source_encoding=document.get('source_set_encoding','shared_source_sets_v1'))
            require(document==expected, 'contract differs from replayed region, outputs, evidence or obligations')
            self.validated[key] = True
        return document

    def build(self, derivation, depth=0):
        return self._build_mode(derivation,depth,compact=self.compact)

    def certify_source_cut(self, document):
        if 'candidate_source_associations' not in document['verification']['blockers']:
            return document
        return self.build({'kind':'source_cut','parent':document})

    def _build_mode(self, derivation, depth, *, compact, shared_origins=None, source_encoding=None):
        original = self.compact
        original_sharing = self._share_plan_sources
        original_encoding = self._source_encoding
        if source_encoding is not None:self._source_encoding = source_encoding
        self.compact = compact
        if shared_origins is not None: self._share_plan_sources = shared_origins
        try:
            document = self._build(derivation,depth)
            if compact:
                self.validated[document['contract_id']] = True
                self.plans[document['contract_id']] = json.dumps(document,separators=(',',':'),ensure_ascii=False)
            return document
        finally:
            self.compact = original
            self._share_plan_sources = original_sharing
            self._source_encoding = original_encoding

    def _parent(self, item, depth):
        if not self.compact or 'schema_version' in item:
            document = self.validate(item,depth)
            # An explicit old contract may participate in a compact union, but
            # the recipe must replay to the new representation deterministically.
            if self.compact and document['schema_version']==1:
                return self.build(document['derivation'],depth)
            return document
        require(set(item)=={'contract_id','derivation'}, 'invalid replacement plan parent recipe')
        if item['contract_id'] in self.plans:
            document = json.loads(self.plans[item['contract_id']])
            require(document['derivation']==item['derivation'], 'replacement plan parent recipe mismatch')
        else:
            document = self.build(item['derivation'],depth)
        require(document['contract_id']==item['contract_id'], 'replacement plan parent identity mismatch')
        return document

    @staticmethod
    def _recipe(document):
        return {'contract_id':document['contract_id'],'derivation':document['derivation']}

    def _build(self, derivation, depth=0):
        require(depth<=16, 'contract parent nesting limit exceeded')
        parents = []
        additional_inputs = []
        kind = derivation.get('kind')
        if kind=='source_cut':
            from .proof_regions import prove_source
            require(set(derivation)=={'kind','parent'}, 'invalid source cut derivation')
            parent=self._parent(derivation['parent'],depth+1)
            result=deepcopy(parent)
            result['derivation']={'kind':'source_cut','parent':self._recipe(parent) if self.compact else parent}
            blockers=result['verification']['blockers']
            if blockers==['candidate_source_associations']:
                proof=prove_source(self,parent)
                result['verification']['source_region_function_proof']=proof
                if proof['status']=='verified':
                    blockers.remove('candidate_source_associations')
                    result['verification']['status']='verified_old_region'
                    for output in result['outputs']:
                        output['rtl_function_of_this_output_proven']=True
                        if proof.get('requires_edit_input_preservation'):
                            output['functional_correspondence']='archived_source_original_input_functions'
                        else:
                            output['functional_correspondence']=proof['rule'].removesuffix('_v1')
                    if proof.get('requires_edit_input_preservation'):
                        result['conditions']['inputs_are_independent_in_function_proof']=False
                        result['conditions']['requires_edit_input_preservation']=True
                        result['conditions']['input_relation_domain']='original_primary_inputs'
                        result['conditions']['functional_edit_requirements'].extend([
                            'rederive_patch_from_complete_new_source_cones',
                            'prove_all_reused_input_source_definitions_unchanged',
                            'retain_entire_actual_input_driver_cones'])
            # Keep all candidate refs, original precision and causal-history
            # flags. This is a separate region-level functional certificate.
            return seal(result)
        if kind in {'selection','source_cells','source_operation'}:
            fields={'kind','selector'} | ({'cell_name'} if kind=='source_operation' else set())
            require(set(derivation)==fields, 'invalid selection derivation')
            from .partition_store import operation_certificate, source_seeds
            roots=(self.operation_roots(derivation['selector'],derivation['cell_name'])
                   if kind=='source_operation' else [])
            certificate=operation_certificate(self,roots) if roots else None
            selection = ({'seeds':source_seeds(self,derivation['selector']),
                          'final_cells':[],'final_connections':[]} if certificate else self.query(derivation['selector']))
            requested = {c['ref'] for c in selection['final_cells']}
            if kind=='source_operation':
                roots=self.operation_roots(derivation['selector'],derivation['cell_name'])
                require(len(roots)==1, 'changed operation has no unique captured creation binding')
                requested=self.operation_cells(roots)
            # An automatic gate replacement asks for source-associated gates.
            # Source-only observations (e.g. unused constant padding bits) are
            # not electrical outputs of that gate cut. True gate outputs and
            # every external consumer still come from slice_module/audit_cut.
            # Connection-only edits require the separate rebinding fallback.
            connections = {c['ref'] for c in selection['final_connections']} if kind=='selection' else set()
            source_ids = set(selection['seeds'])
            starting = requested
        elif kind=='union':
            require(set(derivation)=={'kind','parents'} and 2<=len(derivation['parents'])<=32,
                    'contract union requires 2 to 32 distinct parents')
            parents = [self._parent(p,depth+1) for p in derivation['parents']]
            require(len({p['contract_id'] for p in parents})==len(parents), 'duplicate parent contract')
            parents.sort(key=lambda p:p['contract_id'])
            derivation = {'kind':'union','parents':[self._recipe(p) for p in parents] if self.compact else parents}
            requested = {r for p in parents for r in p['request']['cell_refs']}
            connections = {c['ref'] for p in parents for c in p['region']['connections']}
            source_ids = {r for p in parents for r in p['request']['source_ids']}
            starting = {c['ref'] for p in parents for c in p['region']['cells']}
            additional_inputs = [b['original_bit'] for p in parents for b in p['boundary'] if b['reason']=='new_edit_dependency']
        elif kind=='extend_inputs':
            require(set(derivation)=={'kind','parent','input_bits'} and isinstance(derivation['input_bits'],list)
                    and all(type(b) is int for b in derivation['input_bits']), 'invalid edit input extension')
            require(derivation['input_bits']==sorted(set(derivation['input_bits'])), 'edit input extension must be sorted and unique')
            parent=self._parent(derivation['parent'],depth+1);parents=[parent]
            if self.compact:
                derivation = {**derivation,'parent':self._recipe(parent)}
            requested=set(parent['request']['cell_refs']);connections={c['ref'] for c in parent['region']['connections']}
            source_ids=set(parent['request']['source_ids']);starting={c['ref'] for c in parent['region']['cells']}
            additional_inputs=derivation['input_bits']+[b['original_bit'] for b in parent['boundary'] if b['reason']=='new_edit_dependency']
        else:
            require(False, 'unknown contract derivation')
        require(starting or connections, 'no mapped final objects for a region contract; this does not prove no RTL effect')
        closure = group_closure(self.trace,starting)
        refs = set(closure['required_final_cell_refs'])
        policy=getattr(self,'evidence_budget',None)
        if policy:policy.check_nodes(len(refs),'closed_final_region_cells')
        closed = group_closure(self.trace,refs)
        from .partition_store import region_certificate
        partition=region_certificate(self,refs)
        cells = ([self._cell(ref,self.trace.objects[ref]) for ref in sorted(refs)] if partition else self.cells(refs))
        connection_rows = [self.connection(ref) for ref in sorted(connections)]
        names = [unescape(c['name']) for c in cells]
        sliced,boundary = slice_module(self.module,names,'region',connection_rows)
        if kind=='union':
            # An extra input inherited from a parent ceases to be external
            # when its driver is included by another parent.
            driven={b for name in names for port,bits in self.module['cells'][name]['connections'].items()
                    if self.module['cells'][name]['port_directions'][port]=='output' for b in bits}
            additional_inputs=[b for b in additional_inputs if b not in driven]
        extend_inputs(self.module,names,sliced,boundary,additional_inputs)
        # Constants are VALUES, not identities. Only the captured LHS can bind
        # a constant connection to a top port; never collect all equal literals.
        unresolved_connections = []
        for row in boundary:
            if 'external_users' in row: continue
            bit = row['original_bit']
            if isinstance(bit,int):
                row['external_users'] = [u for u in row['users'] if u['kind']=='module_port' or u['name'] not in names]
            else:
                lhs = row['original_lhs']; name = unescape(lhs['wire'])
                port = self.module['ports'].get(name)
                if port and port['direction']=='output' and port['bits'][lhs['offset']]==bit:
                    row['external_users'] = [{'kind':'module_port','name':name,'offset':lhs['offset']}]
                else:
                    row['external_users'] = []
                    unresolved_connections.append({'connection_ref':row['connection_ref'],
                                                   'reason':'constant_lhs_has_no_observable_endpoint_binding'})
        cut = audit_cut(self.module,names,boundary)
        require(cut['selected_cell_cut_complete'], 'contract electrical boundary is incomplete')
        recorded = {}
        for cell in cells:
            state = self.trace.objects[cell['ref']]['state']
            recorded[unescape(state['name'])] = {'type':unescape(state['type']),
                'parameters':{unescape(k):v for k,v in state['parameters'].items()},
                'port_directions':{unescape(k):v for k,v in state['port_directions'].items()},
                'connections':{unescape(k):[resolve_bit(b,self.module) for b in bs] for k,bs in state['connections'].items()}}
        self.notify('region_output_functions', cells=len(cells), boundary_ports=len(boundary))
        functions = verify_outputs(recorded,sliced['modules']['region']['cells'],boundary)
        self.notify('region_supporting_evidence')
        # The supplementary proof binds these exact final objects to captured
        # input objects and covers every outside use. Retaining the original
        # broad candidates does not require re-expanding them into a false
        # causal explanation for this independently proved impact region.
        supporting = set() if partition else supporting_nodes(self.trace.edges,refs|connections)
        indexed_edges = [] if partition else incoming(self.trace.edges,supporting)
        edges = [e for _,e in indexed_edges]
        indexed_associations = indexed_rows(self.trace,'abc_associations','ref',supporting)
        associations = [r for _,r in indexed_associations]
        origin_sets = self._origin_pool
        origin_ids = origin_sets.union([c['origin_ids'] for c in cells]+[c['origins'] for c in connection_rows])
        invocation_ids = {a['invocation_id'] for a in associations}
        provenance = {'record_event_ids':sorted({e['event_id'] for e in edges}),
            'coverage':self.manifest['coverage'], 'coverage_gaps':self.manifest['coverage_gaps'],
            'source_completeness_proven':False, 'complete_causal_history':False}
        if partition:
            stored_library=getattr(self,'proof_evidence',None)
            library_partition=partition['id'] in getattr(self,'_proof_library_certificate_ids',set())
            provenance['functional_partition']={'id':partition['id'],
                'artifact':('proof-evidence:regions.sqlite3' if library_partition else
                            self.manifest['functional_partitions']['artifact']),
                'rule':partition['proof']['rule'], 'all_external_outputs':True,
                'original_candidate_associations_retained_in_baseline':True}
            if stored_library and library_partition:
                provenance['functional_partition']['proof_library_sha256']=stored_library.document['sha256']
            if partition.get('source_proof'):
                # Original-input certificates identify the proof by method.
                proof = partition['source_proof']
                provenance['functional_partition']['source_proof_rule'] = proof.get('rule') or proof['method']
        if self.compact:
            # Indices name the deterministic, manifest-bound replay view, not
            # arbitrary caller files. validate() reconstructs each reference.
            # Keep identities beside indices for readable diagnostics; no ABC
            # joint-group history or raw edge is copied into an online plan.
            provenance.update(evidence_encoding='baseline_replay_references_v1',
                source_ids=sorted(origin_ids),
                supporting_edge_indices=[i for i,e in indexed_edges],
                abc_associations=[{'ref':a['ref'],'invocation_id':a['invocation_id'],'evidence_index':i}
                                  for i,a in indexed_associations],
                abc_internal=[{'invocation_id':r['invocation_id'],'evidence_index':i}
                              for i,r in indexed_rows(self.trace,'abc_internal','invocation_id',invocation_ids)])
        else:
            provenance.update(sources=[self.trace.sources[s] for s in sorted(origin_ids)],
                supporting_edges=edges, abc_associations=associations,
                abc_internal=[r for _,r in indexed_rows(self.trace,'abc_internal','invocation_id',invocation_ids)])
        by_name = {unescape(c['name']):c for c in cells}
        outputs = []
        output_seeds = []
        for proof in functions['outputs']:
            boundary_row = next(b for b in boundary if b['port']==proof['port'])
            contributing = [by_name[n] for n in proof['cone_cells']]
            connection_refs = {s['ref'] for s in boundary_row.get('source_connections',[])}
            if 'connection_ref' in boundary_row: connection_refs.add(boundary_row['connection_ref'])
            contributing_connections = [c for c in connection_rows if c['ref'] in connection_refs]
            sources = origin_sets.ordered_union([c['origin_ids'] for c in contributing]+
                                                 [c['origins'] for c in contributing_connections])
            candidates = [c['ref'] for c in contributing+contributing_connections if c['precision'] not in EXACT_PRECISIONS]
            output_seeds.append({c['ref'] for c in contributing} | connection_refs)
            outputs.append({**proof, 'external_users':boundary_row['external_users'],
                'connection_refs':sorted(connection_refs), 'contributing_cell_refs':[c['ref'] for c in contributing],
                'recorded_source_ids':sources, 'candidate_refs':candidates,
                'association_evidence_refs':[],
                'source_correspondence':'candidate' if candidates else 'recorded_relations_and_declared_local_proofs',
                'source_completeness_proven':False, 'rtl_function_of_this_output_proven':False,
                'obligation':'preserve_for_every_external_consumer_unless_explicitly_reassigned_by_a_validated_edit'})
        for output, evidence in zip(outputs, output_associations(edges, associations, output_seeds)):
            output['association_evidence_refs'] = evidence
        candidates = sorted(c['ref'] for c in cells+connection_rows if c['precision'] not in EXACT_PRECISIONS)
        conditions = {'baseline_must_match':True, 'input_binding':'actual_one_bit_net_signals_with_recorded_polarity',
            'inputs_are_independent_in_function_proof':True,
            'equivalent_implementation_requirements':['implement_every_certified_output_function',
                'preserve_all_external_consumer_bindings','preserve_input_bits_and_polarities',
                'check_single_drivers_and_no_combinational_cycles'],
            'functional_edit_requirements':['provide_new_function_specification','account_for_all_shared_source_obligations',
                'check_new_dependencies_fit_boundary','validate_any_changed_consumer_binding'],
            'functional_edit_assessed':False,
            'outside_return_paths':outside_paths(self.module,names,boundary)}
        blockers = []
        if not functions['all_outputs_verified']: blockers.append('output_functions_not_fully_proven')
        if not closed['complete_for_recorded_groups']: blockers.append('recorded_group_not_closed')
        conditional=bool(partition and partition['proof'].get('requires_edit_input_preservation'))
        if conditional:
            conditions['inputs_are_independent_in_function_proof']=False
            conditions['requires_edit_input_preservation']=True
            conditions['input_relation_domain']='original_primary_inputs'
        if candidates or conditional: blockers.append('candidate_source_associations')
        if unresolved_connections: blockers.append('connection_consumers_not_fully_bound')
        result = {'schema_version':2 if self.compact else 1,
            'report_type':'replacement_plan' if self.compact else 'region_contract',
            'proof_rule':PLAN_RULE if self.compact else RULE,
            'baseline':self.baseline, 'derivation':derivation,
            'request':{'cell_refs':sorted(requested), 'connection_refs':sorted(connections), 'source_ids':sorted(source_ids)},
            'region':{'cells':cells,'connections':connection_rows,'recorded_cell_functions':recorded},
            'expansion':{'added_cell_refs':sorted(refs-requested), 'reason':'recorded_joint_group_closure',
                         'upstream_cone_added':False},
            'boundary':boundary, 'outputs':outputs, 'electrical_cut':cut, 'recorded_group_closure':closed,
            **({'other_recorded_source_ids':sorted(origin_ids-source_ids)} if self.compact else
               {'other_recorded_sources':[self.trace.sources[s] for s in sorted(origin_ids-source_ids)]}),
            'provenance':provenance, 'conditions':conditions,
            'verification':{'status':'verified_old_region' if not blockers else 'partial_old_region',
                'blockers':blockers, 'all_output_functions':functions,
                'candidate_refs':candidates, 'unresolved_connection_users':unresolved_connections,
                'scope':'baseline_region_functions_and_reported_evidence_only'},
            'safe_for_incremental_reuse':False, 'end_to_end_exact':False, 'synthesis_invocations':0}
        if self.compact:
            # Output functions are retained once, in outputs. The validation
            # summary refers to those same ports rather than embedding the DAG
            # a second time (which can dominate an arithmetic region's plan).
            result['verification']['all_output_functions'] = {
                **{k:v for k,v in functions.items() if k!='outputs'},
                'output_evidence':'outputs',
                'outputs':[{k:v for k,v in r.items() if k not in {'function','cone_cells'}}
                           for r in functions['outputs']]}
        if len(self.trace.instance_catalog)>1:
            result['hierarchy'] = {'netlist_view':self.trace.view_rule,'instances':self.trace.instance_catalog,
                'recorded_flatten_events':list(self.trace.flatten_events.values()),
                'shared_definition_is_not_shared_physical_logic':True}
        if parents:
            counts = {}
            for p in parents:
                for c in p['region']['cells']: counts[c['ref']] = counts.get(c['ref'],0)+1
            mappings = []
            for p in parents:
                for old in p['boundary']:
                    new = next((b for b in boundary if b['direction']==old['direction'] and
                                connection_identity(old) in boundary_identities(b)),None)
                    mappings.append({'parent_id':p['contract_id'],'parent_port':old['port'],
                        'direction':old['direction'],'original_bit':old['original_bit'],
                        'new_port':new['port'] if new else None,
                        'disposition':'retained_boundary' if new else 'internalized'})
            result['union'] = {'parent_ids':[p['contract_id'] for p in parents],
                'overlapping_cell_refs':sorted(r for r,count in counts.items() if count>1),
                'parent_boundary_mapping':mappings, 'all_outputs_recomputed':True,
                'reused_association_refs':sorted({a['ref'] for p in parents for a in p['provenance']['abc_associations']})}
        if self.compact and self._share_plan_sources:
            pack_plan_sources(result, origin_sets, self._source_encoding)
        self.notify('region_plan_encoding', cells=len(cells))
        return seal(deepcopy(result))

    def expanded_provenance(self, document):
        """Resolve evidence only for an explicit audit/export, never for splice."""
        provenance = document['provenance']
        if document['schema_version']==1: return provenance
        self.validate(document)
        return {**{k:v for k,v in provenance.items()
                   if k not in {'source_ids','supporting_edge_indices','evidence_encoding'}},
            'sources':[self.trace.sources[s] for s in provenance['source_ids']],
            'supporting_edges':[self.trace.edges[i] for i in provenance['supporting_edge_indices']],
            'abc_associations':[self.trace.abc_associations[r['evidence_index']] for r in provenance['abc_associations']],
            'abc_internal':[self.trace.abc_internal[r['evidence_index']] for r in provenance['abc_internal']]}


def publish(path, document):
    path = Path(path).absolute()
    require(path.suffix=='.json', 'contract output must be a new .json file')
    require(not path.exists() and not path.is_symlink(), 'refusing to overwrite '+str(path))
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.region-contract-',dir=path.parent) as tmp:
        staged = Path(tmp)/'contract.json'
        staged.write_text(json.dumps(document,indent=2,ensure_ascii=False)+'\n')
        os.link(staged,path)
    return {'out':str(path), 'contract_id':document['contract_id'],
            'status':document['verification']['status'], 'validated':True,
            'selected_cell_count':len(document['region']['cells']), 'output_count':len(document['outputs']),
            'safe_for_incremental_reuse':False}


def generate(args):
    context = ContractContext(args.directory)
    selector = {key:getattr(args,key,None) for key in SELECTOR_KEYS}
    if selector['source']: selector['source'] = str(Path(selector['source']).resolve())
    document = context.build({'kind':'selection','selector':selector})
    context.validate(document)
    return {**publish(args.out,document),'changed_or_missing_base_inputs':context.input_changes()}


def export_selection(context, document):
    """Reuse the existing netlist exporter for an exact (possibly union) region."""
    require(context.validate(document)==document, 'unvalidated export contract')
    refs = {c['ref'] for c in document['region']['cells']+document['region']['connections']}
    supporting = set(refs)
    for edge in reversed(context.trace.edges):
        if edge['to'] in supporting: supporting.add(edge['from'])
    nodes = [r for ref,r in context.trace.process_nodes.items() if ref in supporting]
    actions = {r['action'] for r in nodes if 'action' in r}
    provenance = context.expanded_provenance(document)
    invocations = {r['invocation_id'] for r in provenance['abc_associations']}
    changed = context.input_changes()
    cells,connections = document['region']['cells'],document['region']['connections']
    if document['schema_version']==2:
        cells = [{**c,'origin_ids':cell_origins(document,c),
                  'all_origins':[context.trace.sources[s] for s in cell_origins(document,c)]} for c in cells]
    return {'final_cells':cells, 'final_connections':connections, 'resolution':'contract_region',
        'association_precision':sorted({r['precision'] for r in cells+connections}),
        'seeds':document['request']['source_ids'], 'sources':provenance['sources'],
        'edges':provenance['supporting_edges'],
        'events':[r for r in context.trace.events if r['seq'] in provenance['record_event_ids']],
        'process_actions':[r for ref,r in context.trace.process_actions.items() if ref in actions],
        'process_proof_nodes':nodes, 'process_discards':[],
        'techmap_bit_maps':[r for r in context.trace.techmap_bits if r['ref'] in supporting],
        'coverage':provenance['coverage'], 'coverage_gaps':provenance['coverage_gaps'],
        'abc_associations':provenance['abc_associations'], 'abc_internal':provenance['abc_internal'],
        'abc_regions':[r for r in context.trace.regions if r['invocation_id'] in invocations],
        'abc_refinement_fallbacks':context.trace.abc_fallbacks,
        'cut_proven_refs':[c['ref'] for c in cells if c['precision']=='abc_internal_cut'],
        'joint_cut_proven_refs':[c['ref'] for c in cells if c['precision']=='abc_internal_joint_cut'],
        'changed_or_missing_base_inputs':changed, 'end_to_end_exact':False}


def validate(args):
    context = ContractContext(args.directory)
    document = context.validate(json.loads(Path(args.contract).read_text()))
    changed = context.input_changes()
    return {'valid':True, 'contract_id':document['contract_id'], 'status':document['verification']['status'],
            'changed_or_missing_base_inputs':changed, 'current_input_files_match_baseline':not changed,
            'all_output_functions_verified':document['verification']['all_output_functions']['all_outputs_verified'],
            'safe_for_incremental_reuse':False, 'synthesis_invocations':0}


def merge(args):
    require(len(args.contracts)>=2, 'contract union requires at least two contracts')
    context = ContractContext(args.directory)
    parents = [context.validate(json.loads(Path(p).read_text())) for p in args.contracts]
    document = context.build({'kind':'union','parents':parents})
    context.validate(document)
    return {**publish(args.out,document),'changed_or_missing_base_inputs':context.input_changes()}
