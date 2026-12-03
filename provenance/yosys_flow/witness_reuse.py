"""Import capture facts, never old engines or edit-specific certificates."""
import hmac
import json
from pathlib import Path
import shutil
import time

from .common import digest, require
from .persistent_index import _SEMANTIC_FILES
from .proof_checkpoint import atomic_json
from .proof_store import implementation, signature

# The raw-capture verifiers must match even when the function-library consumer
# changed. All producer options and artifact hashes remain bound and checked.
CAPTURE_FILES = set(_SEMANTIC_FILES) | {
    'checkpoint_evidence.py', 'evidence_relations.py', 'fraig_evidence.py',
    'rewrite_recovery.py', 'region_functions.py',
}


def adopt(context, source, destination, store):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    require(source != destination, 'witness import must use a distinct evidence directory')
    current = implementation()
    seals = {}
    for path in sorted(source.glob('checkpoints-*/witness-auth.json')):
        document = json.loads(path.read_text())
        auth = document.pop('authentication', '')
        require(hmac.compare_digest(auth, signature(document)), 'imported witness authentication mismatch')
        binding = document['binding']
        require(binding['baseline'] == context.baseline['manifest_sha256'], 'imported witness baseline differs')
        require(all(binding['implementation'].get(n) == current[n] for n in CAPTURE_FILES),
                'imported witness capture/validation implementation differs')
        require(binding['invocation'] not in seals, 'duplicate imported witness invocation')
        for name, sha in document['files'].items():
            artifact = path.parent / name
            require(artifact.parent == path.parent and artifact.resolve().is_relative_to(path.parent.resolve())
                    and digest(artifact) == sha, 'imported witness artifact changed')
        seals[binding['invocation']] = (path.parent, document)
    started = time.perf_counter()
    copied = 0
    for ordinal, region in enumerate(context.trace.regions):
        inv = region['invocation_id']
        require(inv in seals, 'imported witness invocation missing')
        original, document = seals[inv]
        target = destination / ('checkpoints-' + str(ordinal))
        target.mkdir(exist_ok=False)
        for name in document['files']:
            shutil.copy2(original / name, target / name)
            require(digest(target / name) == document['files'][name], 'witness changed during import')
        # Checkpoints additionally checks the original producer options.
        document = {**document, 'binding': {**document['binding'], 'implementation': current}}
        atomic_json(target / 'witness-auth.json', {**document, 'authentication': signature(document)})
        store.completed['endpoint:' + inv + ':witnesses'] = target.name
        copied += 1
    store.commit()
    return dict(rule='authenticated_capture_facts_only_v1', invocations=copied,
                source=str(source), copy_seconds=time.perf_counter()-started,
                engines_reused=0, region_certificates_reused=0, edit_target_used=False)
