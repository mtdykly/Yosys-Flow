import unittest
from types import SimpleNamespace

from yosys_flow.boundary_candidates import inputs, configure, unique
from yosys_flow.abc_partition import Graph, Partitioner
from yosys_flow.boundary_scan import hop_engine, sweep, install


class BoundaryCandidateTests(unittest.TestCase):
    def test_bounded_deterministic_sparse_dense_and_wide_interfaces(self):
        for count in (0, 1, 8, 128, 4097):
            names=[f'i{i}' for i in range(count)]
            samples,mask,info=inputs(names,budget=512)
            self.assertEqual((samples,mask,info),inputs(reversed(names),budget=512))
            self.assertLessEqual(info['vectors'],512)
            self.assertFalse(info['proof'])
            self.assertEqual(set(samples),set(names))
            for value in samples.values():
                self.assertEqual(value&1,0)
                self.assertEqual((value>>1)&1,1)
                self.assertLessEqual(value,mask)

    def test_rare_function_candidates_are_separated_but_never_assumed(self):
        names=[f'i{i}' for i in range(16)]
        header='.model t\n.inputs '+' '.join(names)+'\n.outputs rare zero\n'
        # A 16-input minterm is usually all-zero in 256 uniform vectors. The
        # sparse vectors distinguish it from zero without calling any solver.
        body='.names '+' '.join(names)+' rare\n1'+'0'*15+' 1\n.names zero\n.end\n'
        engine=Partitioner(Graph(header+body),Graph(header+body))
        configure(engine)
        self.assertNotEqual(engine.sa['rare'],engine.sa['zero'])
        self.assertFalse(engine.proofs)

    def test_candidate_cap_counts_functions_instead_of_aliases(self):
        classes=SimpleNamespace(find=lambda value:value)
        engine=SimpleNamespace(sa={'source':0},sb={f'n{i}':0 for i in range(40)},mask=255,
            b={f'n{i}':2 if i<39 else 4 for i in range(40)},classes=classes,
            candidates={0:[f'n{i}' for i in range(40)]})
        self.assertEqual(list(unique(engine,'source',limit=2)),[('n0',0),('n39',0)])

    def test_coverage_observations_are_not_equivalence_facts(self):
        header='.model t\n.inputs a b\n.outputs y\n'
        a=Graph(header+'.names a b y\n11 1\n.end\n')
        b=Graph(header+'.names a b y\n1- 1\n-1 1\n.end\n')
        endpoint=Partitioner(a,b);hop=hop_engine(endpoint,a,b)
        result=sweep(hop);install(endpoint,hop,{'after':{'command':'dc2'}})
        self.assertEqual(result['new_proofs'],0)
        self.assertEqual(hop.boundary_coverage[0]['status'],'no_sample_candidate')
        self.assertNotEqual(endpoint.classes.find(endpoint.a['y']),endpoint.classes.find(endpoint.b['y']))
        # A deliberately colliding proposal also cannot establish equality.
        hop=hop_engine(endpoint,a,b)
        hop.sa['y']=hop.sb['y']=0;hop.candidates={0:['y']}
        sweep(hop);install(endpoint,hop,{})
        self.assertEqual(hop.boundary_coverage[0]['status'],'candidate_unproved')
        self.assertFalse(hop.proofs)
        self.assertNotEqual(endpoint.classes.find(endpoint.a['y']),endpoint.classes.find(endpoint.b['y']))
