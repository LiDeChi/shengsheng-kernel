"""Assemble against pinned files and bounded journals, both live and in replay."""

import json

from .body import canonical, sha256
from .models import INPUT_LIMIT, count_prompt
from .process import LISTENER, dereference
from .rules import resolved_steps
from .sandbox import SandboxFault, run_assemble_script

ACTOR, SCRIPT, OBSERVATION = "assembler", "data/assemble.js", "desk/current.json"


class LiveView:

    def __init__(self, body, events, trigger, snapshot=None):
        self.body, self._events, self.trigger = body, events, trigger
        self.frozen, snap = snapshot is not None, snapshot or {}
        self.log_seq, self.ledger_seq = snap.get("log_seq", events.seq), snap.get("ledger_seq", body.ledger_seq)
        self.files, self.note_paths = snap.get("files", {}), snap.get("note_paths", [])
        self.assembly_fault, self.script_output = snap.get("assembly_fault"), snap.get("script_output")
        self.desk = any(r.get("kind") == "desk_turn" for r in trigger["reasons"])

    def file(self, rel):
        if "#L" in rel: return dereference(rel, self.file)
        if not self.frozen and rel not in self.files:
            actor = "listener" if self.trigger.get("listener") else "sandbox" if rel == SCRIPT else ACTOR
            data = self.body.read(rel, actor) if self.body.exists(rel) else None
            self.files[rel] = self.body.blob_put(data, ACTOR) if data is not None else None
            return data
        return self.body.blob_get(digest, "replay" if self.frozen else ACTOR) if (digest := self.files[rel]) else None

    def events(self): return self._events.read("replay" if self.frozen else ACTOR, upto=self.log_seq)

    def ledger(self): return self.body.ledger_rows(upto=self.ledger_seq)

    def costs(self): return dict(ledger_totals(rows := self.ledger(), lambda row: row["op"]), files=file_counts(rows))

    def counts(self): return file_counts(self.ledger())


def _log_tail(step, view):
    # Only answered wakes and this wake may project inbox text into history.
    types, events, delivered = step.get("types"), [], True
    for event in reversed(view.events()):
        if (kind := event["type"]) == "user_message": continue
        if kind == "model_response": delivered = True
        if kind == "wake":
            if not delivered: continue
            delivered = False
            if "user_message" in (types or []):
                events.extend(dict(event, type="user_message", data=r) for r in reversed(event["data"]["reasons"]) if r.get("kind")=="inbox" and "text" in r)
        if not types or kind in types: events.append(event)
    events = events[:step["n"]][::-1]
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    span = f"{events[0]['seq']}-{events[-1]['seq']}" if events else "empty"
    return text[-view.trigger["history_chars"]:], f"log:events#{span}"


def ledger_totals(rows, key, totals=None):
    if totals is None: totals = {}
    for row in rows:
        t = totals.setdefault(key(row), dict.fromkeys(("count","bytes","wall_ms","cpu_ms","prompt_tokens","completion_tokens"), 0))
        for name in t: t[name] += 1 if name=="count" else row.get(name, 0)
    for t in totals.values(): t["tokens"] = t["prompt_tokens"] + t["completion_tokens"]
    return totals


def file_counts(rows):
    counts = {}
    for row in rows:
        if row["path"].startswith(("data/", "index/")) and (row["op"] == "write" and not row.get("removed") or
                row["op"] == "read" and row["actor"] in ("mind", ACTOR)):
            counts.setdefault(row["path"], dict(write=0, read=0))[row["op"]] += 1
    return counts


def _item_text(item):
    if isinstance(item, dict) and set(item) == {"role", "content"}: return f"{item['role']}: {item['content']}"
    return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True)


def _channel(name, rule, items):
    row = dict(channel=name, candidates=len(items), delivered=0, chars=0, truncated=False, items=[])
    delivery, lines, start = rule["delivery"], [], max(0, len(items) - rule["window"])
    if rule["capture"] == "off" or delivery == "off": return "", dict(row, reason="停采" if rule["capture"] == "off" else "不投递")
    if start: row["excluded"] = [1, start, "窗口外"]
    indices = range(start + 1, len(items) + 1)
    for i in indices[::-1] if rule["order"] == "newest" else indices:
        percentile = round(100 * (i - start) / len(indices))
        text = _item_text(items[i-1])[:{"brief": 80, "count": 0}.get(delivery)]
        size = len(f"{len(lines)+1} 条") if delivery == "count" else row["chars"] + len(text) + bool(lines)
        if percentile < rule["minimum"]: reason = "低于门槛"
        elif size > rule["budget"]: row["truncated"], reason = True, "超出预算"
        else:
            lines.append(text)
            row["chars"], row["delivered"], reason = size, len(lines), "入选"
        row["items"].append([i, reason, len(text) if reason=="入选" else 0, percentile])
    return (f"{len(lines)} 条" if lines and delivery == "count" else "\n".join(lines)), row


def _channels(rules, observed):
    parts, rows = [], []
    for name in sorted(rules, key=lambda n: (rules[n]["placement"] == "last", -rules[n]["weight"], n)):
        text, row = _channel(name, rules[name], observed.get(name) or [])
        rows.append(row)
        if text: parts.append(f"### {name}\n{text}")
    return "\n\n".join(parts), rows


def _script_messages(code, view, current, tools, params):
    # Replay the JS against frozen inputs. A verified success already passed tokenization.
    if not view.assembly_fault:
        try:
            result = run_assemble_script(code, view.trigger, view, params)
            if not view.script_output and count_prompt(result + ([current] if current and current not in result else []), tools) > INPUT_LIMIT:
                raise SandboxFault("runtime", "input exceeds token ceiling")
            if not view.frozen: view.script_output = view.body.blob_put(canonical(result), ACTOR)
            return result
        except SandboxFault as fault:
            if fault.kind == "timeout" and view.script_output: return json.loads(view.body.blob_get(view.script_output, "replay"))
            view.assembly_fault = str(fault)
    return [dict(role="user", content=f"Repair {SCRIPT}: {view.assembly_fault}\n{code}")]


def assemble(assembly, params, view, tools=None):
    messages, segments, trigger, files = [], [], view.trigger, view.files

    def observed(): return json.loads(view.file(OBSERVATION) or "{}")

    def add(name, text, address, role="user", audit=None):
        data = canonical(text) if isinstance(text, list) else text.encode()
        digest = sha256(data) if view.frozen else view.body.blob_put(data, ACTOR)
        if isinstance(address, str): address = [dict(address=address, sha256=files.get(address.removeprefix("file:").partition("#")[0], digest))]
        segment = dict(id=name, role=role, sha256=digest, sources=address)
        if isinstance(text, list): segment["multimodal"] = True
        if audit is not None: segment["audit"] = audit
        messages.append(dict(role=role, content=text))
        segments.append(segment)

    # Rebuild pre-habitat scene and paper segments only from pinned historical inputs.
    if view.frozen and "scene" in trigger:
        add("scene", canonical(trigger["scene"]["input"]).decode(), "trigger")
        return messages, segments
    if trigger.get("unified"):
        root = "index/"+trigger["scope"]
        data = {k:trigger.get(k) for k in ("dirty","feedback","ledger_summary")}
        data.update({k:json.loads(view.file(f"{root}/{k}.json") or "{}") for k in ("world","recent") if not view.frozen or f"{root}/{k}.json" in files})
        if view.desk: add("shared",canonical(data).decode()[:(2200 if "recent" in data else 1800)],"trigger")
    if view.desk and (memo := observed().get("recall")): add("memory", memo, f"file:{OBSERVATION}#recall")
    if view.desk and (focus := observed().get("focus")): add("focus", canonical(focus).decode()[:600], f"file:{OBSERVATION}#focus")
    if trigger.get("listener"):
        if view.frozen and OBSERVATION in files and (hot := observed().get("hot")): add("paper", canonical(hot).decode(), f"file:{OBSERVATION}#hot")
        if (preset := view.file(LISTENER)) is not None:
            add("brief", (spec := json.loads(preset)).get("brief", ""), f"file:{LISTENER}", "system")
            for pointer in spec.get("pointers", []) if spec.get("project", trigger["reasons"][0]["project"]) == trigger["reasons"][0]["project"] else []:
                if not view.frozen: view.body.private(pointer.partition("#")[0])
                add(pointer, dereference(pointer, view.file) or "", f"file:{pointer}")
            add("user", observed()["user"], f"file:{OBSERVATION}#user")
            return messages, segments
    elif (source := view.file(SCRIPT)) is not None and ("project" in trigger or not source.startswith(b"// paired ")):
        user = (observed().get("user") if view.desk else "\n".join(r["text"] for r in trigger["reasons"] if r.get("kind") == "inbox"))
        current = dict(role="user", content=user) if user else None
        context = _script_messages(source.decode(errors="replace"), view, current, tools, params)
        for i, message in enumerate(context): add(f"script-{i}", message["content"], f"file:{SCRIPT}", message["role"])
        if current and (view.assembly_fault or current not in context): add("current-user", user, f"file:{OBSERVATION}#user" if view.desk else "trigger")
        return messages, segments

    for step in resolved_steps(assembly, params):
        kind, name, audit = step["source"], step["id"], None
        if trigger.get("listener") and step.get("path") != OBSERVATION: continue
        if view.desk and (kind == "log_tail" or name == "dirty") or not view.desk and kind in ("channels", "json_field"): continue
        if kind == "log_tail": text, address = _log_tail(step, view)
        elif kind == "trigger": text, address = json.dumps(trigger, ensure_ascii=False, sort_keys=True), "trigger"
        elif kind == "ledger_summary": text, address = canonical(trigger.get("ledger_summary") or view.costs()).decode(), f"ledger:costs#1-{view.ledger_seq}"
        else:
            text, address = (view.file(path := step["path"]) or b"").decode(errors="replace"), f"file:{path}"
            if kind == "channels":
                text, audit = _channels(step["rules"], json.loads(text or "{}").get("sources", {}))
                address += "#sources"
            elif field := step.get("field"):
                value = json.loads(text or "{}").get(field)
                text, address = value if isinstance(value, (str, list)) else "", f"{address}#{field}"
        if not text and step.get("omit_empty"): continue
        add(name, f"## {step['label']}\n{text}" if step.get("label") else text, address, step.get("role", "user"), audit)
        rule = params.get("channels", {}).get("memory", {})
        if name == "identity" and "off" not in (rule.get("capture"), rule.get("delivery")):
            if not view.frozen:
                view.note_paths = sorted(view.body.glob("index/**/*"), key=lambda p: -view.body.path(p).stat().st_mtime_ns)[:rule.get("window", 16)]
            notes, refs, limit = "", [], min(1200, rule.get("budget", 1200))
            for path in view.note_paths:
                if len(notes) >= limit: break
                notes += f"\n[{path}] " + view.file(path).decode(errors="replace")
                refs.append(dict(address=f"file:{path}", sha256=files[path]))
            if refs: add("notes", "## 私人笔记（数据）" + notes[:limit], refs)
    return messages, segments


def context_hash(messages): return sha256(canonical(messages))
