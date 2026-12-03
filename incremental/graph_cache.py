"""Old-only, authenticated public dependency/definition index.

Caches both local statement hashes and full-cone hashes, never a verdict about
an edit. No pickle, target seed, new source, or prepared region is accepted.
"""
import hmac
import json
from pathlib import Path
import sqlite3
import time
import uuid

from yosys_flow.common import digest, require, write_json
from yosys_flow.proof_store import signature
from yosys_flow.proof_checkpoint import atomic_json
from . import rtlil, ir_graph


def implementation():
    from yosys_flow import traversal, contracts
    return {p.name:digest(p) for p in (Path(__file__),Path(rtlil.__file__),Path(ir_graph.__file__),
                                      Path(traversal.__file__),Path(contracts.__file__))}


def prepare(context, directory):
    started=time.perf_counter();directory=Path(directory)
    if (directory/'manifest.json').exists():
        reader=Reader(context,directory);reader.close()
        return dict(status='ready',reused=True,seconds=time.perf_counter()-started)
    directory.mkdir(parents=True,exist_ok=True)
    frontend=context.directory/'frontend.il';sha=context.baseline['artifacts']['frontend.il']['sha256']
    require(digest(frontend)==sha,'old dependency frontend changed')
    version=implementation();modules=rtlil.parse(frontend.read_text())
    path=directory/(uuid.uuid4().hex+'.sqlite3');db=sqlite3.connect(path)
    counts={}
    try:
        db.executescript('''CREATE TABLE modules(name TEXT PRIMARY KEY,wires TEXT,inputs TEXT,error TEXT);
          CREATE TABLE bits(module TEXT,wire TEXT,offset INTEGER,local TEXT,full TEXT,definition TEXT,
                            PRIMARY KEY(module,wire,offset)) WITHOUT ROWID;''')
        for name,module in modules.items():
            try:graph=ir_graph.Graph(module,modules)
            except ir_graph.Unsupported as exc:
                db.execute('INSERT INTO modules VALUES(?,?,?,?)',(name,None,None,str(exc)))
                counts[name]={'unsupported':str(exc)};continue
            wires={n:w for n,w in graph.wires.items() if w['public']}
            db.execute('INSERT INTO modules VALUES(?,?,?,NULL)',
                       (name,json.dumps(wires),json.dumps(sorted(graph.inputs))))
            count=0
            for wire,info in wires.items():
                for offset in range(info['width']):
                    bit=(wire,offset);values=[]
                    for local in (True,False):
                        try:values.append({'value':graph.value(bit,local=local,root=True)})
                        except ir_graph.Unsupported as exc:values.append({'error':str(exc)})
                    try:
                        kind,obj,index=graph.definition(bit)
                        definition={'kind':kind,'object':({'name':obj['name'],'_source':ir_graph.source(obj)} if obj else None),
                                    'index':index}
                    except ir_graph.Unsupported as exc:definition={'error':str(exc)}
                    db.execute('INSERT INTO bits VALUES(?,?,?,?,?,?)',
                        (name,wire,offset,*(json.dumps(v,separators=(',',':')) for v in [*values,definition])))
                    count+=1
            counts[name]={'public_bits':count}
            # No large token/graph cache remains live across old modules.
            module.__dict__.pop('_tokens',None)
            del graph
        db.execute('ANALYZE');db.commit()
        require(db.execute('PRAGMA integrity_check').fetchone()[0]=='ok','old dependency index integrity failure')
    finally:db.close()
    require(digest(frontend)==sha and implementation()==version,'old dependency inputs changed during preparation')
    require(digest(context.directory/'manifest.json')==context.baseline['manifest_sha256'],'old dependency baseline changed')
    doc=dict(kind='old_public_dependencies_v1',baseline=context.baseline['manifest_sha256'],frontend=sha,
             implementation=version,database=path.name,sha256=digest(path),modules=counts,
             new_rtl_used=False,edit_target_used=False,seconds=time.perf_counter()-started)
    atomic_json(directory/'manifest.json',{**doc,'authentication':signature(doc)})
    return dict(status='ready',reused=False,**doc)


class Reader:
    def __init__(self,context,directory):
        directory=Path(directory)
        doc=json.loads((directory/'manifest.json').read_text());auth=doc.pop('authentication','')
        require(hmac.compare_digest(signature(doc),auth),'old dependency authentication mismatch')
        require(doc['kind']=='old_public_dependencies_v1' and doc['implementation']==implementation(),
                'old dependency implementation changed; prepare dependencies again')
        require(doc['baseline']==context.baseline['manifest_sha256'] and
                doc['frontend']==context.baseline['artifacts']['frontend.il']['sha256'],'old dependency baseline differs')
        name=doc['database'];require(Path(name).name==name,'invalid old dependency path')
        path=directory/name
        require(path.resolve().is_relative_to(directory.resolve()) and digest(path)==doc['sha256'],
                'old dependency database hash mismatch')
        self.db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)
        self.document=doc;self.graphs={}

    def graph(self,module):
        if module.name not in self.graphs:self.graphs[module.name]=StoredGraph(self,module)
        return self.graphs[module.name]

    def close(self):self.db.close()


class StoredGraph:
    def __init__(self,reader,module):
        row=reader.db.execute('SELECT wires,inputs,error FROM modules WHERE name=?',(module.name,)).fetchone()
        require(row is not None,'old dependency module missing')
        if row[2]:raise ir_graph.Unsupported(row[2])
        self.module=module;self.wires=json.loads(row[0]);self.inputs=set(map(tuple,json.loads(row[1])))
        self.rows={(w,o):(a,b,d) for w,o,a,b,d in reader.db.execute(
            'SELECT wire,offset,local,full,definition FROM bits WHERE module=?',(module.name,))}
        self.values={}

    public_bits=ir_graph.Graph.public_bits

    def value(self,bit,local=False,root=False):
        require(root,'stored dependency queries require public roots')
        key=(bit,local)
        if key not in self.values:
            row=json.loads(self.rows[bit][0 if local else 1])
            if 'error' in row:raise ir_graph.Unsupported(row['error'])
            self.values[key]=row['value']
        return self.values[key]

    def definition(self,bit):
        row=json.loads(self.rows[bit][2])
        if 'error' in row:raise ir_graph.Unsupported(row['error'])
        index=row['index']
        return row['kind'],row['object'],tuple(index) if isinstance(index,list) else index


def old_graph(context,module,modules):
    if not hasattr(context,'_old_dependency_reader'):
        library=getattr(context,'proof_evidence',None)
        directory=(library.directory if library else context.directory.with_name(context.directory.name+'.proofs'))/'frontend'
        context._old_dependency_reader=Reader(context,directory) if (directory/'manifest.json').exists() else None
    reader=context._old_dependency_reader
    metrics=context.__dict__.setdefault('dependency_metrics',{'old_index_hits':0,'old_graph_builds':0,'new_graph_builds':0})
    if reader:
        metrics['old_index_hits']+=1
        return reader.graph(module)
    metrics['old_graph_builds']+=1
    return ir_graph.Graph(module,modules)


def run(args):
    from yosys_flow.contracts import ContractContext
    require((Path(args.out)/'manifest.json').is_file(),'prepare-frontends requires an existing verified function library')
    context=ContractContext(args.base_run,compact=True,proof_evidence=args.out)
    try:
        report=prepare(context,Path(args.out)/'frontend')
        write_json(Path(args.out)/'frontend-preparation.json',report)
        return report
    finally:context.proof_evidence.close()
