"""Old-only source functions at the original primary-input domain.

A structural match to an authenticated ABC entry function may reuse that
function's proved class. It is NOT an independent-cut theorem. Final electrical
bindings are checked against the actual imported gates, including polarity.
"""
from collections import defaultdict
import hmac
import json
from pathlib import Path
import sqlite3
import time
import uuid

from .common import digest, require, unescape, TraceError
from .structural import Expressions
from .region_functions import Circuit

RULE = 'original_input_function_correspondence_v1'


def final_bindings(context, region):
    """Return only ABC wires whose actual driver and all pins still match."""
    from .native import resolve_bit
    imports = context.trace.abc_imports[region['invocation_id']]
    wires, gates = {}, {}
    for imp in imports.values():
        for port, bits in imp['ports'].items():
            require(len(bits) == 1, 'non-bit ABC import')
            value = bits[0]
            if isinstance(value, str): continue
            name = unescape(value['wire'])
            try: bit = resolve_bit(imp['target_ports'][port][0], context.module)
            except TraceError:
                if not name.startswith('ys__n') or int(name[5:]) not in set(region['output_ports']) | set(region['input_ports']):
                    continue
                bit = resolve_bit(region['signals'][int(name[5:])], context.module)
            require(name not in wires or wires[name] == bit, 'inconsistent ABC wire')
            wires[name] = bit
        gates[unescape(imp['ports']['\\Y'][0]['wire'])] = imp
    for i in region['input_ports']:
        wires['ys__n'+str(i)] = resolve_bit(region['signals'][i], context.module)
    drivers = {}
    for name, cell in context.module['cells'].items():
        for p, direction in cell['port_directions'].items():
            if direction != 'output': continue
            for bit in cell['connections'][p]:
                require(bit not in drivers, 'multiple final drivers')
                drivers[bit] = cell
    result = {n:b for n,b in wires.items() if n.startswith('ys__n') and int(n[5:]) in region['input_ports']}
    for wire, imp in gates.items():
        actual = drivers.get(wires.get(wire))
        if not actual or actual['type'] != '$_'+unescape(imp['type'])+'_': continue
        valid = True
        for p, bits in imp['ports'].items():
            v = bits[0]; expected = v if isinstance(v, str) else wires.get(unescape(v['wire']))
            if expected is None or actual['connections'].get(unescape(p)) != [expected]: valid = False; break
        if valid: result[wire] = wires[wire]
    return result


def match_source(source, graph, literals, signals, top):
    """No source-name equality is used as a function proof; compare full terms."""
    algebra = Expressions()
    bindings = {n:algebra.variable(n) for n in graph.pis}
    circuit = Circuit.__new__(Circuit)
    circuit.cells, circuit.drivers, circuit.manager = source.cells, source.drivers, algebra
    circuit.values = {}
    for n in graph.pis:
        require(n.startswith('ys__n'), 'source bridge needs captured input identities')
        signal = signals[int(n[5:])]
        require(isinstance(signal, dict), 'source bridge input is not a source wire')
        key = (top, unescape(signal['wire']), signal['offset'])
        row = source.db.execute('SELECT value FROM aliases WHERE path=? AND wire=? AND offset=?', key).fetchone()
        require(row is not None, 'source bridge input has no original alias')
        bit = json.loads(row[0])
        require(bit in source.primary and bit not in circuit.values, 'source bridge input is not a unique original primary input')
        circuit.values[bit] = bindings[n]
    require(set(circuit.values) == source.primary, 'source bridge invocation does not cover original primary inputs')
    order, _ = graph.window(list(graph.nodes), graph.inputs, limit=None)
    values = graph.values(order, bindings, algebra.one)
    by_term = {}
    for name, expression in values.items():
        v = expression.literal; normal = literals[name] ^ (v & 1)
        require(v//2 not in by_term or by_term[v//2] == normal, 'contradictory source bridge function classes')
        by_term[v//2] = normal
    rows = []; unknown = 0
    # Stream aliases; Circuit memoizes full old source functions only offline.
    for path, wire, offset, value in source.db.execute('SELECT path,wire,offset,value FROM aliases ORDER BY path,wire,offset'):
        bit = json.loads(value)
        expression = circuit.value(bit).literal
        if expression//2 not in by_term: unknown += 1; continue
        rows.append((path, wire, offset, bit, by_term[expression//2] ^ (expression & 1)))
    aliases = {(p,w,o):literal for p,w,o,b,literal in rows}
    entry = []
    for name in values:
        if not name.startswith('ys__n'): continue
        bit = signals[int(name[5:])]
        if not isinstance(bit, dict) or not bit['wire'].startswith('\\'): continue
        key = (top, unescape(bit['wire']), bit['offset'])
        if aliases.get(key) == literals[name]: entry.append((name, literals[name], *key))
    return rows, entry, unknown


def prepare(context, directory):
    from .proof_store import Reader, StoredPartitioner, signature, implementation
    from .proof_checkpoint import atomic_json
    start = time.perf_counter(); directory = Path(directory)
    store = Reader(context, directory, load_source_bridge=False)
    require(store.source is not None, 'source function bridge requires archived lowering')
    fingerprint = implementation()
    folder = directory/'source-functions'; folder.mkdir(exist_ok=True)
    path = folder/(uuid.uuid4().hex+'.sqlite3'); db = sqlite3.connect(path)
    reports = []
    try:
        db.executescript('''
          CREATE TABLE sources(inv TEXT,path TEXT,wire TEXT,offset INTEGER,bit TEXT,literal INTEGER,
                               PRIMARY KEY(inv,path,wire,offset));
          CREATE INDEX source_classes ON sources(inv,literal);
          CREATE TABLE entry(inv TEXT,node TEXT,literal INTEGER,path TEXT,wire TEXT,offset INTEGER,
                             PRIMARY KEY(inv,node));
          CREATE INDEX entry_classes ON entry(inv,literal);
          CREATE TABLE final(inv TEXT,node TEXT,bit INTEGER,literal INTEGER,PRIMARY KEY(inv,node));
          CREATE INDEX final_classes ON final(inv,literal);
          CREATE INDEX final_bits ON final(bit);
        ''')
        for region in context.trace.regions:
            inv = region['invocation_id']; engine = StoredPartitioner(store, inv)
            try:
                rows, entry, unknown = match_source(store.source, engine.first, engine.a,
                                                   region['signals'], context.baseline['module'])
            except TraceError as exc:
                reports.append(dict(invocation=inv,status='uncovered',reason=str(exc))); continue
            db.executemany('INSERT INTO sources VALUES(?,?,?,?,?,?)',
                ((inv,p,w,o,json.dumps(b),v) for p,w,o,b,v in rows))
            db.executemany('INSERT INTO entry VALUES(?,?,?,?,?,?)', ((inv,*r) for r in entry))
            final = [(n,b,engine.b[n]) for n,b in final_bindings(context,region).items()
                     if n in engine.b and isinstance(b,int)]
            db.executemany('INSERT INTO final VALUES(?,?,?,?)', ((inv,*r) for r in final))
            reports.append(dict(invocation=inv,status='ready',source_functions=len(rows),
                                entry_functions=len(entry),final_bindings=len(final),unmatched_source_functions=unknown))
        db.execute('ANALYZE'); db.commit()
        require(db.execute('PRAGMA integrity_check').fetchone()[0]=='ok','source function database integrity failure')
    finally:
        db.close(); store.close()
    require(implementation()==fingerprint, 'source bridge implementation changed during preparation')
    document=dict(schema=1,rule=RULE,baseline=context.baseline['manifest_sha256'],implementation=fingerprint,
        functions_sha256=store.document['sha256'],source_manifest_sha256=digest(directory/'source/manifest.json'),
        database=path.name,sha256=digest(path),new_rtl_used=False,edit_target_used=False,
        input_domain='original_primary_inputs',inputs_are_independent_at_region_boundary=False,
        invocations=reports,seconds=time.perf_counter()-start)
    atomic_json(folder/'manifest.json',{**document,'authentication':signature(document)})
    return document


class SourceBridge:
    def __init__(self, store):
        from .proof_store import signature, implementation
        folder=store.directory/'source-functions'; doc=json.loads((folder/'manifest.json').read_text())
        auth=doc.pop('authentication','')
        require(hmac.compare_digest(signature(doc),auth),'source bridge authentication mismatch')
        require(doc['schema']==1 and doc['implementation']==implementation(),'source bridge implementation changed')
        require(doc['baseline']==store.document['baseline_manifest_sha256'] and
                doc['functions_sha256']==store.document['sha256'] and
                doc['source_manifest_sha256']==digest(store.directory/'source/manifest.json'),'source bridge belongs to another library')
        name=doc['database'];require(Path(name).name==name,'invalid source bridge path')
        path=folder/name
        require(path.resolve().is_relative_to(folder.resolve()) and digest(path)==doc['sha256'],'source bridge hash mismatch')
        self.db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True);self.db.execute('PRAGMA query_only=ON')
        self.document=doc; self.store=store

    def source_matches(self, inv, literal):
        return self.db.execute('SELECT node,path,wire,offset,literal FROM entry WHERE inv=? AND literal IN (?,?) ORDER BY node',
                               (inv,literal,literal^1)).fetchall()

    def signals(self, path, wire, offset):
        return sorted(set((b,bool((a^v)&1)) for a,b,v in self.db.execute(
            'SELECT s.literal,f.bit,f.literal FROM sources s JOIN final f ON f.inv=s.inv '
            'AND f.literal IN (s.literal,s.literal|1,s.literal&~1) '
            'WHERE s.path=? AND s.wire=? AND s.offset=?',(path,unescape(wire),offset))))

    def aliases(self, bit):
        return [dict(instance=p,wire=w,offset=o,inverted=bool((a^v)&1),invocation=inv,literal=v)
            for inv,p,w,o,a,v in self.db.execute(
                'SELECT s.inv,s.path,s.wire,s.offset,s.literal,f.literal FROM final f JOIN sources s '
                'ON f.inv=s.inv AND s.literal IN (f.literal,f.literal|1,f.literal&~1) WHERE f.bit=? '
                'ORDER BY s.path,s.wire,s.offset',(bit,))]

    def close(self): self.db.close()
