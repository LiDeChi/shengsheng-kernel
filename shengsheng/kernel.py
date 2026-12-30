"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import asyncio
import json
import os
import re
import threading
import uuid
from functools import cache, partial
from pathlib import Path

from .assembler import LiveView, OBSERVATION, PRIVATE, SCRIPT, assemble, author_selection, context_hash
from . import relationship
from .body import DESIGNER, KERNEL, Body, BodyError, canonical, cap_hot_json, count_lines, sha256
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
    def __init__(self, root, model, clock=None, evolve=False, *, exclusive=False):
        self.body = Body(root, clock, exclusive)
        self.events = EventLog(self.body)
        self.rules = Rules(self.body, self.events)
        self.model, self.evolve = model, evolve
        self.lock, self.active = threading.Lock(), None
        self.paired = self.signal_intercepted = self.signal_wake = False
        if evolve:
            prewarm()
            if self.body.exists("desk/author.json"):
                self._finish_author()

    def _local(self, path, signal):
        if path == "data/habitat/world.js":
            allowed = ("index/" + signal["signal"]["project"] + "/",)
            source = signal["address"][5:]
        elif path == "data/habitat/author.js":
            allowed = ("data/authors/" + signal["author_id"] + "/", "world/search/", "world/feedback/")
            source = None
        else:
            raise BodyError("unknown habitat script")

        def read(key):
            if self.body.script_path(key) != key or not (key == source or key.startswith(allowed)):
                raise BodyError("out of scope")
            raw = self.body.read(key, "sandbox") if self.body.exists(key) else None
            if raw and source is None and key.startswith("world/"):
                item = json.loads(raw)
                if (Path(key).stem != sha256(raw) or item.get("origin") != "env"
                        or item.get("author_id") != signal["author_id"]):
                    raise BodyError("wrong author receipt")
            return raw

        self._seed(path)
        code = self.body.read(path, KERNEL).decode()
        return run_signal_script(code, signal, None, read, body=self.body)

    def observe(self, channel, data, project="proj-default"):
        if not self.evolve or not data.get("kind") or channel not in ("search", "feedback") or not re.fullmatch(r"[\w-]{1,80}", project): raise ValueError("invalid world destination")
        with self.lock:
            raw = canonical(dict(data, origin="env", project=project, observed_at=self.body.clock()))
            path = f"world/{channel}/{(digest := self.body.blob_put(raw, KERNEL))}.json"
            self.body.write(path, raw, KERNEL)
            mark = dict(address="file:" + path, last_seq=self.body.ledger_seq, signal=dict(project=project))
            action = self._local("data/habitat/world.js", mark)
            if not action.get("wake"):
                raise BodyError("unprojected observation")
            for key, text in self._checked(action)["writes"].items():
                if key.startswith(f"data/archive/{project}/") and key.endswith(".jsonl"):
                    for line in text.splitlines():
                        self.body.archive_append(key, line, json.loads(line)["version"], KERNEL)
                elif key.startswith(f"index/{project}/") and key.endswith(".json"):
                    self.body.write_json(key, cap_hot_json(json.loads(text)), KERNEL)
                else:
                    raise BodyError("wrong project")
            forward = data["kind"] == "creator_csv" and data.get("eligible") is True and action.get("forward", True) is True
            info = dict(kind=data["kind"], project=project, forward=forward,
                        program=self.body.blob_put(self.body.read("data/habitat/world.js", KERNEL), KERNEL))
            event = self.archive("world_signal", dict(kind="world_signal", path=path, request=digest), info=info)
        if forward:
            self.commission("feedback", data["author_id"], feedback=path)
        return event

    def archive(self, kind, entry, actor=KERNEL, *, info=None):
        name = uuid.uuid4().hex
        self.body.write_json(f"calls/requests/{name}.json", entry, KERNEL)
        data = dict(info or {}, call_id=name, receipt=sha256(canonical(entry)))
        if "path" in entry:
            data["path"] = entry["path"]
        return self.events.append(kind, data, actor)

    def artifact(self, kind, path, data, actor, *, prior=None, **fields):
        self._private(path)
        digest = self.body.blob_put(data, KERNEL) if data is not None else None
        entry = dict(kind=kind, path=path, request=digest, **fields)
        if prior is None:
            self.archive(kind, entry, actor)
        elif (prior["receipt"] != sha256(canonical(entry)) or
              self.body.read_json(f"calls/requests/{prior['call_id']}.json", KERNEL) != entry):
            raise BodyError("conflicting author receipt")
        if data is not None: return self.body.write(path, data, actor)
        self.body.path(path).unlink(missing_ok=True)
        self.body.meter(actor, "write", path, 0, removed=True)

    def author_history(self, author_id):
        if not re.fullmatch("[a-z0-9_-]{1,48}", author_id): raise ValueError("invalid author")
        return [(Path(path).stem, e) for e in self.events.read(KERNEL) if e["data"].get("author_id") == author_id
                for path in e["data"].get("paths", ()) if re.fullmatch(rf"data/authors/{author_id}/env/v[0-9]{{4,}}\.json", path)]

    def commission(self, phase, author_id, *, validate=None, **inputs):
        if not self.evolve or not self.model or "carbon" in self.model.name.lower() or os.getenv("ENABLE_BILLABLE_GCP_API", "false") != "false": raise BodyError("non-billable model required")
        with self.lock:
            if self.body.exists("desk/author.json"): self._finish_author()
            path = "data/habitat/author.js"
            run = partial(self._local, path)
            history = self.author_history(author_id)
            if history: inputs.update(head=history[-1][0], anchor=history[-1][1]["hash"], parent=history[-2][0] if len(history)>1 else None,
                                      parent_anchor=history[-2][1]["hash"] if len(history)>1 else None)
            request = dict(phase=phase, author_id=author_id, inputs=inputs)
            if self.active:
                raise BodyError("commission unavailable")
            material = dict(run(request), phase=phase, author_id=author_id)
            program = f"data/authors/{author_id}/assembly.js"
            if not self.body.exists(program):
                program = "data/habitat/assembly.js"
                self._seed(program)
            reason = dict(kind="commission", author_id=author_id, phase=phase,
                          program=self.body.blob_put(self.body.read(program, KERNEL), KERNEL),
                          manager=self.body.blob_put(self.body.read(path, KERNEL), KERNEL),
                          material=self.body.blob_put(canonical(material), KERNEL))
            selected = author_selection(self.body, reason, KERNEL)
            if phase == "feedback" and selected.get("adjust") is False:
                why = selected.get("reason")
                if not isinstance(why, str) or not why.strip():
                    raise BodyError("missing author decision")
                return self.events.append("feedback_held", dict(reason, decision=dict(source=inputs["feedback"], reason=why)), MIND)
            call = self._wake([reason], selection=selected)
            if not call:
                raise BodyError("commission unavailable")
            result = run(dict(request, answer=json.loads(self.body.read(f"outbox/{call}.txt", KERNEL)),
                              call=call, assessment=selected.get("assessment")))
            self._checked(result, author_id)
            if validate:
                for spec in json.loads(next(iter(result["writes"].values()))): validate(spec)
            self.body.write_json("desk/author.json", dict(result, author_id=author_id, source=call), KERNEL)
            return self._finish_author()

    def _finish_author(self):
        path = "desk/author.json"
        change = self.body.read_json(path, KERNEL)
        self._checked(change, change["author_id"])
        kind, writes = change.pop("kind"), change.pop("writes")
        data = dict(change, paths=list(writes), decision=change.get("decision"))
        events = self.events.verified(KERNEL)
        if events is None:
            raise BodyError("invalid author history")
        event = next((e for e in reversed(events) if e["type"] == kind and e["data"] == data), None)
        if not event:
            # A receipt can survive a crash before the corresponding file is replaced.
            prior = {e["data"]["path"]: e["data"] for e in events if e["type"] == "facts" and e["origin"] == "self"}
            for key, text in writes.items():
                if not self.body.exists(key):
                    self.artifact("facts", key, text.encode(), MIND, source=data["source"], prior=prior.get(key))
                elif self.body.read(key, KERNEL) != text.encode():
                    raise BodyError("conflicting author commit")
            if kind == "expectation_miss": self.pain(kind, data["author_id"], data["decision"], "env", source=data["decision"]["source"])
            event = self.events.append(kind, data, MIND)
        self.body.path(path).unlink()
        return event

    def preempt(self):
        if self.active:
            _, cancel = self.active
            self.active = None
            if cancel:
                cancel()

    def _infer(self, messages, tools, reason, snapshot, *, model=None):
        model = model or self.model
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
                    request = self.body.blob_put(canonical(event["request"]), KERNEL)
                    entry = {**snapshot, "request": request, "tool_reads": dict(reads)}
                    receipt = self.archive("model_request", entry)
                    steps.append(dict(id=receipt["data"]["call_id"], started=self.body.timer()))
                else:
                    usage = {key: event[key] for key in ("prompt_tokens", "completion_tokens")}
                    steps[-1].update(usage)
                    self.body.meter(MIND, "model", model.name, 0, started=steps[-1].pop("started"), **usage)

        self.active = flight = [reason, getattr(model, "cancel", None)]
        if run:
            options = {"dialogue": True} if relationship.DIALOGUE in snapshot["files"] else {}
            future = asyncio.run_coroutine_threadsafe(
                run(messages, tools, read=read, evolve=stage, record=record, **options), _model_loop())
            flight[1] = future.cancel
        self.lock.release()
        error = None
        try:
            args = (messages, tools) if tools else (messages,)
            if not run and snapshot.get("role") == "delegate":
                record(dict(phase="request", request=dict(messages=messages, tools=tools)))
            result = future.result() if run else model.complete(*args)
            if not run and snapshot.get("role") == "delegate":
                record(dict(phase="response", prompt_tokens=result["prompt_tokens"], completion_tokens=result["completion_tokens"]))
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

    def pain(self, kind, target, detail, origin="self", **refs):
        if refs and self.body.exists("sys/pain.jsonl") and any(r.get("source") == refs["source"] for r in self.body.since("sys/pain.jsonl", 0)[0]): return
        self.body.append(path := "sys/pain.jsonl", canonical(dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin, kind=kind, target=target, detail=str(detail)[:512], **refs)) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        triggers = self.body.read_json(TRIGGERS, KERNEL)
        new = dict(id=name, kind=kind, origin="self", enabled=True, **fields)
        self.set_triggers([t for t in triggers if t["id"] != name] + [new], KERNEL)

    def _private(self, path):
        if (not isinstance(path, str) or not path.startswith(SANDBOX_WRITABLE_PREFIXES)
                or "\\" in path or str(self.body.path(path).relative_to(self.body.root)) != path):
            raise ValueError(f"invalid private path: {path}")

    def _checked(self, action, author_id=None):
        for path, text in action.get("writes", {}).items():
            self._private(path)
            if author_id is not None and not path.startswith(f"data/authors/{author_id}/"):
                raise BodyError("wrong author")
            script = path in ("data/on_signal.js", SCRIPT, relationship.POLICY) or path.endswith(".js") and path.startswith(("data/assembly/", "data/authors/"))
            if not isinstance(text, str) or script and len(text.encode()) > 4096:
                raise ValueError("invalid body text")
        return action

    def _evolve(self, action, actor=MIND, project=None, written=None):
        for path, text in self._checked(action).get("writes", {}).items():
            self.body.write(path, text.encode(), actor)
            if written is not None:
                written[path] = sha256(text.encode())
            if path == "data/on_signal.js":
                self._install("on_signal", "on_signal")
        seconds = action.get("next_timer_s")
        if type(seconds) is int and 0 <= seconds <= 86400:
            self._install("self_timer", "once", due=self.body.clock() + seconds, project=project)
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
            result = run_signal_script(code, signal, state, lambda p: self.body.read(self.body.script_path(p), MIND), body=self.body)
            if type(result.get("wake", False)) is not bool or type(result.get("next_timer_s")) not in (int, type(None)):
                raise ValueError("invalid signal scheduling result")
            self._evolve(result, "sandbox", signal.get("project"))
            self.signal_wake = result.get("wake", False)
            if self.signal_wake and queue:
                self.body.append("wake/signals.jsonl", canonical(signal) + b"\n", KERNEL)
            self.body.write_json("wake/signal.json", result.get("state", state), KERNEL)
            if "data/emit.txt" in result.get("writes", {}) and not relationship.quiet(self.body, signal.get("project")):
                return self._deliver(f"signal-{self.body.ledger_seq}", result["writes"]["data/emit.txt"])
        except Exception as exc:
            self.pain("sandbox_fault", path, exc)

    def _deliver(self, key, text):
        path = f"outbox/{key}.txt"
        self.body.write(path, text.encode(), KERNEL)
        return path

    def _seed(self, path):
        if not self.body.exists(path):
            seed = Path(__file__).with_name("seed") / path.removeprefix("data/")
            self.body.write(path, seed.read_bytes(), DESIGNER)

    def _seed_script(self):
        package = Path(__file__).parent
        if self.body.exists(SCRIPT):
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
            if relationship.quiet(self.body, t.get("project")):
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
                    if key == "world" and re.fullmatch(r"world/(search|feedback)/[a-f0-9]{64}\.json", rel) and self.body.exists("blobs/" + Path(rel).stem):
                        continue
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
                if t.get("project"):
                    mark["project"] = t["project"]
                self.on_signal(mark, queue=False)
                if self.signal_wake or not self.signal_intercepted and t.get("wake", True):
                    reasons.append(mark)
                elif not self.signal_intercepted:
                    dirty.append(mark)
        if dirty:
            self.body.write_json(DIRTY, self.body.read_json(DIRTY, KERNEL, default=[]) + dirty, KERNEL)
        ready, held = [], []
        for reason in reasons:
            if reason["kind"] == "signal" and isinstance(reason.get("signal"), dict) and reason["signal"].get("project"):
                reason["project"] = reason["signal"]["project"]
            paused = reason["kind"] != "inbox" and relationship.quiet(self.body, reason.get("project"))
            (held if paused else ready).append(reason)
        state["pending"] = ready + held
        changed = canonical(state) != before
        if changed:
            self.body.write_json(WAKE_STATE, state, KERNEL)
        if not ready or now < state.get("retry_at", 0) or (not changed and self._fuse()):
            return
        batch, remaining = split_pending(ready, state.get("batch_limit", 8192))
        call_id = self._wake(batch)
        if call_id is False:
            return None
        if call_id:
            state["pending"] = remaining + held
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

    def _wake(self, reasons, *, private=None, dialogue=None, selection=None):
        trigger = dict(reasons=reasons, history_from_wakes=True, project_inbox=True, delivered_history=True)
        trigger.update(body_tool=self.evolve, runtime=2, history_chars=512 if self.evolve else 4096)
        if self.evolve and len(reasons) == 1 and reasons[0].get("kind") == "commission" and "materials" not in reasons[0]:
            trigger.update(commission=True, body_tool=False)
            if selection is not None:
                trigger["author"] = True
        elif private is not None:
            trigger.update(body_tool=False, relationshipRevision=private["revision"])
        elif self.evolve and self.body.exists("sys/pain.jsonl"):
            trigger["feedback"] = json.loads(self.body.read("sys/pain.jsonl", KERNEL).splitlines()[-1])
            trigger["feedback"]["detail"] = trigger["feedback"]["detail"][:96]
        self.events.append("wake", trigger, KERNEL)
        tripped = self._fuse()
        if tripped:
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        started, version = self.body.timer(), self.rules.head(KERNEL)
        view = LiveView(self.body, self.events, trigger)
        if selection is not None:
            view.selection = selection
            view.files.update({"desk/author/" + k: reasons[0][k] for k in ("program", "material", "manager")})
        if dialogue is not None:
            view.files[relationship.DIALOGUE] = self.body.blob_put(canonical(dialogue), KERNEL)
            self._seed(relationship.POLICY)
            view.file(relationship.POLICY)
            view.files[relationship.DIALOGUE + "/brief"] = view.files[relationship.POLICY]
        if private is not None:
            # Pin this turn directly. Never leave the raw material in desk/current.json.
            view.files[PRIVATE] = self.body.blob_put(canonical(private), KERNEL)
            view.files[OBSERVATION] = self.body.blob_put(b"{}", KERNEL)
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
        if dialogue is not None:
            received = json.loads(view.file(OBSERVATION))
            update = relationship.change(result.get("continuity"), received["user"], dialogue["previous"],
                                         call_id, record["ts"])
            if update:
                record["continuity"] = dict(update, session=received.get("sessionId") or "")
        if "driver_input" in result:
            record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        record["response"] = self.body.blob_put(result["text"].encode(), KERNEL)
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"] if private is None and not trigger.get("commission") else "", tool_calls=[c["name"] for c in record["tool_calls"]],
                                                  **({"quiet": True} if "quietUntil" in record.get("continuity", {}) else {}),
                                                  receipt=sha256(canonical(record))), MIND)
        if private is not None:
            return call_id
        self._deliver(call_id, result["text"])
        if trigger.get("commission"):
            return call_id
        if not view.desk and self.body.exists(DIRTY):
            self.body.write_json(DIRTY, [], KERNEL)
        for index, action in enumerate(result["actions"]):
            receipt = dict(call_id=call_id, index=index, written={})
            try:
                self._evolve(action, project=reasons[0].get("project") if reasons else None, written=receipt["written"])
            except (BodyError, ValueError, OSError) as exc:
                receipt["error"] = type(exc).__name__
                self.pain("sandbox_fault", BODY, exc)
            self.events.append("action_result", receipt, KERNEL)
        return call_id
