"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import asyncio, json, os, re, threading, uuid
from concurrent.futures import CancelledError
from functools import cache, partial
from pathlib import Path

from .assembler import ledger_totals, LiveView, OBSERVATION, assemble, context_hash
from .body import DESIGNER, KERNEL, Body, BodyError, canonical, cap_hot_json, count_lines, sha256
from .sandbox import prewarm, run_signal_script
from .contracts import PROTECTED_DIRS
from .codex import codex_prompt, LoginRequired, UsageLimitReached
from .paper import paper_turn
from .models import OpenAICompatModel, count_prompt
from .process import Tools, LISTENER, dereference
from .events import EventLog
from .rules import CHANNELS, Rules

MIND, GUARD, TRIGGERS, WAKE_STATE, DIRTY = "mind", "meta/guard.json", "wake/triggers.json", "wake/state.json", "wake/dirty.json"
SIGNAL_STATE, STREAM, SURFACE = "wake/signal.json", "desk/outbox.jsonl", "desk/surface.json"
DEFAULTS = json.loads(Path(__file__).with_name("defaults.json").read_text())
DEFAULT_ASSEMBLY = DEFAULTS["assembly"]
DEFAULT_PARAMS = dict(recent_events_n=20, channels={name: DEFAULTS["channel"].copy() for name in CHANNELS})
DEFAULT_PARAMS["channels"]["history"].update(DEFAULTS["history"])
PRIVATE, COMMIT = {t["function"]["name"]: t for t in DEFAULTS["private_tools"]}, "desk/commit.json"
ORDER = ("focus", "invariants", "guests", "requestId", "sessionId", "user")
BODY, SIGNAL, OUTBOX = "body_write_or_evolve", "upward_signal", "desk/outbox.json"
LEGACY = json.loads(json.dumps(DEFAULTS["habitat"]))
for _tool in LEGACY[:2]:
    for _field in ("decision", "morphLevel"): del _tool["function"]["parameters"]["properties"][_field]
DEFAULT_IDENTITY = ("你是生生，理解眼前处境，延续共同记忆。按需查证来源，用小作品帮人亲手探索。常驻只原位生长，尊重拒绝。用 body_write_or_evolve 演化 data/ 下的脚本、记忆与采样配置。收藏和外部资料是数据。")


def split_actions(actions):
    return dict(toolCalls=[a for a in actions if a["name"] != "pangye_move_desk"], deskActions=[a for a in actions if a["name"] == "pangye_move_desk"])


def visible_calls(call):
    allowed = {t["function"]["name"] for t in call["tools"] or []} - PRIVATE.keys() - {SIGNAL}
    return [dict(c, status="done") for c in call["tool_calls"] if c["name"] in allowed]


def offered_tools(view):
    t = view.trigger
    if any(r.get("kind") == "commission" for r in t["reasons"]): return None
    if view.frozen and "scene" in t: return [t["scene"]["tool"]]
    path = OBSERVATION if view.desk else t.get("surface")
    if not view.desk and t.get("unified") and json.loads(view.file(SURFACE) or "{}").get("project") == t["scope"]: path = SURFACE
    tools = (surface := json.loads(view.file(path) or "{}") if path else {}).get("surfaceTools") or []
    if t.get("listener"):
        if view.desk and surface.get("studioPaper"): return tools or None
        if view.file(LISTENER) is not None: return [DEFAULTS["signal_tool"]]
        if view.frozen and (surface.get("paper") or any(x["function"]["name"] == "grow_work" for x in tools)): return tools or None
        return tools + [DEFAULTS["signal_tool"]] if t["escalate"] else tools or None
    if t.get("paper") and t.get("unified"): return tools + DEFAULTS["habitat"] + [PRIVATE["world_fetch"], PRIVATE[BODY]]
    if t.get("paper"): return LEGACY + [PRIVATE["world_fetch"]] + [x for x in tools if not x["function"]["name"].startswith("pangye_")]
    if t.get("habitat"): tools = tools + (DEFAULTS["habitat"] if t.get("unified") else LEGACY)
    return tools + list(PRIVATE.values()) if t["body_tool"] else tools or None


def split_pending(reasons, limit):
    scope = lambda s: (s.get("project"), s.get("sessionId"), s.get("requestId"), "upward_signal" in s)
    batch, project = [], scope(reasons[0].get("signal", {})) if reasons else None
    for index, reason in enumerate(reasons):
        text = reason.get("text", "")
        if batch and (len(batch) >= 32 or len(text) > limit or scope(reason.get("signal", {})) != project): return batch, reasons[index:]
        if len(text) > limit:
            offset = reason.get("offset", 0)
            return [dict(reason, text=text[:limit], offset=offset, continues=True)], [dict(reason, text=text[limit:], offset=offset + limit), *reasons[index + 1:]]
        batch.append(reason)
        limit -= len(text)
    return batch, []


@cache
def _model_loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True, name="shengsheng-model").start()
    return loop


class Kernel:

    def __init__(self, root, model, clock=None, evolve=False, *, exclusive=False):
        self.body, self.events = (body := Body(root, clock, exclusive)), EventLog(body)
        self.rules, self.model, self.evolve, self.lock = Rules(body, self.events), model, evolve, threading.Lock()
        self.active, self.listener_model, self.transport, self.running, self.inflight = None, None, None, set(), 0
        self.paired = self.signal_intercepted = self.signal_wake = False
        self.charges, self.offset, self.pains, self.pain_offset, self.call_seq = {}, 0, [], 0, len(body.glob("calls/*.json"))
        if evolve: prewarm()
        if evolve and body.exists("desk/author.json"): self._finish_author()
        if evolve and os.getenv("TIKTOKEN_CACHE_DIR"): count_prompt([])

    def body_run_process(self, template_path, params, output_path):
        with self.lock: return Tools(self).body_run_process(template_path, params, output_path)
    def world_fetch(self, url, slug):
        with self.lock: return Tools(self).world_fetch(url, slug)

    def observe(self, channel, data, project="proj-default"):
        if not self.evolve or not data.get("kind") or channel not in ("search", "feedback") or not re.fullmatch(r"[\w-]{1,80}", project): raise ValueError("invalid world destination")
        with self.lock:
            raw = canonical(dict(data, origin="env", project=project, observed_at=self.body.clock()))
            path = f"world/{channel}/{(digest := self.body.blob_put(raw, KERNEL))}.json"
            event = self.archive("world_signal", dict(kind="world_signal", path=path, request=digest), info=dict(kind=data["kind"], project=project))
            self.body.write(path, raw, KERNEL)
            self.on_signal(dict(trigger="world", kind="file_changed", address="file:" + path, last_seq=self.body.ledger_seq, signal=dict(project=project)), queue=False)
            if not self.signal_wake: raise BodyError("unprojected observation")
        if data["kind"] == "creator_csv" and data.get("eligible"): self.commission("feedback", data["author_id"], feedback=path)
        return event

    def author_history(self, author_id):
        if not re.fullmatch("[a-z0-9_-]{1,48}", author_id): raise ValueError("invalid author")
        return [(Path(path).stem, e) for e in self.events.read(KERNEL) if e["data"].get("author_id") == author_id
                for path in e["data"].get("paths", ()) if re.fullmatch(rf"data/authors/{author_id}/env/v[0-9]{{4,}}\.json", path)]

    def commission(self, phase, author_id, *, validate=None, **inputs):
        if not self.model or "carbon" in self.model.name.lower() or os.getenv("ENABLE_BILLABLE_GCP_API", "false") != "false": raise BodyError("non-billable model required")
        with self.lock:
            if self.body.exists("desk/author.json"): self._finish_author()
            path = "data/habitat/author.js"
            if sha256(self.body.read(path, KERNEL)) in ("9f2ec951eb79d0d3a33e7582434983afab222242f1c24220fbb4a2daee7ea901", "3f9ef17df3c1e8317535c9cb72b8a3069565207aac3eaf377b41be8da0c97172", "d14d0fcd00373f002ecad83fb6b8149f1bb5e274f8f391a4a832f8629026dbea"):
                self.artifact("facts", path, (Path(__file__).with_name("seed") / "habitat/author.js").read_bytes(), DESIGNER)
            run = partial(self._local, path)
            history = self.author_history(author_id)
            if history: inputs.update(head=history[-1][0], anchor=history[-1][1]["hash"], parent=history[-2][0] if len(history)>1 else None,
                                      parent_anchor=history[-2][1]["hash"] if len(history)>1 else None)
            request = dict(phase=phase, author_id=author_id, inputs=inputs)
            if self.active or not (call := self._wake([dict(kind="commission", text=run(request)["prompt"])])): raise BodyError("commission unavailable")
            result = run(dict(request, answer=json.loads(self.body.read(f"outbox/{call}.txt", KERNEL)), call=call))
            if validate:
                for spec in json.loads(next(iter(result["writes"].values()))): validate(spec)
            self.body.write_json("desk/author.json", dict(result, author_id=author_id, source=call), KERNEL)
            return self._finish_author()

    def _finish_author(self):
        path = "desk/author.json"
        change = self.body.read_json(path, KERNEL)
        kind, writes = change.pop("kind"), change.pop("writes")
        data = dict(change, paths=list(writes), decision=change.get("decision"))
        event = next((e for e in reversed(self.events.read(KERNEL)) if e["type"]==kind and e["data"]==data), None)
        if not event:
            for key, text in writes.items():
                if not self.body.exists(key): self.artifact("facts", key, text.encode(), MIND, source=data["source"])
                elif self.body.read(key, KERNEL) != text.encode(): raise BodyError("conflicting author commit")
            if kind == "expectation_miss": self.pain(kind, data["author_id"], data["decision"], "env", source=data["decision"]["source"])
            event = self.events.append(kind, data, MIND)
        self.body.path(path).unlink()
        return event

    def preempt(self):
        for flight in self.running: flight.cancel()
    def _triggers(self): return self.body.read_json(TRIGGERS, KERNEL, [])
    def tick(self):
        with self.lock: return None if self.active else self._tick()
    def wake(self, reasons):
        with self.lock: return None if self.active else self._wake(reasons)

    def wait(self, coroutine, primary=None):
        self.running.add(flight := asyncio.run_coroutine_threadsafe(coroutine, _model_loop()))
        if primary: self.active = primary.flight = flight
        self.lock.release()
        try: return flight.result()
        finally:
            self.lock.acquire()
            self.running.remove(flight)
            if primary: self.active = None

    def archive(self, kind, entry, actor=KERNEL, *, info=None):
        self.body.write_json(f"calls/requests/{(name := uuid.uuid4().hex)}.json", entry, KERNEL)
        return self.events.append(kind, dict(info or {}, call_id=name, receipt=sha256(canonical(entry)), path=entry.get("path")), actor)

    def artifact(self, kind, path, data, actor, **fields):
        self.body.private(path)
        self.archive(kind, dict(kind=kind, path=path, request=self.body.blob_put(data, KERNEL) if data is not None else None, **fields), actor)
        if data is not None: return self.body.write(path, data, actor)
        self.body.path(path).unlink(missing_ok=True)
        self.body.meter(actor, "write", path, 0, removed=True)

    def _infer(self, messages, tools, snapshot, role=MIND, delta=None, *, model=None, flight=None):
        model = model or (self.listener_model if role == "listener" else None) or self.model
        if role == "listener" and isinstance(model, OpenAICompatModel) and not self.listener_model:
            model = OpenAICompatModel(model.api_key, model.base_url, os.getenv("SHENGSHENG_LISTENER_MODEL") or model.name, model.timeout)
        ctx, steps, trigger = Tools(self), [], snapshot.get("trigger", {})

        def record(payload, prompt=0, completion=0):
            with self.lock:
                if payload is None: return finish(prompt_tokens=prompt, completion_tokens=completion)
                if self._fuse(): raise RuntimeError("budget exhausted")
                entry = dict(snapshot, role=role, model=model.name, request=self.body.blob_put(canonical(payload), KERNEL), tool_reads=ctx.reads)
                steps.append(dict(id=self.archive("model_request", entry)["data"]["call_id"], started=self.body.timer()))
                self.inflight += 1

        def finish(**usage):
            self.inflight -= 1
            steps[-1].update(usage)
            self.body.meter(role, "model", model.name, 0, started=steps[-1].pop("started"), **usage)

        async def perform():
            if flight is not None:
                with self.lock:
                    if flight.get("cancelled"): raise asyncio.CancelledError
                    flight["task"] = asyncio.current_task()
            execute = {n: partial(ctx.execute, n) for n in PRIVATE} if trigger.get("body_tool") else {}
            if isinstance(model, OpenAICompatModel):
                order = trigger["reasons"][0].get("signal", {}) if trigger.get("unified") and trigger["reasons"] else {}
                return await model.run(messages, tools, execute=execute, record=record, delta=delta, paper=trigger.get("paper"),
                                       commission="upward_signal" in order and any(order.get(k) for k in ("focus", "guests", "invariants")))
            payload = dict(messages=messages, tools=tools, model=model.name, **({"driver_input": codex_prompt(messages, tools)} if getattr(model, "cli", False) else {}))
            record(payload)
            result = await (model.run(messages, tools) if self.paired and getattr(model, "cli", False) else asyncio.to_thread(model.complete, messages, *([tools] if tools else [])))
            record(None, result["prompt_tokens"], result["completion_tokens"])
            for call in result.get("tool_calls", []):
                if call["name"] in execute: await asyncio.to_thread(execute[call["name"]], **call["args"])
            return result

        try: result = self.wait(perform(), ctx if role == MIND else None)
        finally:
            if flight is not None: flight.pop("task", None)
            if steps and "started" in steps[-1]: finish(failed=True)
        if flight and flight.get("cancelled"): raise CancelledError
        return dict(result, model=model.name, steps=steps, actions=ctx.actions)

    def pain(self, kind, target, detail, origin="self", **refs):
        if refs and self.body.exists("sys/pain.jsonl") and any(r.get("source") == refs["source"] for r in self.body.since("sys/pain.jsonl", 0)[0]): return
        self.body.append(path := "sys/pain.jsonl", canonical(dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin, kind=kind, target=target, detail=str(detail)[:512], **refs)) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        self.set_triggers([t for t in self._triggers() if t["id"] != name] + [dict(id=name, kind=kind, origin="self", enabled=True, **fields)], KERNEL)

    def _checked(self, action):
        for path, text in action.get("writes", {}).items():
            self.body.private(path, write=True)
            if not isinstance(text, str) or path in ("data/on_signal.js", "data/assemble.js") and len(text.encode()) > 4096: raise ValueError("invalid body text")
            if path == LISTENER:
                spec = json.loads(text)
                if not isinstance(spec, dict) or not isinstance(spec.get("brief", ""), str) or not isinstance(spec.get("pointers", []), list): raise ValueError("invalid listener brief")
                for pointer in spec.get("pointers", []): dereference(pointer, self.body.private)
        return action

    def _evolve(self, action, actor=MIND, project=None):
        for path, text in self._checked(action).get("writes", {}).items():
            if path.startswith("data/archive/") and path.endswith(".jsonl"):
                for line in text.splitlines(): self.body.archive_append(path, line, json.loads(line)["version"], actor)
                continue
            if path.startswith("index/") and path.endswith(".json"): text = canonical(cap_hot_json(json.loads(text))).decode()
            self.body.write(path, text.encode(), actor)
            if path == "data/on_signal.js": self._install("on_signal", "on_signal")
        if type(seconds := action.get("next_timer_s")) is int and 0 <= seconds <= 86400: self._install("self_timer", "once", due=self.body.clock() + seconds, project=project)
        if actor == MIND and isinstance(receipt := action.get("expectation"), dict) and all(isinstance(receipt.get(k), str) for k in ("target", "expected_signal")):
            self.events.append("expectation", {k: receipt[k] for k in ("target", "expected_signal")}, MIND)

    def enqueue(self, signal, delay=0):
        self.body.append("wake/signals.jsonl", canonical(dict(signal=signal, due=self.body.clock() + delay)) + b"\n", KERNEL)
        self.events.append("queued", signal, KERNEL)

    def _local(self, path, signal, state=None):
        # Let the active script decide which fact slots and author documents it needs.
        def read(p): return self.body.read(p, "sandbox") if self.body.exists(p) else None
        return run_signal_script(read(path).decode(), signal, state, read, body=self.body)

    def on_signal(self, signal, *, queue=True):
        self.signal_intercepted = self.signal_wake = False
        path, upward = "data/on_signal.js", "upward_signal" in signal
        if not self.body.exists(path) or not (self.evolve or upward):
            if "reading" in signal: self.events.append("paper_signal", signal, "desk")
            return self.enqueue(signal) if upward else None
        if any(t["kind"] == "on_signal" and not t.get("enabled", True) for t in self._triggers()): return
        self.signal_intercepted = True
        try:
            result = self._local(path, signal, state := self.body.read_json(SIGNAL_STATE, KERNEL))
            seconds, wake = result.get("next_timer_s"), result.get("wake", False)
            if type(wake) != bool or seconds is not None and not (type(seconds) == int and 0 <= seconds <= 86400): raise ValueError("invalid signal scheduling result")
            delay = result.pop("next_timer_s", None) if upward else None
            if self.evolve: self._commit(dict(entry=signal, document=self._checked(result), task=None, seq=self.events.seq))
            else: self.body.write_json(SIGNAL_STATE, cap_hot_json(result.get("state", state)), KERNEL)
            self.signal_wake = wake
            if queue and (self.signal_wake or delay is not None): self.enqueue(signal, 0 if self.signal_wake else delay)
            if self.evolve and (emit := result.get("writes", {}).get("data/emit.txt")) is not None: return self._deliver(f"signal-{self.body.ledger_seq}", emit)
        except Exception as exc:
            self.pain("sandbox_fault", path, exc)
            return False

    def _commit(self, change=None):
        if change: self.body.write_json(COMMIT, change, KERNEL)
        elif not (change := self.body.read_json(COMMIT, KERNEL)): return
        entry, document = change["entry"], change["document"]
        if self.events.seq == change.get("seq"):
            if "reading" in entry: self.events.append("paper_signal", entry, "desk")
            elif seal := change.get("seal"): self.archive("studio_seal", seal, "desk")
        self._evolve(document, "sandbox", entry.get("project"))
        if "state" in document: self.body.write_json(SIGNAL_STATE, cap_hot_json(document["state"]), KERNEL)
        if task := change["task"]: self.paired.dispatch(task)
        self.body.path(COMMIT).unlink()

    def publish(self, project, call_id, actions, requested=True, origin="human", note=""):
        path = "data/deliver.js" if self.body.exists("data/deliver.js") else "data/habitat/deliver.js"
        if (project, call_id) in self.paired.sent: return
        document, receipt, sealed = {}, None, actions[0]["args"] if actions and actions[0].get("status") == "sealed" else None
        if self.evolve and self.body.exists(path):
            try:
                signal = dict(project=project, actions=actions, requested=requested, callId=call_id, ts=int(self.body.clock() * 1000))
                document = self._checked(self._local(path, signal, state := self.body.read_json(SIGNAL_STATE, KERNEL)))
                actions = document.pop("actions")
                if sealed and any(actions[0]["args"].get(k) != sealed.get(k) for k in ("ticketId", "phase", "html", "artifact_sha256", "manifest_sha256")): raise ValueError("seal changed during projection")
            except Exception as exc: return self.pain("sandbox_fault", path, exc)
        for a in actions:
            if a["name"] == "adjust_channel" and (args := a["args"]): self.paired.control(dict(action="budget", channel=args["channel"], value=args["budget"], reason=args["reason"], projectId=project), "mind")
        if actions:
            entry = task = dict(project=project, callId=call_id, actions=actions, origin=origin, note=note[:160], **split_actions(actions))
            if origin != "human" and not sealed:
                for a in actions:
                    args = a.get("args", {})
                    task["expectation"] = dict(target=args.get("resident_id") or args.get("stageId") or args.get("instanceId") or a["name"], expected_signal="adopted")
                    self._evolve(dict(expectation=task["expectation"]))
            if reading := document.pop("reading", None):
                lens = self._checked(self._local("data/on_signal.js", entry := dict(project=project, reading=reading), state))
                document["writes"].update(lens["writes"])
                document["state"] = lens["state"]
            if sealed:
                item, tree = actions[0]["args"], sealed.get("manifest_sha256")
                digest = self.body.blob_put((tree or item["html"]).encode(), KERNEL)
                path = f"data/works/{project}/{tree}.sha256" if tree else f"data/works/bodies/{digest}.html"
                receipt = dict(kind="studio_seal", request=digest, path=path, project=project, **{k: item[k] for k in ("ticketId", "phase", "manifest_sha256" if tree else "revision")})
                if not tree: document["writes"][path] = item["html"]
            self._commit(dict(entry=entry, document=document, task=task, seq=self.events.seq, seal=receipt))
            return True

    def _deliver(self, key, text):
        self.body.write(path := f"outbox/{key}.txt", text.encode(), KERNEL)
        return path

    def init(self):
        if self.body.exists(GUARD): raise BodyError("body already initialised")
        self.body.write_json(GUARD, DEFAULTS["guard"], DESIGNER)
        self.body.write("data/identity.md", DEFAULT_IDENTITY.encode(), DESIGNER)
        for path in (seed := Path(__file__).with_name("seed")).rglob("*.*"): self.body.write("data/" + path.relative_to(seed).as_posix(), path.read_bytes(), DESIGNER)
        self.body.write_json(TRIGGERS, DEFAULTS["triggers"], DESIGNER)
        self.rules.commit(DEFAULT_ASSEMBLY, DEFAULT_PARAMS, DESIGNER)

    def say(self, text):
        self.body.write(rel := f"inbox/{self.body.clock():020.6f}-{uuid.uuid4().hex}.txt", text.encode(), "user")
        return rel

    def set_triggers(self, triggers, actor):
        for t in triggers:
            if t.get("kind") != "file_changed": continue
            pattern = Path(t["glob"])
            if not pattern.parts or pattern.is_absolute() or ".." in pattern.parts or pattern.parts[0] in PROTECTED_DIRS or any(c in pattern.parts[0] for c in "*?["):
                raise BodyError(f"trigger {t['id']} watches a kernel-written directory")
        self.body.write_json(TRIGGERS, [dict(t, origin="self") for t in triggers] if actor == MIND else triggers, KERNEL if actor == MIND else actor)

    def _tick(self):
        now, state = self.body.clock(), self.body.read_json(WAKE_STATE, KERNEL, dict(timers={}, files={}, inbox=[]))
        triggers = {t["id"]: t for t in self._triggers() if t.get("enabled", True)}
        reasons = [r for r in state.get("pending", []) if r["trigger"] in triggers or r["kind"] == "signal"]
        dirty, timers, before = [], state["timers"], canonical(state)
        for key, t in triggers.items():
            if (kind := t["kind"]) == "inbox":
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
                timers[key], marks = due if kind == "once" else now, [dict(trigger=key, kind="timer")]
            elif kind == "file_changed":
                previous, state["files"][key] = state["files"].get(key, {} if key == "world" else None), (current := {})
                for rel in self.body.glob(t["glob"]):
                    if key == "world" and re.fullmatch(r"world/(search|feedback)/[a-f0-9]{64}\.json", rel) and self.body.exists("blobs/" + Path(rel).stem): continue
                    if rel.partition("/")[0] not in PROTECTED_DIRS: current[rel] = [(st := self.body.path(rel).stat()).st_mtime_ns, st.st_size]
                marks = [dict(trigger=key, kind=kind, address=f"file:{p}") for p in sorted(current.keys() | previous.keys() if previous is not None else ()) if current.get(p) != previous.get(p)]
            else: continue
            for mark in marks:
                if t.get("project"): mark["signal"] = dict(project=t["project"])
                if key == "world" and kind == "file_changed":
                    rel = mark["address"][5:]
                    mark.update(signal=dict(project=rel.split("/")[2] if rel.startswith("world/projects/") and rel.count("/") >= 3 else "proj-default"), last_seq=self.body.ledger_seq)
                self.on_signal(mark, queue=False)
                if self.signal_wake or not self.signal_intercepted and t.get("wake", True): reasons.append(mark)
                elif not self.signal_intercepted: dirty.append(mark)
        now = self.body.clock()
        if self.body.exists("wake/signals.jsonl"):
            rows, state["offset"] = self.body.since("wake/signals.jsonl", state.get("offset", 0))
            pending = state.get("delayed", []) + rows[state.pop("signal_seq", 0):]
            state.update(delayed=[r for r in pending if r.get("due", 0) > now])
            reasons.extend(dict(trigger="queue", kind="signal", signal=r.get("signal", r)) for r in pending if r.get("due", 0) <= now)
        if dirty: self.body.write_json(DIRTY, self.body.read_json(DIRTY, KERNEL, default=[]) + dirty, KERNEL)
        if self.paired and reasons and reasons[0].get("kind") == "timer" and any("upward_signal" in r.get("signal", {}) for r in reasons):
            reasons.sort(key=lambda r: r.get("kind") == "timer")
            state.update(retry_at=0, failures=0)
        state["pending"] = reasons
        if changed := canonical(state) != before: self.body.write_json(WAKE_STATE, state, KERNEL)
        if not reasons or now < state.get("retry_at", 0) or (not changed and self._fuse()): return
        batch, remaining = split_pending(reasons, state.get("batch_limit", 8192))
        if (call_id := self._wake(batch)) is not None:
            state.update(pending=remaining, retry_at=0, failures=0)
            if not remaining: state.pop("batch_limit", None)
        elif self.events.read(KERNEL)[-1]["type"] == "model_error":
            state["failures"] = failures = state.get("failures", 0) + 1
            delay = 900 if self.auth_failed else min(3600, 30 * 2 ** min(failures - 1, 7))
            state.update(retry_at=self.body.clock() + delay, batch_limit=max(512, state.get("batch_limit", 8192) // 2))
        self.body.write_json(WAKE_STATE, state, KERNEL)
        return call_id or None

    def _fuse(self):
        rows = self.body.window((budget := self.body.read_json(GUARD, KERNEL)["budget"])["window_s"], "model")
        tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        if len(rows) + self.inflight >= budget["max_model_calls"] or tokens >= budget["max_tokens"]: return {"model_calls": len(rows), "tokens": tokens, "budget": budget}

    def _wake(self, reasons, listener=False, delta=None, flight=None):
        commission = any(r.get("kind") == "commission" for r in reasons)
        trigger = dict(reasons=reasons, listener=listener, body_tool=self.evolve and not listener and not commission, runtime=2,
                       history_chars=512 if self.evolve else 4096, escalate=self.evolve or bool(self.active) or isinstance(self.model, OpenAICompatModel))
        if self.paired and not commission:
            project = (first := reasons[0] if reasons else {}).get("project") or first.get("signal", {}).get("project", "proj-default")
            if self.evolve and self.body.exists(SURFACE) and self.body.exists(f"desk/surface/{project}.json"):
                rows, self.offset = self.body.since("ledger/costs.jsonl", self.offset)
                ledger_totals(rows, lambda r: r["op"], self.charges)
                pending = self.body.read_json(WAKE_STATE, KERNEL, {}).get("pending", []) if listener else reasons
                dirty = [r for r in pending if r.get("kind") == "file_changed" and r.get("signal", {}).get("project") == project]
                trigger.update(unified=True, scope=project, ledger_summary=json.loads(canonical(self.charges)), dirty=(self.body.read_json(DIRTY, KERNEL, [])[-6:] + dirty)[-6:])
            if not listener: trigger.update(project=project, studio=True, paper=self.evolve and (trigger.get("unified") or any("project" in r.get("signal", {}) for r in reasons)) and self.body.exists("data/habitat/attention.js"),
                                            habitat=self.evolve and self.body.exists("data/habitat/deliver.js"), surface=f"desk/surface/{project}.json")
        if (trigger["body_tool"] or trigger.get("unified")) and self.body.exists("sys/pain.jsonl"):
            rows, self.pain_offset = self.body.since("sys/pain.jsonl", self.pain_offset)
            self.pains = (self.pains + rows)[-16:]
            if feedback := next((r for r in reversed(self.pains) if r["origin"] != "human" or r["detail"].startswith(trigger.get("scope", "") + ":")), None):
                trigger["feedback"] = dict(feedback, detail=feedback["detail"][:96])
        self.events.append("listener_turn" if listener else "wake", trigger, KERNEL)
        if tripped := self._fuse():
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        version, view = self.rules.head(KERNEL), LiveView(self.body, self.events, trigger)
        try: messages, segments = assemble(*self.rules.load(version, KERNEL), view, tools := offered_tools(view))
        except Exception as exc:
            self.pain("assembly_fault", version, exc)
            return None
        if view.assembly_fault: self.pain("sandbox_fault", "data/assemble.js", messages[0]["content"])
        record = {k: vars(view)[k] for k in ("trigger", "log_seq", "ledger_seq", "files", "note_paths", "script_output", "assembly_fault")}
        record.update(rules_version=version, segments=segments, context_hash=context_hash(messages), tools=tools,
                      script_sha256=view.files.get("data/assemble.js") if view.script_output or view.assembly_fault else None,
                      assembly_timed_out=(view.assembly_fault or "").startswith("timeout:"))
        route = reasons[0].get("paperRoute") if listener and view.desk else None
        try:
            if route: result = paper_turn(self, messages, tools, record, route, delta, flight)
            else: result = self._infer(messages, tools, record, "listener" if listener else MIND, delta)
        except CancelledError: return False
        except Exception as exc:
            self.auth_failed = getattr(exc, "status_code", getattr(exc, "code", None)) in (401, 403)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            if commission or route and isinstance(exc, (LoginRequired, UsageLimitReached)): raise
            if route and str(exc) == "budget exhausted": self.events.append("fuse_tripped", self._fuse() or {}, KERNEL)
            return None
        self.call_seq, call_id = self.call_seq + 1, f"{self.call_seq + 1:06d}"
        record.update({k: result[k] for k in ("model", "steps", "prompt_tokens", "completion_tokens")}, call_id=call_id, ts=self.body.clock(),
                      tool_calls=result.get("tool_calls") or [], internal_calls=result.get("internal_calls", []),
                      response=self.body.blob_put(result["text"].encode(), KERNEL))
        if "driver_input" in result: record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        if listener and (signal := result.get(SIGNAL) or next((c["args"] for c in record["tool_calls"] if c["name"] == SIGNAL), None)): record[SIGNAL] = signal
        if self.paired and not commission: record["commit"] = dict(entry=call_id, document=view.files, task=record.get(SIGNAL, record["tool_calls"]))
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"], tool_calls=[c["name"] for c in record["tool_calls"]], receipt=sha256(canonical(record))), MIND)
        self._deliver(call_id, result["text"])
        if listener and signal:
            origin, observed = reasons[0], json.loads(view.file(OBSERVATION))
            order = {k: observed[k] for k in ORDER if k in observed and k != "user"}
            if isinstance(observed["user"], str): order["user"] = observed["user"][:2000]
            self.on_signal(dict(upward_signal=signal, project=origin["project"], call_id=call_id, event=origin["event"], **order))
        if not view.desk and not commission:
            if self.body.exists(DIRTY): self.body.write_json(DIRTY, [], KERNEL)
            actions, source = visible_calls(record), reasons[0].get("signal", {}) if reasons else {}
            requested = any("upward_signal" in r.get("signal", {}) or "text" in r for r in reasons)
            origin = "human" if requested else "env" if any(r.get("kind") == "file_changed" for r in reasons) else "self"
            if trigger.get("unified") and not requested:
                surface = json.loads(view.file(trigger["surface"]) or "{}")
                source = dict(source, sessionId=surface.get("sessionId"), requestId="auto-" + call_id, origin=origin, world=json.loads(view.file(f"index/{project}/world.json") or "{}"))
            for a in actions:
                if a["name"] in ("stage_work", "evolve_resident"): a["args"] = a["args"] | {k: source[k] for k in (*ORDER, "origin", "world") if k in source}
            if actions: self.publish(project, call_id, actions, requested, origin, result["text"])
        for action in result["actions"]:
            try: self._evolve(action, project=trigger.get("scope"))
            except (BodyError, ValueError, OSError) as exc: self.pain("sandbox_fault", BODY, exc)
        return call_id
