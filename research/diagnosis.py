"""Post-hoc sensitivity check of the response protocol. Never replaces study-1 decisions."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import re

from .agents import SYSTEMS
from .audit import load
from .balanced import positives
from .run import digest
from .score import letter,compare
from .tasks import own,public,validate


def marked(text):
    """An explicit initial marker only, with optional Markdown bold. Do not infer missing letters."""
    clean=text.strip().removeprefix('**')
    m=re.match(r'^(?:\(([A-Z])\)|([A-Z])\.?)(?=\s|\*\*|$)',clean)
    if not m or re.search(r'\([A-Z]\)|\bor\s+[A-Z]\b',clean[m.end():]): return ''
    return m[1] or m[2]


def evaluate(root,study):
    validate(root)
    cases=[*public(root),*own(),*positives(root)]
    raw=load(study/'decisions.jsonl')+load(study/'additional.jsonl')+load(study/'lookup.jsonl')
    pi=load(study/'pi-controlled.jsonl')
    if len(pi)!=len(cases) or len({r['id'] for r in pi})!=len(pi):
        raise ValueError('incomplete controlled comparison')
    by_id={(r['id'],r['agent']):r for r in raw}
    if len(raw)!=len(by_id): raise ValueError('duplicate prior observation')
    for r in pi:
        old=by_id[r['id'],'pi']
        if (r['agent']!='pi' or r['refs']!=old['refs'] or r['input_hash']!=old['input_hash']
                or r['input_tokens']!=old['input_tokens'] or not 0<=r['output_tokens']<=5):
            raise ValueError('different Pi input or cap')
        by_id[r['id'],'pi']=r
    groups=dict(bbh=[],bfcl_route=[],updates=[],matched=[])
    for c in cases:
        row=dict(id=c.name,group=c.group,agents={})
        systems=(*SYSTEMS,'lookup') if c.suite=='updates' else SYSTEMS
        for name in systems:
            r=by_id.pop((c.name,name))
            if r['input_hash']!=digest(asdict(c.item)): raise ValueError('mismatched input')
            hit=not c.support or c.support in r['refs']
            choice=marked(r['text'])
            row['agents'][name]=dict(choice=choice,action=choice==c.answer,hit=hit,
                                      strict=letter(r['text'])==c.answer and hit,
                                      success=choice==c.answer and hit)
        groups[c.suite].append(row)
        if c.group=='irrelevance': groups['matched'].append(row)
    if by_id: raise ValueError('extra response')
    summary={}
    for k,batch in groups.items():
        names=tuple(batch[0]['agents'])
        values=compare(batch,systems=names)
        for name,entry in values['by_agent'].items():
            entries=[r['agents'][name] for r in batch]
            entry.update(recognized=sum(bool(r['choice']) for r in entries),
                         action=sum(r['action'] for r in entries))
        summary[k]=dict(strict=compare(batch,metric='strict',systems=names),marked=values)
        if k=='updates': summary[k]['without_lookup']=compare(batch)
    (study/'option-check.json').write_text(json.dumps(summary,indent=2)+'\n')
    (study/'option-rows.json').write_text(json.dumps(groups,indent=1)+'\n')
    for k,v in summary.items():
        m=v['marked']
        print(k,{s:d['correct'] for s,d in m['by_agent'].items()},m['gap_pp'],m['gap_ci'])


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('root',type=Path)
    p.add_argument('study',type=Path)
    args=p.parse_args()
    evaluate(args.root,args.study)
