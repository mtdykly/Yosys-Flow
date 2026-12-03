import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from yosys_flow.common import digest, TraceError
from yosys_flow.proof_store import implementation, signature
from yosys_flow.witness_reuse import adopt


class WitnessReuseTests(unittest.TestCase):
    def fixture(self, root, change=None):
        source=root/'old';part=source/'checkpoints-0';part.mkdir(parents=True)
        (part/'captured.json').write_text('{"actual":"capture"}')
        versions=implementation();versions['boundary_scan.py']='older consumer'
        document={'binding':dict(baseline='baseline',invocation='abc1',implementation=versions,
                                 rewrites=True,cec_timeout=60,cec_attempts=8),
                  'files':{'captured.json':digest(part/'captured.json')}}
        if change:change(document)
        (part/'witness-auth.json').write_text(json.dumps({**document,'authentication':signature(document)}))
        (source/'regions.sqlite3').write_text('must not be imported')
        (source/'functions.sqlite3').write_text('must not be imported')
        context=SimpleNamespace(baseline={'manifest_sha256':'baseline'},
                                trace=SimpleNamespace(regions=[{'invocation_id':'abc1'}]))
        destination=root/'new';destination.mkdir()
        store=SimpleNamespace(completed={},commit=lambda:None)
        return context,source,destination,store

    def test_only_verified_capture_facts_cross_consumer_version(self):
        with tempfile.TemporaryDirectory() as temporary, patch('yosys_flow.proof_store._authentication_key',return_value=b'w'*32):
            c,s,d,store=self.fixture(Path(temporary))
            before=digest(s/'checkpoints-0/witness-auth.json')
            report=adopt(c,s,d,store)
            self.assertEqual(report['invocations'],1)
            self.assertEqual(report['engines_reused'],0)
            self.assertEqual(report['region_certificates_reused'],0)
            self.assertFalse((d/'regions.sqlite3').exists())
            self.assertFalse((d/'functions.sqlite3').exists())
            self.assertEqual(before,digest(s/'checkpoints-0/witness-auth.json'))
            self.assertEqual(digest(s/'checkpoints-0/captured.json'),digest(d/'checkpoints-0/captured.json'))
            document=json.loads((d/'checkpoints-0/witness-auth.json').read_text())
            self.assertEqual(document['binding']['implementation'],implementation())
            auth=document.pop('authentication');self.assertEqual(auth,signature(document))

    def test_wrong_capture_verifier_or_baseline_rejected(self):
        changes=[lambda d:d['binding']['implementation'].update({'abc_internal.py':'changed'}),
                 lambda d:d['binding'].update(baseline='different')]
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp, \
                 patch('yosys_flow.proof_store._authentication_key',return_value=b'w'*32):
                args=self.fixture(Path(tmp),change)
                with self.assertRaisesRegex(TraceError,'differs'):adopt(*args)

    def test_tampered_artifact_and_signature_rejected(self):
        for name in ('captured.json','witness-auth.json'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp, \
                 patch('yosys_flow.proof_store._authentication_key',return_value=b'w'*32):
                c,s,d,store=self.fixture(Path(tmp))
                path=s/'checkpoints-0'/name
                if name=='captured.json':path.write_text('changed')
                else:
                    value=json.loads(path.read_text());value['authentication']='bad';path.write_text(json.dumps(value))
                with self.assertRaises(TraceError):adopt(c,s,d,store)
