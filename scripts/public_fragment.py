"""Export only an author's checked public fragment, never their private decision context."""
import argparse
import json
import re
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from shengsheng.kernel import Kernel
from shengsheng.body import canonical, sha256
from shengsheng.replay import replay_call


def decode_output(raw):
    text=raw.decode().strip().removeprefix('```json').removesuffix('```')
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Preserve JavaScript escaped apostrophes verbatim inside the JSON string.
        return json.loads(text.replace("\\'", "\\\\'"))


def verified_call(world, actor, item):
    kernel = Kernel(world/actor, None, exclusive=True)
    with kernel.body.writer:
        for call in kernel.events.responses('desk'):
            text=kernel.body.blob_get(call['response'],'desk')
            if sha256(text)!=call['response']:
                raise ValueError('response content changed')
            try:
                original=decode_output(text)
            except ValueError:
                continue
            if canonical(original)==canonical(item):
                break
        else:
            raise ValueError('unconfirmed fragment')
        if not replay_call(kernel,call['call_id'])['derived_ok']:
            raise ValueError("invalid call")
    return call


def public_work(world, actor, name, edition):
    cast="world.json" if actor in ("A","B") else "invitations.json"
    author=json.loads((world/cast).read_bytes())[actor]
    item=json.loads((world/'works'/actor/(name+'.json')).read_bytes())
    call=verified_call(world,actor,item)
    html=item['html']
    if re.search(r'<(?:iframe|embed|object|link|base|form)\b|<script\b[^>]*\bsrc\s*=|\b(?:fetch|XMLHttpRequest|WebSocket|localStorage|sessionStorage|postMessage|eval)\b|(?:parent|top|opener)\s*\.',html,re.I):
        raise ValueError("only local, self-contained fragments are allowed")
    source=sha256(canonical(item))
    work_id='work-'+sha256(canonical([author['name'],call['call_id'],source]))[:16]
    return dict(id=work_id,title=item['title'],srcdoc=html,summary=item['question'],layout='wide',status='running',
        studioWork=dict(author=author['name'],question=item['question'],material=item['material'],decision=item['decision'],
                        edition=edition,digest=source), provenance=dict(actor=actor,call_id=call['call_id'],
                        response=call['response'],program=sha256(html.encode())))


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('world',type=Path)
    p.add_argument('actor',choices=['A','B'])
    p.add_argument('name')
    p.add_argument('edition')
    args=p.parse_args()
    if not re.fullmatch('[a-z0-9_-]{1,48}',args.name):p.error('invalid work')
    result=public_work(args.world,args.actor,args.name,args.edition)
    out=args.world.parent/(args.actor+'-'+args.name+'.public.json')
    if not out.exists():out.write_bytes(canonical(result))
    assert out.read_bytes()==canonical(result)
    print(out.name,result['title'],result['id'],result['provenance']['call_id'])
