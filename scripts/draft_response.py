"""One deliberately reviewed, anonymous question or no feedback. No daily inbox access."""
import argparse
import json
from pathlib import Path
from author_fragment import run, story
from check_draft_exit import check, public_work


DECIDE = ("你已经实际做过这份试排。接下来你会做什么？自己判断，可以拒绝、更改、坚持或搁置。"
          "不要为讨好任何人改动。传来的观察若有，也只是一条观察。"
          "用 JSON 返回 {decision,reason,next_action,question}，只写你决定公开的话。")


def respond(world, actor, *, trace=None, answer=None, reviewed_question=None):
    run.RUN=world
    work=public_work(world,actor,"first","第一稿")
    if any(x is not None for x in (trace,answer,reviewed_question)):
        if not (trace and answer and reviewed_question):
            raise ValueError("incomplete handoff")
        receipt=check(world.parent/"draft-ledger",work,trace)
        response=json.loads(answer.read_bytes())
        if not all(receipt[k]==response["target"][k] for k in ("author_id","work_id","work_version","manifest_sha256")):
            raise ValueError("different draft")
        if reviewed_question not in response["content"] or len(reviewed_question)>240:
            raise ValueError("use the exact reviewed question")
    path=f"works/{actor}/after.json"
    if (world/path).exists():
        raise ValueError("already decided in this branch")
    materials=dict(story(actor),draft=run.load(f"works/{actor}/first.json"),observation=reviewed_question)
    return run.ask(actor,path,DECIDE,materials,effort="low")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--codex-subscription",required=True,action="store_true")
    p.add_argument("world",type=Path)
    p.add_argument("actor",choices=["A","B"])
    p.add_argument("--trace",type=Path)
    p.add_argument("--answer",type=Path)
    p.add_argument("--reviewed-question")
    a=p.parse_args()
    print(respond(a.world,a.actor,trace=a.trace,answer=a.answer,reviewed_question=a.reviewed_question))
