"""Validate what would be sent, without generating or reusing any predictions."""
import sys,json,tempfile
from pathlib import Path
from research.tasks import own
from research.run import digest
from examples.layers import Evidence,turn,terms
from examples.layers.__main__ import project
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


def verify(study):
    seen={x['id']:x for x in map(json.loads,(study/'lookup.jsonl').read_text().splitlines())}
    checks=[]
    for c in own():
        item=c.item
        scope,={r.scope for r in item.records}
        key,={r.key for r in item.records if r.key in set(terms(item.query))}
        index=Evidence(r for r in item.records if r.scope==scope)
        selected=project(index,item.query,key,k=3,chars=6000)
        if [r.ref for r in selected]!=seen[c.name]['refs']: raise ValueError('different records')
        with tempfile.TemporaryDirectory() as tmp:
            m=EchoModel()
            kernel=Kernel(tmp,m,evolve=True)
            kernel.init()
            index.attach(kernel,item.prompt,selected)
            turn(kernel,item.query)
            messages=[dict(role='system',content=item.prompt),dict(role='user',content=selected[0].line()),
                      dict(role='user',content=item.query)]
            if m.last!=messages: raise ValueError("different messages")
            if selected[0].ref!=c.support: raise ValueError("wrong support")
            if replay_all(kernel)!=dict(calls=1,failed=[],log_chain_ok=True): raise ValueError("replay failed")
            checks.append(dict(id=c.name,message_hash=digest(messages),ref=selected[0].ref))
    result=dict(same_input=len(checks),inference=False,model="EchoModel",checks=checks)
    (study/'direct-check.json').write_text(json.dumps(result,indent=2)+'\n')
    print('Exact-key pre-model message and replay checks:',len(checks))


if __name__=='__main__': verify(Path(sys.argv[1]))
