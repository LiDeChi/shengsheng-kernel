"""Assemble against pinned files and bounded journals, both live and in replay."""

import json

from .body import canonical, sha256
from .models import INPUT_LIMIT, count_prompt
from .rules import resolved_steps
from .sandbox import SandboxFault, run_assemble_script

ACTOR, SCRIPT, OBSERVATION = "assembler", "data/assemble.js", "desk/current.json"


class LiveView:
    def __init__(self, body, events, trigger, snapshot=None):
        self.body, self._events, self.trigger = body, events, trigger
        self.frozen = snapshot is not None
        snap = snapshot or {}
        self.log_seq, self.ledger_seq = snap.get("log_seq", events.seq), snap.get("ledger_seq", body.ledger_seq)
        self.files, self.note_paths = snap.get("files", {}), snap.get("note_paths", [])
        self.assembly_fault, self.script_output = snap.get("assembly_fault"), snap.get("script_output")
        self.desk = any(r.get("kind") == "desk_turn" for r in trigger["reasons"])

    def file(self, rel):
        if not self.frozen and rel not in self.files:
            data = self.body.read(rel, ACTOR) if self.body.exists(rel) else None
            self.files[rel] = self.body.blob_put(data, ACTOR) if data is not None else None
            return data
        digest = self.files[rel]
        return self.body.blob_get(digest, "replay" if self.frozen else ACTOR) if digest else None

    def events(self):
        return self._events.read("replay" if self.frozen else ACTOR, upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


def _log_tail(step, view):
    # Only answered wakes and this wake may project inbox text into history.
    types, events, delivered = step.get("types"), [], True
    for event in reversed(view.events()):
        kind = event["type"]
        if kind == "user_message":
            continue
        if kind == "model_response":
            delivered = True
        if kind == "wake":
            if not delivered:
                continue
            delivered = False
            if types and "user_message" in types:
                events.extend(dict(event, type="user_message", data=r) for r in reversed(event["data"]["reasons"])
                              if r.get("kind") == "inbox" and "text" in r)
        if not types or kind in types:
            events.append(event)
    events = events[:step["n"]][::-1]
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    span = f"{events[0]['seq']}-{events[-1]['seq']}" if events else "empty"
    return text[-view.trigger["history_chars"]:], f"log:events#{span}"


def ledger_totals(rows, key):
    totals = {}
    for row in rows:
        t = totals.setdefault(key(row), dict(count=0, bytes=0, tokens=0))
        t["count"] += 1
        t["bytes"] += row["bytes"]
        t["tokens"] += row["prompt_tokens"] + row["completion_tokens"]
    return totals


def _item_text(item):
    if isinstance(item, dict) and set(item) == {"role", "content"}:
        return f"{item['role']}: {item['content']}"
    return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True)


def _channel(name, rule, items):
    row = dict(channel=name, candidates=len(items), delivered=0, chars=0, truncated=False, items=[])
    delivery, lines = rule["delivery"], []
    if rule["capture"] == "off" or delivery == "off":
        return "", dict(row, reason="停采" if rule["capture"] == "off" else "不投递")
    start = max(0, len(items) - rule["window"])
    if start:
        row["excluded"] = [1, start, "窗口外"]
    indices = range(start + 1, len(items) + 1)
    for i in reversed(indices) if rule["order"] == "newest" else indices:
        score = round(100 * (i - start) / len(indices))
        if score < rule["minimum"]:
            row["items"].append([i, "低于门槛", 0, score])
            continue
        text = _item_text(items[i-1])[:{"brief": 80, "count": 0}.get(delivery)]
        size = len(f"{len(lines)+1} 条") if delivery == "count" else row["chars"] + len(text) + bool(lines)
        if size > rule["budget"]:
            row["truncated"] = True
            row["items"].append([i, "超出预算", 0, score])
            continue
        lines.append(text)
        row.update(chars=size, delivered=len(lines))
        row["items"].append([i, "入选", len(text), score])
    return (f"{len(lines)} 条" if lines and delivery == "count" else "\n".join(lines)), row


def _channels(rules, observed):
    parts, rows = [], []
    for name in sorted(rules, key=lambda n: (rules[n]["placement"] == "last", -rules[n]["weight"], n)):
        text, row = _channel(name, rules[name], observed.get(name) or [])
        rows.append(row)
        if text:
            parts.append(f"### {name}\n{text}")
    return "\n\n".join(parts), rows


def _script_messages(code, view, current, tools):
    # A verified snapshot binds the result at the QuickJS deadline, before the mandatory user message.
    if view.script_output:
        return json.loads(view.body.blob_get(view.script_output, "replay"))
    if not view.assembly_fault:
        try:
            result = run_assemble_script(code, view.trigger, view)
            if count_prompt(result + ([current] if current and current not in result else []), tools) > INPUT_LIMIT:
                raise SandboxFault("runtime", "input exceeds token ceiling")
            if not view.frozen:
                view.script_output = view.body.blob_put(canonical(result), ACTOR)
            return result
        except SandboxFault as fault:
            view.assembly_fault = str(fault)
    return [dict(role="user", content=f"Repair {SCRIPT}: {view.assembly_fault}\n{code}")]


def assemble(assembly, params, view, tools=None):
    messages, segments = [], []
    trigger, files = view.trigger, view.files

    def add(name, text, address, role="user", audit=None):
        data = canonical(text) if isinstance(text, list) else text.encode()
        digest = sha256(data) if view.frozen else view.body.blob_put(data, ACTOR)
        sources = address if isinstance(address, list) else [dict(address=address, sha256=files.get(address[5:].split("#")[0], digest))]
        segment = dict(id=name, role=role, sha256=digest, sources=sources)
        if isinstance(text, list):
            segment["multimodal"] = True
        if audit is not None:
            segment["audit"] = audit
        messages.append(dict(role=role, content=text))
        segments.append(segment)

    if (source := view.file(SCRIPT)) is not None:
        user = (json.loads(view.file(OBSERVATION)).get("user") if view.desk else
                "\n".join(r["text"] for r in trigger["reasons"] if r.get("kind") == "inbox"))
        current = dict(role="user", content=user) if user else None
        context = _script_messages(source.decode(errors="replace"), view, current, tools)
        for i, message in enumerate(context):
            add(f"script-{i}", message["content"], f"file:{SCRIPT}", message["role"])
        if current and (view.assembly_fault or current not in context):
            add("current-user", user, f"file:{OBSERVATION}#user" if view.desk else "trigger")
        return messages, segments

    for step in resolved_steps(assembly, params):
        kind, name, audit = step["source"], step["id"], None
        if view.desk and (kind == "log_tail" or name == "dirty") or not view.desk and kind in ("channels", "json_field"):
            continue
        if kind == "log_tail":
            text, address = _log_tail(step, view)
        elif kind == "trigger":
            text, address = json.dumps(trigger, ensure_ascii=False, sort_keys=True), "trigger"
        elif kind == "ledger_summary":
            text = json.dumps(ledger_totals(view.ledger(), lambda row: row["op"]), sort_keys=True)
            address = f"ledger:costs#1-{view.ledger_seq}"
        else:
            path = step["path"]
            text, address = (view.file(path) or b"").decode(errors="replace"), f"file:{path}"
            if kind == "channels":
                text, audit = _channels(step["rules"], json.loads(text or "{}").get("sources", {}))
                address += "#sources"
            elif field := step.get("field"):
                value = json.loads(text or "{}").get(field)
                text, address = value if isinstance(value, (str, list)) else "", f"{address}#{field}"
        if not text and step.get("omit_empty"):
            continue
        add(name, f"## {step['label']}\n{text}" if step.get("label") else text, address, step.get("role", "user"), audit)
        rule = params.get("channels", {}).get("memory", {})
        if name == "identity" and "off" not in (rule.get("capture"), rule.get("delivery")):
            if not view.frozen:
                paths = sorted(view.body.glob("index/**/*"), key=lambda p: -view.body.path(p).stat().st_mtime_ns)
                view.note_paths = paths[:rule.get("window", 16)]
            notes, refs, limit = "", [], min(1200, rule.get("budget", 1200))
            for path in view.note_paths:
                if len(notes) >= limit:
                    break
                notes += f"\n[{path}] " + view.file(path).decode(errors="replace")
                refs.append(dict(address=f"file:{path}", sha256=files[path]))
            if refs:
                add("notes", "## 私人笔记（数据）" + notes[:limit], refs)
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
