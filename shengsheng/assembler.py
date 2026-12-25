"""Builds a model context from rules and a view of the body, and records where every part came from.

Replay bounds the same view to the recorded journal positions and file hashes.
"""

import json

from .body import canonical, sha256
from .contracts import SANDBOX_MAX_WALL_MS
from .models import INPUT_LIMIT, count_prompt
from .rules import resolved_steps
from .sandbox import SandboxFault, run_assemble_script

ACTOR = "assembler"
SCRIPT = "data/assemble.js"
OBSERVATION = "desk/current.json"


class LiveView:
    """Read a bounded journal and pin each file to its first observed value."""

    def __init__(self, body, events, trigger, snapshot=None):
        self.body, self._events, self.trigger = body, events, trigger
        self.frozen = snapshot is not None
        self.actor = "replay" if self.frozen else ACTOR
        snap = snapshot or {}
        self.log_seq, self.ledger_seq = snap.get("log_seq", events.seq), snap.get("ledger_seq", body.ledger_seq)
        self.files = snap.get("files", {})
        self.accounting_version = snap.get("accounting_version", 1 if self.frozen else 2)
        self.script_sha256 = snap.get("script_sha256", self.files.get(SCRIPT))
        self.assembly_fault, self.note_paths = snap.get("assembly_fault"), snap.get("note_paths", [])
        self.script_output = snap.get("script_output")
        self.modern = trigger.get("runtime") == 2
        self.legacy_hash = snap.get("context_hash") if not self.modern else None
        self.desk = any(r.get("kind") == "desk_turn" for r in trigger.get("reasons", []))

    def file(self, rel):
        if self.frozen or rel in self.files:
            digest = self.files[rel]
            return self.body.blob_get(digest, self.actor) if digest else None
        data = self.body.read(rel, ACTOR) if self.body.exists(rel) else None
        self.files[rel] = self.body.blob_put(data, ACTOR) if data is not None else None
        return data

    def script(self):
        if self.frozen:
            return self.body.blob_get(self.script_sha256, self.actor) if self.script_sha256 else None
        if self.body.exists(SCRIPT):
            code = self.file(SCRIPT)
            self.script_sha256 = self.files[SCRIPT]
            return code

    def events(self):
        return self._events.read(self.actor, upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


def _file(step, view):
    path, field = step["path"], step.get("field")
    data = view.file(path)
    text = data.decode(errors="replace") if data else ""
    if field:
        text = json.loads(text or "{}").get(field)
        if not isinstance(text, (str, list)):
            text = ""
    address = f"file:{path}" + (f"#{field}" if field else "")
    return text, [{"address": address, "sha256": view.files[path]}]


def _log_tail(step, view):
    # Scan backwards so only the current wake and previously answered wakes
    # contribute text. Inbox arrivals may contain an undispatched suffix.
    trigger, types = view.trigger, step.get("types")
    events, delivered = [], True
    for event in reversed(view.events()):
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
            events.append(event)
        if kind == "wake" and types and "user_message" in types and trigger.get("project_inbox"):
            events.extend({**event, "type": "user_message", "data": reason}
                          for reason in reversed(event["data"]["reasons"]) if reason.get("kind") == "inbox" and "text" in reason)
    events.reverse()
    events = events[-step["n"]:] if step["n"] else []
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    if "history_chars" in view.trigger:
        text = text[-view.trigger["history_chars"]:]
    span = f"{events[0]['seq']}-{events[-1]['seq']}" if events else "empty"
    return text, [{"address": f"log:events#{span}", "sha256": sha256(text.encode())}]


def ledger_totals(rows, key):
    totals = {}
    for row in rows:
        t = totals.setdefault(key(row), {"count": 0, "bytes": 0, "tokens": 0})
        t["count"] += 1
        t["bytes"] += row.get("bytes", 0)
        t["tokens"] += row.get("prompt_tokens", 0) + row.get("completion_tokens", 0)
    return totals


def _ledger_summary(step, view):
    text = json.dumps(ledger_totals(view.ledger(), lambda row: row["op"]), sort_keys=True)
    return text, [{"address": f"ledger:costs#1-{view.ledger_seq}", "sha256": sha256(text.encode())}]


def _trigger(step, view):
    text = json.dumps(view.trigger, ensure_ascii=False, sort_keys=True)
    return text, [{"address": "trigger", "sha256": sha256(text.encode())}]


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
    start = max(0, len(items) - rule["window"])
    if start:
        row["excluded"] = [1, start, "窗口外"]
    indices = range(start + 1, len(items) + 1)
    lines = []
    for index in reversed(indices) if rule["order"] == "newest" else indices:
        score = round(100 * (index - start) / len(indices))
        if score < rule["minimum"]:
            row["items"].append([index, "低于门槛", 0, score])
            continue
        text = _item_text(items[index-1])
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


SOURCES = {"json_field": _file, "channels": _channels, "file": _file, "log_tail": _log_tail, "ledger_summary": _ledger_summary, "trigger": _trigger}


def _repair(code, fault):
    return [{"role": "user", "content": f"Repair {SCRIPT}: {fault}\n{code}"}]


def _script_messages(code, view, current, tools):
    # Old manifests held only the hash of the repair. New calls bind the actual
    # fault in their event receipt, independent of the replay machine's clock.
    if view.legacy_hash:
        for fault in (f"timeout: {SANDBOX_MAX_WALL_MS}ms", "runtime: input exceeds token ceiling"):
            if view.legacy_hash == context_hash(_repair(code, fault)):
                view.assembly_fault = fault
    if view.assembly_fault:
        return _repair(code, view.assembly_fault)
    for retry in (True, False) if view.frozen else (False,):
        try:
            result = run_assemble_script(code, view.trigger, view)
            prompt = result + [current] if current and current not in result else result
            if view.modern and count_prompt(prompt, tools) > INPUT_LIMIT:
                raise SandboxFault("runtime", "input exceeds token ceiling")
            if not view.frozen:
                view.script_output = view.body.blob_put(canonical(result), ACTOR)
            return result
        except SandboxFault as fault:
            if retry and fault.kind == "timeout":
                continue
            if view.frozen and fault.kind == "timeout" and view.script_output:
                # The authenticated sandbox boundary precedes the mandatory user message.
                return json.loads(view.body.blob_get(view.script_output, "replay"))
            view.assembly_fault = str(fault)
    return _repair(code, view.assembly_fault)


def _notes(view, rule):
    if not view.frozen:
        paths = view.body.glob("index/**/*")
        view.note_paths = sorted(paths, key=lambda path: view.body.path(path).stat().st_mtime_ns, reverse=True)[:rule.get("window", 16)]
    notes, sources = [], []
    budget = min(1200, rule.get("budget", 1200))
    for path in view.note_paths:
        if budget <= 0:
            break
        text, refs = _file({"path": path}, view)
        line = f"[{path}] {text}"[:budget]
        notes.append(line)
        sources.extend(refs)
        budget -= len(line) + 1
    return "## 私人笔记（数据）\n" + "\n".join(notes), sources


def assemble(assembly, params, view, tools=None):
    messages, segments = [], []

    def add(name, message, sources, audit=None):
        text = message["content"]
        data = canonical(text) if isinstance(text, list) else text.encode()
        digest = sha256(data) if view.frozen else view.body.blob_put(data, ACTOR)
        segment = dict(id=name, role=message["role"], sha256=digest, sources=sources)
        if isinstance(text, list):
            segment["multimodal"] = True
        if audit is not None:
            segment["audit"] = audit
        messages.append(message)
        segments.append(segment)

    source = view.script()
    if source is not None:
        current = None
        if view.modern:
            if view.desk:
                text, refs = _file(dict(path=OBSERVATION, field="user"), view)
            else:
                text = "\n".join(r["text"] for r in view.trigger["reasons"] if r.get("kind") == "inbox")
                refs = [{"address": "trigger", "sha256": sha256(canonical(view.trigger))}]
            if text:
                current = dict(role="user", content=text)
        context = _script_messages(source.decode(errors="replace"), view, current, tools)
        for i, message in enumerate(context):
            add(f"script-{i}", message, [{"address": f"file:{SCRIPT}", "sha256": sha256(source)}])
        if current and (view.assembly_fault or current not in context):
            add("current-user", current, refs)
        return messages, segments

    for step in resolved_steps(assembly, params):
        if view.desk and (step["source"] == "log_tail" or step["id"] == "dirty"):
            continue
        if not view.desk and step["source"] in ("channels", "json_field"):
            continue
        text, sources, *audit = SOURCES[step["source"]](step, view)
        if not text and step.get("omit_empty"):
            continue
        if step.get("label"):
            text = f"## {step['label']}\n{text}"
        add(step["id"], dict(role=step.get("role", "user"), content=text), sources, *audit)
        if view.modern and step["id"] == "identity":
            rule = params.get("channels", {}).get("memory", {})
            if rule.get("capture") != "off" and rule.get("delivery") != "off":
                text, sources = _notes(view, rule)
                if sources:
                    add("notes", dict(role="user", content=text), sources)
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
