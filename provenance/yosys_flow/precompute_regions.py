"""Materialize region certificates before any revised RTL or edit target exists."""
import time
from pathlib import Path

from .common import require
from .contracts import ContractContext
from .online_evidence import Budget, EvidenceBlocked
from .partition_store import certificates
from .proof_checkpoint import atomic_json
from .proof_regions import cache_path, derive


def prepare(args):
    require(args.limit>0 and args.node_limit>0 and args.seconds_per_region>0,
            'region preparation limits must be positive')
    directory=Path(args.proof_evidence)
    context=ContractContext(args.directory,compact=True,proof_evidence=directory)
    store=context.proof_evidence
    started=time.perf_counter()
    try:
        require(store.source is not None,'prepare-evidence must include the old source representation')
        require(not context.manifest.get('functional_partitions') and store.document['preparation_scope']
                and all(row.get('target_independent') for row in store.document['preparation_scope']),
                'use an original baseline and target-independent function library')
        require(len(context.trace.instance_catalog)==1,'offline region enumeration requires a single module')
        report=dict(baseline=context.baseline['manifest_sha256'],library_sha256=store.document['sha256'],
                    new_rtl_used=False,edit_target_used=False,attempted=0,uncovered=[],
                    limit_reached=False,certificate_database=cache_path(store).name)
        archived=list(certificates(context))
        seen=set()
        for edge in context.trace.edges:
            if edge.get('capture')!='ast_generation_scope':continue
            root=edge['to']
            if root in seen or context.trace.objects.get(root,{}).get('record_type')!='cell_create':continue
            if report['attempted']==args.limit:
                report['limit_reached']=True
                break
            seen.add(root)
            # Use only archive anchors and the current candidate. Earlier regions
            # remain available by signed lookup, independently of enumeration order.
            context._functional_partitions=list(archived)
            context._proof_library_certificate_ids=set()
            context.__dict__.pop('_partition_endpoints',None)
            context._proof_region_attempts={}
            context.evidence_budget=Budget(args.seconds_per_region,args.node_limit)
            report['attempted']+=1
            try:
                if derive(context,[root],composition_only=True) is None:
                    report['uncovered'].append(store.metrics['misses'][-1])
            except EvidenceBlocked as exc:
                report['uncovered'].append(dict(root=root,code=exc.code,detail=exc.detail))
        report.update(written=store.metrics['derived_regions'],cache_hits=store.metrics['cache_hits'],
                      elapsed_seconds=time.perf_counter()-started)
        atomic_json(directory/'precomputed-regions.json',report)
        return report
    finally:
        store.close()
