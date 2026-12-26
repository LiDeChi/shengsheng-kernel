"""Pair by task, audit before scoring, and resample the paired observations."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
import json
from pathlib import Path
import re

import numpy as np
from .tasks import LIMIT
from .run import digest, plan, SYSTEMS
from examples.layers import Evidence

TRIALS = 5000


def letter(text, relaxed=False):
    pattern = r'(?:\(([A-Z])\)|([A-Z]))'
    match = re.match(pattern+r'(?=[\s.)]|$)',text.strip()) if relaxed else re.fullmatch(pattern+r'\.?',text.strip())
    return (match.group(1) or match.group(2)) if match else ''


def pct(value):
    return round(100*float(value), 3)


def ci(samples):
    return [pct(z) for z in np.quantile(samples, [.025,.975])]


def resample(rows, metric, cluster=False, systems=SYSTEMS):
    """Repeated cluster IDs deliberately count repeated questions, not independent QA items."""
    rng = np.random.default_rng(210413)
    values = np.array([[r['agents'][s][metric] for s in systems] for r in rows],dtype=float)
    groups = defaultdict(list)
    for i,r in enumerate(rows):
        groups[r['group']].append(i)
    groups = list(groups.values())
    if cluster:
        totals = np.array([values[ix].sum(0) for ix in groups])
        sizes = np.array(list(map(len,groups)))
        picks = rng.integers(len(groups),size=(TRIALS,len(groups)))
        means = totals[picks].sum(1) / sizes[picks].sum(1)[:,None]
    else:
        means = sum(values[rng.choice(g,(TRIALS,len(g)))].sum(axis=1) for g in groups)/len(rows)
    return values,means


def compare(rows, metric='success', cluster=False, systems=SYSTEMS):
    if not rows: raise ValueError('empty comparison')
    v,b = resample(rows,metric,cluster,systems)
    best = int(v[:,1:].mean(axis=0).argmax()+1)
    delta = v[:,0].mean()-v[:,best].mean()
    gap = b[:,0]-b[:,1:].max(axis=1)
    result = dict(n=len(v),best_opponent=systems[best],gap_pp=pct(delta),gap_ci=ci(gap),
                  relative_pct=pct(delta/v[:,best].mean()) if v[:,best].mean() else None,
                  by_agent={},pairs={})
    for j,s in enumerate(systems):
        col = v[:,j]
        result['by_agent'][s]=dict(score=pct(col.mean()),ci=ci(b[:,j]),correct=int(col.sum()))
        if not j: continue
        diff = v[:,0]-col
        wins,losses,draws=(int(np.count_nonzero(diff==c)) for c in (1,-1,0))
        result['pairs'][s]=dict(wins=wins,losses=losses,ties=draws,
            both_failed=int(((v[:,0]==0)&(col==0)).sum()),
            strict=pct(wins/len(diff)),non_tie=pct(wins/(wins+losses)) if wins+losses else None,
            win_share=pct((wins+draws/2)/len(diff)),ci=ci(.5+(b[:,0]-b[:,j])*.5),
            delta_pp=pct(diff.mean()))
    return result


def decisions(root,pi,out):
    work,lock = plan(root,pi)
    if json.loads((out/'lock.json').read_text())!=lock: raise ValueError('frozen files changed')
    answers=[json.loads(s) for s in (out/'decisions.jsonl').read_text().splitlines()]
    if len(answers)!=len(work): raise ValueError('incomplete paired experiment')
    rows={}
    for (c,s),r in zip(work,answers,strict=True):
        if [r['id'],r['agent'],r['input_hash']]!=[c.name,s,digest(asdict(c.item))]:
            raise ValueError('case mismatch')
        refs=r['refs']
        available={item.ref for item in c.item.records}
        if len(refs)>LIMIT or len(set(refs))!=len(refs) or not set(refs)<=available:
            raise ValueError('invalid source references')
        if not (0<r['input_tokens']<=4096 and 0<=r['output_tokens']<=lock['output_tokens']):
            raise ValueError('invalid usage')
        if s==SYSTEMS[0]:
            index=Evidence(c.item.records)
            if r['pointers']!=[index.pointer(v) for v in refs] or r['replay']!=dict(calls=1,failed=[],log_chain_ok=True):
                raise ValueError('invalid kernel receipts')
        row=rows.setdefault(c.name,dict(id=c.name,group=c.group,suite=c.suite,
                                         target=c.answer,support=c.support,agents={}))
        hit=not c.support or c.support in refs
        choice=letter(r['text'])
        action=choice==c.answer
        row['agents'][s]=dict(choice=choice,action=action,hit=hit,success=action and hit,
                              relaxed=letter(r['text'],True)==c.answer and hit)
    if any(set(r['agents'])!=set(SYSTEMS) for r in rows.values()):
        raise ValueError('missing or duplicated system')
    return list(rows.values()),answers


def memory(out):
    rows=[]
    skipped=json.loads((out/'memory-omissions.json').read_text())
    for line in (out/'memory.jsonl').read_text().splitlines():
        x=json.loads(line)
        g=set(x['support'])
        if not g or set(x['picks'])!=set(SYSTEMS): raise ValueError('unpaired retrieval')
        row=dict(id=x['id'],group=x['cluster'],category=x['category'],agents={})
        for s,p in x['picks'].items():
            if len(p)>5 or len(p)!=len(set(p)): raise ValueError('invalid top 5')
            row['agents'][s]=dict(success=bool(g.intersection(p)),full=g.issubset(p),
                                  coverage=len(g.intersection(p))/len(g))
        rows.append(row)
    if len(rows)+len(skipped)!=1986 or len(set([r['id'] for r in rows]+[r[0] for r in skipped]))!=1986:
        raise ValueError('retrieval cases changed')
    summary=compare(rows,cluster=True)
    summary['omitted']=dict(Counter(reason for _,reason in skipped))
    for s in SYSTEMS:
        for metric in ('coverage','full'):
            summary['by_agent'][s][metric]=pct(np.mean([r['agents'][s][metric] for r in rows]))
    summary['category']=grouped(rows,'category')
    return summary


def grouped(rows, field='group'):
    return {g:dict(n=len(batch),**{s:pct(np.mean([r['agents'][s]['success'] for r in batch])) for s in SYSTEMS})
            for g in sorted(set(r[field] for r in rows)) if (batch:=[r for r in rows if r[field]==g])}


def main(root,pi,out):
    rows,answers=decisions(root,pi,out)
    report={'locomo_retrieval':memory(out)}
    for suite in ('bfcl_route','bbh','updates'):
        batch=[r for r in rows if r['suite']==suite]
        sub=report[suite]=compare(batch)
        sub['groups']=grouped(batch)
        for s in SYSTEMS:
            use=[a for a in answers if a['agent']==s and a['id'] in {r['id'] for r in batch}]
            a=sub['by_agent'][s]
            for m in ['action','relaxed']+(['hit'] if suite=='updates' else []):
                a[m]=pct(np.mean([r['agents'][s][m] for r in batch]))
            a['invalid']=sum(not r['agents'][s]['choice'] for r in batch)
            a['prompt_tokens']=sum(t['input_tokens'] for t in use)
            a['output_tokens']=sum(t['output_tokens'] for t in use)
            a['p50_wall_s']=round(float(np.median([t['wall_s'] for t in use])),3)
            a['p95_wall_s']=round(float(np.quantile([t['wall_s'] for t in use],.95)),3)
    pairs=[p for k in ('bbh','bfcl_route') for p in report[k]['pairs'].values()]
    report['pilot']=dict(public_point=all(p['win_share']>=50 for p in pairs),
        public_lower=all(p['ci'][0]>=50 for p in pairs),
        public_accuracy=all(report[k]['by_agent'][SYSTEMS[0]]['score']>=50 for k in ('bbh','bfcl_route')),
        own_point=report['updates']['gap_pp']>=5,own_lower=report['updates']['gap_ci'][0]>=5,
        formal_market_target=None)
    (out/'graded.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
    (out/'results.json').write_text(json.dumps(report,indent=2)+'\n')
    print(report['pilot'])


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for flag in ('root','pi','out'): p.add_argument(flag,type=Path)
    args=p.parse_args()
    main(args.root,args.pi,args.out)
