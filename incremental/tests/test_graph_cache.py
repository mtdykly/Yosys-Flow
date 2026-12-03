from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from incremental import rtlil, ir_graph, graph_cache, statements
from yosys_flow.common import digest, TraceError


TEXT = '''module \\demo
  wire input 1 \\a
  wire input 2 \\b
  wire output 3 \\y
  wire \\t
  wire $w
  wire $p
  attribute \\src "example.v:2.1-2.20"
  cell $and $c
    connect \\A \\a
    connect \\B \\b
    connect \\Y $w
  end
  connect \\t $w
  process $proc
    assign $p \\t
    switch \\b
      case 1'1
        assign $p \\a
    end
    sync always
      update \\y $p
  end
end
'''


class GraphCacheTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);(self.root/'frontend.il').write_text(TEXT)
        (self.root/'manifest.json').write_text('{}')
        self.context=SimpleNamespace(directory=self.root,baseline={
            'manifest_sha256':digest(self.root/'manifest.json'),
            'artifacts':{'frontend.il':{'sha256':digest(self.root/'frontend.il')}}})

    def test_all_public_local_full_hashes_and_definitions_match_live_graph(self):
        modules=rtlil.parse(TEXT);live=ir_graph.Graph(modules['demo'],modules)
        report=graph_cache.prepare(self.context,self.root/'cache')
        self.assertFalse(report['new_rtl_used']);self.assertFalse(report['edit_target_used'])
        reader=graph_cache.Reader(self.context,self.root/'cache');self.addCleanup(reader.close)
        with patch.object(ir_graph.Graph,'__init__',side_effect=AssertionError('old graph rebuilt')):
            cached=reader.graph(modules['demo'])
        self.assertEqual(cached.public_bits(),live.public_bits())
        for bit in [*live.public_bits(),*live.inputs]:
            for local in (True,False):
                self.assertEqual(cached.value(bit,local=local,root=True),live.value(bit,local=local,root=True))
            a,b=live.definition(bit),cached.definition(bit)
            self.assertEqual(a[0],b[0]);self.assertEqual(a[2],b[2])
            if a[1]:
                self.assertEqual(a[1]['name'],b[1]['name'])
                self.assertEqual(ir_graph.source(a[1]),ir_graph.source(b[1]))

    def test_damaged_database_wrong_frontend_and_stale_algorithm_rejected(self):
        graph_cache.prepare(self.context,self.root/'cache')
        modified=deepcopy(self.context);modified.baseline['artifacts']['frontend.il']['sha256']='wrong'
        with self.assertRaisesRegex(TraceError,'baseline differs'):graph_cache.Reader(modified,self.root/'cache')
        with patch.object(graph_cache,'implementation',return_value={'changed':True}):
            with self.assertRaisesRegex(TraceError,'implementation changed'):graph_cache.Reader(self.context,self.root/'cache')
        doc=json.loads((self.root/'cache/manifest.json').read_text())
        with (self.root/'cache'/doc['database']).open('ab') as f:f.write(b'damage')
        with self.assertRaisesRegex(TraceError,'hash mismatch'):graph_cache.Reader(self.context,self.root/'cache')

    def test_cycles_and_undriven_roots_still_reject_after_storage(self):
        text="module \\demo\n  wire \\a\n  wire \\b\n  connect \\a \\b\n  connect \\b \\a\n  wire \\unused\nend\n"
        (self.root/'frontend.il').write_text(text)
        self.context.baseline['artifacts']['frontend.il']['sha256']=digest(self.root/'frontend.il')
        graph_cache.prepare(self.context,self.root/'cache')
        reader=graph_cache.Reader(self.context,self.root/'cache');self.addCleanup(reader.close)
        cached=reader.graph(rtlil.parse(text)['demo'])
        for name in ('\\a','\\unused'):
            with self.assertRaises(ir_graph.Unsupported):cached.value((name,0),root=True)

    def test_module_token_reuse_never_changes_canonical_rows_or_graph_hashes(self):
        modules=rtlil.parse(TEXT);module=modules['demo']
        first=module.canonical_objects(modules)
        a=ir_graph.Graph(module,modules)
        second=module.canonical_objects(modules)
        b=ir_graph.Graph(module,modules)
        self.assertEqual(first,second)
        for bit in a.public_bits():self.assertEqual(a.value(bit,root=True),b.value(bit,root=True))
        for text in ('  connect \\A \\b','attribute \\src "a b\\\" c"','  wire \\quoted"id','\tparameter \\X 32\'01'):
            self.assertEqual(rtlil.tokens(text),rtlil.TOKEN.findall(text))

    def test_conditional_anchors_are_loaded_only_on_demand(self):
        from unittest.mock import Mock
        graph=SimpleNamespace(module=SimpleNamespace(name='demo'),inputs=set(),
            wires={'\\n'+str(i):dict(public=True,width=1) for i in range(1000)},
            value=Mock(return_value='same-full-function'))
        bridge=SimpleNamespace(signals=Mock(return_value=[(42,False)]),
            aliases=Mock(return_value=[dict(instance='demo',wire='n40',offset=0)]))
        context=SimpleNamespace(proof_evidence=SimpleNamespace(source_bridge=bridge))
        coarse={'demo':{'cells':{},'netnames':{'n'+str(i):{'bits':[i+2]} for i in range(1000)}}}
        with patch('yosys_flow.partition_store.certificates',return_value=[{'proof':{'requires_edit_input_preservation':True}}]):
            slicer=statements.Slice(context,{'demo':(graph,graph)},coarse,None)
        bridge.signals.assert_not_called();graph.value.assert_not_called()
        slicer.ensure_final(42)
        self.assertEqual(graph.value.call_count,2)
        self.assertEqual(bridge.signals.call_count,1)
        slicer.ensure_final(42);slicer.ensure_new(('demo',42))
        self.assertEqual(bridge.signals.call_count,1)
        self.assertEqual(len(slicer.loaded),1)
