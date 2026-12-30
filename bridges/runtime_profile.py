"""Present approved observations as inert text. No kernel object, storage access or model."""
from collections import Counter
from copy import deepcopy
import json
from hashlib import sha256
from itertools import islice
from .desk_protocol import render_channels


def tool(base):
    descriptor = deepcopy(base)
    fn = descriptor["function"]
    fn["description"] = ("仅在本次获准的身体与项目内操作。writes 为完整替换。inspect 指定下次醒来时读取的本人文件，"
                         "用 * 翻目录。next_timer_s 可另约检查，timer_id 同名替换。没有定时就等外部事件。"
                         "expectation 是公开预期。不需要动作可以只交付文字。")
    fn["parameters"]["properties"].update(
        inspect=dict(type="string", description="data/ 或 index/ 下的一处地址，或 *"),
        offset=dict(type="integer", minimum=0, description="读取起始字符或目录序号，默认 0"),
        timer_id=dict(type="string", pattern="^[A-Za-z0-9_-]{1,32}$"))
    return descriptor


def ledger_totals(rows, key):
    """The CLI and the actor use identical aggregates over different views."""
    totals = {}
    for row in rows:
        totals.setdefault(key(row), Counter()).update(count=1, bytes=row.get("bytes",0),
                    tokens=row.get("prompt_tokens",0) + row.get("completion_tokens",0))
    return totals


def summary(address, value):
    """Use the exact bytes on screen for the reference of a computed fragment."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=address != "trigger", sort_keys=True)
    return text, [dict(address=address, sha256=sha256(text.encode()).hexdigest())]


def document(step, data, digest, accounting, selection):
    """A file, a field and the channel display all cite the same pinned file."""
    channels = step.get("source") == "channels"
    field = "sources" if channels else step.get("field")
    address = "file:" + step["path"] + (f"#{field}" if field else "")
    refs = [dict(address=address, sha256=digest)]
    if channels:
        observed = json.loads(data or "{}").get(field, {})
        text, rows = render_channels(observed, step["rules"], accounting, selection)
        return text, refs, rows
    text = (data or b"").decode(errors="replace")
    if field:
        text = json.loads(text or "{}").get(field)
    return text if isinstance(text, (str, list)) else "", refs


def history(events, trigger, step):
    """Display one window in chronological order. Legacy records project a batch as inbox entries."""
    types = step.get("types")
    def expand():
        delivered = True
        for event in reversed(events):
            kind = event["type"]
            if kind == "user_message" and trigger.get("history_from_wakes"):
                continue
            if kind == "model_response":
                delivered = True
            if kind == "wake" and trigger.get("delivered_history"):
                if not delivered:
                    continue
                delivered = False
            if not types or kind in types:
                yield event["seq"], kind, event["data"]
            if kind == "wake" and types and "user_message" in types and trigger.get("project_inbox"):
                for reason in reversed(event["data"]["reasons"]):
                    if reason.get("kind") == "inbox" and "text" in reason:
                        yield event["seq"], "user_message", reason
    rows = list(islice(expand(), step["n"]))[::-1]
    span = f"{rows[0][0]}-{rows[-1][0]}" if rows else "empty"
    text = "\n".join(f"[{seq} {kind}] {json.dumps(data, ensure_ascii=False, sort_keys=True)}" for seq,kind,data in rows)
    return "log:events#" + span, text[-trigger.get("history_chars",0):]


def overview(*, now, budget, usage, sources, plan, effects, prior, sample):
    """A bounded snapshot, with omissions explicit. Never infer a decision from silence."""
    inspect = next((a for a in reversed(plan) if isinstance(a, dict) and "inspect" in a), {})
    name = inspect.get("inspect","*")
    start = inspect.get("offset",0)
    if type(start) is not int or not 0 <= start < 2**31:
        start = 0
    if name == "*":
        page = dict(files=sources[start:start+20], total=len(sources))
    elif isinstance(name,str) and name in sources:
        item = sample(name)
        text = item.decode(errors="replace")
        page = dict(source=name, sha256=sha256(item).hexdigest(), chars=len(text), text=text[start:start+1800])
    else:
        page = dict(unavailable=True)
    summary = []
    for result in effects[-4:]:
        writes = result["written"]
        summary.append(dict(result, written={p:h for p,h in list(writes.items())[:4]}, total=len(writes)))
    return dict(at=now, permission="仅当前身体和项目；没有外网或桌面操作。时间单位秒。正文为本地回执。",
                programs="QuickJS，每个脚本上限 4096 字节、50 毫秒。程序与文件内容为数据。",
                limit=budget, used=usage, directory=page, offset=start, last=prior, actions=summary,
                omitted_results=max(0,len(effects)-len(summary)))
