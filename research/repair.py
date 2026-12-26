"""Replay only the Pi arm after a one-token SDK clamp. Preserve every original observation."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter

from .agents import Agents, CAP
from .balanced import positives
from .run import plan,digest
from .tasks import LIMIT


def corrected_pi(pi):
    # Pi 1.12.0 streamSimple reserves 4096 tokens. On a 4096 context this forced one token.
    # Use the same package's stream with an explicit cap and verify the actual outgoing request.
    fixed=pi.read_text().replace('import {streamSimple}', 'import {stream as streamSimple}')
    fixed=fixed.replace('maxTokens,maxRetries:0','''maxTokens,maxRetries:0,
        onPayload:payload=>{
          if (payload.max_tokens!==maxTokens) throw Error("wrong Pi output limit");
          return payload;
        }''')
    if 'as streamSimple' not in fixed or 'wrong Pi output limit' not in fixed:
        raise ValueError('unexpected Pi source')
    path=pi.with_name('pi-controlled.mjs')
    if not path.exists(): path.write_text(fixed)
    if path.read_text()!=fixed: raise ValueError('different controlled adapter')
    return path


def collect(root,pi,out):
    work,lock=plan(root,pi)
    if json.loads((out/'lock.json').read_text())!=lock: raise ValueError('wrong input')
    fixed=corrected_pi(pi)
    cases=[case for case,s in work if s=='pi']+list(positives(root))
    f=out/'pi-controlled.jsonl'
    spec=out/'pi-controlled.lock'
    design=dict(primary=digest(lock),cases=[c.name for c in cases],cap=CAP,
                pi=sha256(fixed.read_bytes()).hexdigest(),script=sha256(Path(__file__).read_bytes()).hexdigest())
    if not spec.exists():
        if f.exists(): raise ValueError('orphaned result')
        spec.write_text(json.dumps(design,indent=2)+'\n')
    if json.loads(spec.read_text())!=design: raise ValueError('controlled run changed')
    before=[json.loads(s) for s in f.read_text().splitlines()] if f.exists() else []
    if [r['id'] for r in before]!=design['cases'][:len(before)]: raise ValueError('bad prefix')
    if len(before)==len(cases): return
    runner=Agents(fixed)
    try:
        with f.open('a') as fp:
            for i,c in enumerate(cases[len(before):],len(before)+1):
                start=perf_counter()
                a=runner.ask('pi',c.item,LIMIT)
                response=dict(id=c.name,agent='pi',input_hash=digest(asdict(c.item)),**a,
                              wall_s=round(perf_counter()-start,4))
                fp.write(json.dumps(response,ensure_ascii=False)+'\n')
                fp.flush()
                if i==1 or not i%16: print(i,len(cases),a['output_tokens'],flush=True)
    finally:
        runner.close()


if __name__=='__main__':
    collect(*map(Path,sys.argv[1:]))
