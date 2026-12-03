import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from yosys_flow.common import TraceError
from incremental.conditioned_edit import check_inputs, authorize, verify_handoff, bind_mapped_patch, verify_splice_authorization


class ConditionedEditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name);self.frontend=self.path/'new.il';self.frontend.write_text('new frontend')
        self.patch=self.path/'patch.il';self.patch.write_text('generated patch')
        self.module={'ports':{'a':{'direction':'input','bits':[2]},'b':{'direction':'input','bits':[3]}},
            'cells':{'up':{'type':'$_AND_','connections':{'A':[2],'B':[3],'Y':[4]},'port_directions':{'A':'input','B':'input','Y':'output'}},
                     'target':{'type':'$_OR_','connections':{'A':[2],'B':[4],'Y':[5]},'port_directions':{'A':'input','B':'input','Y':'output'}}}}
        bridge=SimpleNamespace(aliases=lambda bit:[{'instance':'top','wire':'t','offset':0,'inverted':False}])
        self.ctx=SimpleNamespace(module=self.module,baseline={'manifest_sha256':'old'},proof_evidence=SimpleNamespace(source_bridge=bridge))
        self.contract={'contract_id':'contract','baseline':self.ctx.baseline,'conditions':{'requires_edit_input_preservation':True},
             'region':{'cells':[{'name':'target'}]},'boundary':[{'port':'i','direction':'input','original_bit':4}]}
        self.aliases={4:[dict(instance='top',wire='t',offset=0,old_inverted=False,
            old_function_fingerprint='equal',new_function_fingerprint='equal',unchanged_full_definition=True)]}
        self.bindings={'i':['i']}

    def test_valid_then_patch_frontend_and_retained_driver_tampering(self):
        auth=authorize(self.ctx,self.contract,self.aliases,self.patch.read_text(),self.bindings,self.frontend)
        self.assertTrue(verify_handoff(self.ctx,self.contract,self.patch,self.bindings,self.frontend))
        mapped={'ports':{},'cells':{}}
        signed=bind_mapped_patch(auth,mapped)
        verify_splice_authorization(signed,self.module,self.contract,mapped,self.bindings)
        with self.assertRaisesRegex(TraceError,'mapped patch'):verify_splice_authorization(signed,self.module,self.contract,{},self.bindings)
        for path in (self.patch,self.frontend):
            original=path.read_text();path.write_text('tampered')
            with self.assertRaises(TraceError):verify_handoff(self.ctx,self.contract,self.patch,self.bindings,self.frontend)
            path.write_text(original)
        self.module['cells']['up']['type']='$_XOR_'
        with self.assertRaisesRegex(TraceError,'driver'):verify_handoff(self.ctx,self.contract,self.patch,self.bindings,self.frontend)

    def test_changed_upstream_definition_or_wrong_polarity_rejected(self):
        self.aliases[4][0]['new_function_fingerprint']='changed'
        with self.assertRaisesRegex(TraceError,'input changed'):check_inputs(self.ctx,self.contract,self.aliases)
        self.aliases[4][0]['new_function_fingerprint']='equal'
        self.aliases[4][0]['old_inverted']=True
        with self.assertRaises(TraceError):check_inputs(self.ctx,self.contract,self.aliases)

    def test_standalone_and_forged_evidence_rejected(self):
        with self.assertRaisesRegex(TraceError,'standalone'):verify_handoff(self.ctx,self.contract,self.patch,self.bindings,self.frontend)
        row=authorize(self.ctx,self.contract,self.aliases,self.patch.read_text(),self.bindings,self.frontend)
        row['conditions']['retained_driver_cells']=[]
        with self.assertRaisesRegex(TraceError,'authentication'):verify_handoff(self.ctx,self.contract,self.patch,self.bindings,self.frontend)


from unittest.mock import patch
from incremental.tests.test_replacement import NATIVE


@unittest.skipUnless(NATIVE.is_file(),'native Yosys not built')
class ConditionalIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from yosys_flow.cli import parser
        from yosys_flow.runner import run
        cls.tmp=tempfile.TemporaryDirectory();cls.root=Path(cls.tmp.name)
        cls.old=cls.root/'old.v'
        cls.old.write_text('module top(input a,b,c,d,e,f,output y,z,w);\nwire t;\nassign t=a&b;\nassign y=t^c;\nassign z=t|d;\nassign w=e&f;\nendmodule\n')
        cls.base=cls.root/'base'
        run(parser().parse_args(['run','--source',str(cls.old),'--top','top','--out',str(cls.base),
                                 '--native-yosys',str(NATIVE),'--prepare-evidence']))

    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()

    def test_source_bridge_tampering_and_wrong_generation_rejected(self):
        import json
        import shutil
        from yosys_flow.contracts import ContractContext
        from yosys_flow.proof_store import Reader, signature
        context=ContractContext(self.base,proof_evidence=False)
        source=Path(str(self.base)+'.proofs')
        for mode in ('database','generation'):
            target=self.root/('damaged-'+mode);shutil.copytree(source,target)
            path=target/'source-functions/manifest.json';doc=json.loads(path.read_text())
            if mode=='database':
                with (path.parent/doc['database']).open('ab') as stream:stream.write(b'tamper')
            else:
                doc.pop('authentication');doc['functions_sha256']='another-generation'
                doc['authentication']=signature(doc);path.write_text(json.dumps(doc))
            with self.assertRaises(TraceError):Reader(context,target)

    def test_first_edit_uses_conditional_proof_and_checks_all_shared_outputs(self):
        import json
        from incremental.automatic import run
        from incremental.__main__ import parser
        from yosys_flow.proof_store import StoredPartitioner
        from yosys_flow.boolean import ProofBudgetExceeded
        new=self.root/'new.v';new.write_text(self.old.read_text().replace('t=a&b','t=a|b'))
        out=self.root/'edit'
        with patch.object(StoredPartitioner,'region',side_effect=ProofBudgetExceeded('test_independent_cut_unavailable')):
            result=run(parser().parse_args(['auto','--base-run',str(self.base),'--new-source',str(new),
                '--native-yosys',str(NATIVE),'--no-equivalence-precheck','--out',str(out)]))
        self.assertEqual(result['status'],'passed',result.get('failure'))
        plan=json.loads((out/'replacement-plan.json').read_text())
        self.assertFalse(plan['conditions']['inputs_are_independent_in_function_proof'])
        self.assertTrue(plan['conditions']['requires_edit_input_preservation'])
        self.assertEqual(plan['verification']['source_region_function_proof']['input_domain'],'original_primary_inputs')
        spec=json.loads((out/'patch-specification.json').read_text())
        self.assertTrue(spec['conditional_input_verification']['conditions']['input_relations_preserved'])
        self.assertTrue(result['checks']['all_top_outputs_match_new_full_synthesis'])
        self.assertLess(result['splice']['removed_cells'],result['splice']['base_cells'])


    def test_equivalent_shared_expression_can_diverge_after_edit(self):
        import json
        from yosys_flow.runner import run as baseline
        from yosys_flow.cli import parser as flow_parser
        from incremental.automatic import run
        from incremental.__main__ import parser
        from yosys_flow.proof_store import StoredPartitioner
        from yosys_flow.boolean import ProofBudgetExceeded
        old=self.root/'factored.v'
        old.write_text('module top(input a,b,c,d,e,f,output y,z,w);\nwire r;\nassign y=a&(b|c);\nassign r=(a&b)|(a&c);\nassign z=r^d;\nassign w=e|f;\nendmodule\n')
        base=self.root/'factored-base'
        baseline(flow_parser().parse_args(['run','--source',str(old),'--top','top','--out',str(base),
            '--native-yosys',str(NATIVE),'--prepare-evidence']))
        new=self.root/'factored-new.v';new.write_text(old.read_text().replace('y=a&','y=a|'))
        out=self.root/'factored-edit'
        with patch.object(StoredPartitioner,'region',side_effect=ProofBudgetExceeded('test_independent_cut_unavailable')):
            result=run(parser().parse_args(['auto','--base-run',str(base),'--new-source',str(new),
                '--native-yosys',str(NATIVE),'--no-equivalence-precheck','--out',str(out)]))
        self.assertEqual(result['status'],'passed',result.get('failure'))
        self.assertEqual(result['selection_strategy'],'statement_dependency_slice')
        self.assertLess(result['splice']['removed_cells'],result['splice']['base_cells'])
        plan=json.loads((out/'replacement-plan.json').read_text())
        self.assertTrue(plan['conditions']['requires_edit_input_preservation'])
        self.assertTrue(result['checks']['all_top_outputs_match_new_full_synthesis'])

    def test_two_actual_shared_ports_cannot_be_assigned_different_functions(self):
        from incremental.statements import Slice
        from incremental.ir_graph import Unsupported
        slicer=Slice.__new__(Slice);slicer.conditional=True;slicer.context=SimpleNamespace(baseline={'module':'top'})
        slicer.output_polarities={};slicer.aliases={5:[
            dict(instance='top',wire='y',offset=0,new_bit=7,old_inverted=False,
                 new_function_fingerprint='new-y',unchanged_full_definition=False),
            dict(instance='top',wire='z',offset=0,new_bit=8,old_inverted=False,
                 new_function_fingerprint='unchanged-z',unchanged_full_definition=True)]}
        row=dict(original_bit=5,port='out',external_users=[
            dict(kind='module_port',name='y',offset=0),dict(kind='module_port',name='z',offset=0)])
        with self.assertRaises(Unsupported):slicer.output(row)

    def test_complementary_copies_do_not_hide_primary_input_cut(self):
        from yosys_flow.runner import run as baseline
        from yosys_flow.cli import parser as flow_parser
        from incremental.automatic import run
        from incremental.__main__ import parser
        from yosys_flow.proof_store import StoredPartitioner
        from yosys_flow.boolean import ProofBudgetExceeded
        old=self.root/'copies.v'
        old.write_text('module top(input a,b,c,d,output y,na,z);\nassign y=a^b;\nassign na=~a;\nassign z=c&d;\nendmodule\n')
        base=self.root/'copies-base'
        baseline(flow_parser().parse_args(['run','--source',str(old),'--top','top','--out',str(base),
            '--native-yosys',str(NATIVE),'--prepare-evidence']))
        new=self.root/'copies-new.v';new.write_text(old.read_text().replace('y=a^b','y=a|b'))
        with patch.object(StoredPartitioner,'region',side_effect=ProofBudgetExceeded('test_independent_cut_unavailable')):
            result=run(parser().parse_args(['auto','--base-run',str(base),'--new-source',str(new),
                '--native-yosys',str(NATIVE),'--no-equivalence-precheck','--out',str(self.root/'copies-edit')]))
        self.assertEqual(result['status'],'passed',result.get('failure'))
        self.assertEqual(result['selection_strategy'],'statement_dependency_slice')
        self.assertEqual(result['splice']['removed_cells'],1)

    def test_input_cut_cannot_use_a_downstream_equivalent_copy(self):
        from incremental.conditioned_edit import cut_policy,choose_cut
        def cell(a,b,y):return {'connections':{'A':[a],'B':[b],'Y':[y]},'port_directions':{'A':'input','B':'input','Y':'output'}}
        module={'ports':{'i':{'direction':'input','bits':[10,11]}},
                'cells':{'selected':cell(10,11,20),'downstream':cell(20,10,2),'retained':cell(10,11,30)}}
        policy=cut_policy(module,{'selected'})
        self.assertEqual(choose_cut({(10,False),(30,True)},policy),(10,False))
        self.assertEqual(choose_cut({(2,False),(30,True)},policy),(30,True))
        self.assertIsNone(choose_cut({(2,False),(20,True)},policy))
