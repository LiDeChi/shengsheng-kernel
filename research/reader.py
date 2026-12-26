"""A voluntary, offline comprehension check. A human participant sees one randomly selected text."""
import argparse
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
from statistics import mean

BASE=Path(__file__).resolve().parents[1]/'examples/chenyu'
ARTICLES=[BASE/'creator/final.md',BASE/'evaluation/control.md']
QUESTIONS=[
    ('先把 400 美元全部转给乙，乙当天最多能从这笔钱里提取多少现金？',
     ['150 美元','250 美元','400 美元'],1,'转账没有用掉乙的取现额度，但也没有提高它。'),
    ('若还没有付款，怎样能让乙今天拿齐 400 美元现钞？',
     ['甲取 250 美元交给乙，其余转账','甲转账 400 美元，乙分两次各取 200 美元','甲取 150 美元交给乙，再转 250 美元由乙取出'],2,
     '甲还可取 150 美元。乙用自己的 250 美元额度取出转来的部分。'),
    ('只改一个条件。乙这周也已取过 60 美元并花完。两人今天最多能凑出多少现钞？',
     ['340 美元','400 美元','250 美元'],0,'两人剩余的额度分别为 150 和 190 美元。'),
    ('另一笔 600 美元存款一直留到次年 2 月，按文中的折算规则，能确定什么？',
     ['届时一定能拿到 840 比索现金','折算本金为 840 比索，实际购汇能力仍未知','存款可以随时原币提取'],1,
     '折算只确定了本金。实际领款额和能成交的汇价仍须另查。'),
    ('只靠文中两份法令，能否判断支付链断裂有多少应归因于限现？',
     ['能，限现先发生，支付链后断裂','能，政府预计可以转账，所以全与限现无关','不能，政策判断和事后回顾不足以分解不同原因的影响'],2,
     '还需能区分现金短缺、信贷收缩等原因的独立证据。')]
SCENE=('下面是新的假设。2001 年 12 月，甲在银行现有存款 1,000 美元，本周已取过 100 美元并花完。'
       '乙没有存款，本周还没有取过钱。两人各只有一个账户，手头都没有现钞，柜台能按规定足额付现。'
       '甲要付给乙 400 美元，乙今天要用现钞。前三题各自从这里出发。')


def versions():
    return [sha256(p.read_bytes()).hexdigest() for p in ARTICLES]


def trial_id():
    return sha256(json.dumps([versions(),SCENE,QUESTIONS],ensure_ascii=False).encode()).hexdigest()


def article(file):
    html=[]
    for i,line in enumerate(file.read_text().splitlines()):
        if not line: continue
        tag='p' if i else 'h1'
        text=re.sub(r'\[([^]]+)\]\((https://www.argentina.gob.ar/[^)]+)\)',
                    r'<a href="\2" target="_blank" rel="noreferrer">\1</a>',escape(line.removeprefix('# ')))
        html.append(f'<{tag}>{text}</{tag}>')
    return ''.join(html)


def render(dest):
    data=dict(version=trial_id(),hashes=versions(),texts=[article(p) for p in ARTICLES],scene=SCENE,qs=QUESTIONS)
    template=Path(__file__).with_name('reader.html').read_text()
    dest.write_text(template.replace('__TRIAL__',json.dumps(data,ensure_ascii=False).replace('<',r'\u003c')))


def summarize(files):
    """Descriptive only. Participant IDs detect repeated files, not repeated people."""
    seen=set()
    scores=[[],[]]
    for path in files:
        row=json.loads(path.read_text())
        token=row['trial']
        if not re.fullmatch(r'[0-9a-f]{32}',token) or token in seen or row['version']!=trial_id():
            raise ValueError('duplicate, invalid or incompatible submission')
        seen.add(token)
        answers=row['answers']
        if len(answers)!=len(QUESTIONS) or any(type(a) is not int or a not in range(3) for a in answers):
            raise ValueError('incomplete responses')
        arm=versions().index(row['article'])
        scores[arm].append([int(q[2]==a) for q,a in zip(QUESTIONS,answers,strict=True)])
    return {title:dict(n=len(rows),all_five=sum(all(r) for r in rows),
                       transfer_both=sum(all(r[1:3]) for r in rows),
                       correct_by_item=[sum(col) for col in zip(*rows)],
                       mean_correct=mean(map(sum,rows)) if rows else None)
            for title,rows in zip(['final','control'],scores,strict=True)}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--render',type=Path)
    action.add_argument('--score',type=Path,nargs='+')
    args=parser.parse_args()
    if args.render: render(args.render)
    else: print(json.dumps(summarize(args.score),indent=2))
