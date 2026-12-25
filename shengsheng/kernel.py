"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import json
import multiprocessing
import os
import signal
import threading
import uuid
from pathlib import Path

from .assembler import LiveView, assemble, context_hash
from .codex import CodexModel, codex_prompt
from .models import OpenAICompatModel
from .body import DESIGNER, KERNEL, Body, BodyError, canonical, count_lines, sha256
from .sandbox import run_signal_script
from .contracts import PROTECTED_DIRS, SANDBOX_WRITABLE_PREFIXES
from .events import EventLog
from .rules import CHANNELS, Rules

MIND = "mind"
TRIGGERS = "wake/triggers.json"
WAKE_STATE = "wake/state.json"
DIRTY = "wake/dirty.json"
GUARD = "meta/guard.json"
# A file watcher on a directory the kernel itself writes would wake the kernel on its own output.
OBSERVATION = "desk/current.json"

# Conservative max(cl100k_base, o200k_base) plus boundary padding, keyed by exact
# sorted JSON bytes of Freestyle's description-free paperTools and paperFormat.
# Any edited fragment falls back to the UTF-8 byte bound along with dynamic text.
FRAGMENT_BUDGETS = {
    # 82fd182
    "41bfd9e545615f1642b81616aa3ec321f970ae74915ed2c1c906446b2638f351": 3100,
    "e0d725828ea35e552db6c337313267475508bad80087c0aa553a2a420c3d6b2d": 750,
    # 9bbdb87
    "372969f5100935411aacb6a7cf18f9f18a8db3581c1c0e212971cfebc3e04782": 3100,
    "878f54d4019d9e42133f08141b419403848158879ebd6a4a0f27c3ce83eb00da": 600,
}


BODY = "body_write_or_evolve"
BODY_TOOL = dict(type="function", function=dict(name=BODY, parameters=dict(type="object", properties={
    "writes": dict(type="object", additionalProperties=dict(type="string"), description="data/ or index/ path to text"),
    "next_timer_s": dict(type="integer", minimum=0, maximum=86400),
    "expectation": dict(type="object", properties={key: dict(type="string") for key in ("target", "expected_signal")})
})))

def offered_tools(view):
    tools = json.loads(view.file(OBSERVATION)).get("surfaceTools") if view.desk else None
    return [*(tools or []), BODY_TOOL] if view.trigger.get("body_tool") else tools or None

def input_bound(messages, tools):
    size = len(codex_prompt(messages, tools).encode())
    if tools and tools[-1] == BODY_TOOL:
        size -= len(json.dumps(BODY_TOOL, ensure_ascii=False).encode()) - 160
        tools = tools[:-1]
    for part in [tools or [], *(m["content"] for m in messages)]:
        data = json.dumps(part, ensure_ascii=False, sort_keys=True).encode()
        size -= len(data) - FRAGMENT_BUDGETS.get(sha256(data), len(data))
    return size

DEFAULT_GUARD = {"budget": {"window_s": 86400, "max_model_calls": 200, "max_tokens": 2000000}}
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
DEFAULT_IDENTITY = ("你是生生的心智。正文独立交付。如有身体工具，writes按路径写文本，next_timer_s为秒。"
                    "data/on_signal.js与data/assemble.js均为无参JS函数体，须写return。"
                    "前者全局signal,state,read，返回{state,writes}，写data/emit.txt即交付。"
                    "后者全局trigger,view_file,view_events,view_ledger，返回模型输入[{role,content}]。"
                    "desk/current.json为当前请求，desk/history/<call_id>.json存输入与产物。")


FRAGMENT_BUDGETS[sha256(json.dumps(DEFAULT_IDENTITY, ensure_ascii=False).encode())] = 180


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


def _driver(pipe, complete, args):
    os.setsid()
    pipe.send(os.getpid())
    try:
        pipe.send(complete(*args))
    except Exception as exc:
        pipe.send(getattr(exc, "code", None))


class Kernel:
    def __init__(self, root, model, clock=None, evolve=False):
        self.body = Body(root, clock) if clock else Body(root)
        self.events = EventLog(self.body)
        self.rules = Rules(self.body, self.events)
        self.model = model
        self.evolve = evolve
        self.lock = threading.Lock()
        self.active = None
        self.paired = False

    def preempt(self):
        if self.active:
            _, cancel = self.active
            self.active = None
            if cancel:
                try:
                    cancel()
                except ProcessLookupError:
                    pass  # Driver exited between reply and cancellation.

    def _infer(self, messages, tools, reason):
        args = (messages, tools) if tools else (messages,)
        if self.evolve and input_bound(messages, tools) > 6000:
            raise ValueError("input exceeds token ceiling")
        complete = self.model.complete
        cancel = getattr(self.model, "cancel", None)
        worker = None
        if self.paired and isinstance(self.model, (CodexModel, OpenAICompatModel)):
            reader, writer = multiprocessing.Pipe(False)
            worker = multiprocessing.get_context("fork").Process(target=_driver, args=(writer, complete, args))
            with writer:
                worker.start()
            group = reader.recv()

            def cancel():
                os.killpg(group, signal.SIGKILL)
        self.active = flight = (reason, cancel)
        self.lock.release()
        try:
            result = reader.recv() if worker else complete(*args)
        except Exception as exc:
            result = getattr(exc, "code", None)
        finally:
            self.lock.acquire()
            cancelled = self.active is not flight
            if not cancelled:
                self.active = None
            if worker:
                reader.close()
                worker.join(timeout=0.05)
        if cancelled:
            return None
        if not isinstance(result, dict):
            error = RuntimeError("driver failed")
            error.code = result
            raise error
        return result

    def pain(self, kind, target, detail, origin="self"):
        path = "sys/pain.jsonl"
        row = dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin,
                   kind=kind, target=target, detail=str(detail)[:512])
        self.body.append(path, canonical(row) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        triggers = self.body.read_json(TRIGGERS, KERNEL)
        new = dict(id=name, kind=kind, origin="self", enabled=True, **fields)
        self.set_triggers([t for t in triggers if t["id"] != name] + [new], KERNEL)

    def _schedule(self, seconds):
        if type(seconds) is int and 0 <= seconds <= 86400:
            self._install("self_timer", "once", due=self.body.clock() + seconds)

    def _evolve(self, action, actor=MIND):
        writes = action.get("writes", {})
        for path, text in writes.items():
            if not path.startswith(SANDBOX_WRITABLE_PREFIXES) or str(self.body.path(path).relative_to(self.body.root)) != path:
                raise BodyError(path)
            if not isinstance(text, str) or (path in ("data/on_signal.js", "data/assemble.js") and len(text.encode()) > 4096):
                raise BodyError("invalid body text")
        for path, text in writes.items():
            self.body.write(path, text.encode(), actor)
            if path == "data/on_signal.js":
                self._install("on_signal", "on_signal")
        self._schedule(0 if actor == "sandbox" and action.get("wake") else action.get("next_timer_s"))
        receipt = action.get("expectation") if actor == MIND else None
        if isinstance(receipt, dict) and all(isinstance(receipt.get(k), str) for k in ("target", "expected_signal")):
            self.events.append("expectation", dict(target=receipt["target"], expected_signal=receipt["expected_signal"]), MIND)

    def on_signal(self, signal):
        if not self.evolve or not any(t["kind"] == "on_signal" and t.get("enabled", True)
                                      for t in self.body.read_json(TRIGGERS, KERNEL)):
            return
        path = "data/on_signal.js"
        try:
            code = self.body.read(path, MIND).decode()
            state = self.body.read_json("wake/signal.json", KERNEL)
            result = run_signal_script(code, signal, state, lambda p: self.body.read(p, MIND), body=self.body)
            if type(result.get("wake", False)) is not bool or type(result.get("next_timer_s")) not in (int, type(None)):
                raise ValueError("invalid signal scheduling result")
            self._evolve(result, "sandbox")
            self.body.write_json("wake/signal.json", result.get("state", state), KERNEL)
            if "data/emit.txt" in result.get("writes", {}):
                return self._deliver(f"signal-{self.body.ledger_seq}", result["writes"]["data/emit.txt"])
        except Exception as exc:
            self.pain("sandbox_fault", path, exc)

    def _deliver(self, key, text):
        path = f"outbox/{key}.txt"
        self.body.write(path, text.encode(), KERNEL)
        return path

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
                    or pattern.parts[0] in PROTECTED_DIRS or any(c in pattern.parts[0] for c in "*?[")):
                raise BodyError(f"trigger {t['id']} watches a kernel-written directory")
        if actor == MIND:
            triggers = [dict(t, origin="self") for t in triggers]
            actor = KERNEL
        self.body.write_json(TRIGGERS, triggers, actor)

    def tick(self):
        with self.lock:
            if not self.active:
                return self._tick()

    def _tick(self):
        """Deterministic, model-free pass over the triggers. Wakes the mind at most once."""
        now = self.body.clock()
        triggers = self.body.read_json(TRIGGERS, KERNEL, default=[])
        state = self.body.read_json(WAKE_STATE, KERNEL, default={"timers": {}, "files": {}, "inbox": []})
        before = json.dumps(state, sort_keys=True)
        enabled = {t["id"] for t in triggers if t.get("enabled", True)}
        reasons = [r for r in state.get("pending", []) if r["trigger"] in enabled]
        dirty = []
        for t in triggers:
            if t["id"] not in enabled:
                continue
            if t["kind"] == "once" and now >= t["due"] and state["timers"].get(t["id"]) != t["due"]:
                state["timers"][t["id"]] = t["due"]
                reasons.append({"trigger": t["id"], "kind": "timer"})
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
                    if path.relative_to(self.body.root).parts[0] in PROTECTED_DIRS:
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
        else:
            state.pop("pending", None)
        changed = json.dumps(state, sort_keys=True) != before
        if changed:
            self.body.write_json(WAKE_STATE, state, KERNEL)
        if not reasons or now < state.get("retry_at", 0) or (not changed and self._fuse()):
            return None
        batch, remaining = split_pending(reasons, state.get("batch_limit", 8192))
        call_id = self._wake(batch)
        if call_id is False:
            return None
        if call_id:
            for key in ("pending", "retry_at", "failures"):
                state.pop(key, None)
            if remaining:
                state["pending"] = remaining
            else:
                state.pop("batch_limit", None)
        elif self.events.read(KERNEL)[-1]["type"] == "model_error":
            state["failures"] = failures = state.get("failures", 0) + 1
            if self.auth_failed:
                state["retry_at"] = self.body.clock() + 900
            else:
                state["retry_at"] = self.body.clock() + min(3600, 30 * 2 ** min(failures - 1, 7))
                state["batch_limit"] = max(512, state.get("batch_limit", 8192) // 2)
        self.body.write_json(WAKE_STATE, state, KERNEL)
        return call_id

    def _fuse(self):
        budget = self.body.read_json(GUARD, KERNEL)["budget"]
        rows = self.body.window(budget["window_s"], "model")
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
            self.pain("assembly_fault", version, exc)
            raise
        if view.assembly_fault:
            self.pain("sandbox_fault", "data/assemble.js", messages[0]["content"])
        return version, view, messages, segments

    def wake(self, reasons):
        with self.lock:
            if not self.active:
                return self._wake(reasons)

    def _wake(self, reasons):
        trigger = dict(reasons=reasons, history_from_wakes=True, project_inbox=True, delivered_history=True)
        if self.evolve or any(r.get("kind") == "inbox" for r in reasons):
            trigger["history_chars"] = 512 if self.evolve else 4096
        trigger["body_tool"] = self.evolve
        if self.evolve and self.body.exists("sys/pain.jsonl"):
            trigger["feedback"] = json.loads(self.body.read("sys/pain.jsonl", KERNEL).splitlines()[-1])
            trigger["feedback"]["detail"] = trigger["feedback"]["detail"][:96]
        self.events.append("wake", trigger, KERNEL)
        tripped = self._fuse()
        if tripped:
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        started = self.body.timer()
        try:
            version, view, messages, segments = self._assemble(trigger)
            tools = offered_tools(view)
            result = self._infer(messages, tools, reasons[0] if reasons else {})
            if result is None:
                return False
        except Exception as exc:
            self.body.meter(MIND, "model", self.model.name, 0, started=started, failed=True)
            self.auth_failed = getattr(exc, "code", None) in (401, 403)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            return None
        usage = {key: result[key] for key in ("prompt_tokens", "completion_tokens")}
        self.body.meter(MIND, "model", self.model.name, 0, started=started, **usage)
        for message in messages:
            content = message["content"]
            self.body.blob_put(canonical(content) if isinstance(content, list) else content.encode(), KERNEL)
        call_id = f"{len(self.body.glob('calls/*.json')) + 1:06d}"
        snapshot = ("trigger", "log_seq", "ledger_seq", "files", "script_sha256", "accounting_version")
        record = {key: getattr(view, key) for key in snapshot}
        record.update(call_id=call_id, ts=self.body.clock(), model=self.model.name, rules_version=version,
                      segments=segments, context_hash=context_hash(messages), tools=tools, assembly_timed_out=view.assembly_fault == "timeout",
                      tool_calls=result.get("tool_calls") or [], **usage)
        if "driver_input" in result:
            record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        record["response"] = self.body.blob_put(result["text"].encode(), KERNEL)
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"], tool_calls=[c["name"] for c in record["tool_calls"]],
                                                  receipt=sha256(canonical(record))), MIND)
        self._deliver(call_id, result["text"])
        if not view.desk and self.body.exists(DIRTY):
            self.body.write_json(DIRTY, [], KERNEL)
        for call in record["tool_calls"]:
            if self.evolve and call["name"] == BODY:
                try:
                    self._evolve(call["args"])
                except Exception as exc:
                    self.pain("sandbox_fault", BODY, exc)
        if not result["text"].strip() and not result.get("tool_calls"):
            replies = [e["data"] for e in self.events.read(KERNEL) if e["type"] == "model_response"]
            dry = sum(not r["text"].strip() and not r.get("tool_calls") for r in replies)
            if dry / len(replies) > .08:
                self.pain("dry_wake", call_id, f"{dry}/{len(replies)}")
        return call_id
