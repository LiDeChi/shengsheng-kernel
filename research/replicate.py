"""Repeat the full four-way decision test with a different loopback model in a fresh process."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

import httpx
from . import agents, run, score
from .tasks import validate
from .lookup import collect, score as score_lookup
from . import balanced
from .repair import corrected_pi


def configure(port,model,cap):
    if not 1<=port<=65535 or not 1<=cap<=2048:
        raise ValueError("invalid local port or response budget")
    url=f'http://127.0.0.1:{port}/v1'
    info=httpx.get(url+'/models',timeout=10,trust_env=False).raise_for_status().json()
    entry,=[d for d in info['data'] if d['id']==model]
    # The primary adapters read their configuration from module constants. This process
    # runs only one configuration and writes its actual alias and cap into both manifests.
    agents.URL=url
    agents.MODEL=agents.Local.name=run.MODEL=model
    agents.CAP=run.CAP=cap
    meta=entry.get('meta',{})
    return dict(model=model,cap=cap,server={k:meta.get(k) for k in ('n_params','n_ctx','ftype')},
                run_type='separate model replication, not the original small-model result',
                driver=sha256(Path(__file__).read_bytes()).hexdigest())


def replicate(args):
    validate(args.data)
    config=configure(args.port,args.model,args.cap)
    _,lock=run.plan(args.data,args.pi)
    config['case_digest']=lock['cases']
    fixed=corrected_pi(args.pi)
    config['pi_driver']=sha256(fixed.read_bytes()).hexdigest()
    # Always send the declared budget. Keep the original pi.mjs as the archived study-1 adapter.
    run.Agents=balanced.Agents=lambda _pi: agents.Agents(fixed)
    print(json.dumps(config,ensure_ascii=False),flush=True)
    if args.check_only: return
    if args.out.resolve()==args.original.resolve(): raise ValueError('use a new study directory')
    manifest=args.out/'replication.json'
    if not manifest.exists():
        args.out.mkdir(parents=True,exist_ok=False)
        manifest.write_text(json.dumps(config,indent=2)+'\n')
    if config!=json.loads(manifest.read_text()): raise ValueError('different replication settings')
    if json.loads((args.original/'lock.json').read_text())['cases']!=lock['cases']:
        raise ValueError('cannot compare different cases')
    run.run(args.data,args.pi,args.out)
    # Retrieval used no model. Reuse its raw reference IDs without counting a second sample.
    for name in ('memory.jsonl','memory-omissions.json'):
        (args.out/name).write_bytes((args.original/name).read_bytes())
    score.main(args.data,args.pi,args.out)
    collect(args.data,args.pi,args.out)
    score_lookup(args.out)
    balanced.run(args.data,args.pi,args.out)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for k in ('data','pi','original','out'): p.add_argument(k,type=Path)
    p.add_argument('--model',required=True)
    p.add_argument('--port',type=int,default=18090)
    p.add_argument('--cap',type=int,default=5)
    p.add_argument('--check-only',action='store_true')
    replicate(p.parse_args())
