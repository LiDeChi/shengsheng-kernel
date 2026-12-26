"""Non-generative LoCoMo evidence retrieval. No answer text enters the index."""
import argparse
import json
from pathlib import Path
import re

from examples.layers import Record
from .agents import rankers, SYSTEMS
from .tasks import validate


def resolve(items, ids):
    """Handle padded numbers and combined IDs only when the full field is parseable."""
    evidence=set()
    for val in items:
        if not re.fullmatch(r'\s*D\d+:\d+(?:(?:[;, ]+\s*)D\d+:\d+)*\s*', val):
            return None
        for session,line in re.findall(r'D(\d+):(\d+)',val):
            evidence.add(f'D{int(session)}:{int(line)}')
    return evidence if evidence and evidence<=ids else None


def evaluate(root, out):
    validate(root)
    ignored=[]
    count=0
    out.mkdir(parents=True, exist_ok=True)
    with (out/'memory.jsonl').open('w') as f:
        for c in json.loads((root/'locomo10.json').read_text()):
            records=[Record(r['dia_id'],r['speaker']+': '+r['text']) for key,session in c['conversation'].items()
                     if re.fullmatch(r'session_\d+',key) for r in session]
            index,select=rankers(records)
            for n,q in enumerate(c['qa']):
                name=c['sample_id']+'/'+str(n)
                if q['category']==5:
                    ignored.append([name,'adversarial'])
                    continue
                support=resolve(q['evidence'],index.positions.keys())
                if not support:
                    ignored.append([name,'unresolved'])
                    continue
                ranks={s:[r.ref for r in select(s,q['question'],5)] for s in SYSTEMS}
                f.write(json.dumps(dict(id=name,cluster=c['sample_id'],category=q['category'],
                                        support=sorted(support),picks=ranks))+'\n')
                count+=1
            f.flush()
            print(c['sample_id'],count,flush=True)
    if count+len(ignored)!=1986: raise ValueError('incomplete input')
    (out/'memory-omissions.json').write_text(json.dumps(ignored,indent=1)+'\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('root',type=Path)
    parser.add_argument('out',type=Path)
    args=parser.parse_args()
    evaluate(args.root,args.out)
