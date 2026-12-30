"""Bind the current world's public leaves to Freestyle's existing native paper tools."""
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shengsheng.body import canonical, sha256
from shengsheng.desk import make_server, write_link
from shengsheng.kernel import Kernel
from reader_turn import BRANCHES, advance, initial, load

HOME = ROOT / ".telemetry/native-desk"


def effect(text, names):
    return re.sub(r"[AB]", lambda m: names[m[0]], text)


def existing(state, base):
    """Only a reader's own versioned proposal can supply a matching public receipt."""
    parent = sha256(canonical(state))
    receipts = {}
    component = None
    for path in sorted(BRANCHES.glob("*/event.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
        request = json.loads(path.with_name("request.json").read_bytes())
        source = request.get("source")
        if not source or request.get("actor") != "reader":
            continue
        event = json.loads(path.read_bytes())
        key = request["first"]
        if (request["parent_version"] != base or event["parent_hash"] != parent
                or request["parent_hash"] != parent or source["base"] != base
                or request["before"] != state or event["before"] != request["state"]
                or event["before"]["offer"] != {"by":"reader", "first":key}
                or key != source["first"] or event["event_id"] != source["event_id"]
                or event["event_id"] != path.parent.name):
            continue
        if component is None:
            component = source["id"]
        if source["id"] == component:
            receipts.setdefault(key, event)
    return component or "folio-" + parent[:16], receipts


class Book:
    """The only external action is an explicitly submitted new order. Replays are local."""
    def __init__(self):
        self.seed = load("world.json")
        self.events, self.state = initial()
        self.base = self.events[-1]["version"]
        self.name = self.seed["object"].split("的")[0]
        self.names = {key:self.seed[key]["name"] for key in self.state["pages"]}
        self.id, _ = existing(self.state, self.base)

    def account(self):
        steps = [dict(title=e["by"]+" · "+e["action"],
                      detail="「"+e["said"]+"」　"+effect(e["outcome"], self.names),
                      status="done") for e in self.events]
        return dict(title=self.seed["object"], summary=self.seed["title"], steps=steps)

    def offer(self, messages):
        with self.kernel.lock:
            active = self.kernel.active
            if not active or active[0].get("sessionId") != "yuwan-editor":
                return None
            request = self.kernel.body.read_json("desk/current.json","desk")
            rid = active[0]["request"]
        items = request["sources"].get("interactions",[])
        if len(items) != 1 or not isinstance(items[0],dict):
            raise ValueError("缺少活页提议")
        first = items[0].get("first")
        event = dict(name="interactions",kind="yuwan_offer",id=self.id,base=self.base,
                     first=first,event_id=rid)
        if (first not in self.names or items[0]!=event or request["requestId"]!=rid
                or request["user"]!="提议"+self.names[first]+"先讲"
                or not any(json.dumps(event,ensure_ascii=False,sort_keys=True) in m["content"]
                           for m in messages if isinstance(m["content"],str))):
            raise ValueError("未投递或不匹配的提议")
        _, receipts = existing(self.state, self.base)
        result = receipts.get(first)
        if result is None:
            if "--replay-only" in sys.argv:
                return "没有这项提议的历史回执，回放模式未发送新请求。"
            result = advance(first, rid, event)
            prefix = ""
        else:
            prefix = "已有回执回放\n"
        return prefix + f'{result["by"]} · {result["action"]}\n「{result["said"]}」\n{effect(result["outcome"], self.names)}'

    def complete(self,messages,tools=None):
        response = dict(prompt_tokens=0, completion_tokens=0, tool_calls=[])
        query=messages[-1]["content"]
        allowed={tool["function"]["name"] for tool in tools or []}
        answer = self.offer(messages)
        if answer:
            response["text"]=answer
        elif (isinstance(query,str) and any(name in query for name in (self.name,self.seed["title"],self.seed["object"]))
              and "pangye_create_component" in allowed):
            props = self.account()
            args=dict(instanceId=self.id,spec=dict(kind="agent-steps",name=props["title"]),
                      props=props,mode="open",layout="wide")
            response["text"]="《"+self.seed["title"]+"》"
            response["tool_calls"]=[dict(id="open-"+self.id,name="pangye_create_component",args=args)]
        else:
            response["text"]="输入「打开"+self.name+"」查看两张活页。"
        return response


if __name__ == "__main__":
    book=Book()
    book.kernel=kernel=Kernel(HOME/"body",book)
    with make_server(kernel,port=0) as server:
        write_link(HOME/"desk.link",server.server_port,server.token)
        print("Paired with native Freestyle",flush=True)
        server.serve_forever()
