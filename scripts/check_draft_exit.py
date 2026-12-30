"""Replay the author's source and verify an isolated browser exit via local operations."""
import argparse
import json
from pathlib import Path
from public_fragment import Kernel, public_work
from src.works_promo import PromoRefused, record_draft_exit, verified_events


def check(folder, verified, trace):
    def read(name):
        return json.loads((trace / name).read_bytes())
    event, steps = read("exit.json"), read("path.json")
    k = Kernel(folder, None, evolve=True, exclusive=True)
    with k.body.writer:
        return receive_checked(k,verified,event,steps)

def receive_checked(k,verified,event,steps):
    if not k.body.exists("rules/HEAD"):
        k.init()
    def receive(obj):
        return record_draft_exit(k, verified, obj, steps)
    first = receive(event)
    before = len(verified_events(k))
    again = receive(event)
    assert again["duplicate"] and first["event"] == again["event"]
    for key in ("author_id","work_version","manifest_sha256"):
        try:
            receive({**event,key:"unrelated"})
        except PromoRefused:
            continue
        raise ValueError("accepted a mismatched " + key)
    assert before == len(verified_events(k))
    print("same event after retry, no wrong author/version/digest writes",first["event"])
    return first


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("world",type=Path)
    p.add_argument("actor",choices=["A","B"])
    p.add_argument("trace",type=Path)
    a=p.parse_args()
    root=a.world.parent
    work=public_work(a.world,a.actor,"first","第一稿")
    receipt=check(root/"draft-ledger",work,a.trace)
    out=a.trace/"verified.json"
    if not out.exists():
        out.write_text(json.dumps(receipt,ensure_ascii=False,indent=2))
    assert json.loads(out.read_bytes())["event"]==receipt["event"]
