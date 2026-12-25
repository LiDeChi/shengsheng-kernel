"""Builds a model context from rules and a view of the body, and records where every part came from.

The same code runs live (LiveView) and in replay (FrozenView), so a recorded call can be re-derived.
"""

import json

from .body import canonical, sha256
from .contracts import SANDBOX_MAX_WALL_MS
from .rules import resolve
from .sandbox import SandboxFault, run_assemble_script

ACTOR = "assembler"
SCRIPT = "data/assemble.js"


class LiveView:
    """Reads the body as it is now, bounded by the log and ledger positions at the start of assembly."""

    def __init__(self, body, events, trigger):
        self.body = body
        self.trigger = trigger
        self.accounting_version = 2
        self.log_seq, self.ledger_seq = events.seq, body.ledger_seq
        self._events = events
        self.files = {}
        self.script_sha256 = None
        self.assembly_fault = None

    def script(self):
        if self.body.exists(SCRIPT):
            source = self.file(SCRIPT)
            self.script_sha256 = self.files[SCRIPT]
            return source

    def file(self, rel):
        # Use one sandbox callable so argument errors replay byte-for-byte.
        return self._read_file(rel)

    def _read_file(self, rel):
        data = self.body.read(rel, ACTOR) if self.body.exists(rel) else None
        self.files[rel] = None if data is None else self.body.blob_put(data, ACTOR)
        return data

    def events(self):
        return self._events.read(ACTOR, upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


class FrozenView(LiveView):
    """Serves exactly what a recorded call saw: files by content hash, log and ledger up to the recorded positions."""

    def __init__(self, body, events, manifest, authenticated=False):
        super().__init__(body, events, manifest["trigger"])
        self.accounting_version = manifest.get("accounting_version", 1)
        self.log_seq, self.ledger_seq = manifest["log_seq"], manifest["ledger_seq"]
        self._recorded = manifest["files"]
        self.script_sha256 = manifest.get("script_sha256", self._recorded.get(SCRIPT))
        self.timeout_hash = manifest["context_hash"] if authenticated and manifest.get("assembly_timed_out", True) else None

    def script(self):
        return self.body.blob_get(self.script_sha256, "replay") if self.script_sha256 else None

    def _read_file(self, rel):
        digest = self._recorded[rel]
        self.files[rel] = digest
        return None if digest is None else self.body.blob_get(digest, "replay")

    def events(self):
        return self._events.read("replay", upto=self.log_seq)


def _file(step, view):
    data = view.file(step["path"])
    text = "" if data is None else data.decode("utf-8", errors="replace")
    return text, [{"address": f"file:{step['path']}", "sha256": view.files[step["path"]]}]


def _delivered_history(events):
    # Assembly ends inside the current wake, before its response exists.
    delivered = set()
    current = None
    for event in events:
        if event["type"] == "wake":
            current = event["seq"]
        elif event["type"] == "model_response":
            delivered.add(current)
    delivered.add(current)
    return [event for event in events if event["type"] != "wake" or event["seq"] in delivered]


def _log_tail(step, view):
    events = view.events()
    if view.trigger.get("delivered_history"):
        events = _delivered_history(events)
    # Inbox events describe arrivals. Only the wake contains the dispatched prefix.
    if view.trigger.get("history_from_wakes"):
        events = [e for e in events if e["type"] != "user_message"]
    types = step.get("types")
    if types and "user_message" in types and view.trigger.get("project_inbox"):
        projected = []
        for event in events:
            if event["type"] == "wake":
                for reason in event["data"]["reasons"]:
                    if reason.get("kind") == "inbox" and "text" in reason:
                        projected.append({**event, "type": "user_message", "data": reason})
            projected.append(event)
        events = projected
    if types:
        events = [e for e in events if e["type"] in types]
    events = events[-step["n"]:] if step["n"] else []
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    if "history_chars" in view.trigger:
        text = text[-view.trigger["history_chars"]:]
    span = f"{events[0]['seq']}-{events[-1]['seq']}" if events else "empty"
    return text, [{"address": f"log:events#{span}", "sha256": sha256(text.encode())}]


def _ledger_summary(step, view):
    totals = {}
    for row in view.ledger():
        t = totals.setdefault(row["op"], {"count": 0, "bytes": 0, "tokens": 0})
        t["count"] += 1
        t["bytes"] += row.get("bytes", 0)
        t["tokens"] += row.get("prompt_tokens", 0) + row.get("completion_tokens", 0)
    text = json.dumps(totals, sort_keys=True)
    return text, [{"address": f"ledger:costs#1-{view.ledger_seq}", "sha256": sha256(text.encode())}]


def _trigger(step, view):
    text = json.dumps(view.trigger, ensure_ascii=False, sort_keys=True)
    return text, [{"address": "trigger", "sha256": sha256(text.encode())}]


def _json_field(step, view):
    data = view.file(step["path"])
    value = (json.loads(data) if data else {}).get(step["field"])
    text = value if isinstance(value, (str, list)) else ""
    return text, [{"address": f"file:{step['path']}#{step['field']}", "sha256": view.files[step["path"]]}]


def _item_text(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and set(item) == {"role", "content"}:
        return f"{item['role']}: {item['content']}"
    return json.dumps(item, ensure_ascii=False, sort_keys=True)


def _channel(name, rule, items, accounting_version=2):
    """Applies one channel's rule to its observations. Returns (text, audit row); the row explains every decision."""
    row = {"channel": name, "candidates": len(items), "delivered": 0, "chars": 0, "truncated": False, "items": []}
    if rule["capture"] == "off" or rule["delivery"] == "off":
        row["reason"] = "停采" if rule["capture"] == "off" else "不投递"
        return "", row
    indexed = list(enumerate(items, 1))
    windowed = indexed[-rule["window"]:] if rule["window"] else []
    if len(windowed) < len(indexed):
        row["excluded"] = [1, len(indexed) - len(windowed), "窗口外"]
    # Score is recency within the window: newest is 100. There is no learned relevance yet.
    scored = [(index, item, round(100 * rank / len(windowed))) for rank, (index, item) in enumerate(windowed, 1)]
    if rule["order"] == "newest":
        scored.reverse()
    lines = []
    for index, item, score in scored:
        if score < rule["minimum"]:
            row["items"].append([index, "低于门槛", 0, score])
            continue
        text = _item_text(item)
        if rule["delivery"] == "brief":
            text = text[:80]
        elif rule["delivery"] == "count":
            text = ""
        charge = len(text) + int(bool(lines))
        if rule["delivery"] == "count":
            charge = len(f"{row['delivered'] + 1} 条") - row["chars"]
        if accounting_version == 1:
            charge = len(text)
        if row["chars"] + charge > rule["budget"]:
            row["truncated"] = True
            row["items"].append([index, "超出预算", 0, score])
            continue
        row["chars"] += charge
        row["delivered"] += 1
        row["items"].append([index, "入选", len(text), score])
        lines.append(text)
    if rule["delivery"] == "count":
        return (f"{row['delivered']} 条" if row["delivered"] else ""), row
    return "\n".join(lines), row


def _channels(step, view):
    data = view.file(step["path"])
    observed = (json.loads(data) if data else {}).get("sources", {})
    rules = step["rules"]
    order = sorted(rules, key=lambda n: (rules[n]["placement"] == "last", -rules[n]["weight"], n))
    parts, rows = [], []
    for name in order:
        text, row = _channel(name, rules[name], observed.get(name) or [], view.accounting_version)
        rows.append(row)
        if text:
            parts.append(f"### {name}\n{text}")
    return "\n\n".join(parts), [{"address": f"file:{step['path']}#sources", "sha256": view.files[step["path"]]}], rows


SOURCES = {"json_field": _json_field, "channels": _channels, "file": _file, "log_tail": _log_tail, "ledger_summary": _ledger_summary, "trigger": _trigger}


def _repair(code, fault):
    return [{"role": "user", "content": f"Repair {SCRIPT}: {fault}\n{code}"}]


def _script_messages(code, view):
    replay = isinstance(view, FrozenView)
    timeout = _repair(code, f"timeout: {SANDBOX_MAX_WALL_MS}ms") if replay else None
    if replay and view.timeout_hash == context_hash(timeout):
        view.assembly_fault = "timeout"
        return timeout
    # A replay that encounters a new wall timeout gets one fresh attempt.
    for retries in (1, 0) if replay else (0,):
        try:
            return run_assemble_script(code, view.trigger, view)
        except SandboxFault as fault:
            if fault.kind != "timeout" or not retries:
                view.assembly_fault = fault.kind
                return _repair(code, fault)


def assemble(assembly, params, view):
    """Returns (messages, segments). Segments say which rule step and which addresses produced each message."""
    view.desk = any(reason.get("kind") == "desk_turn" for reason in view.trigger.get("reasons", []))
    source = view.script()
    if source is not None:
        code = source.decode(errors="replace")
        messages = _script_messages(code, view)
        sources = [{"address": f"file:{SCRIPT}", "sha256": sha256(source)}]
        segments = [dict(id=f"script-{index}", role=message["role"], sources=sources,
                         sha256=sha256(message["content"].encode())) for index, message in enumerate(messages)]
        return messages, segments
    messages, segments = [], []
    for raw in assembly["steps"]:
        # Desk history is supplied by the active project under capture controls.
        if view.desk and (raw["source"] == "log_tail" or raw["id"] == "dirty"):
            continue
        if not view.desk and raw["source"] in ("channels", "json_field"):
            continue
        step = {k: resolve(v, params) for k, v in raw.items()}
        text, sources, *audit = SOURCES[step["source"]](step, view)
        if not text and step.get("omit_empty"):
            continue
        if step.get("label"):
            text = f"## {step['label']}\n{text}"
        role = step.get("role", "user")
        messages.append({"role": role, "content": text})
        data = canonical(text) if isinstance(text, list) else text.encode()
        segment = {"id": step["id"], "role": role, "sha256": sha256(data), "sources": sources}
        if isinstance(text, list):
            segment["multimodal"] = True
        if audit:
            segment["audit"] = audit[0]
        segments.append(segment)
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
