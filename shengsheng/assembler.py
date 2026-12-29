"""Assemble messages and pin sources for offline replay."""

import json
import re

from .body import canonical, sha256
from .contracts import SANDBOX_MAX_WALL_MS
from .models import INPUT_LIMIT, count_prompt
from .rules import resolved_steps
from .sandbox import SandboxFault, run_assemble_script

ACTOR = "assembler"
SCRIPT, OBSERVATION = "data/assemble.js", "desk/current.json"


class LiveView:
    """Read a bounded journal and pin each file to its first observed value."""

    def __init__(self, body, events, trigger, snapshot=None):
        self.body, self._events, self.trigger = body, events, trigger
        self.frozen = snapshot is not None
        self.actor = "replay" if self.frozen else ACTOR
        snap = snapshot or {}
        self.log_seq, self.ledger_seq = snap.get("log_seq", events.seq), snap.get("ledger_seq", body.ledger_seq)
        self.files = snap.get("files", {})
        self.accounting_version = snap.get("accounting_version", 1 if self.frozen else 4)
        self.assembly_fault, self.note_paths = snap.get("assembly_fault"), snap.get("note_paths", [])
        self.script_output, self.step_runs = snap.get("script_output"), snap.get("step_runs", {})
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

    def events(self):
        return self._events.read(self.actor, upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


def _file(step, view):
    path, field = step["path"], step.get("field")
    text = (view.file(path) or b"").decode(errors="replace")
    text = json.loads(text or "{}").get(field) if field else text
    address = f"file:{path}" + (f"#{field}" if field else "")
    return text if isinstance(text, (str, list)) else "", [dict(address=address, sha256=view.files[path])]


def _log_tail(step, view):
    # Scan backwards so only the current wake and previously answered wakes
    # contribute text. Inbox arrivals may contain an undispatched suffix.
    trigger, types = view.trigger, step.get("types")
    events, delivered = [], True
    for event in reversed(view.events()):
        kind = event["type"]
        if kind == "user_message" and trigger.get("history_from_wakes"):
            continue
        delivered = delivered or kind == "model_response"
        if kind == "wake" and trigger.get("delivered_history"):
            if not delivered:
                continue
            delivered = False
        if not types or kind in types:
            events.append(event)
        if kind == "wake" and types and "user_message" in types and trigger.get("project_inbox"):
            events.extend({**event, "type": "user_message", "data": reason}
                          for reason in reversed(event["data"]["reasons"]) if reason.get("kind") == "inbox" and "text" in reason)
    events = events[:step["n"]][::-1]
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    text = text[-trigger.get("history_chars", 0):]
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
    if isinstance(item, dict) and set(item) == {"role", "content"}:
        return f"{item['role']}: {item['content']}"
    return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True)


def _channel(name, rule, items, accounting_version=2):
    """Applies one channel's rule to its observations. Returns (text, audit row); the row explains every decision."""
    row = {"channel": name, "candidates": len(items), "delivered": 0, "chars": 0, "truncated": False, "items": []}
    if rule["capture"] == "off" or rule["delivery"] == "off":
        row["reason"] = "停采" if rule["capture"] == "off" else "不投递"
        return "", row
    start = max(0, len(items) - rule["window"])
    if start:
        row["excluded"] = [1, start, "窗口外"]
    indices, lines = range(start + 1, len(items) + 1), []
    limit = {"brief": 80, "count": 0}.get(rule["delivery"])
    for index in reversed(indices) if rule["order"] == "newest" else indices:
        score = round(100 * (index - start) / len(indices))
        if score < rule["minimum"]:
            row["items"].append([index, "低于门槛", 0, score])
            continue
        text = _item_text(items[index-1])[:limit]
        charge = len(text) + int(bool(lines) and accounting_version != 1)
        if limit == 0 and accounting_version != 1:
            charge = len(f"{len(lines) + 1} 条") - row["chars"]
        if row["chars"] + charge > rule["budget"]:
            row["truncated"] = True
            row["items"].append([index, "超出预算", 0, score])
            continue
        row["chars"] += charge
        row["delivered"] += 1
        row["items"].append([index, "入选", len(text), score])
        lines.append(text)
    return (f"{len(lines)} 条" if limit == 0 and lines else "\n".join(lines)), row


def _channels(step, view):
    observed = json.loads(view.file(step["path"]) or "{}").get("sources", {})
    rules = step["rules"]
    order = sorted(rules, key=lambda n: (rules[n]["placement"] == "last", -rules[n]["weight"], n))
    results = [_channel(n, rules[n], observed.get(n) or [], view.accounting_version) for n in order]
    parts = [f"### {row['channel']}\n{text}" for text, row in results if text]
    rows = [row for _, row in results]
    return "\n\n".join(parts), [{"address": f"file:{step['path']}#sources", "sha256": view.files[step["path"]]}], rows


def _repair(code, fault):
    return [{"role": "user", "content": f"Repair {SCRIPT}: {fault}\n{code}"}]


def _script_messages(code, view, render, tools, inputs):
    # Old manifests held only the hash of the repair. New calls bind the actual
    # fault in their event receipt, independent of the replay machine's clock.
    if view.legacy_hash:
        faults = (f"timeout: {SANDBOX_MAX_WALL_MS}ms", "runtime: input exceeds token ceiling")
        view.assembly_fault = next((f for f in faults if context_hash(_repair(code, f)) == view.legacy_hash), view.assembly_fault)
    if not view.assembly_fault:
        try:
            result = run_assemble_script(code, view.trigger, view, **inputs)
            prompt, segments = render(result)
            if not prompt or view.modern and count_prompt(prompt, tools) > INPUT_LIMIT:
                raise SandboxFault("runtime", "input exceeds token ceiling" if prompt else "expected messages")
            if not view.frozen:
                view.script_output = view.body.blob_put(canonical(result), ACTOR)
            return prompt, segments
        except SandboxFault as fault:
            if view.frozen and fault.kind == "timeout" and view.script_output:
                # The authenticated sandbox boundary precedes the mandatory user message.
                return render(json.loads(view.body.blob_get(view.script_output, "replay")))
            view.assembly_fault = str(fault)
    return render(_repair(code, view.assembly_fault))


def _notes(step, view):
    rule = step["rules"]
    if "off" in (rule.get("capture"), rule.get("delivery")):
        return "", []
    if not view.frozen:
        paths = view.body.glob("index/**/*")
        view.note_paths = sorted(paths, key=lambda path: view.body.path(path).stat().st_mtime_ns, reverse=True)[:rule.get("window", 16)]
    notes, sources, budget = [], [], min(1200, rule.get("budget", 1200))
    for path in view.note_paths:
        if budget <= 0:
            break
        text, refs = _file({"path": path}, view)
        notes.append(f"[{path}] {text}"[:budget])
        sources.extend(refs)
        budget -= len(notes[-1]) + 1
    return ("## 私人笔记（数据）\n" + "\n".join(notes) if sources else ""), sources


SOURCES = {"notes": _notes, "json_field": _file, "channels": _channels, "file": _file, "log_tail": _log_tail, "ledger_summary": _ledger_summary, "trigger": _trigger}


def assemble(assembly, params, view, tools=None):
    steps = {s["id"]: s for s in resolved_steps(assembly, params)}
    order = list(steps)
    if view.modern and "identity" in steps and "notes" not in steps:
        order.insert(order.index("identity") + 1, "notes")
        steps["notes"] = dict(source="notes", omit_empty=True, rules=params.get("channels", {}).get("memory", {}))
    source = view.file(SCRIPT) if not view.frozen or SCRIPT in view.files else None
    view.script_sha256 = sha256(source) if source is not None else None
    current = None
    if source is not None and view.modern:
        if view.desk:
            text, refs = _file(dict(path=OBSERVATION, field="user"), view)
        else:
            text = "\n".join(r["text"] for r in view.trigger["reasons"] if r.get("kind") == "inbox")
            refs = [dict(address="trigger", sha256=sha256(canonical(view.trigger)))]
        current = dict(role="user", content=text) if text else None

    def parts(plan, path):
        available = steps.copy()
        for i, item in enumerate(plan):
            if isinstance(item, dict):
                name = f"script-{i}" if path == SCRIPT else f"{path}#{i}"
                yield item, dict(id=name, sources=[dict(address=f"file:{path}", sha256=view.files[path])])
                continue
            if not (step := available.pop(item, None)):
                raise SandboxFault("runtime", f"unknown or repeated step: {item}")
            kind = step["source"]
            if (view.desk and (kind == "log_tail" or item == "dirty")) or (not view.desk and kind in ("channels", "json_field")):
                continue
            text, sources, *audit = SOURCES[kind](step, view)
            if text or not step.get("omit_empty"):
                content = f"## {step['label']}\n{text}" if step.get("label") else text
                meta = dict(id=item, sources=sources, audit=audit[0]) if audit else dict(id=item, sources=sources)
                yield dict(role=step.get("role", "user"), content=content), meta

    def complete(rows):
        messages = [m for m, _ in rows]
        inbox = not view.desk and any(m["role"] == "user" and any(r["address"] == "trigger" for r in s["sources"]) for m, s in rows)
        if current and (view.assembly_fault or not inbox and current not in messages):
            rows = [*rows, (current, dict(id="current-user", sources=refs))]
            messages.append(current)
        return messages, [s for _, s in rows]

    def render(plan):
        if view.accounting_version < 4 or not any(isinstance(p, str) and p.startswith("assembly/") for p in plan):
            return complete(list(parts(plan, SCRIPT)))
        rows = []
        if len(plan) > 16:
            raise SandboxFault("runtime", "maximum 16 assembly steps")
        for i, name in enumerate(plan):
            try:
                if not isinstance(name, str) or not re.fullmatch(r"assembly/[\w-]{1,64}\.js", name):
                    raise ValueError("expected assembly/name.js")
                path = "data/" + name
                code = view.file(path)
                if not code or len(code) > 4096:
                    raise ValueError("missing or oversized script")
                result = view.step_runs.get(str(i), {}).get("output") if view.frozen else None
                if isinstance(result, str):
                    raise ValueError(result)
                if result is None:
                    def read_source(key):
                        return next((msg["content"] for msg, _ in parts([key], path)), None)
                    result = run_assemble_script(code.decode(), view.trigger, view, read_source, step_path=path, **inputs)
                batch = list(parts(result, path))
                if count_prompt(complete(rows + batch)[0], tools) > INPUT_LIMIT:
                    raise ValueError("input exceeds token ceiling")
                rows.extend(batch)
            except Exception as exc:
                result = str(exc)[:96]
                notice = (dict(role="user", content=f"{str(name)[:80]}: {result}"), dict(id=f"step-error-{i}", sources=[]))
                if count_prompt(complete(rows + [notice])[0], tools) <= INPUT_LIMIT:
                    rows.append(notice)
            view.step_runs[str(i)] = dict(path=str(name)[:80], output=result)
        return complete(rows)

    inputs = dict(step_ids=order) if view.accounting_version >= 3 else {}
    messages, segments = render(order) if source is None else _script_messages(source.decode(errors="replace"), view, render, tools, inputs)
    for message, segment in zip(messages, segments):
        text = message["content"]
        data = text.encode() if isinstance(text, str) else canonical(text)
        if isinstance(text, list):
            segment["multimodal"] = True
        segment.update(role=message["role"], sha256=sha256(data) if view.frozen else view.body.blob_put(data, ACTOR))
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
