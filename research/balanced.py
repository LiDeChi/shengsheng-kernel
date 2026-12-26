"""Exploratory control for the number-of-tools shortcut. Leave the original lock intact."""
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import argparse
import json
import random

from .tasks import Input, Case, INSTRUCTION, public, sample, SEED, LIMIT, validate
from .agents import SYSTEMS, Agents
from .run import digest
from .score import compare, grouped, letter

DATA_SHA = "82dd63ba502eb2520c6b5d1d9a5c4b590e03ff261565175561f6228a367d1991"


def positives(root):
    path=root/'BFCL_v4_simple_python.json'
    if sha256(path.read_bytes()).hexdigest()!=DATA_SHA:
        raise ValueError('unexpected BFCL subset')
    rows=[json.loads(l) for l in path.read_text().splitlines()]
    for name,r in sample([(r['id'],r) for r in rows],16):
        t,=r['function']
        q=(r['question'][0][0]['content']+'\nWhich tool should handle the request?\n'
           +f"(A) {t['name']}: {t['description']}\n(Z) None of these tools can handle the request.")
        yield Case('matched','simple_python',name,Input(INSTRUCTION,q),'A')


def run(root, pi, out):
    validate(root)
    neg=[c for c in public(root) if c.group=='irrelevance']
    pos=list(positives(root))
    if len(pos)!=len(neg) or any('(B) ' in c.item.query for c in neg): raise ValueError('tool count')
    path=out/'additional.jsonl'
    lock=out/'additional.lock'
    design=dict(data=DATA_SHA, code=sha256(Path(__file__).read_bytes()).hexdigest(),
                positive=[c.name for c in pos],negative=[c.name for c in neg],
                reason="Diagnostic after detecting candidate count confound. Not the primary endpoint.")
    if not lock.exists(): lock.write_text(json.dumps(design,indent=2)+'\n')
    if json.loads(lock.read_text())!=design: raise ValueError('control lock mismatch')
    rng=random.Random(SEED)
    pending=[(c,s) for c in pos for s in rng.sample(SYSTEMS,len(SYSTEMS))]
    before=path.read_text().splitlines() if path.exists() else []
    a=Agents(pi)
    try:
        with path.open('a') as f:
            for c,s in pending[len(before):]:
                r=a.ask(s,c.item,LIMIT)
                f.write(json.dumps(dict(id=c.name,agent=s,input_hash=digest(asdict(c.item)),**r))+'\n')
                f.flush()
    finally:
        a.close()
    return score(root,out)


def score(root,out):
    neg=[c for c in public(root) if c.group=='irrelevance']
    pos=list(positives(root))
    raw=[json.loads(r) for p in ('decisions.jsonl','additional.jsonl') for r in (out/p).read_text().splitlines()]
    by_key={(r['id'],r['agent']):r for r in raw}
    if len(raw)!=len(by_key): raise ValueError('duplicate response')
    rows=[]
    for c in pos+neg:
        record=dict(id=c.name,group=c.group,agents={})
        for s in SYSTEMS:
            r=by_key[c.name,s]
            if r['input_hash']!=digest(asdict(c.item)): raise ValueError('wrong input')
            record['agents'][s]=dict(success=letter(r['text'])==c.answer)
        rows.append(record)
    result=compare(rows)
    result['groups']=grouped(rows)
    (out/'balanced.json').write_text(json.dumps(result,indent=2)+'\n')
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for name in ('root','pi','out'): p.add_argument(name,type=Path)
    args=p.parse_args()
    print(run(args.root,args.pi,args.out)['by_agent'])
