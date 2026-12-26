"""Scenario adapters. Steering is deterministic. Manuscripts can be live or archived."""
import json
import time
from pathlib import Path

from shengsheng.body import canonical
from shengsheng.models import OpenAICompatModel

from . import perception

HERE = Path(__file__).parent
CREATOR = HERE / "creator"
WORLD = "data/worlds/chenyu/"
PROJECT = "proj-default"
TOOLS = ["pangye_create_component", "pangye_update_component"]
SURFACE = [dict(type="function", function=dict(name=t, parameters={"type":"object"})) for t in TOOLS]
STAGE = "chenyu"
CHOICES = {
    "source_a": ("12 月 · 取现", "1570/2001 第 2、4、5 条。每人在同一家机构所有账户合计，每周最多提取 250 比索或 250 美元现金。境内账户转账另有规定。"),
    "source_b": ("2 月 · 折算", "214/2002 第 2、4、9 条。原有美元存款按 1 比 1.40 折算，银行可依法用比索偿付。另有调整、利息和债券选择。"),
    "checking": ("我在核对", "已记录你在核对材料。需要时可以再点开对照。"),
    "help": ("请帮我对照", "已请求按日期和付款方式对照。"),
    "undo": ("收起对照", "已请求收起本次对照。"),
    "keep": ("保留对照", "保留这份对照。"),
    "continue": ("继续读", "继续阅读。")
}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def install_world(k):
    files = {WORLD+name: (CREATOR/name).read_text() for name in
             ("sources.json", "history.jsonl", "brief.md", "expectations.json")}
    files["data/listener.json"] = json.dumps(dict(brief="只转交本次阅读请求，勿代替作者推断读者的想法。",
                                                pointers=[WORLD+"brief.md#L1-L1"]), ensure_ascii=False)
    # Neither the initial desk nor an unrelated project should receive the whole private journal.
    files["data/assemble.js"] = """return [{role:'user',content:JSON.stringify(trigger.reasons)}]"""
    catalog = {key: dict(type="item", appearance=CHOICES[key][0], spec_path=WORLD+"sources.json",
                         source_work=STAGE, history_pointer=WORLD+"history.jsonl#L"+span)
               for key,span in [("source_a","3-L3"),("source_b","4-L4")]}
    files["data/stages/proj-default/chenyu.json"] = json.dumps(catalog, ensure_ascii=False)
    with k.lock:
        k._evolve({"writes":files}, "designer")


def world_job(k, name, instruction, files):
    job = dict(mode="model", brief=(CREATOR/"brief.md").read_text(),
               pointers=[WORLD+path for path in files], steps=[instruction])
    spec = WORLD + name + ".json"
    with k.lock:
        k._evolve({"writes":{spec:json.dumps(job, ensure_ascii=False)}})
    k.body_run_process(spec, {}, WORLD+name+".md")
    return k.body.read(WORLD+name+".md", "editor").decode()


def present(article, edition, revision=None):
    # No model output becomes executable code.
    program = "const article=" + json.dumps(article) + ", edition=" + json.dumps(edition) + ";\n"
    props = dict(program=program + (HERE/"scene.js").read_text(), interval=1,
                 objects=[dict(object_id=key, kind="item", name=label, roleSummary=info)
                          for key,(label,info) in CHOICES.items()])
    args = dict(instanceId=STAGE, props=props, mode="open")
    if revision:
        return dict(id=edition, name=TOOLS[1], args=dict(args, ifMatch=revision, componentId="env-stage"))
    return dict(id=edition, name=TOOLS[0], args=dict(args, spec=dict(kind="env-stage", name="陈隅 · 危机手记")))


def comparison(key, close=False):
    args = dict(instanceId=key, mode="dock" if close else "open")
    if close:
        return dict(id=key+"-close", name=TOOLS[1], args=dict(args, componentId="agent-steps", props={}))
    steps = [
        dict(title="12 月，限制的是每周提取的现钞", detail=CHOICES["source_a"][1]),
        dict(title="2 月，改变的是银行还钱的币种", detail=CHOICES["source_b"][1]),
        dict(title="还缺什么才能算出损失？", detail="先查实际到账金额、日期和当日能用的购汇价，再与原存款比较。")
    ]
    args.update(spec=dict(kind="agent-steps", name="两道法令的区别"), props=dict(steps=steps))
    return dict(id=key, name=TOOLS[0], args=args)


def reply(text, calls=None, **fields):
    # This adapter has no provider usage receipt. Zero billable calls, not a token estimate.
    return dict(text=text, prompt_tokens=0, completion_tokens=0, tool_calls=calls or [], **fields)


class Listener:
    name = "scenario-listener"

    def complete(self, messages, tools=None):
        if len(messages) != 3 or "共同约稿" not in messages[1]["content"]:
            raise ValueError("listener exceeded or missed its brief")
        return reply("已转交陈隅的阅读请求。", upward_signal=dict(request="read_draft"))


class ReadingDesk:
    """Two separate inputs: a local writer process and the desk's bounded actions."""
    def __init__(self, writer, output):
        self.writer, self.output = writer, output
        self.name = "chenyu-" + writer
        self.log = []

    def manuscript(self, messages):
        name = messages[-1]["content"].split()[0]
        if name not in ("draft", "article", "transfer", "final"):
            raise ValueError("unknown task")
        request = self.output/(name+".request.json")
        write_json(request, messages)
        if name != "draft" and self.writer == "openai":
            return OpenAICompatModel().complete(messages)
        if name != "draft" and self.writer == "exchange":
            # Expose exactly the local-world messages for a separate author session.
            path = self.output/(name+".reply.md")
            print(f"waiting for {path} (request saved in {request})", flush=True)
            deadline = time.monotonic() + 1800
            while not path.is_file():
                if time.monotonic() >= deadline:
                    raise TimeoutError(name)
                time.sleep(.25)
        else:
            path = CREATOR/(name+".md")
        content = path.read_text().strip()
        if not content.startswith("# "):
            raise ValueError("expected Markdown manuscript")
        return reply(content+"\n")

    def complete(self, messages, tools=None):
        if not tools:
            return self.manuscript(messages)
        signals = [r["signal"] for r in json.loads(messages[-1]["content"]) if r["kind"] == "signal"]
        if not signals or any(s.get("project") != PROJECT for s in signals):
            return reply("无本项目请求。")
        available = {t["function"]["name"] for t in tools}
        if not set(TOOLS) <= available:
            raise ValueError("missing desk surface")
        calls = []
        for s in signals:
            if s.get("upward_signal",{}).get("request") == "read_draft":
                calls.append(present(self.k.body.read(WORLD+"draft.md","mind").decode(), "初稿"))
            elif s.get("kind") == "manuscript_ready":
                file = "final.md" if s.get("proofread") else "article.md"
                calls.append(present(self.k.body.read(WORLD+file,"mind").decode(), "修订稿", s["revision"]))
        if any("stage" in s for s in signals):
            d = perception.decide(self.k)
            if d["action"] == "compare":
                calls.append(comparison(d["id"]))
            else:
                history = perception.inspect(self.k)["history"]
                last = history[-1] if history else {}
                if last.get("result") in ("checking", "undo") and last.get("action"):
                    calls.append(comparison(last["action"]["id"], close=True))
        self.log.extend(dict(tool=c["name"], id=c["id"], mode=c["args"]["mode"]) for c in calls)
        return reply("已按本次授权更新书案。" if calls else "维持当前页面。", calls)
