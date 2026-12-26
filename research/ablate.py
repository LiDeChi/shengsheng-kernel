"""Secondary retrieval-only intervention. Never use model predictions or select a seed by outcome."""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import sys

from examples.layers import Evidence, terms
from .tasks import own,LIMIT


def probes():
    counts=Counter()
    by_group={}
    for j in range(16):
        for case in own(f"mechanism-replicate-{j:02}"):
            rows=case.item.records
            # Keep text, question and number of visible records fixed; vary only use of version fields.
            plain=Evidence([replace(r,key="") for r in rows])
            evidence=Evidence(rows)
            last={}
            for row in rows:
                last[row.scope,row.key]=row
            arrival=Evidence(last.values())
            stats=by_group.setdefault(case.group, Counter())
            for tag,index in [('unversioned',plain),('last_arrival',arrival),('versioned',evidence)]:
                visible=index.select(case.item.query, LIMIT)
                ids=[r.ref for r in visible]
                counts[tag]+=case.support in ids
                stats[tag]+=case.support in ids
                counts[tag+'_first']+=bool(ids) and ids[0]==case.support
                counts[tag+'_stale_visible']+=bool(set(ids)-{r.ref for r in evidence.active})
            # Strong structured control: group by declared key and carry the highest version.
            # Parse the explicitly named identifier from the query without consulting the gold.
            tokens=set(terms(case.item.query))
            matches=[r for r in rows if r.key in tokens]
            best=max(matches,key=lambda r:r.version,default=None)
            counts['structured_lookup']+=bool(best and best.ref==case.support)
            counts['n']+=1
            stats['n']+=1
    return dict(counts=counts,groups=by_group,model_calls=0)


if __name__=='__main__':
    data=probes()
    print(data)
    Path(sys.argv[1]).write_text(json.dumps(data,indent=2)+'\n')
