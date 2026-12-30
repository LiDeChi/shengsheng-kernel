"""Exercise the existing fast listener and desk against one checked, local public work."""
import argparse
import json
from pathlib import Path
from experience_desk import Subscription
from bridges.listener import listen, experience_turn
from shengsheng.body import canonical, sha256
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all

def target_of(record):
    meta=record["studioWork"]
    if sha256(record["srcdoc"].encode()) != record["provenance"]["program"]:
        raise ValueError("source changed")
    fields=dict(title=record["title"],question=meta["question"],material=meta["material"],
                decision=meta["decision"],html=record["srcdoc"])
    if sha256(canonical(fields))!=meta["digest"]:
        raise ValueError("public item differs from the author's receipt")
    return dict(author_id=record["provenance"]["actor"],author=meta["author"],title=record["title"],
                work_id=record["id"],work_version=meta["edition"],id=record["id"],
                manifest_sha256=meta["digest"],question=meta["question"],material=meta["material"],decision=meta["decision"])


def conversation(folder, target, text, action, key):
    k=Kernel(folder,Subscription("gpt-6.3-astra","medium"),exclusive=True)
    with k.body.writer:
        if not k.body.exists("rules/HEAD"):
            k.init()
        desk=Desk(k)
        desk.bind_workspace("isolated-encounter")
        project="proj-default"
        if (project,key) in desk.receipts:
            raise ValueError("this question was already delivered")
        scope=desk.state(project)
        if any(scope["rules"][channel]["capture"]!="on" for channel in ("interactions","component")):
            raise PermissionError("not captured")
        focus=listen(Subscription("gpt-6-luna","low"),text,target,action)
        print("listener",focus["listener"],flush=True)
        result=experience_turn(desk,dict(requestId=key,mindId=desk.mind_id,version=scope["version"],projectId=project,
            sessionId=target["work_id"],anchored=False,op="turn"),focus)
        check=replay_all(k)
        if not check["calls"] or not check["log_chain_ok"] or check["failed"]:
            raise ValueError("unverified reply")
        return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-subscription",required=True,action="store_true")
    parser.add_argument("record",type=Path)
    parser.add_argument("key")
    parser.add_argument("text")
    parser.add_argument("--event",type=Path)
    args=parser.parse_args()
    target=target_of(json.loads(args.record.read_bytes()))
    if not args.key.isidentifier():
        parser.error("invalid key")
    event=json.loads(args.event.read_bytes()) if args.event else None
    result=conversation(args.record.parent/"conversation",target,args.text,event,args.key)
    with (args.record.parent/(args.key+".answer.json")).open("x") as out:
        json.dump(result,out,ensure_ascii=False,indent=2)
    print(result["manifest"]["callId"],result["content"][:240])
