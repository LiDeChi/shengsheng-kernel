"""Offline, label-free handoff to an additional agent. Never send user files."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path

from .tasks import public, own, validate, LIMIT
from .run import digest
from .agents import CAP, SYSTEMS, MODEL
from .score import compare,letter


def packets(root):
    validate(root)
    items={}
    for c in [*public(root),*own()]:
        data=asdict(c.item)
        key=digest(data)
        if key in items: raise ValueError("identical input twice")
        packet=dict(id=key,input=data,max_records=LIMIT,max_output_tokens=CAP)
        items[key]=(c,packet)
    return items


def export(root,path):
    rows=packets(root)
    with path.open('x') as f:
        for key in sorted(rows):
            f.write(json.dumps(rows[key][1],ensure_ascii=False)+'\n')


def read_answers(path,items):
    replies={}
    for line in path.read_text().splitlines():
        r=json.loads(line)
        key=r['id']
        if key not in items or key in replies: raise ValueError("unknown or repeated case")
        c,_=items[key]
        refs=r['refs']
        if not isinstance(refs,list) or len(refs)>LIMIT or len(set(refs))!=len(refs) or not set(refs)<={x.ref for x in c.item.records}:
            raise ValueError('invalid references')
        if not isinstance(r['text'],str) or not r.get('model') or not r.get('agent'):
            raise ValueError('missing raw response or configuration')
        for field,cap in [('input_tokens',4096),('output_tokens',CAP)]:
            if type(r[field]) is not int or not (1 if field=='input_tokens' else 0)<=r[field]<=cap:
                raise ValueError('token comparison requires measured usage within budget')
        replies[key]=r
    if set(replies)!=set(items): raise ValueError('incomplete batch')
    if len({(r['agent'],r['model']) for r in replies.values()})!=1:
        raise ValueError('mixed agents or model identifiers')
    return replies


def compare_file(root,path,study):
    items=packets(root)
    replies=read_answers(path,items)
    ours={}
    for line in (study/'decisions.jsonl').read_text().splitlines():
        r=json.loads(line)
        if r['agent']!=SYSTEMS[0]: continue
        if r['input_hash'] in ours: raise ValueError('repeated primary case')
        ours[r['input_hash']]=r
    if set(ours)!=set(items): raise ValueError('missing primary result')
    groups={}
    def grade(c,r):
        return dict(success=letter(r['text'])==c.answer and (not c.support or c.support in r['refs']))
    for key,(c,_) in items.items():
        primary=ours[key]
        refs=primary['refs']
        if (primary['id']!=c.name or len(refs)>LIMIT or len(set(refs))!=len(refs)
                or not set(refs)<={r.ref for r in c.item.records}):
            raise ValueError('invalid primary references or id')
        agents={SYSTEMS[0]:grade(c,ours[key]),'external':grade(c,replies[key])}
        groups.setdefault(c.suite,[]).append(dict(group=c.group,agents=agents))
    config=next(iter(replies.values()))
    return dict(agent=config['agent'],model=config['model'],declared_same_model=config['model']==MODEL,
                provenance="externally reported refs and token usage, no verification of provider receipts",
                paired={k:compare(v,systems=(SYSTEMS[0],'external')) for k,v in groups.items()})


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('root',type=Path)
    parser.add_argument('path',type=Path)
    parser.add_argument('--compare-against',type=Path)
    opt=parser.parse_args()
    if opt.compare_against:
        print(json.dumps(compare_file(opt.root,opt.path,opt.compare_against),indent=2))
    else:
        export(opt.root,opt.path)
