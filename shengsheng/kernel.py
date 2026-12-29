"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import asyncio
import json
import threading
import uuid
from functools import cache
from pathlib import Path

from .assembler import LiveView, OBSERVATION, SCRIPT, assemble, context_hash
from .body import DESIGNER, KERNEL, Body, BodyError, canonical, count_lines, sha256
from .sandbox import prewarm, run_signal_script
from .contracts import PROTECTED_DIRS, SANDBOX_WRITABLE_PREFIXES
from .events import EventLog
from .rules import CHANNELS, Rules

MIND = "mind"
TRIGGERS, WAKE_STATE, DIRTY = "wake/triggers.json", "wake/state.json", "wake/dirty.json"
GUARD = "meta/guard.json"
DEFAULTS = json.loads(Path(__file__).with_name("defaults.json").read_text())
DEFAULT_ASSEMBLY, DEFAULT_IDENTITY = DEFAULTS["assembly"], DEFAULTS["identity"]
DEFAULT_PARAMS = dict(recent_events_n=20, channels={name: DEFAULTS["channel"].copy() for name in CHANNELS})
DEFAULT_PARAMS["channels"]["history"].update(DEFAULTS["history"])
BODY_TOOL = DEFAULTS["body_tool"]
BODY = BODY_TOOL["function"]["name"]


def offered_tools(view):
    tools = json.loads(view.file(OBSERVATION)).get("surfaceTools") if view.desk else None
    return [*(tools or []), BODY_TOOL] if view.trigger.get("body_tool") else tools or None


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


@cache
def _model_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True, name="shengsheng-model").start()
    return loop


class Kernel:
    def __init__(self, root, model, clock=None, evolve=False):
        self.body = Body(root, clock)
        self.events = EventLog(self.body)
        self.rules = Rules(self.body, self.events)
        self.model, self.evolve = model, evolve
        self.lock, self.active = threading.Lock(), None
        self.paired = self.signal_intercepted = self.signal_wake = False
        if evolve:
            prewarm()

    def preempt(self):
        if self.active:
            _, cancel = self.active
            self.active = None
            if cancel:
                cancel()

    def _infer(self, messages, tools, reason, snapshot):
        model = self.model
        run = getattr(model, "run", None) if self.paired or not getattr(model, "cli", False) else None
        reads, steps, staged, actions = {}, [], {}, []

        def read(path):
            with self.lock:
                if self.active is not flight:
                    raise asyncio.CancelledError
                self._private(path)
                if path in staged:
                    data = staged[path].encode()
                else:
                    data = self.body.read(path, MIND) if self.body.exists(path) else None
                reads[path] = self.body.blob_put(data, KERNEL) if data is not None else None
                return data.decode(errors="replace") if data is not None else None

        def stage(action):
            actions.append(self._checked(action))
            staged.update(action["writes"])

        def record(event):
            with self.lock:
                if self.active is not flight:
                    raise asyncio.CancelledError
                if event["phase"] == "request":
                    if steps and self._fuse():
                        raise RuntimeError("budget exhausted during tool run")
                    name = uuid.uuid4().hex
                    request = self.body.blob_put(canonical(event["request"]), KERNEL)
                    entry = {**snapshot, "request": request, "tool_reads": dict(reads)}
                    self.body.write_json(f"calls/requests/{name}.json", entry, KERNEL)
                    self.events.append("model_request", {"call_id": name, "receipt": sha256(canonical(entry))}, KERNEL)
                    steps.append(dict(id=name, started=self.body.timer()))
                else:
                    usage = {key: event[key] for key in ("prompt_tokens", "completion_tokens")}
                    steps[-1].update(usage)
                    self.body.meter(MIND, "model", model.name, 0, started=steps[-1].pop("started"), **usage)

        self.active = flight = [reason, getattr(model, "cancel", None)]
        if run:
            future = asyncio.run_coroutine_threadsafe(
                run(messages, tools, read=read, evolve=stage, record=record), _model_loop())
            flight[1] = future.cancel
        self.lock.release()
        error = None
        try:
            args = (messages, tools) if tools else (messages,)
            result = future.result() if run else model.complete(*args)
        except Exception as exc:
            error = exc
        finally:
            self.lock.acquire()
        if steps and "started" in steps[-1]:
            self.body.meter(MIND, "model", model.name, 0, started=steps[-1]["started"], failed=True)
        if self.active is not flight:
            return None
        self.active = None
        if error:
            if not steps:
                self.body.meter(MIND, "model", model.name, 0, failed=True)
            raise error
        if self.evolve:
            actions.extend(call["args"] for call in result.get("tool_calls", []) if call["name"] == BODY)
        return dict(result, steps=steps, actions=actions)

    def pain(self, kind, target, detail, origin="self"):
        path = "sys/pain.jsonl"
        row = dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin,
                   kind=kind, target=target, detail=str(detail)[:512])
        self.body.append(path, canonical(row) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        triggers = self.body.read_json(TRIGGERS, KERNEL)
        new = dict(id=name, kind=kind, origin="self", enabled=True, **fields)
        self.set_triggers([t for t in triggers if t["id"] != name] + [new], KERNEL)

    def _private(self, path):
        if (not isinstance(path, str) or not path.startswith(SANDBOX_WRITABLE_PREFIXES)
                or "\\" in path or str(self.body.path(path).relative_to(self.body.root)) != path):
            raise ValueError(f"invalid private path: {path}")

    def _checked(self, action):
        for path, text in action.get("writes", {}).items():
            self._private(path)
            script = path in ("data/on_signal.js", SCRIPT) or path.startswith("data/assembly/") and path.endswith(".js")
            if not isinstance(text, str) or script and len(text.encode()) > 4096:
                raise ValueError("invalid body text")
        return action

    def _evolve(self, action, actor=MIND):
        for path, text in self._checked(action).get("writes", {}).items():
            self.body.write(path, text.encode(), actor)
            if path == "data/on_signal.js":
                self._install("on_signal", "on_signal")
        seconds = action.get("next_timer_s")
        if type(seconds) is int and 0 <= seconds <= 86400:
            self._install("self_timer", "once", due=self.body.clock() + seconds)
        receipt = action.get("expectation") if actor == MIND else None
        if isinstance(receipt, dict) and all(isinstance(receipt.get(k), str) for k in ("target", "expected_signal")):
            self.events.append("expectation", dict(target=receipt["target"], expected_signal=receipt["expected_signal"]), MIND)

    def on_signal(self, signal, *, queue=True):
        self.signal_intercepted = self.signal_wake = False
        if not self.evolve or not any(t["kind"] == "on_signal" and t.get("enabled", True)
                                      for t in self.body.read_json(TRIGGERS, KERNEL)):
            return
        self.signal_intercepted = True
        path = "data/on_signal.js"
        try:
            code = self.body.read(path, MIND).decode()
            state = self.body.read_json("wake/signal.json", KERNEL)
            result = run_signal_script(code, signal, state, lambda p: self.body.read(p, MIND), body=self.body)
            if type(result.get("wake", False)) is not bool or type(result.get("next_timer_s")) not in (int, type(None)):
                raise ValueError("invalid signal scheduling result")
            self._evolve(result, "sandbox")
            self.signal_wake = result.get("wake", False)
            if self.signal_wake and queue:
                self.body.append("wake/signals.jsonl", canonical(signal) + b"\n", KERNEL)
            self.body.write_json("wake/signal.json", result.get("state", state), KERNEL)
            if "data/emit.txt" in result.get("writes", {}):
                return self._deliver(f"signal-{self.body.ledger_seq}", result["writes"]["data/emit.txt"])
        except Exception as exc:
            self.pain("sandbox_fault", path, exc)

    def _deliver(self, key, text):
        path = f"outbox/{key}.txt"
        self.body.write(path, text.encode(), KERNEL)
        return path

    def _seed_script(self):
        package = Path(__file__).parent
        if self.body.exists(SCRIPT) and sha256(self.body.read(SCRIPT, KERNEL)) != "0882c11a47fde30791985f7daf2bb5afa31d3aa4df29a3de3a3ad35d567ef566":
            return
        for file in (package / "assembly").glob("*.js"):
            if not self.body.exists(path := f"data/assembly/{file.name}"):
                self.body.write(path, file.read_bytes(), DESIGNER)
        self.body.write(SCRIPT, (package / "assemble.js").read_bytes(), DESIGNER)

    def init(self):
        if self.body.exists(GUARD):
            raise BodyError("body already initialised")
        self.body.write_json(GUARD, DEFAULTS["guard"], DESIGNER)
        self.body.write("data/identity.md", DEFAULT_IDENTITY.encode(), DESIGNER)
        self._seed_script()
        self.body.write_json(TRIGGERS, DEFAULTS["triggers"], DESIGNER)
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
        triggers = {t["id"]: t for t in self.body.read_json(TRIGGERS, KERNEL, []) if t.get("enabled", True)}
        state = self.body.read_json(WAKE_STATE, KERNEL, dict(timers={}, files={}, inbox=[]))
        before = canonical(state)
        reasons = [r for r in state.get("pending", []) if r["trigger"] in triggers]
        dirty, timers = [], state["timers"]
        for key, t in triggers.items():
            kind = t["kind"]
            if kind == "inbox":
                for rel in sorted(set(self.body.glob("inbox/*.txt")) - set(state["inbox"])):
                    text = self.body.read(rel, KERNEL).decode(errors="replace")
                    event = self.events.append("user_message", dict(address=f"file:{rel}", text=text), KERNEL)
                    state["inbox"].append(rel)
                    reasons.append(dict(trigger=key, kind=kind, event=event["seq"], text=text))
                continue
            if kind == "on_signal" and self.body.exists("wake/signals.jsonl"):
                rows = self.body.read("wake/signals.jsonl", KERNEL).splitlines()
                reasons.extend(dict(trigger=key, kind="signal", signal=json.loads(row))
                               for row in rows[state.get("signal_seq", 0):])
                state["signal_seq"] = len(rows)
                continue
            if kind in ("timer", "once"):
                due = t["due"] if kind == "once" else timers.setdefault(key, now) + t["every_s"]
                if now < due or kind == "once" and timers.get(key) == due:
                    continue
                timers[key] = due if kind == "once" else now
                marks = [dict(trigger=key, kind="timer")]
            elif kind == "file_changed":
                previous = state["files"].get(key)
                current = state["files"][key] = {}
                for rel in self.body.glob(t["glob"]):
                    path = self.body.path(rel)
                    if path.relative_to(self.body.root).parts[0] not in PROTECTED_DIRS:
                        stat = path.stat()
                        current[rel] = [stat.st_mtime_ns, stat.st_size]
                if previous is None:
                    continue
                marks = [dict(trigger=key, kind=kind, address=f"file:{p}")
                         for p in sorted(current.keys() | previous.keys()) if current.get(p) != previous.get(p)]
            else:
                continue
            for mark in marks:
                self.on_signal(mark, queue=False)
                if self.signal_wake or not self.signal_intercepted and t.get("wake", True):
                    reasons.append(mark)
                elif not self.signal_intercepted:
                    dirty.append(mark)
        if dirty:
            self.body.write_json(DIRTY, self.body.read_json(DIRTY, KERNEL, default=[]) + dirty, KERNEL)
        state["pending"] = reasons
        changed = canonical(state) != before
        if changed:
            self.body.write_json(WAKE_STATE, state, KERNEL)
        if not reasons or now < state.get("retry_at", 0) or (not changed and self._fuse()):
            return
        batch, remaining = split_pending(reasons, state.get("batch_limit", 8192))
        call_id = self._wake(batch)
        if call_id is False:
            return None
        if call_id:
            state["pending"] = remaining
            state.pop("retry_at", None)
            state.pop("failures", None)
            if not remaining:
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

    def wake(self, reasons):
        with self.lock:
            if not self.active:
                return self._wake(reasons)

    def _wake(self, reasons):
        trigger = dict(reasons=reasons, history_from_wakes=True, project_inbox=True, delivered_history=True)
        trigger.update(body_tool=self.evolve, runtime=2, history_chars=512 if self.evolve else 4096)
        if self.evolve and self.body.exists("sys/pain.jsonl"):
            trigger["feedback"] = json.loads(self.body.read("sys/pain.jsonl", KERNEL).splitlines()[-1])
            trigger["feedback"]["detail"] = trigger["feedback"]["detail"][:96]
        self.events.append("wake", trigger, KERNEL)
        tripped = self._fuse()
        if tripped:
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        started, version = self.body.timer(), self.rules.head(KERNEL)
        view = LiveView(self.body, self.events, trigger)
        try:
            self._seed_script()
            tools = offered_tools(view)
            messages, segments = assemble(*self.rules.load(version, KERNEL), view, tools)
        except Exception as exc:
            self.pain("assembly_fault", version, exc)
            return None
        if view.assembly_fault:
            self.pain("sandbox_fault", "data/assemble.js", messages[0]["content"])
        record = dict(trigger=trigger, log_seq=view.log_seq, ledger_seq=view.ledger_seq, files=view.files,
                      rules_version=version, segments=segments, context_hash=context_hash(messages), tools=tools,
                      script_sha256=view.script_sha256, accounting_version=view.accounting_version, note_paths=view.note_paths,
                      script_output=view.script_output, step_runs=view.step_runs, assembly_fault=view.assembly_fault,
                      assembly_timed_out=(view.assembly_fault or "").startswith("timeout:"))
        try:
            result = self._infer(messages, tools, reasons[0] if reasons else {}, record)
            if result is None:
                return False
        except Exception as exc:
            self.auth_failed = getattr(exc, "status_code", getattr(exc, "code", None)) in (401, 403)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            return None
        usage = {key: result[key] for key in ("prompt_tokens", "completion_tokens")}
        if not result["steps"]:
            self.body.meter(MIND, "model", self.model.name, 0, started=started, **usage)
        call_id = f"{len(self.body.glob('calls/*.json')) + 1:06d}"
        record.update(call_id=call_id, ts=self.body.clock(), model=self.model.name, steps=result["steps"],
                      tool_calls=result.get("tool_calls") or [], internal_calls=result.get("internal_calls", []), **usage)
        if "driver_input" in result:
            record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        record["response"] = self.body.blob_put(result["text"].encode(), KERNEL)
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"], tool_calls=[c["name"] for c in record["tool_calls"]],
                                                  receipt=sha256(canonical(record))), MIND)
        self._deliver(call_id, result["text"])
        if not view.desk and self.body.exists(DIRTY):
            self.body.write_json(DIRTY, [], KERNEL)
        for action in result["actions"]:
            try:
                self._evolve(action)
            except (BodyError, ValueError, OSError) as exc:
                self.pain("sandbox_fault", BODY, exc)
        return call_id
