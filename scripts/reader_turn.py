"""One public reader offer, followed by an independent decision in a fork of 榆湾 v3."""
import argparse
import json
import re
import shutil
from copy import deepcopy
from pathlib import Path
from threading import Lock

from shared_encounter import RUN, Voice, Kernel, canonical, load, replay_call, sha256, step

BRANCHES = RUN / "branches"
PROMPT = """你是弥川。根据本人的目标、前次经历和乡册当前的实际情况，独立选择下一步。读者是可以提出新版本合印次序的共同编者，但不能替你或枝禾作决定。提议若存在，by=reader 表示读者提出，first 是提议的首页。第一版的历史不能重写。你有权不同意、还价或采取其他可执行行动，不必迁就任何人。只在 options 中逐字选一个。不要预设外界已执行或替别人说话。只在 text 返回 JSON {action,said,why,alternative,belief,next}，said 是你愿意公开写在乡册给读者的一两句话，写清这次选择和考虑，其他字段留给自己的简短判断。总计不超过 350 字。"""
LOCK = Lock()


def store(path, data):
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2)


def initial():
    events = [load(f"event-{n}.json") for n in (1, 2, 3)]
    assert events[0]["after"] == events[1]["before"] and events[1]["after"] == events[2]["before"]
    return events, events[-1]["after"]


def advance(first=None, request_id="control", desk_request=None):
    """No proposal for control. The reader may offer an order, never commit an edition."""
    if first not in (None,"A","B") or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}",request_id):
        raise ValueError("invalid offer")
    folder = BRANCHES / request_id
    seed = load("world.json")
    history, base = initial()
    state = deepcopy(base)
    if first:
        if state["offer"] is not None:
            raise ValueError("open offer")
        state["offer"] = {"by":"reader", "first":first}
    options = step(seed, state, "B")["options"]
    request = dict(parent_version=3, parent_hash=sha256(canonical(base)), before=base,
                   event_id=request_id, actor="reader" if first else None, first=first,
                   state=state, options=options, source=desk_request)
    with LOCK:
        if folder.exists():
            if json.loads((folder/"request.json").read_text()) != request:
                raise ValueError("conflicting offer")
            if (folder/"event.json").is_file():
                return json.loads((folder/"event.json").read_text())
            raise ValueError("response pending")
        folder.mkdir(parents=True)
        store(folder/"request.json", request)
        shutil.copytree(RUN/"B",folder/"B")
    public = {who:dict(name=seed[who]["name"], public=seed[who]["public"]) for who in ("A","B")}
    public_history = [{k:v for k,v in e.items() if k not in ("peer_before","peer_after","peer","choice_hash")}
                      for e in history]
    materials=dict(actor="B",world=seed["world"],object=seed["object"],participants=public,
                   private=seed["B"]["private"],your_previous=[load("choice-2.json")],
                   actual_history=public_history,state=state,options=options)
    kernel=Kernel(folder/"B",Voice("gpt-6.3-astra","medium"))
    ref=kernel.wake([dict(kind="commission",actor="B",text=PROMPT,materials=materials)])
    if not ref or not replay_call(kernel,ref)["derived_ok"]:
        raise RuntimeError("unconfirmed response")
    answer=json.loads(kernel.body.read(f"outbox/{ref}.txt","desk").decode().strip().removeprefix("```json").removesuffix("```"))
    if answer["action"] not in options or not isinstance(answer["said"],str) or not answer["said"].strip():
        raise ValueError("unusable response")
    result=step(seed,state,"B",answer["action"])
    event=dict(event_id=request_id, parent_hash=request["parent_hash"], call_id=ref,
               by=seed["B"]["name"], actor="B", action=answer["action"],said=answer["said"],
               before=state, after=result["state"], outcome=result["consequence"],
               next_options=step(seed,result["state"],"A")["options"])
    store(folder/"event.json",event)
    return event


if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--codex-subscription", action="store_true",required=True)
    ap.parse_args()
    print(advance()["action"])
