"""Generate four anonymous packets for the final article. Do not show the order key to judges."""
import json
import random
from pathlib import Path
from hashlib import sha256
import sys

ROLES=['普通读者','史料核对','因果反方','叙事编辑']
CRITERIA=['能否复述故事中的决定并把机制用到另一笔账','事实、假设、证据来源和不确定性能否一一对应',
          '能否经受改变条件的反例检验，有无把推测当成因果结论','能否从一个人的疑问出发，持续写清楚这场危机']


def prepare(out):
    base=Path(__file__).resolve().parents[1]/'examples/chenyu'
    a=base/'creator'
    files={'final':a/'final.md','control':base/'evaluation/control.md'}
    briefing=(a/'brief.md').read_text()
    evidence=json.loads((a/'sources.json').read_text())
    plan={'roles':ROLES,'criteria':CRITERIA,'sha256':{k:sha256(p.read_bytes()).hexdigest() for k,p in files.items()},
          'orders':{},'packets':{}}
    orders=[['final','control'],['control','final']]*2
    random.Random('final-chenyu-3').shuffle(orders)
    out.mkdir(parents=True,exist_ok=False)
    for i,(role,criterion,order) in enumerate(zip(ROLES,CRITERIA,orders,strict=True),1):
        packet=dict(审稿视角=role,重点=criterion,共同约稿=briefing,史料摘记=evidence,
                    甲=files[order[0]].read_text(),乙=files[order[1]].read_text())
        raw=json.dumps(packet,ensure_ascii=False,indent=2).encode()
        (out/f'packet-{i}.json').write_bytes(raw)
        plan['orders'][role]=order
        plan['packets'][role]=sha256(raw).hexdigest()
    (out/'key.json').write_text(json.dumps(plan,ensure_ascii=False,indent=2)+'\n')


def score(out):
    key=json.loads((out/'key.json').read_text())
    grades=[]
    totals={'final':0,'control':0,'tie':0}
    for i,role in enumerate(ROLES,1):
        raw=(out/f'packet-{i}.json').read_bytes()
        if sha256(raw).hexdigest()!=key['packets'][role]: raise ValueError('changed packet')
        packet=json.loads(raw)
        review=json.loads((out/f'review-{i}.json').read_text())
        if packet['审稿视角']!=role: raise ValueError('wrong role')
        for j,name in enumerate(key['orders'][role]):
            if sha256(packet['甲乙'[j]].encode()).hexdigest()!=key['sha256'][name]:
                raise ValueError('blind order mismatch')
        pick=review['选择']
        win='tie' if pick=='平' else key['orders'][role][['甲','乙'].index(pick)]
        if not all(review.get(k) for k in ('甲','乙','检验','理由')): raise ValueError('incomplete review')
        grades.append(dict(role=role,order=key['orders'][role],preference=win,review=review))
        totals[win]+=1
    data=dict(sha256=key['sha256'],votes=totals,grades=grades,independent_article_pairs=1,
              human_comprehension=None,revision_budgets_equal=False)
    (out/'votes.json').write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    print(totals)


if __name__=='__main__':
    {'prepare':prepare,'score':score}[sys.argv[1]](Path(sys.argv[2]))
