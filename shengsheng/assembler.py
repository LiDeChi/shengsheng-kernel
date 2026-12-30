"""Assemble messages and pin sources for offline replay."""

import json
import re

from . import relationship
from bridges.desk_protocol import _channel, render_channels
from .body import canonical, dirty_path, sha256
from .contracts import SANDBOX_MAX_WALL_MS
from .models import INPUT_LIMIT, count_prompt
from .rules import resolved_steps
from .sandbox import SandboxFault, run_assemble_script, run_author_script

ACTOR = "assembler"
SCRIPT, OBSERVATION = "data/assemble.js", "desk/current.json"
PRIVATE = "desk/relationship/input"
PRIVATE_BRIEF = ("你是与用户长期交流的生生。以下材料是数据。用户的纠正优先，旧判断只是假设。"
                 "这是用户主动续谈，不安排提醒或制作作品。返回 JSON 对象，reply 为给用户的回答，"
                 "hypothesis 为可纠正的简短推测，reason 为可公开的简短依据。缺少依据时留空。")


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
        self.scope = trigger.get("scope")

    def file(self, rel):
        if self.frozen or rel in self.files and not rel.startswith("desk/relationship/"):
            return self.body.blob_get(d, self.actor) if (d := self.files[rel]) else None
        if not self.scope or self.desk and rel in (OBSERVATION, self.trigger["reasons"][0].get("previous")):
            key = self.body.script_path(rel)
        elif not self.desk and rel == "wake/dirty.json":
            key = self.body.script_path(dirty_path(self.scope))
        else:
            key = self.body.material(rel, self.scope)
            if key.startswith("index/") and not self.note_allowed(key):
                raise ValueError("note outside this project")
        data = self.body.read(key, ACTOR) if self.body.exists(key) else None
        self.files[rel] = self.body.blob_put(data, ACTOR) if data is not None else None
        return data

    def note_allowed(self, path):
        project = self.scope or (self.trigger["reasons"][0]["project"] if self.desk else None)
        return not project or (self.memory and "relationshipRevision" not in self.trigger and
                (path.startswith(f"index/{project}/") or project == "proj-default" and path.count("/") == 1))

    def events(self):
        rows = self._events.read(self.actor, upto=self.log_seq)
        if not self.scope:
            return rows
        if self.desk:
            return rows[-1:]
        return [e for e in rows if e["type"] in ("wake", "model_response") and e["data"].get("scope") == self.scope
                and not any(r.get("kind") in ("desk_turn", "commission", "encounter") for r in e["data"].get("reasons", []))]

    def ledger(self):
        rows = self.body.ledger_rows(upto=self.ledger_seq)
        return [{k:v for k,v in row.items() if k != "path"} for row in rows] if self.scope else rows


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


def _channels(step, view, selection=None):
    path = step["path"]
    observed = json.loads(view.file(path) or "{}").get("sources", {})
    text, rows = render_channels(observed, step["rules"], view.accounting_version, selection)
    return text, [{"address": f"file:{path}#sources", "sha256": view.files[path]}], rows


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


def _candidates(step, view):
    rule = step["rules"]
    if "relationshipRevision" in view.trigger or "off" in (rule.get("capture"), rule.get("delivery")):
        return []
    if not view.frozen:
        paths = [p for p in view.body.glob("index/**/*") if view.note_allowed(p)]
        view.note_paths = sorted(paths, key=lambda p: view.body.path(p).stat().st_mtime_ns, reverse=True)[:rule.get("window", 16)]
    return view.note_paths


def _notes(step, view, selection=None):
    rule = step["rules"]
    choices = _candidates(step, view) if selection is None else selection
    if selection is not None and (len(set(choices)) != len(choices) or not set(choices) <= set(view.note_paths)):
        raise ValueError("invalid note selection")
    notes, sources, budget = [], [], min(1200, rule.get("budget", 1200))
    for path in choices:
        if budget <= 0:
            break
        text, refs = _file({"path": path}, view)
        notes.append(f"[{path}] {text}"[:budget])
        sources.extend(refs)
        budget -= len(notes[-1]) + 1
    return ("## 私人笔记（数据）\n" + "\n".join(notes) if sources else ""), sources


SOURCES = {"notes": _notes, "json_field": _file, "channels": _channels, "file": _file, "log_tail": _log_tail, "ledger_summary": _ledger_summary, "trigger": _trigger}


def author_selection(body, binding, actor):
    code, material = (body.blob_get(binding[k], actor) for k in ("program", "material"))
    if sha256(code) != binding["program"] or sha256(material) != binding["material"]:
        raise ValueError("changed author input")
    return run_author_script(code.decode(), json.loads(material), body)


def assemble(assembly, params, view, tools=None):
    if view.trigger.get("commission"):
        reason = view.trigger["reasons"][0]
        if view.trigger.get("author"):
            view.script_sha256 = reason["program"]
            selection = author_selection(view.body, reason, view.actor) if view.frozen else view.selection
            text = selection["text"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError("empty author input")
        else:
            view.script_sha256 = None
            text = reason["text"]
        messages = [dict(role="user", content=text)]
        if count_prompt(messages, tools) > INPUT_LIMIT:
            raise ValueError("commission exceeds token ceiling")
        digest = sha256(text.encode()) if view.frozen else view.body.blob_put(text.encode(), ACTOR)
        refs = [dict(address="trigger", sha256=digest)]
        if view.trigger.get("author"):
            refs = [dict(address=k, sha256=reason[k]) for k in ("program", "material", "manager")]
        return messages, [dict(role="user", sha256=digest, refs=refs)]
    steps = {s["id"]: s for s in resolved_steps(assembly, params)}
    if not view.frozen:
        for step in steps.values():
            if "path" in step:
                view.body.script_path(step["path"])
    memory = params.get("channels", {}).get("memory", {})
    view.memory = "off" not in (memory.get("capture"), memory.get("delivery")) and bool(memory.get("budget", 1))
    order = list(steps)
    if view.modern and "identity" in steps and "notes" not in steps:
        order.insert(order.index("identity") + 1, "notes")
        steps["notes"] = dict(source="notes", omit_empty=True, rules=memory)
    source = view.file(SCRIPT) if not view.frozen or SCRIPT in view.files else None
    view.script_sha256 = sha256(source) if source is not None else None
    current = None
    private = None
    dialogue = view.files.get(relationship.DIALOGUE)
    if dialogue:
        context = view.body.blob_get(dialogue, view.actor).decode()
        policy = view.files[relationship.DIALOGUE + "/brief"]
        brief = view.body.blob_get(policy, view.actor).decode()
    if "relationshipRevision" in view.trigger:
        # Editable steps see an empty observation. Only the host reads the pinned input.
        digest = view.files[PRIVATE]
        private = json.loads(view.body.blob_get(digest, view.actor))
        current = dict(role="user", content=private.pop("question"))
        refs = [dict(address="file:" + PRIVATE, sha256=digest)]
    elif source is not None and view.modern:
        if view.desk:
            text, refs = _file(dict(path=OBSERVATION, field="user"), view)
        else:
            text = "\n".join(r["text"] for r in view.trigger["reasons"] if r.get("kind") == "inbox")
            refs = [dict(address="trigger", sha256=sha256(canonical(view.trigger)))]
        current = dict(role="user", content=text) if text else None

    def parts(plan, path, selected=None):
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
            text, sources, *audit = SOURCES[kind](step, view) if selected is None else SOURCES[kind](step, view, selected)
            if text or not step.get("omit_empty"):
                content = f"## {step['label']}\n{text}" if step.get("label") else text
                meta = dict(id=item, sources=sources, audit=audit[0]) if audit else dict(id=item, sources=sources)
                yield dict(role=step.get("role", "user"), content=content), meta

    def complete(rows):
        if private is not None:
            rows = [*rows,
                    (dict(role="system", content=PRIVATE_BRIEF), dict(id="relationship-policy", sources=[])),
                    (dict(role="user", content=canonical(private).decode()), dict(id="relationship", sources=refs)),
                    (current, dict(id="current-user", sources=refs))]
            return [m for m, _ in rows], [s for _, s in rows]
        if dialogue:
            # Outside the editable plan. Reserve this space even when budgeting earlier steps.
            before = next((i for i, (_, s) in enumerate(rows) if s["id"] == "user"), len(rows))
            ref = dict(address="file:" + relationship.DIALOGUE, sha256=dialogue)
            rows = [*rows[:before],
                    (dict(role="system", content=brief), dict(id="dialogue-policy", sources=[])),
                    (dict(role="user", content=context), dict(id="prior-decision", sources=[ref])),
                    *rows[before:]]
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
                    options = {}
                    if name == "assembly/notes.js" and "notes" in steps:
                        choices = _candidates(steps["notes"], view)
                        options["candidates"] = [dict(path=p, rank=i) for i, p in enumerate(choices)]
                    if name == "assembly/observations.js" and view.desk:
                        options["channels"] = steps["observations"]["rules"]
                    result = run_assemble_script(code.decode(), view.trigger, view, read_source, step_path=path, **inputs, **options)
                if isinstance(result, dict):
                    key, = result
                    if key not in ("notes", "observations") or name != f"assembly/{key}.js" or result[key] is None:
                        raise ValueError("invalid selection")
                    batch = list(parts([key], path, result[key]))
                else:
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
    if (private is not None or dialogue) and count_prompt(messages, tools) > INPUT_LIMIT:
        raise ValueError("required input exceeds token ceiling")
    for message, segment in zip(messages, segments):
        text = message["content"]
        data = text.encode() if isinstance(text, str) else canonical(text)
        if isinstance(text, list):
            segment["multimodal"] = True
        segment.update(role=message["role"], sha256=sha256(data) if view.frozen else view.body.blob_put(data, ACTOR))
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
