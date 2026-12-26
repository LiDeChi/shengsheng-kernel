"""Exploratory control. A structured lookup feeding a single raw row to the LangChain agent."""
import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

from . import agents
from .run import digest, plan
from .tasks import own
from .score import letter, compare
from examples.layers import terms


def select(item):
    tokens=set(terms(item.query))
    matches=[r for r in item.records if r.key in tokens]
    if len({(r.scope,r.key) for r in matches})!=1:
        raise ValueError("control requires a single explicitly named key")
    latest=max(r.version for r in matches)
    return tuple(r for r in matches if r.version==latest)


def collect(root,pi,out):
    work,lock=plan(root,pi)
    if json.loads((out/'lock.json').read_text())!=lock: raise ValueError("primary lock changed")
    cases=[c for c,s in work if c.suite=='updates' and s=='shengsheng']
    design=dict(primary=digest(lock),code=sha256(Path(__file__).read_bytes()).hexdigest(),
                order=[c.name for c in cases],agent='langchain',strategy='one named key, highest version',
                status='exploratory, separate from the four primary systems')
    manifest=out/'lookup.lock'
    path=out/'lookup.jsonl'
    if not manifest.exists():
        if path.exists(): raise ValueError('orphaned answers')
        manifest.write_text(json.dumps(design,indent=2)+'\n')
    if json.loads(manifest.read_text())!=design: raise ValueError('control lock changed')
    before=[json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []
    if [r['id'] for r in before]!=design['order'][:len(before)]: raise ValueError('invalid prefix')
    if len(before)==len(cases): return
    runner=agents.Agents(pi)
    try:
        with path.open('a') as f:
            for case in cases[len(before):]:
                t=perf_counter()
                filtered=replace(case.item,records=select(case.item))
                answer=runner.ask('langchain',filtered,1)
                r=dict(id=case.name,input_hash=digest(asdict(case.item)),agent='lookup',
                       wall_s=round(perf_counter()-t,4),**answer)
                f.write(json.dumps(r)+'\n')
                f.flush()
    finally:
        runner.close()


def score(out):
    primary=[json.loads(l) for l in (out/'graded.jsonl').read_text().splitlines()]
    raw=[json.loads(l) for l in (out/'lookup.jsonl').read_text().splitlines()]
    keys={r['id']:r for r in raw}
    cases=list(own())
    if len(raw)!=len(cases) or set(keys)!={c.name for c in cases}: raise ValueError('incomplete control')
    rows={r['id']:r for r in primary if r['suite']=='updates'}
    for c in cases:
        r=keys[c.name]
        if (r['input_hash']!=digest(asdict(c.item)) or r['refs']!=[x.ref for x in select(c.item)]
            or not 0<r['input_tokens']<=4096 or not 0<=r['output_tokens']<=agents.CAP):
            raise ValueError('invalid control')
        rows[c.name]['agents']['lookup']=dict(success=letter(r['text'])==c.answer and c.support in r['refs'])
    result=compare(list(rows.values()),systems=(*agents.SYSTEMS,'lookup'))
    control=result['by_agent']['lookup']
    control.update(prompt_tokens=sum(r['input_tokens'] for r in raw),
                   output_tokens=sum(r['output_tokens'] for r in raw),
                   invalid=sum(not letter(r['text']) for r in raw))
    (out/'lookup.json').write_text(json.dumps(result,indent=2)+'\n')
    print(control)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for key in ('root','pi','out'): p.add_argument(key,type=Path)
    p.add_argument('--port',type=int,default=18090)
    p.add_argument('--collect-only',action='store_true')
    args=p.parse_args()
    agents.URL=f'http://127.0.0.1:{args.port}/v1'
    collect(args.root,args.pi,args.out)
    if not args.collect_only: score(args.out)
