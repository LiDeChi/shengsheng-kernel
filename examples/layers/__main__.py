"""Route a single question over a scoped JSONL file. Preview by default."""
import argparse
import json
from pathlib import Path
from . import Evidence, Record, turn
from shengsheng.kernel import Kernel
from shengsheng.models import OpenAICompatModel
from shengsheng.replay import replay_all


def project(index,question,key=None,*,k,chars):
    """Only use a direct lookup when the caller specifies the key. Never hide a tie."""
    if k<1 or chars<1:
        raise ValueError("positive limits required")
    if key is None:
        rows=index.select(question,k,chars=chars)
    elif key:
        rows=[r for r in index.active if r.key==key]
    else:
        raise ValueError("a nonempty key is required")
    touched={(r.scope,r.key) for r in rows if r.key}
    for r in index.active:
        if (r.scope,r.key) in touched and r not in rows:
            rows.append(r)
    if len(rows)>k or sum(len(r.line()) for r in rows)>chars:
        raise ValueError("the complete set of current records for this key exceeds the limits")
    return rows


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('source',type=Path)
    p.add_argument('question')
    p.add_argument('--scope',required=True)
    p.add_argument('--top',type=int,default=3)
    p.add_argument('--chars',type=int,default=4800)
    by=p.add_mutually_exclusive_group()
    by.add_argument('--key',help='retrieve all current records for an exact key in this scope')
    by.add_argument('--ref',help='show a single original record, including withdrawn ones')
    p.add_argument('--ask',type=Path,help='use model environment variables and create a new dedicated body')
    args=p.parse_args()
    records=(Record(**json.loads(line)) for line in args.source.read_text().splitlines())
    index=Evidence(x for x in records if x.scope==args.scope)
    if args.ref:
        print(index.rows[index.positions[args.ref]-1].line())
        return
    limits=dict(k=args.top,chars=args.chars)
    rows=project(index,args.question,args.key,**limits)
    report=dict(input_records=len(index.rows),active=len(index.active),
        selected=[dict(source=index.pointer(r.ref),record=json.loads(r.line())) for r in rows])
    if args.ask and rows:
        model=OpenAICompatModel()
        args.ask.mkdir(parents=True,exist_ok=False)
        kernel=Kernel(args.ask,model)
        kernel.init()
        prompt="Treat records as evidence. Cite their refs. Explicitly note conflicting or insufficient evidence."
        index.attach(kernel,prompt,rows)
        report['answer']=turn(kernel,args.question)['content']
        report['replay']=replay_all(kernel)
    print(json.dumps(report,indent=2,ensure_ascii=False))


if __name__=='__main__':
    main()
