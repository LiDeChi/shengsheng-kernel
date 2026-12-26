"""Run only model decisions here. No scoring during collection. Restart at the last complete row."""
import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import random
from time import perf_counter
from .agents import Agents, MODEL, SYSTEMS, CAP
from .tasks import public, own, SEED, LIMIT, validate


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def plan(root, pi):
    validate(root)
    cases = [*public(root),*own()]
    rng=random.Random(SEED)
    rng.shuffle(cases)
    work = []
    for c in cases:
        for name in rng.sample(SYSTEMS,len(SYSTEMS)):
            work.append((c,name))
    sources = Path(__file__).parent
    code = [*map(sources.joinpath,['run.py','tasks.py','agents.py','pi.mjs','protocol.md','sources.sha256']),
            sources.parent/'examples/layers/__init__.py']
    if pi.read_bytes() != (sources/'pi.mjs').read_bytes():
        raise ValueError("Pi wrapper mismatch")
    lock = dict(seed=SEED, cases=digest([asdict(c) for c in cases]),model=MODEL,
                temperature=0, k=LIMIT, output_tokens=CAP,
                code={str(p.relative_to(sources.parent)):sha256(p.read_bytes()).hexdigest() for p in code},
                order=[[c.name,s] for c,s in work])
    return work,lock


def run(root, pi, out):
    work,lock=plan(root, pi)
    out.mkdir(parents=True,exist_ok=True)
    manifest=out/'lock.json'
    path=out/'decisions.jsonl'
    if not manifest.exists():
        if path.exists(): raise ValueError("orphaned run")
        manifest.write_text(json.dumps(lock,indent=2)+'\n')
    if lock!=json.loads(manifest.read_text()): raise ValueError('different inputs or code')
    seen=[json.loads(r) for r in path.read_text().splitlines()] if path.exists() else []
    if [[r['id'],r['agent']] for r in seen]!=lock['order'][:len(seen)]: raise ValueError('bad prefix')
    a=Agents(pi)
    try:
        with path.open('a') as f:
            for j,(c,s) in enumerate(work[len(seen):],len(seen)+1):
                start=perf_counter()
                reply=a.ask(s,c.item,LIMIT)
                row=dict(id=c.name,agent=s,input_hash=digest(asdict(c.item)),**reply,
                         wall_s=round(perf_counter()-start,4))
                f.write(json.dumps(row,ensure_ascii=False)+'\n')
                f.flush()
                if j<=4 or not j%16: print(j,len(work),c.suite,flush=True)
    finally:
        a.close()


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for name in ('root','pi','out'): p.add_argument(name,type=Path)
    args=p.parse_args()
    run(args.root,args.pi,args.out)
