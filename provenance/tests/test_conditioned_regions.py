import json
import sqlite3
import unittest
from types import SimpleNamespace
from yosys_flow.abc_partition import Graph, Partitioner
from yosys_flow.common import TraceError
from yosys_flow.conditioned_regions import region, preserved_cone
from yosys_flow.source_bridge import match_source


def gate(kind, a, b, y):
    return dict(type=kind,parameters={},connections={'A':[a],'B':[b],'Y':[y]},
                port_directions={'A':'input','B':'input','Y':'output'})


class ConditionedRegionsTests(unittest.TestCase):
    def engine(self, old, final, public):
        e=Partitioner(Graph(old),Graph(final))
        for n in e.first.pos:self.assertTrue(e.prove(n,n,0))
        inv='test'
        class Bridge:
            document={'sha256':'bridge'}
            def source_matches(_, invocation, literal):
                return [(n,'top',n,0,e.classes.find(e.a[n])) for n in sorted(public)
                        if e.classes.find(e.a[n])//2==literal//2]
        # Stored reader values are already canonical.
        e.a={n:e.classes.find(v) for n,v in e.a.items()}
        e.b={n:e.classes.find(v) for n,v in e.b.items()}
        e.inv=inv;e.store=SimpleNamespace(source_bridge=Bridge())
        return e

    def test_conditional_group_retains_domain_instead_of_claiming_independence(self):
        h='.model m\n.inputs a b c\n.outputs ys__n2\n'
        old=h+'.names a b ys__n0\n11 1\n.names a ys__n1\n1 1\n.names ys__n0 ys__n1 ys__n2\n11 1\n.end\n'
        final=h+'.names a b cut\n11 1\n.names cut ys__n2\n1 1\n.end\n'
        e=self.engine(old,final,{'a','b','ys__n0','ys__n1','ys__n2'})
        r=region(e,['ys__n2'])
        self.assertFalse(r['inputs_are_independent'])
        self.assertTrue(r['requires_edit_input_preservation'])
        self.assertEqual(r['export_nodes'],['cut','ys__n2'])
        self.assertEqual(r['input_domain'],'original_primary_inputs')

    def test_every_shared_external_output_is_included(self):
        h='.model m\n.inputs a b c d\n.outputs ys__n1 ys__n2\n'
        text=h+'.names a b ys__n0\n11 1\n.names ys__n0 c ys__n1\n11 1\n.names ys__n0 d ys__n2\n11 1\n.end\n'
        e=self.engine(text,text,{'a','b','c','d','ys__n0','ys__n1','ys__n2'})
        r=region(e,['ys__n0'])
        self.assertEqual({r['export'] for r in r['outputs']},{'ys__n1','ys__n2'})
        e.store.source_bridge.source_matches=lambda inv,lit:[]
        with self.assertRaises(TraceError):region(e,['ys__n0'])

    def test_final_sharing_closes_outputs_outside_source_tfo(self):
        h='.model m\n.inputs a b c d\n.outputs ys__n2 ys__n4\n'
        old=h+('.names b c ys__n0\n1- 1\n-1 1\n.names a ys__n0 ys__n2\n11 1\n'
               '.names a b u\n11 1\n.names a c v\n11 1\n.names u v ys__n3\n1- 1\n-1 1\n'
               '.names ys__n3 d ys__n4\n11 1\n.end\n')
        final=h+('.names b c ys__n0\n1- 1\n-1 1\n.names a ys__n0 ys__n2\n11 1\n'
                 '.names ys__n2 d ys__n4\n11 1\n.end\n')
        e=self.engine(old,final,{'a','b','c','d','ys__n0','ys__n2','ys__n3','ys__n4'})
        r=region(e,['ys__n2'])
        self.assertEqual(r['source_affected_outputs'],['ys__n2'])
        self.assertEqual(r['captured_outputs'],['ys__n2','ys__n4'])
        self.assertIn('ys__n4',r['export_nodes'])

    def test_retained_cone_rejects_return_paths_and_cycles(self):
        module={'ports':{'a':{'direction':'input','bits':[2]},'b':{'direction':'input','bits':[3]}},
                'cells':{'up':gate('$_AND_',2,3,4),'target':gate('$_OR_',4,2,5),
                         'down':gate('$_XOR_',5,3,6)}}
        self.assertEqual(preserved_cone(module,{'target'},[4]),['up'])
        with self.assertRaisesRegex(TraceError,'depends on replaced'):preserved_cone(module,{'target'},[6])
        module['cells']['up']['connections']['A']=[6]
        with self.assertRaisesRegex(TraceError,'cycle'):preserved_cone(module,set(),[4])

    def test_source_names_are_not_function_proofs(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close)
        db.execute('CREATE TABLE aliases(path,wire,offset,value)')
        db.executemany('INSERT INTO aliases VALUES(?,?,?,?)',[('top','a',0,'2'),('top','b',0,'3'),('top','y',0,'4')])
        source=SimpleNamespace(db=db,primary={2,3},cells={'and':gate('$_AND_',2,3,4)},drivers={4:'and'})
        graph=Graph('.model m\n.inputs ys__n0 ys__n1\n.outputs ys__n2\n.names ys__n0 ys__n1 ys__n2\n11 1\n.end\n')
        e=Partitioner(graph,Graph('.model m\n.inputs ys__n0 ys__n1\n.outputs ys__n2\n.names ys__n0 ys__n1 ys__n2\n11 1\n.end\n'))
        signals=[{'wire':'\\'+n,'offset':0} for n in ('a','b','y')]
        rows,entries,unknown=match_source(source,graph,e.a,signals,'top')
        self.assertEqual(len(entries),3)
        source.cells['and']['type']='$_OR_'
        rows,entries,unknown=match_source(source,graph,e.a,signals,'top')
        self.assertEqual(len(entries),2);self.assertEqual(unknown,1)
