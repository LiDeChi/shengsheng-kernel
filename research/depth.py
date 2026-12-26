"""Exploratory cost of expanding the same evidence list, without any model or answer text."""
import json
from pathlib import Path
import re
import sys

from examples.layers import Evidence, Record
from .tasks import validate
from .audit import retrieval, load

DEPTHS=(1,5,10,20)


def measure(root,study):
    validate(root)
    retrieval(root,study)
    by_id={r['id']:r for r in load(study/'memory.jsonl')}
    totals={k:dict(any_hit=0,all_hit=0,characters=0) for k in DEPTHS}
    rows=[]
    for c in json.loads((root/'locomo10.json').read_text()):
        records=[Record(r['dia_id'],r['speaker']+': '+r['text']) for key,session in c['conversation'].items()
                 if re.fullmatch(r'session_\d+',key) for r in session]
        index=Evidence(records)
        sizes={r.ref:len(r.line()) for r in records}
        for i,q in enumerate(c['qa']):
            name=c['sample_id']+'/'+str(i)
            if name not in by_id: continue
            evidence=by_id[name]
            support=set(evidence['support'])
            # Preserve the original five. Extend using the same index, skipping duplicate refs.
            refs=list(evidence['picks']['shengsheng'])
            initial=len(refs)
            remaining=6000-sum(sizes[r] for r in refs)
            if remaining<0: raise ValueError('primary budget exceeded')
            for row in index.select(q['question'],max(DEPTHS)+5,chars=6000):
                if len(refs)==max(DEPTHS): break
                if row.ref not in refs and sizes[row.ref]<=remaining:
                    refs.append(row.ref)
                    remaining-=sizes[row.ref]
            rows.append(dict(id=name,extra=refs[initial:]))
            for k in DEPTHS:
                selected=refs[:min(k,initial) if k<=5 else k]
                t=totals[k]
                t['any_hit']+=bool(support.intersection(selected))
                t['all_hit']+=support.issubset(selected)
                t['characters']+=sum(sizes[r] for r in selected)
    if len(rows)!=len(by_id): raise ValueError('unmatched question')
    summary=dict(n=len(rows),max_chars=6000,depths=totals)
    (study/'extra-refs.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
    (study/'depth.json').write_text(json.dumps(summary,indent=2)+'\n')
    print(summary)


if __name__=='__main__':
    measure(*map(Path,sys.argv[1:]))
