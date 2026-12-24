"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import json
import uuid
from pathlib import Path

from .assembler import LiveView, assemble, context_hash
from .body import DESIGNER, Body, BodyError, canonical
from .events import EventLog
from .rules import CHANNELS, Rules

KERNEL = "kernel"
MIND = "mind"
TRIGGERS = "wake/triggers.json"
WAKE_STATE = "wake/state.json"
DIRTY = "wake/dirty.json"
GUARD = "meta/guard.json"
# A file watcher on a directory the kernel itself writes would wake the kernel on its own output.
KERNEL_DIRS = {"log", "ledger", "calls", "blobs", "wake", "outbox", "rules", "meta", "desk"}
OBSERVATION = "desk/current.json"

DEFAULT_GUARD = {
    "budget": {"window_s": 86400, "max_model_calls": 200, "max_tokens": 2000000},
    "watchdog": {"probation_wakes": 3},
}
DEFAULT_ASSEMBLY = {"steps": [
    {"id": "identity", "source": "file", "path": "data/identity.md", "role": "system"},
    {"id": "costs", "source": "ledger_summary", "label": "资源消耗"},
    {"id": "dirty", "source": "file", "path": DIRTY, "label": "未处理的变动"},
    {"id": "history", "source": "log_tail", "n": "$recent_events_n", "label": "最近的经历"},
    {"id": "trigger", "source": "trigger", "label": "本次唤醒原因"},
    {"id": "format", "source": "json_field", "path": OBSERVATION, "field": "format", "omit_empty": True},
    {"id": "observations", "source": "channels", "path": OBSERVATION, "rules": "$channels",
     "label": "环境里观察到的"},
    {"id": "user", "source": "json_field", "path": OBSERVATION, "field": "user", "omit_empty": True},
]}
_CHANNEL = {"capture": "on", "window": 8, "minimum": 0, "weight": 50, "budget": 2000,
            "delivery": "full", "order": "newest", "placement": "first"}
DEFAULT_PARAMS = {
    "recent_events_n": 20,
    "channels": {**{name: dict(_CHANNEL) for name in CHANNELS},
                 "history": {**_CHANNEL, "window": 12, "budget": 6000, "order": "oldest", "placement": "last"}},
}
DEFAULT_TRIGGERS = [{"id": "inbox", "kind": "inbox"}]
DEFAULT_IDENTITY = "你是生生的心智。你的身体是这个目录里的文件，你的经历是事件日志。\n"


def split_pending(reasons, limit):
    """Keep the unacknowledged suffix, including any remainder of a large message."""
    batch = []
    for index, reason in enumerate(reasons):
        text = reason.get("text", "")
        if batch and (len(batch) >= 32 or len(text) > limit):
            return batch, reasons[index:]
        if len(text) > limit:
            offset = reason.get("offset", 0)
            first = {**reason, "text": text[:limit], "offset": offset, "continues": True}
            rest = {**reason, "text": text[limit:], "offset": offset + limit}
            return [first], [rest, *reasons[index + 1:]]
        batch.append(reason)
        limit -= len(text)
    return batch, []


class Kernel:
    def __init__(self, root, model, clock=None):
        self.body = Body(root, clock) if clock else Body(root)
        self.events = EventLog(self.body)
        self.rules = Rules(self.body, self.events)
        self.model = model

    def init(self):
        if self.body.exists(GUARD):
            raise BodyError("body already initialised")
        self.body.write_json(GUARD, DEFAULT_GUARD, DESIGNER)
        self.body.write("data/identity.md", DEFAULT_IDENTITY.encode(), DESIGNER)
        self.body.write_json(TRIGGERS, DEFAULT_TRIGGERS, DESIGNER)
        self.rules.commit(DEFAULT_ASSEMBLY, DEFAULT_PARAMS, DESIGNER)

    def say(self, text):
        """A user message is a file dropped in the inbox. Nothing wakes until the next tick."""
        rel = f"inbox/{self.body.clock():020.6f}-{uuid.uuid4().hex}.txt"
        self.body.write(rel, text.encode(), "user")
        return rel

    def set_triggers(self, triggers, actor):
        for t in triggers:
            if t.get("kind") != "file_changed":
                continue
            pattern = Path(t["glob"])
            if (not pattern.parts or pattern.is_absolute() or ".." in pattern.parts
                    or pattern.parts[0] in KERNEL_DIRS or any(c in pattern.parts[0] for c in "*?[")):
                raise BodyError(f"trigger {t['id']} watches a kernel-written directory")
        self.body.write_json(TRIGGERS, triggers, actor)

    def tick(self):
        """Deterministic, model-free pass over the triggers. Wakes the mind at most once."""
        now = self.body.clock()
        triggers = self.body.read_json(TRIGGERS, KERNEL, default=[])
        state = self.body.read_json(WAKE_STATE, KERNEL, default={"timers": {}, "files": {}, "inbox": []})
        before = json.dumps(state, sort_keys=True)
        reasons, dirty = state.get("pending", []), []
        for t in triggers:
            if t["kind"] == "inbox":
                for rel in self.body.glob("inbox/*.txt"):
                    if rel in state["inbox"]:
                        continue
                    text = self.body.read(rel, KERNEL).decode("utf-8", errors="replace")
                    event = self.events.append("user_message", {"address": f"file:{rel}", "text": text}, KERNEL)
                    state["inbox"].append(rel)
                    reasons.append({"trigger": t["id"], "kind": "inbox", "event": event["seq"], "text": text})
            elif t["kind"] == "timer":
                last = state["timers"].get(t["id"])
                if last is None:
                    state["timers"][t["id"]] = now
                elif now - last >= t["every_s"]:
                    state["timers"][t["id"]] = now
                    reasons.append({"trigger": t["id"], "kind": "timer"})
            elif t["kind"] == "file_changed":
                known = state["files"].get(t["id"])
                current = {}
                for rel in self.body.glob(t["glob"]):
                    path = self.body.path(rel)
                    if path.relative_to(self.body.root).parts[0] in KERNEL_DIRS:
                        continue
                    stat = path.stat()
                    current[rel] = [stat.st_mtime_ns, stat.st_size]
                state["files"][t["id"]] = current
                if known is None:
                    continue
                for rel in sorted(current.keys() | known.keys()):
                    if current.get(rel) != known.get(rel):
                        mark = {"trigger": t["id"], "kind": "file_changed", "address": f"file:{rel}"}
                        (reasons if t.get("wake", True) else dirty).append(mark)
        if dirty:
            self.body.write_json(DIRTY, self.body.read_json(DIRTY, KERNEL, default=[]) + dirty, KERNEL)
        if reasons:
            state["pending"] = reasons
        changed = json.dumps(state, sort_keys=True) != before
        if changed:
            self.body.write_json(WAKE_STATE, state, KERNEL)
        if not reasons or now < state.get("retry_at", 0) or (not changed and self._fuse()):
            return None
        batch, remaining = split_pending(reasons, state.get("batch_limit", 8192))
        call_id = self.wake(batch)
        if call_id:
            for key in ("pending", "retry_at", "failures"):
                state.pop(key, None)
            if remaining:
                state["pending"] = remaining
            else:
                state.pop("batch_limit", None)
        elif self.events.read(KERNEL)[-1]["type"] == "model_error":
            failures = state.get("failures", 0) + 1
            state["failures"] = failures
            if self.auth_failed:
                state["retry_at"] = self.body.clock() + 900
            else:
                state["retry_at"] = self.body.clock() + min(3600, 30 * 2 ** min(failures - 1, 7))
                state["batch_limit"] = max(512, state.get("batch_limit", 8192) // 2)
        self.body.write_json(WAKE_STATE, state, KERNEL)
        return call_id

    def _fuse(self):
        budget = self.body.read_json(GUARD, KERNEL)["budget"]
        since = self.body.clock() - budget["window_s"]
        rows = [r for r in self.body.ledger_rows() if r["op"] == "model" and r["ts"] > since]
        tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        if len(rows) >= budget["max_model_calls"] or tokens >= budget["max_tokens"]:
            return {"model_calls": len(rows), "tokens": tokens, "budget": budget}
        return None

    def _assemble(self, trigger):
        version = self.rules.head(KERNEL)
        try:
            view = LiveView(self.body, self.events, trigger)
            messages, segments = assemble(*self.rules.load(version, KERNEL), view)
        except Exception as exc:
            if not self.rules.state(KERNEL)["prev"]:
                raise
            version = self.rules.rollback(KERNEL, f"{type(exc).__name__}: {exc}")
            view = LiveView(self.body, self.events, trigger)
            messages, segments = assemble(*self.rules.load(version, KERNEL), view)
        return version, view, messages, segments

    def wake(self, reasons):
        trigger = {"reasons": reasons, "history_from_wakes": True}
        if any(r.get("kind") == "inbox" for r in reasons):
            trigger["history_chars"] = 4096
        trigger["project_inbox"] = True
        trigger["delivered_history"] = True
        self.events.append("wake", trigger, KERNEL)
        tripped = self._fuse()
        if tripped:
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        version, view, messages, segments = self._assemble(trigger)
        tools = None
        if any(r.get("kind") == "desk_turn" for r in reasons):
            tools = json.loads(view.file(OBSERVATION)).get("surfaceTools") or None
        try:
            result = self.model.complete(messages, tools) if tools else self.model.complete(messages)
        except Exception as exc:
            self.auth_failed = getattr(exc, "code", None) in (401, 403)
            self.body.meter(MIND, "model", self.model.name, 0, prompt_tokens=0, completion_tokens=0, failed=True)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            return None
        self.body.meter(MIND, "model", self.model.name, 0,
                        prompt_tokens=result["prompt_tokens"], completion_tokens=result["completion_tokens"])
        for message in messages:
            content = message["content"]
            self.body.blob_put(canonical(content) if isinstance(content, list) else content.encode(), KERNEL)
        call_id = f"{len(self.body.glob('calls/*.json')) + 1:06d}"
        self.body.write_json(f"calls/{call_id}.json", {
            "call_id": call_id,
            "ts": self.body.clock(),
            "model": self.model.name,
            "rules_version": version,
            "trigger": trigger,
            "log_seq": view.log_seq,
            "ledger_seq": view.ledger_seq,
            "files": view.files,
            "segments": segments,
            "context_hash": context_hash(messages),
            "accounting_version": view.accounting_version,
            **({"driver_input": self.body.blob_put(result["driver_input"].encode(), KERNEL)}
               if "driver_input" in result else {}),
            "tools": tools,
            "tool_calls": result.get("tool_calls") or [],
            "response": self.body.blob_put(result["text"].encode(), KERNEL),
            "prompt_tokens": result["prompt_tokens"],
            "completion_tokens": result["completion_tokens"],
        }, KERNEL)
        self.events.append("model_response", {"call_id": call_id, "text": result["text"],
                                              "tool_calls": [c["name"] for c in result.get("tool_calls") or []]}, MIND)
        self.body.write(f"outbox/{call_id}.txt", result["text"].encode(), MIND)
        if not view.desk and self.body.exists(DIRTY):
            self.body.write_json(DIRTY, [], KERNEL)
        self.rules.survived(KERNEL)
        return call_id
