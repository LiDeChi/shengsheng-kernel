"""Account for lost information at each step. Work from saved rows, never sample a model here."""
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path
import re
import sys

from examples.layers import Evidence, terms
from .memory import resolve
from .run import digest
from .tasks import own, validate


def load(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def retrieval(root,study):
    """Validate raw evidence against the corpus. Separate a lexical limit from a ranking miss."""
    validate(root)
    raw=load(study/'memory.jsonl')
    rows={r['id']:r for r in raw}
    omit=json.loads((study/'memory-omissions.json').read_text())
    skipped=dict(omit)
    counts=Counter()
    if len(rows)!=len(raw) or len(skipped)!=len(omit): raise ValueError('duplicate query')
    for c in json.loads((root/'locomo10.json').read_text()):
        text={r['dia_id']:r['speaker']+': '+r['text'] for k,session in c['conversation'].items()
              if re.fullmatch(r'session_\d+',k) for r in session}
        words={k:set(terms(v)) for k,v in text.items()}
        for i,q in enumerate(c['qa']):
            name=c['sample_id']+'/'+str(i)
            support=resolve(q['evidence'],text.keys()) if q['category']!=5 else None
            if not support:
                if skipped.pop(name)!=('adversarial' if q['category']==5 else 'unresolved'):
                    raise ValueError('unexpected omission')
                continue
            row=rows.pop(name)
            if (sorted(support)!=row['support'] or row['cluster']!=c['sample_id']
                or row['category']!=q['category'] or any(set(p)-text.keys() for p in row['picks'].values())):
                raise ValueError('wrong evidence or cluster')
            if support.intersection(row['picks']['shengsheng']): continue
            overlap=any(set(terms(q['question'])) & words[k] for k in support)
            paired=not support.intersection(row['picks']['langchain'])
            counts['some_overlap' if overlap else 'no_overlap']+=1
            if paired: counts['both_some_overlap' if overlap else 'both_no_overlap']+=1
    if rows or skipped: raise ValueError('unmatched query')
    return dict(counts)


def delivery(study):
    cases={c.name:c for c in own()}
    graded={r['id']:r for r in load(study/'graded.jsonl') if r['suite']=='updates'}
    counters={}
    for a in load(study/'decisions.jsonl'):
        if a['id'] not in cases: continue
        c=cases[a['id']]
        if a['input_hash']!=digest(asdict(c.item)): raise ValueError('wrong episode')
        current=graded[c.name]['agents'][a['agent']]
        stale={r.ref for r in c.item.records}-{r.ref for r in Evidence(c.item.records).active}
        refs=a['refs']
        cnt=counters.setdefault(a['agent'],Counter())
        cnt['seen']+=1
        cnt['stale_present']+=bool(stale.intersection(refs))
        cnt['first_is_current']+=bool(refs) and refs[0]==c.support
        cnt['current_in_context']+=c.support in refs
        if not current['hit']:
            cnt['missing']+=1
            cnt['right_without_support']+=current['action']
        elif not current['choice']:
            cnt['format']+=1
        elif not current['action']:
            cnt['wrong_action']+=1
        else:
            cnt['passed']+=1
    for cnt in counters.values():
        if sum(cnt[k] for k in ['missing','format','wrong_action','passed'])!=len(cases):
            raise ValueError('missing observation')
    return counters


if __name__=='__main__':
    root,study=map(Path,sys.argv[1:])
    output=dict(retrieval=retrieval(root,study),delivery=delivery(study))
    (study/'audit.json').write_text(json.dumps(output,indent=2)+'\n')
    print(output)
