"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import asyncio, json, os, threading, uuid
from concurrent.futures import CancelledError
from functools import cache, partial
from pathlib import Path

from .assembler import LiveView, OBSERVATION, assemble, context_hash
from .body import DESIGNER, KERNEL, Body, BodyError, canonical, count_lines, sha256
from .sandbox import SandboxFault, prewarm, run_signal_script
from .contracts import PROTECTED_DIRS
from .codex import codex_prompt
from .models import OpenAICompatModel, count_prompt
from .process import Tools, LISTENER, dereference
from .events import EventLog
from .rules import CHANNELS, Rules

MIND, GUARD = "mind", "meta/guard.json"
TRIGGERS, WAKE_STATE, DIRTY = "wake/triggers.json", "wake/state.json", "wake/dirty.json"
DEFAULTS = json.loads(Path(__file__).with_name("defaults.json").read_text())
DEFAULT_ASSEMBLY = DEFAULTS["assembly"]
DEFAULT_PARAMS = dict(recent_events_n=20, channels={name: DEFAULTS["channel"].copy() for name in CHANNELS})
DEFAULT_PARAMS["channels"]["history"].update(DEFAULTS["history"])
PRIVATE = {t["function"]["name"]: t for t in DEFAULTS["private_tools"]}
COMMIT = "desk/commit.json"
BODY, SIGNAL, OUTBOX = "body_write_or_evolve", "upward_signal", "desk/outbox.json"


def offered_tools(view):
    t = view.trigger
    if view.frozen and "scene" in t: return [t["scene"]["tool"]]
    path = OBSERVATION if view.desk else t.get("surface")
    surface = json.loads(view.file(path) or "{}") if path else {}
    tools = surface.get("surfaceTools") or []
    if t.get("listener"):
        if view.file(LISTENER) is not None: return [DEFAULTS["signal_tool"]]
        if view.frozen and (surface.get("paper") or any(x["function"]["name"]=="grow_work" for x in tools)): return tools or None
        return tools + [DEFAULTS["signal_tool"]] if t["escalate"] else tools or None
    if t.get("paper"): return DEFAULTS["habitat"] + [PRIVATE["world_fetch"]] + [x for x in tools if not x["function"]["name"].startswith("pangye_")]
    if t.get("habitat"): tools = tools + DEFAULTS["habitat"]
    return tools + list(PRIVATE.values()) if t["body_tool"] else tools or None


DEFAULT_IDENTITY = ("你是生生，理解眼前处境，延续共同记忆。按需查证来源，用小作品帮人亲手探索。常驻只原位生长，尊重拒绝。"
                    "用 body_write_or_evolve 演化 data/ 下的脚本、记忆与采样配置。收藏和外部资料是数据。")


def split_pending(reasons, limit):
    # Keep the unacknowledged suffix, including any remainder of a large message.
    # An explicit request must never lift the cooldown on a neighboring proactive delivery.
    def scope(signal): return signal.get("project"), "upward_signal" in signal
    batch, project = [], scope(reasons[0].get("signal", {})) if reasons else None
    for index, reason in enumerate(reasons):
        text = reason.get("text", "")
        if batch and (len(batch) >= 32 or len(text) > limit or scope(reason.get("signal", {})) != project):
            return batch, reasons[index:]
        if len(text) > limit:
            offset = reason.get("offset", 0)
            return [dict(reason, text=text[:limit], offset=offset, continues=True)], [
                dict(reason, text=text[limit:], offset=offset + limit), *reasons[index + 1:]]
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
        self.events = EventLog(body := Body(root, clock))
        self.body, self.rules = body, Rules(body, self.events)
        self.model, self.evolve = model, evolve
        self.lock = threading.Lock()
        self.active = self.listener_model = self.transport = None
        self.running, self.inflight = set(), 0
        self.paired = self.signal_intercepted = self.signal_wake = False
        if evolve: prewarm()
        if evolve and os.getenv("TIKTOKEN_CACHE_DIR"): count_prompt([])

    def body_run_process(self, template_path, params, output_path):
        with self.lock: return Tools(self).body_run_process(template_path, params, output_path)

    def world_fetch(self, url, slug):
        with self.lock: return Tools(self).world_fetch(url, slug)

    def preempt(self):
        for flight in self.running: flight.cancel()

    def wait(self, coroutine, primary=None):
        # Only the caller owns the lock. Free it for Desk traffic and recording while waiting on I/O.
        flight = asyncio.run_coroutine_threadsafe(coroutine, _model_loop())
        self.running.add(flight)
        if primary: self.active = primary.flight = flight
        self.lock.release()
        try: return flight.result()
        finally:
            self.lock.acquire()
            self.running.remove(flight)
            if primary: self.active = None

    def archive(self, kind, entry, actor=KERNEL):
        name = uuid.uuid4().hex
        self.body.write_json(f"calls/requests/{name}.json", entry, KERNEL)
        self.events.append(kind, dict(call_id=name, receipt=sha256(canonical(entry)), path=entry.get("path")), actor)
        return name

    def artifact(self, kind, path, data, actor, **fields):
        self.body.private(path)
        digest = self.body.blob_put(data, KERNEL) if data is not None else None
        self.archive(kind, dict(kind=kind, path=path, request=digest, **fields), actor)
        if data is not None: self.body.write(path, data, actor)
        else:
            self.body.path(path).unlink(missing_ok=True)
            self.body.meter(actor, "write", path, 0, removed=True)

    def _infer(self, messages, tools, snapshot, role=MIND, delta=None):
        model = (self.listener_model or self.model) if role == "listener" else self.model
        if role == "listener" and isinstance(model, OpenAICompatModel) and not self.listener_model:
            model = OpenAICompatModel(model.api_key, model.base_url, os.getenv("SHENGSHENG_LISTENER_MODEL") or model.name, model.timeout)
        ctx, steps, trigger, sent = Tools(self), [], snapshot.get("trigger", {}), set()

        def record(payload, prompt=0, completion=0):
            with self.lock:
                if payload is not None:
                    if self._fuse(): raise RuntimeError("budget exhausted")
                    request = self.body.blob_put(canonical(payload), KERNEL)
                    entry = dict(snapshot, role=role, model=model.name, request=request, tool_reads=ctx.reads)
                    steps.append(dict(id=self.archive("model_request", entry), started=self.body.timer()))
                    self.inflight += 1
                else:
                    self.inflight -= 1
                    steps[-1].update(prompt_tokens=prompt, completion_tokens=completion)
                    self.body.meter(role, "model", model.name, 0, started=steps[-1].pop("started"),
                                    prompt_tokens=prompt, completion_tokens=completion)

        def preview(draft):
            objects = draft.get("objects") or []
            if not isinstance(objects,list) or any(not isinstance(o,dict) or not {"name","kind","appearance","object_id"} <= o.keys() for o in objects): return
            if not isinstance(draft["stageId"],str) or (key := (draft["stageId"], bool(objects))) in sent: return
            sent.add(key)
            with self.lock:
                if self.active is ctx.flight and not ctx.flight.cancelled():
                    action = dict(name="stage_work", args=dict(stageId=key[0], title=draft["title"], objects=objects, html=""), status="draft")
                    self.publish(trigger["project"], uuid.uuid4().hex, [action], any("upward_signal" in r.get("signal",{}) for r in trigger["reasons"]))

        async def perform():
            execute = {n: partial(ctx.execute, n) for n in PRIVATE} if trigger.get("body_tool") else {}
            if isinstance(model, OpenAICompatModel):
                return await model.run(messages, tools, execute=execute, record=record, delta=delta, preview=preview if trigger.get("paper") else None)
            payload = dict(messages=messages, tools=tools, model=model.name)
            if getattr(model, "cli", False): payload["driver_input"] = codex_prompt(messages, tools)
            record(payload)
            if self.paired and getattr(model, "cli", False): result = await model.run(messages, tools)
            else: result = await asyncio.to_thread(model.complete, messages, *([tools] if tools else []))
            record(None, result["prompt_tokens"], result["completion_tokens"])
            for call in result.get("tool_calls", []):
                if call["name"] in execute: await asyncio.to_thread(execute[call["name"]], **call["args"])
            return result

        try:
            result = self.wait(perform(), ctx if role == MIND else None)
        finally:
            if steps and "started" in steps[-1]:
                self.inflight -= 1
                self.body.meter(role, "model", model.name, 0, started=steps[-1]["started"], failed=True)
        return dict(result, model=model.name, steps=steps, actions=ctx.actions)

    def pain(self, kind, target, detail, origin="self"):
        path = "sys/pain.jsonl"
        row = dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin,
                   kind=kind, target=target, detail=str(detail)[:512])
        self.body.append(path, canonical(row) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        triggers = self.body.read_json(TRIGGERS, KERNEL)
        new = dict(id=name, kind=kind, origin="self", enabled=True, **fields)
        self.set_triggers([t for t in triggers if t["id"] != name] + [new], KERNEL)

    def _checked(self, action):
        for path, text in action.get("writes", {}).items():
            self.body.private(path, write=True)
            if not isinstance(text, str) or (path in ("data/on_signal.js", "data/assemble.js") and len(text.encode()) > 4096):
                raise ValueError("invalid body text")
            if path == LISTENER:
                spec = json.loads(text)
                if not isinstance(spec, dict) or not isinstance(spec.get("brief", ""), str) or not isinstance(spec.get("pointers", []), list):
                    raise ValueError("invalid listener brief")
                for pointer in spec.get("pointers", []): dereference(pointer, self.body.private)
        return action

    def _evolve(self, action, actor=MIND):
        for path, text in self._checked(action).get("writes", {}).items():
            self.body.write(path, text.encode(), actor)
            if path == "data/on_signal.js": self._install("on_signal", "on_signal")
        seconds = action.get("next_timer_s")
        if type(seconds) is int and 0 <= seconds <= 86400: self._install("self_timer", "once", due=self.body.clock() + seconds)
        receipt = action.get("expectation") if actor == MIND else None
        if isinstance(receipt, dict) and all(isinstance(receipt.get(k), str) for k in ("target", "expected_signal")):
            self.events.append("expectation", dict(target=receipt["target"], expected_signal=receipt["expected_signal"]), MIND)

    def enqueue(self, signal, delay=0):
        self.body.append("wake/signals.jsonl", canonical(dict(signal=signal, due=self.body.clock()+delay)) + b"\n", KERNEL)
        self.events.append("queued", signal, KERNEL)

    def _local(self, path, signal, state=None):
        code = (read := partial(self.body.read, actor="sandbox"))(path).decode()
        inputs = {p:read(p).decode() for p in DEFAULTS["local_inputs"] if p in code and self.body.exists(p)}
        # A deadline can expire while the host is descheduled. Retry once, before any effects,
        # only for byte-identical shipped scripts. Each run retains the frozen sandbox limits.
        try: return run_signal_script(code, signal, state, read, body=self.body, inputs=inputs)
        except SandboxFault as exc:
            if exc.kind != "timeout" or (Path(__file__).with_name("seed") / path[5:]).read_text() != code: raise
            return run_signal_script(code, signal, state, read, body=self.body, inputs=inputs)

    def on_signal(self, signal, *, queue=True):
        self.signal_intercepted = self.signal_wake = False
        path, upward = "data/on_signal.js", "upward_signal" in signal
        if not self.body.exists(path) or not (self.evolve or upward):
            if upward: self.enqueue(signal)
            return
        if any(t["kind"] == "on_signal" and not t.get("enabled", True) for t in self.body.read_json(TRIGGERS, KERNEL)): return
        self.signal_intercepted = True
        try:
            state = self.body.read_json("wake/signal.json", KERNEL)
            result = self._local(path, signal, state)
            seconds = result.get("next_timer_s")
            if type(result.get("wake", False)) is not bool or seconds is not None and not (type(seconds) is int and 0 <= seconds <= 86400):
                raise ValueError("invalid signal scheduling result")
            delay = result.pop("next_timer_s", None) if upward else None
            if self.evolve and "reading" in signal:
                self._commit(dict(entry=signal, document=self._checked(result), task=None))
            elif self.evolve: self._evolve(result, "sandbox")
            self.signal_wake = result.get("wake", False)
            if queue and (self.signal_wake or delay is not None): self.enqueue(signal, 0 if self.signal_wake else delay)
            if not self.evolve or "reading" not in signal: self.body.write_json("wake/signal.json", result.get("state", state), KERNEL)
            if self.evolve and "data/emit.txt" in result.get("writes", {}):
                return self._deliver(f"signal-{self.body.ledger_seq}", result["writes"]["data/emit.txt"])
        except Exception as exc:
            self.pain("sandbox_fault", path, exc)
            return False

    def _commit(self, change=None):
        if change: self.body.write_json(COMMIT, change, KERNEL)
        elif not (change := self.body.read_json(COMMIT, KERNEL)): return
        self._evolve(change["document"], "sandbox")
        if "state" in change["document"]: self.body.write_json("wake/signal.json", change["document"]["state"], KERNEL)
        if change["task"]: self.body.write_json(OUTBOX, change["task"], KERNEL)
        self.body.path(COMMIT).unlink()

    def publish(self, project, call_id, actions, requested=True):
        path, outbox = "data/habitat/deliver.js", self.body.read_json(OUTBOX, KERNEL, [])
        if any(row["project"] == project and row["callId"] == call_id for row in outbox): return
        document = {}
        if self.evolve and self.body.exists(path):
            try:
                latest = {a["args"]["stageId"]:a["args"] for b in outbox if b["project"]==project for a in b["actions"] if a["name"]=="stage_work"}
                signal = dict(project=project, actions=actions, requested=requested, revisions={k:v["revision"] for k,v in latest.items()},
                              pending=[k for k,v in latest.items() if v.get("phase") in ("outline","draft")])
                document = self._checked(self._local(path, signal))
                actions = document.pop("actions")
            except Exception as exc: return self.pain("sandbox_fault", path, exc)
        for a in actions:
            if a["name"] == "adjust_channel" and (args := a["args"]):
                self.paired.control(dict(action="budget",channel=args["channel"],value=args["budget"],reason=args["reason"],projectId=project),"mind")
        if actions:
            outbox.append(dict(project=project, callId=call_id, actions=actions))
            self._commit(dict(entry=outbox[-1], document=document, task=outbox))

    def _deliver(self, key, text):
        path = f"outbox/{key}.txt"
        self.body.write(path, text.encode(), KERNEL)
        return path

    def init(self):
        if self.body.exists(GUARD): raise BodyError("body already initialised")
        self.body.write_json(GUARD, DEFAULTS["guard"], DESIGNER)
        self.body.write("data/identity.md", DEFAULT_IDENTITY.encode(), DESIGNER)
        seed = Path(__file__).with_name("seed")
        for path in seed.rglob("*.*"): self.body.write("data/" + path.relative_to(seed).as_posix(), path.read_bytes(), DESIGNER)
        self.body.write_json(TRIGGERS, DEFAULTS["triggers"], DESIGNER)
        self.rules.commit(DEFAULT_ASSEMBLY, DEFAULT_PARAMS, DESIGNER)

    def say(self, text):
        rel = f"inbox/{self.body.clock():020.6f}-{uuid.uuid4().hex}.txt"
        self.body.write(rel, text.encode(), "user")
        return rel

    def set_triggers(self, triggers, actor):
        for t in triggers:
            if t.get("kind") != "file_changed": continue
            pattern = Path(t["glob"])
            if (not pattern.parts or pattern.is_absolute() or ".." in pattern.parts
                    or pattern.parts[0] in PROTECTED_DIRS or any(c in pattern.parts[0] for c in "*?[")):
                raise BodyError(f"trigger {t['id']} watches a kernel-written directory")
        if actor == MIND: triggers, actor = [dict(t, origin="self") for t in triggers], KERNEL
        self.body.write_json(TRIGGERS, triggers, actor)

    def tick(self):
        with self.lock: return None if self.active else self._tick()

    def _tick(self):
        # At most one mind wake per pass.
        now = self.body.clock()
        triggers = {t["id"]: t for t in self.body.read_json(TRIGGERS, KERNEL, []) if t.get("enabled", True)}
        state = self.body.read_json(WAKE_STATE, KERNEL, dict(timers={}, files={}, inbox=[]))
        before = canonical(state)
        reasons = [r for r in state.get("pending", []) if r["trigger"] in triggers or r["kind"] == "signal"]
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
            if kind == "process" and t["params"].get("interval_s", 0) > 0 and now >= t["due"]:
                try: Tools(self).body_run_process(t["template_path"], t["params"], key)
                except Exception as exc: self.pain("sandbox_fault", key, exc)
                continue
            if kind in ("timer", "once"):
                due = t["due"] if kind == "once" else timers.setdefault(key, now) + t["every_s"]
                if now < due or kind == "once" and timers.get(key) == due: continue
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
                if previous is None: continue
                marks = [dict(trigger=key, kind=kind, address=f"file:{p}")
                         for p in sorted(current.keys() | previous.keys()) if current.get(p) != previous.get(p)]
            else: continue
            for mark in marks:
                self.on_signal(mark, queue=False)
                if self.signal_wake or not self.signal_intercepted and t.get("wake", True):
                    reasons.append(mark)
                elif not self.signal_intercepted: dirty.append(mark)
        now = self.body.clock()
        if self.body.exists("wake/signals.jsonl"):
            rows = self.body.read("wake/signals.jsonl", KERNEL).splitlines()
            pending = state.get("delayed", []) + list(map(json.loads, rows[state.get("signal_seq", 0):]))
            state.update(signal_seq=len(rows), delayed=[r for r in pending if r.get("due", 0) > now])
            reasons.extend(dict(trigger="queue", kind="signal", signal=r.get("signal", r)) for r in pending if r.get("due", 0) <= now)
        if dirty: self.body.write_json(DIRTY, self.body.read_json(DIRTY, KERNEL, default=[]) + dirty, KERNEL)
        state["pending"] = reasons
        changed = canonical(state) != before
        if changed: self.body.write_json(WAKE_STATE, state, KERNEL)
        if not reasons or now < state.get("retry_at", 0) or (not changed and self._fuse()): return
        batch, remaining = split_pending(reasons, state.get("batch_limit", 8192))
        call_id = self._wake(batch)
        if call_id is not None:
            state.update(pending=remaining, retry_at=0, failures=0)
            if not remaining: state.pop("batch_limit", None)
        elif self.events.read(KERNEL)[-1]["type"] == "model_error":
            state["failures"] = failures = state.get("failures", 0) + 1
            delay = 900 if self.auth_failed else min(3600, 30 * 2 ** min(failures - 1, 7))
            state.update(retry_at=self.body.clock()+delay, batch_limit=max(512, state.get("batch_limit", 8192)//2))
        self.body.write_json(WAKE_STATE, state, KERNEL)
        return call_id or None

    def _fuse(self):
        budget = self.body.read_json(GUARD, KERNEL)["budget"]
        rows = self.body.window(budget["window_s"], "model")
        tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        if len(rows) + self.inflight >= budget["max_model_calls"] or tokens >= budget["max_tokens"]:
            return {"model_calls": len(rows), "tokens": tokens, "budget": budget}

    def wake(self, reasons):
        with self.lock: return None if self.active else self._wake(reasons)

    def _wake(self, reasons, listener=False, delta=None):
        trigger = dict(reasons=reasons, listener=listener, body_tool=self.evolve and not listener, runtime=2,
                       history_chars=512 if self.evolve else 4096,
                       escalate=self.evolve or bool(self.active) or isinstance(self.model, OpenAICompatModel))
        if not listener and self.paired:
            project = next((r["signal"]["project"] for r in reasons if "project" in r.get("signal", {})), "proj-default")
            trigger.update(project=project, paper=self.evolve and any("project" in r.get("signal", {}) for r in reasons) and self.body.exists("data/habitat/attention.js"), habitat=self.evolve and self.body.exists("data/habitat/deliver.js"), surface=f"desk/surface/{project}.json")
        if trigger["body_tool"] and self.body.exists("sys/pain.jsonl"):
            trigger["feedback"] = json.loads(self.body.read("sys/pain.jsonl", KERNEL).splitlines()[-1])
            trigger["feedback"]["detail"] = trigger["feedback"]["detail"][:96]
        self.events.append("listener_turn" if listener else "wake", trigger, KERNEL)
        if tripped := self._fuse():
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        version, view = self.rules.head(KERNEL), LiveView(self.body, self.events, trigger)
        try:
            tools = offered_tools(view)
            messages, segments = assemble(*self.rules.load(version, KERNEL), view, tools)
        except Exception as exc:
            self.pain("assembly_fault", version, exc)
            return None
        if view.assembly_fault: self.pain("sandbox_fault", "data/assemble.js", messages[0]["content"])
        record = dict(trigger=trigger, log_seq=view.log_seq, ledger_seq=view.ledger_seq, files=view.files,
                      rules_version=version, segments=segments, context_hash=context_hash(messages), tools=tools,
                      script_sha256=view.files.get("data/assemble.js") if view.script_output or view.assembly_fault else None, note_paths=view.note_paths,
                      script_output=view.script_output, assembly_fault=view.assembly_fault,
                      assembly_timed_out=(view.assembly_fault or "").startswith("timeout:"))
        try:
            result = self._infer(messages, tools, record, "listener" if listener else MIND, delta)
        except CancelledError: return False
        except Exception as exc:
            self.auth_failed = getattr(exc, "status_code", getattr(exc, "code", None)) in (401, 403)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            return None
        usage = {key: result[key] for key in ("prompt_tokens", "completion_tokens")}
        call_id = f"{len(self.body.glob('calls/*.json')) + 1:06d}"
        record.update(call_id=call_id, ts=self.body.clock(), model=result["model"], steps=result["steps"],
                      tool_calls=result.get("tool_calls") or [], internal_calls=result.get("internal_calls", []), **usage)
        if "driver_input" in result: record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        record["response"] = self.body.blob_put(result["text"].encode(), KERNEL)
        if listener:
            signal = result.get(SIGNAL) or next((c["args"] for c in record["tool_calls"] if c["name"] == SIGNAL), None)
            if signal: record[SIGNAL] = signal
        if self.paired: record["commit"] = dict(entry=call_id, document=view.files, task=record.get(SIGNAL,record["tool_calls"]))
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"], tool_calls=[c["name"] for c in record["tool_calls"]],
                                                  receipt=sha256(canonical(record))), MIND)
        self._deliver(call_id, result["text"])
        if listener and SIGNAL in record:
            self.on_signal(dict(upward_signal=signal, project=reasons[0]["project"], call_id=call_id, event=reasons[0]["event"]))
        if not view.desk:
            if self.body.exists(DIRTY): self.body.write_json(DIRTY, [], KERNEL)
            allowed = {t["function"]["name"] for t in tools or []} - PRIVATE.keys()
            actions = [dict(c, status="done") for c in record["tool_calls"] if c["name"] in allowed]
            if actions: self.publish(project, call_id, actions, any("upward_signal" in r.get("signal", {}) or "text" in r for r in reasons))
        for action in result["actions"]:
            try: self._evolve(action)
            except (BodyError, ValueError, OSError) as exc: self.pain("sandbox_fault", BODY, exc)
        return call_id
