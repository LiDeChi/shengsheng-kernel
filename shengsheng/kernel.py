"""Wake scheduling, guard rails and the wake -> assemble -> model -> record cycle."""

import json
import os
import re
import threading
import uuid
from contextlib import suppress
from functools import partial
from pathlib import Path

from bridges import desk_protocol, runtime_profile
from bridges.inference import prepare, result_details, usage
from .assembler import LiveView, OBSERVATION, PRIVATE, PROFILE, SCRIPT, assemble, author_selection, context_hash
from . import relationship
from .body import DEFAULT_PROJECT, DESIGNER, KERNEL, SHARE, TEMPLATES, WORKSPACE, Body, BodyError, canonical, cap_hot_json, count_lines, dirty_path, require, sha256
from .sandbox import prewarm, run_signal_script
from .contracts import PROTECTED_DIRS
from .events import EventLog
from .rules import CHANNELS, Rules

MIND = "mind"
TRIGGERS, WAKE_STATE, DIRTY = "wake/triggers.json", "wake/state.json", "wake/dirty.json"
GUARD, AUTHORITY = "meta/guard.json", "wake/autonomy.json"
DEFAULTS = json.loads(Path(__file__).with_name("defaults.json").read_text())
DEFAULT_ASSEMBLY, DEFAULT_IDENTITY = DEFAULTS["assembly"], DEFAULTS["identity"]
DEFAULT_PARAMS = dict(recent_events_n=20, channels={name: DEFAULTS["channel"].copy() for name in CHANNELS})
DEFAULT_PARAMS["channels"]["history"].update(DEFAULTS["history"])
BODY_TOOL = DEFAULTS["body_tool"]
BODY = BODY_TOOL["function"]["name"]
AUTO_TOOL = runtime_profile.tool(BODY_TOOL)


def offered_tools(view):
    tools = json.loads(view.file(OBSERVATION)).get("surfaceTools") if view.desk else None
    action = AUTO_TOOL if PROFILE in view.files else BODY_TOOL
    return [*(tools or []), action] if view.trigger.get("body_tool") else tools or None


split_pending = partial(runtime_profile.split_pending, maximum=32)


class Kernel:
    def __init__(self, root, model, clock=None, evolve=False, *, exclusive=False):
        self.body = Body(root, clock, exclusive)
        self.events = EventLog(self.body)
        self.rules = Rules(self.body, self.events)
        self.model, self.evolve = model, evolve
        self.grant = self.body.read_json(AUTHORITY, KERNEL)
        require(self.grant is None or self.grant is False or isinstance(self.grant, str) and
                re.fullmatch("[0-9a-f]{32}", self.grant), "invalid autonomy record")
        self.lock, self.active = threading.Lock(), None
        self.paired = self.signal_intercepted = self.signal_wake = False
        if evolve:
            prewarm()
            if self.body.exists("desk/author.json"): self._finish_author()

    def _local(self, path, signal, *, pinned=None):
        if path == "data/habitat/world.js":
            allowed, source = ("index/" + signal["signal"]["project"] + "/",), signal["address"][5:]
        else:
            require(path == "data/habitat/author.js", "unknown habitat script")
            allowed, source = ("data/authors/" + signal["author_id"] + "/", "world/search/", "world/feedback/"), None

        def load(key):
            require((key == source or key.startswith(allowed)) and self.body.available(key), "out of scope")
            raw = self.body.read(key, "sandbox", scoped=True)
            if raw and source is None and key.startswith("world/"):
                item = json.loads(raw)
                require(Path(key).stem == sha256(raw) and item.get("origin") == "env" and
                        item.get("author_id") == signal["author_id"], "wrong author receipt")
            return raw.decode() if raw is not None else None

        def read(key, *more):
            require(len(more) < 8, "too many reads")
            return [load(k) for k in (key, *more)] if more else load(key)

        code = self.body.blob_get(pinned or self._program(path), KERNEL)
        require(not pinned or sha256(code) == pinned, "changed manager")
        return run_signal_script(code.decode(), signal, None, read, body=self.body)

    def observe(self, channel, data, project="proj-default"):
        if not self.evolve or not data.get("kind") or channel not in ("search", "feedback") or not re.fullmatch(r"[\w-]{1,80}", project): raise ValueError("invalid world destination")
        with self.lock:
            raw = canonical(dict(data, origin="env", project=project, observed_at=self.body.clock()))
            path = f"world/{channel}/{(digest := self.body.blob_put(raw, KERNEL))}.json"
            self.body.write(path, raw, KERNEL)
            # Deliver the exact bytes just committed. Older programs can still read the source by address.
            mark = dict(address="file:" + path, last_seq=self.body.ledger_seq, signal=dict(project=project), source=raw.decode())
            program = self._program("data/habitat/world.js")
            action = self._local("data/habitat/world.js", mark, pinned=program)
            require(action.get("wake"), "unprojected observation")
            for key, text in self._checked(action)["writes"].items():
                if key.startswith(f"data/archive/{project}/") and key.endswith(".jsonl"):
                    for line in text.splitlines():
                        self.body.archive_append(key, line, json.loads(line)["version"], KERNEL)
                else:
                    require(key.startswith(f"index/{project}/") and key.endswith(".json"), "wrong project")
                    self.body.write_json(key, cap_hot_json(json.loads(text)), KERNEL)
            forward = data["kind"] == "creator_csv" and data.get("eligible") is True and action.get("forward", True) is True
            info = dict(kind=data["kind"], project=project, forward=forward, path=path, program=program)
            event = self.archive("world_signal", dict(kind="world_signal", path=path, request=digest), info=info)
        if forward: self.commission("feedback", data["author_id"], feedback=path)
        return event

    def archive(self, kind, entry, actor=KERNEL, *, info=None):
        name = uuid.uuid4().hex
        self.body.write_json(f"calls/requests/{name}.json", entry, KERNEL)
        data = dict(info or {}, call_id=name, receipt=sha256(canonical(entry)))
        return self.events.append(kind, data, actor)

    def artifact(self, kind, path, data, actor, *, prior=None, **fields):
        self.body.material(path, None)
        digest = self.body.blob_put(data, KERNEL) if data is not None else None
        entry = dict(kind=kind, path=path, request=digest, **fields)
        if prior is None:
            self.archive(kind, entry, actor, info=dict(path=path))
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
            history = self.author_history(author_id)
            prior = next((r for c in self.events.responses(KERNEL) if c["trigger"].get("author")
                          for r in c["trigger"]["reasons"] if r.get("author_id") == author_id), {})
            manager = prior.get("manager") or self._program(path)
            run = partial(self._local, path, pinned=manager)
            if history: inputs.update(head=history[-1][0], anchor=history[-1][1]["hash"], parent=history[-2][0] if len(history)>1 else None,
                                      parent_anchor=history[-2][1]["hash"] if len(history)>1 else None)
            request = dict(phase=phase, author_id=author_id, inputs=inputs)
            require(not self.active, "commission unavailable")
            material = dict(run(request), phase=phase, author_id=author_id)
            program = f"data/authors/{author_id}/assembly.js"
            selected_program = self._program(program) if self.body.exists(program) else prior.get("program") or self._program("data/habitat/assembly.js")
            reason = dict(kind="commission", author_id=author_id, phase=phase, program=selected_program, manager=manager,
                          material=self.body.blob_put(canonical(material), KERNEL))
            selected = author_selection(self.body, reason, KERNEL)
            if phase == "feedback" and selected.get("adjust") is False:
                why = selected.get("reason")
                require(isinstance(why, str) and why.strip(), "missing author decision")
                return self.events.append("feedback_held", dict(reason, decision=dict(source=inputs["feedback"], reason=why)), MIND)
            call = self._wake([reason], selection=selected)
            require(call, "commission unavailable")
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
        events = self.events.verified(KERNEL, error="invalid author history")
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

    def _release(self):
        active, self.active = self.active, None
        if active and active[0].get("kind") == "desk_turn":
            self.body.write(OBSERVATION, b"{}", KERNEL)
        return active

    def cancel_turn(self, scope, actor):
        if (digest := sha256(canonical(scope))) not in self.cancelled:
            self.events.append("desk_cancel", dict(digest=digest), actor)
            self.cancelled.add(digest)

    def _hold(self, state, reason, *, paused=False):
        # Called only while settling the original claim, under the writer lock.
        if (reason["kind"] == "initial" or paused and reason["kind"] == "resumed") and state["started"] == self.grant:
            state["held"] = {self.rules.activation(): uuid.uuid4().hex}
            return True

    def preempt(self, reason="interrupted"):
        if not self.active: return
        trigger, cancel = self._release()
        if self.paired and trigger.get("trigger") == "desk" and trigger.get("kind") in ("desk_turn", "encounter"):
            self.cancel_turn((trigger["project"], trigger["sessionId"], trigger["request"]), KERNEL)
        if cancel: cancel()
        if claim := trigger.get("claim"):
            state = self.body.read_json(WAKE_STATE, KERNEL)
            require(state.pop("claim", None) == claim, "wrong cancellation")
            if reason in ("user_turn", "pause"): self._hold(state, trigger, paused=reason=="pause")
            self.body.write_json(WAKE_STATE, state, KERNEL)
            self.events.append("wake_cancelled", dict(claim=claim, reason=reason), KERNEL)

    def _infer(self, messages, tools, reason, snapshot, *, model=None, dialogue=False):
        model = model or self.model
        reads, steps, staged, actions = {}, [], {}, []
        permitted = self.evolve and snapshot.get("trigger", {}).get("body_tool") and any(t in (BODY_TOOL,AUTO_TOOL) for t in tools or ())
        project = reason.get("project") or DEFAULT_PROJECT

        def read(path):
            key = self.body.material(path, project, source=snapshot["trigger"].get("basis"))
            data = staged[path].encode() if path in staged else self.body.read(key, MIND, scoped=True)
            reads[path] = self.body.blob_put(data, KERNEL) if data is not None else None
            return data.decode(errors="replace") if data is not None else None

        def stage(action):
            actions.append(self._checked(action, project=project))
            staged.update(action.get("writes", {}))

        def record(event):
            if event["phase"] == "request":
                require(not steps or not self._fuse(), "budget exhausted during tool run", RuntimeError)
                request = self.body.blob_put(canonical(event["request"]), KERNEL)
                receipt = self.archive("model_request", dict(snapshot, request=request, tool_reads=dict(reads)))
                steps.append(dict(id=receipt["data"]["call_id"], started=self.body.timer()))
            else:
                steps[-1].update(usage(event))
                self.body.meter(MIND, "model", model.name, 0, started=steps[-1].pop("started"), **usage(event))

        def guarded(callback, arg):
            with self.lock:
                require(self.active is flight, "expired model operation", RuntimeError)
                return callback(arg)

        self.active = flight = [reason, None]
        started = self.body.timer()
        try:
            if digest := snapshot["files"].get(OBSERVATION):
                self.body.write(OBSERVATION, self.body.blob_get(digest, KERNEL), KERNEL)
            wait, flight[1] = prepare(model, messages, tools, paired=self.paired, delegate=snapshot.get("role") == "delegate",
                                      autonomous=snapshot.get("autonomous", False), dialogue=dialogue,
                                      record=partial(guarded,record),
                                      read=partial(guarded,read) if permitted else None, evolve=partial(guarded,stage) if permitted else None)
            self.lock.release()
            try:
                result = wait()
            finally:
                self.lock.acquire()
        except Exception:
            if not steps or "started" in steps[-1]:
                self.body.meter(MIND, "model", model.name, 0, started=steps[-1]["started"] if steps else started, failed=True)
            if self.active is not flight: return None
            raise
        finally:
            accepted = self.active is flight
            if accepted: self._release()
        if not steps: self.body.meter(MIND, "model", model.name, 0, started=started, **usage(result))
        if not accepted: return None
        if permitted:
            actions.extend(call["args"] for call in result.get("tool_calls", []) if call["name"] == BODY)
        return dict(result, steps=steps, actions=actions)

    def pain(self, kind, target, detail, origin="self", **refs):
        if "source" in refs and self.body.exists("sys/pain.jsonl") and any(r.get("source") == refs["source"] for r in self.body.since("sys/pain.jsonl", 0)[0]): return
        self.body.append(path := "sys/pain.jsonl", canonical(dict(seq=count_lines(self.body.path(path)) + 1, ts=self.body.clock(), origin=origin, kind=kind, target=target, detail=str(detail)[:512], **refs)) + b"\n", KERNEL)

    def _install(self, name, kind, **fields):
        triggers = self.body.read_json(TRIGGERS, KERNEL)
        new = dict(id=name, kind=kind, origin="self", enabled=True, automatic=False) | fields
        self.set_triggers([t for t in triggers if t["id"] != name] + [new], KERNEL)

    def _checked(self, action, author_id=None, project=None):
        require(isinstance(action,dict) and isinstance(action.get("writes",{}),dict), "invalid action", ValueError)
        name, seconds = action.get("timer_id","default"), action.get("next_timer_s")
        require(isinstance(name,str) and re.fullmatch("[a-zA-Z0-9_-]{1,32}",name), "invalid timer", ValueError)
        require(seconds is None or type(seconds) is int and 0 <= seconds <= 86400, "invalid delay", ValueError)
        for path, text in action.get("writes", {}).items():
            key = self.body.address(path, project)
            require(not project or not re.match(r"index/[^/]+/(world\.json|facts)(/|$)", key), "world projection")
            require(author_id is None or path.startswith(f"data/authors/{author_id}/"), "wrong author")
            script = path in ("data/on_signal.js", SCRIPT, relationship.POLICY) or path.endswith(".js") and path.startswith(("data/assembly/", "data/authors/"))
            require(isinstance(text, str) and (not script or len(text.encode())<=4096), "invalid body text", ValueError)
        return action

    def _evolve(self, action, actor=MIND, project=None, receipt=None, basis=None):
        require(basis is None or basis and self.body.available(project, basis), "decision superseded")
        suffix = "" if not project or project == DEFAULT_PROJECT else ":" + project
        effects = receipt if receipt is not None else {"written":{}}
        for path, text in self._checked(action, project=project).get("writes", {}).items():
            self.body.publish(path, text, actor, project, basis)
            effects["written"][path] = sha256(text.encode())
            if path == "data/on_signal.js":
                self._install("on_signal" + suffix, "on_signal", project=project or DEFAULT_PROJECT)
        if (seconds := action.get("next_timer_s")) is not None:
            timer = "self_timer" + suffix + (f'/{action["timer_id"]}' if "timer_id" in action else "")
            if basis: timer = "decision/" + basis + "/" + sha256(timer.encode())
            due = self.body.clock() + max(1, seconds)
            self._install(timer, "once", due=due, project=project, automatic=True, basis=basis)
            effects.update(timer=timer, due=due, enabled=bool(self.grant))
        expected = action.get("expectation") if actor == MIND else None
        if isinstance(expected, dict) and all(isinstance(expected.get(k), str) for k in ("target", "expected_signal")):
            self.events.append("expectation", dict(target=expected["target"], expected_signal=expected["expected_signal"]), MIND)

    def on_signal(self, signal, *, queue=True, stream=None):
        self.signal_intercepted = self.signal_wake = False
        project = signal.get("project") or DEFAULT_PROJECT
        if WORKSPACE in self.body.links: return
        if not self.evolve or self.grant is False or not any(t["kind"] == "on_signal" and t.get("enabled", True) and (t.get("project") or DEFAULT_PROJECT) == project
                                      for t in self.body.read_json(TRIGGERS, KERNEL)):
            return
        self.signal_intercepted = True
        path = self.body.material("data/on_signal.js", project)
        try:
            code = self.body.read(path, MIND).decode()
            key = "wake/signal.json" if project == DEFAULT_PROJECT else f"wake/signals/{project}.json"
            state = self.body.read_json(key, KERNEL) if stream is None else stream.get("reading")
            result = run_signal_script(code, signal, state, lambda p: self.body.read(self.body.material(p, project), MIND, scoped=True), body=self.body)
            require(type(result.get("wake",False)) is bool, "invalid signal scheduling result")
            # Anonymous cross-shell readings are shared for live display only.
            # They do not authorize a durable rule, note, timer or model request.
            if stream is not None:
                stream["reading"] = result.get("state", state)
            else:
                self._evolve(result, "sandbox", project)
                self.body.write_json(key, result.get("state", state), KERNEL)
                self.signal_wake = result.get("wake", False)
                if self.signal_wake and queue:
                    self.body.append("wake/signals.jsonl", canonical(signal) + b"\n", KERNEL)
            if (text := result.get("writes", {}).get("data/emit.txt")) is not None and not relationship.quiet(self.body, project):
                return self._deliver(f"signal-{self.body.ledger_seq}", text)
        except Exception as exc:
            self.signal_intercepted = False
            self.pain("sandbox_fault", "data/on_signal.js", exc if stream is None else type(exc).__name__, project=project)

    def _deliver(self, key, text):
        path = f"outbox/{key}.txt"
        self.body.write(path, text.encode(), KERNEL)
        return path

    def _seed(self, path, package=Path(__file__).with_name("seed")):
        if self.body.exists(path): return
        if WORKSPACE in self.body.links and path in ("data/identity.md", relationship.POLICY): package /= "workspace"
        if path == SCRIPT:
            package = package.parent
            for file in (package / "assembly").glob("*.js"):
                self._seed(f"data/assembly/{file.name}", package)
        self.body.write(path, (package / path.removeprefix("data/")).read_bytes(), DESIGNER)

    def _program(self, path):
        self._seed(path)
        return self.body.blob_put(self.body.read(path, KERNEL, scoped=True), KERNEL)

    def init(self, *, autonomous=False, workspace=None):
        require(not self.body.exists(GUARD), "body already initialised")
        require(type(autonomous) is bool and (not autonomous or self.evolve), "autonomy requires explicit opt-in and evolution")
        if workspace is not None:
            require(self.evolve and not autonomous and workspace in ("fixed", "notes", "programs"), "invalid workspace")
            self.body.bind(WORKSPACE, workspace)
        self.body.write_json(GUARD, DEFAULTS["guard"], DESIGNER)
        if workspace: self._seed("data/identity.md")
        else: self.body.write("data/identity.md", DEFAULT_IDENTITY.encode(), DESIGNER)
        self._seed(SCRIPT)
        self.body.write_json(TRIGGERS, DEFAULTS["triggers"], DESIGNER)
        self.rules.commit(DEFAULT_ASSEMBLY, DEFAULT_PARAMS, DESIGNER)
        if autonomous: self._set_grant(uuid.uuid4().hex)

    def _set_grant(self, grant):
        self.body.write_json(AUTHORITY, grant, KERNEL)
        self.grant = grant

    def authorize(self, receipts):
        """The owner selects exact originals, independently of the permission to work offline."""
        with self.lock:
            require(self.evolve and WORKSPACE in self.body.links and self.grant is None and not self.active, "not a new workspace")
            require(not receipts or self.body.notes_allowed, "observation disabled")
            originals = []
            for event in self.events.verified(KERNEL, error="invalid history"):
                if event["type"] in ("rule_change", "rule_rollback"): originals.clear()
                if event["type"] != "model_response" or (token := event["data"].get("receipt")) not in receipts: continue
                call = self.events.response(KERNEL, event)
                require(call and call["rules_version"] == self.rules.head(KERNEL), "changed source")
                reason = call["trigger"]["reasons"][0]
                require(reason["kind"] == "desk_turn" and reason["project"] == DEFAULT_PROJECT and not
                        reason.keys() & {"relationshipRevision", "oneUse", "historyDisabled", "controlsOnly"}, "not a public original")
                independent = desk_protocol.history_class(call) == "direct"
                decision = call.get("continuity", {}).get("decision", {})
                require(independent or decision.get("change") in ("start","correct") and
                        self.body.links.get(DEFAULT_PROJECT) == call["call_id"], "retired source")
                raw = self.body.blob_get(pin := call["files"][OBSERVATION], KERNEL)
                require(sha256(raw) == pin, "source changed")
                originals.append(dict(id=call["call_id"], independent=independent, item=runtime_profile.original(call, json.loads(raw), token)))
            require(len(originals) == len(set(receipts)) == len(receipts), "unknown or repeated selection")
            issue = self.events.append("workspace_consent", dict(receipts=receipts, cut=self.next_call()), "user")
            self.body.bind(SHARE, dict(id=issue["hash"], originals=originals))
            self._set_grant(uuid.uuid4().hex)

    def disable_autonomous(self):
        self._set_grant(False)
        self.preempt("veto")

    def say(self, text):
        """A user message is a file dropped in the inbox. Nothing wakes until the next tick."""
        rel = f"inbox/{self.body.clock():020.6f}-{uuid.uuid4().hex}.txt"
        self.body.write(rel, text.encode(), "user")
        return rel

    def set_triggers(self, triggers, actor):
        for t in (item for item in triggers if item.get("kind") == "file_changed"):
            pattern = Path(t["glob"])
            if (not pattern.parts or pattern.is_absolute() or ".." in pattern.parts
                    or pattern.parts[0] in PROTECTED_DIRS or any(c in pattern.parts[0] for c in "*?[")):
                raise BodyError(f"trigger {t['id']} watches a kernel-written directory")
        if actor == MIND:
            triggers, actor = [dict(t, origin="self", automatic=True) for t in triggers], KERNEL
        self.body.write_json(TRIGGERS, triggers, actor)

    def tick(self, stopped=None):
        with self.lock:
            if not self.active and not (stopped and stopped.is_set()): return self._tick()

    def _tick(self):
        """Collect changes, then consume one authorized batch from just one project."""
        if WORKSPACE in self.body.links and not self.body.links.get(SHARE, {}).get("id"): return
        desk = self.body.read_json("desk/state.json", KERNEL, {})
        if desk.get("paused"): return
        now, auto = self.body.clock(), self.evolve and self.grant
        state = self.body.read_json(WAKE_STATE, KERNEL, dict(timers={},files={},inbox=[]))
        if ticket := state.pop("claim", None):
            if not auto or not self._recover(ticket):
                self.disable_autonomous()
                self.events.append("recovery_blocked", dict(claim=ticket), KERNEL)
            return self.body.write_json(WAKE_STATE, state, KERNEL)
        before, timers = canonical(state), state["timers"]
        ready, held, dirty = [], [], {}
        triggers = {t["id"]:t for t in self.body.read_json(TRIGGERS,KERNEL,[]) if t.get("enabled",True) and
                    (not t.get("basis") or self.body.notes_allowed and self.body.links.get(t["project"]) == t["basis"]) and
                    (auto or t["kind"]=="inbox" or self.grant is None and not t.get("automatic",t.get("origin")=="self") and t["kind"]!="on_signal")}
        pending = [r for r in state.get("pending",[]) if r["trigger"] in triggers and "component" not in r.get("signal",{})]
        # Keep the consumed permit across a pause, including a crash before the panel's acknowledgement.
        permit = desk.get("resumeWake")
        if isinstance(permit, dict): continuation = permit != state.get("resumed") and self.rules.activation() in permit
        else: continuation = permit and not state.get("resumed") and permit in (self.rules.activation(), self.rules.head(KERNEL))
        if auto and (not state.get("started") or continuation) and not relationship.quiet(self.body) and not self._fuse() and now >= state.get("retry_at",0):
            state["resumed" if continuation else "started"] = permit if continuation else auto
            ready.append(dict(kind="resumed" if continuation else "initial",trigger=auto,project=DEFAULT_PROJECT))
        if auto and self.body.exists("wake/signals.jsonl"):
            rows = self.body.read("wake/signals.jsonl", KERNEL).splitlines()
            handlers = {t.get("project", DEFAULT_PROJECT):k for k,t in triggers.items() if t["kind"]=="on_signal"}
            for signal in map(json.loads,rows[state.get("signal_seq",0):]):
                project = signal.get("project") or DEFAULT_PROJECT
                if project in handlers and "component" not in signal:
                    pending.append(dict(trigger=handlers[project],kind="signal",signal=signal,project=project))
            state["signal_seq"] = len(rows)
        for key,t in triggers.items():
            kind, project = t["kind"], t.get("project")
            if kind == "inbox":
                for rel in sorted(set(self.body.glob("inbox/*.txt")) - set(state["inbox"])):
                    text = self.body.read(rel,KERNEL).decode(errors="replace")
                    event = self.events.append("user_message",dict(address=f"file:{rel}",text=text),KERNEL)
                    state["inbox"].append(rel)
                    pending.append(dict(trigger=key,kind=kind,event=event["seq"],text=text))
                continue
            if kind == "on_signal" or relationship.quiet(self.body, project): continue
            marks = ()
            if kind in ("timer","once"):
                due = t["due"] if kind=="once" else timers.setdefault(key,now) + t["every_s"]
                if now < due or kind == "once" and timers.get(key) == due: continue
                timers[key] = due if kind=="once" else now
                marks = [dict(trigger=key,kind="timer")]
            elif kind=="file_changed":
                previous = state["files"].get(key)
                current = state["files"][key] = self.body.snapshot(t["glob"], project or DEFAULT_PROJECT)
                marks = [dict(trigger=key,kind=kind,address="file:"+p) for p in sorted(current.keys() | previous.keys())
                         if current.get(p)!=previous.get(p)] if previous is not None else []
            for mark in marks:
                if project: mark["project"] = project
                if auto:
                    self.body.write_json(WAKE_STATE, dict(state, claim=uuid.uuid4().hex, pending=ready+pending), KERNEL)
                    self.on_signal(mark,queue=False)
                handled = auto and self.signal_intercepted
                if self.signal_wake if handled else t.get("wake",True):
                    pending.append(mark)
                elif not handled:
                    dirty.setdefault(dirty_path(project or DEFAULT_PROJECT),[]).append(mark)
        for path,marks in dirty.items():
            self.body.write_json(path,self.body.read_json(path,KERNEL,[]) + marks,KERNEL)
        def group(r):
            return (r.get("project") or DEFAULT_PROJECT, r["kind"] if auto else None)
        for r in pending:
            quiet = r["kind"]!="inbox" and relationship.quiet(self.body,r.get("project"))
            (held if quiet or ready and group(r)!=group(ready[0]) else ready).append(r)
        state["pending"] = ready + held
        changed = canonical(state)!=before
        batch, remaining = split_pending(ready,state.get("batch_limit",8192))
        claiming = auto and batch and batch[0]["kind"]!="inbox"
        blocked = not ready or now < state.get("retry_at",0) or (claiming or not changed) and self._fuse()
        if claiming and not blocked:
            state["claim"] = batch[0]["claim"] = uuid.uuid4().hex
            state["pending"] = remaining + held
        if changed or claiming and not blocked: self.body.write_json(WAKE_STATE,state,KERNEL)
        if blocked: return
        self.timed_out = False
        call = self._wake(batch)
        if call is False: return False  # The cancelling owner has already settled its claim.
        if state.pop("claim", None) and call is None:
            if not (self.timed_out and self._hold(state,batch[0])): self.disable_autonomous()
        elif call:
            state["pending"] = remaining + held
            for k in ("retry_at","failures") if remaining else ("retry_at","failures","batch_limit"):
                state.pop(k,None)
        elif call is None and self.events.read(KERNEL)[-1]["type"]=="model_error":
            state["failures"] = failures = state.get("failures",0)+1
            state["retry_at"] = self.body.clock() + (900 if self.auth_failed else min(3600,30*2**min(failures-1,7)))
            if not self.auth_failed:
                state["batch_limit"] = max(512,state.get("batch_limit",8192)//2)
        self.body.write_json(WAKE_STATE,state,KERNEL)
        return call

    def _recover(self, ticket):
        """Only restore an authenticated local answer and the single missing receipt."""
        with suppress(BodyError, ValueError, KeyError, TypeError, OSError, StopIteration):
            call = next(c for c in self.events.responses(KERNEL) if "actions" in c and c["trigger"]["reasons"][0].get("claim") == ticket)
            project, key = call["trigger"]["scope"], call["call_id"]
            target = f"outbox/{key}.txt"
            exists = self.body.exists(target)
            response = self.body.read(target, KERNEL) if exists else self.body.blob_get(call["response"], KERNEL)
            require(sha256(response) == call["response"], "response changed")
            if not exists: self.body.write(target, response, KERNEL)
            seen = {e["data"]["index"] for e in self.events.read(KERNEL) if e["type"]=="action_result" and e["data"]["call_id"]==key}
            if missing := set(range(len(call["actions"]))) - seen:
                index, = missing
                receipt = self.body.read_json("wake/last-effect.json", KERNEL)
                require((receipt["call_id"],receipt["index"]) == (key,index) and "error" not in receipt, "uncertain effect")
                action = self._checked(call["actions"][index], project=project)
                require({p:sha256(s.encode()) for p,s in action.get("writes",{}).items()} == receipt["written"], "different effect")
                for name,digest in receipt["written"].items():
                    require(sha256(self.body.read(self.body.material(name, project), KERNEL)) == digest, "target changed")
                if "timer" in receipt:
                    timers = {t["id"]:t.get("due") for t in self.body.read_json(TRIGGERS,KERNEL) if t.get("enabled",True)}
                    require(timers[receipt["timer"]] == receipt["due"], "timer changed")
                self.events.append("action_result",dict(receipt, recovered=True),KERNEL)
            return True

    def _profile(self, view):
        scope, log = view.scope, self.events.verified(KERNEL, error="corrupt history")
        prior, output = next(((c,e["data"]["text"]) for e in reversed(log) if (c := self.events.response(KERNEL,e))
                              and "actions" in c and c["trigger"].get("scope") == scope), ({}, None))
        effects = [e["data"] for e in log if e["type"]=="action_result" and e["data"]["call_id"]==prior.get("call_id")]
        space = self.body.namespace(scope)
        project = "data/" if space == DEFAULT_PROJECT else f"data/projects/{space}/"
        names = {"data/" + p[len(project):] for p in self.body.glob(project + "**/*")} | TEMPLATES
        sources = sorted(name for name,_ in self.body.visible(names.union(self.body.glob("index/**/*")), scope))
        last = runtime_profile.prior_record(prior, output if self.body.notes_allowed else None)
        info = runtime_profile.overview(now=self.body.clock(), sources=sources, plan=prior.get("actions",[]),
                                        effects=effects, prior=last, sample=view.file, **self._fuse(report=True))
        if WORKSPACE in self.body.links:
            info.update(runtime_profile.boundary(self.body.links[WORKSPACE], self.body.links[SHARE]["originals"]))
        view.files[PROFILE] = self.body.blob_put(canonical(info), KERNEL)

    def _fuse(self, report=False):
        budget = self.body.read_json(GUARD, KERNEL)["budget"]
        rows = self.body.window(budget["window_s"], "model")
        tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
        if report: return dict(budget=budget, usage=dict(calls=len(rows), tokens=tokens))
        if len(rows) >= budget["max_model_calls"] or tokens >= budget["max_tokens"]:
            return {"model_calls": len(rows), "tokens": tokens, "budget": budget}

    def next_call(self):
        return f"{len(self.body.glob('calls/*.json')) + 1:06d}"

    def wake(self, reasons):
        with self.lock:
            if not self.active: return self._wake(reasons)

    def _wake(self, reasons, *, private=None, observation=None, dialogue=None, selection=None):
        reason = next(iter(reasons), {})
        trigger = dict(reasons=reasons, history_from_wakes=True, project_inbox=True, delivered_history=True,
                       scope=reason.get("project") or DEFAULT_PROJECT, body_tool=self.evolve and not private and not reason.get("oneUse")
                       and (WORKSPACE not in self.body.links or "claim" in reason),
                       runtime=2, history_chars=512 if self.evolve else 4096)
        basis = dialogue and (dialogue["previous"] or {}).get("callId")
        if basis: trigger["basis"] = basis
        if self.evolve and len(reasons)==1 and reason.get("kind")=="commission" and "materials" not in reason:
            trigger.update(commission=True, body_tool=False, author=selection is not None)
        elif private and "subject" not in private:
            trigger["relationshipRevision"] = private["revision"]
            if WORKSPACE in self.body.links: trigger["separate"] = True
        elif not private and WORKSPACE not in self.body.links and self.evolve and self.body.exists("sys/pain.jsonl"):
            recent = json.loads(self.body.read("sys/pain.jsonl", KERNEL).splitlines()[-1])
            if recent.get("project") == trigger["scope"]:
                trigger["feedback"] = dict(recent, detail=recent["detail"][:96])
        self.events.append("wake", trigger, KERNEL)
        if tripped := self._fuse():
            self.events.append("fuse_tripped", tripped, KERNEL)
            return None
        version = self.rules.head(KERNEL)
        view = LiveView(self.body, self.events, trigger)
        if selection is not None:
            view.selection = selection
            view.files.update({"desk/author/" + k: reason[k] for k in ("program","material","manager")})
        # The native reader sees only a live copy. Assembly and replay use this invocation's pin.
        if view.desk:
            view.files[OBSERVATION] = self.body.blob_put(canonical(observation or {}), KERNEL)
        if private or dialogue:
            view.files[PRIVATE if private else relationship.DIALOGUE] = self.body.blob_put(canonical(private or dialogue), KERNEL)
        if dialogue:
            self._seed(relationship.POLICY)
            view.file(relationship.POLICY)
            view.files[relationship.DIALOGUE + "/brief"] = view.files[relationship.POLICY]
        try:
            self._seed(SCRIPT)
            rules = self.rules.load(version, KERNEL)
            if "claim" in reason:
                self._profile(view)
            tools = offered_tools(view)
            messages, segments = assemble(*rules, view, tools)
        except Exception as exc:
            self.pain("assembly_fault", version, exc)
            return None
        if view.assembly_fault:
            self.pain("sandbox_fault", SCRIPT, view.assembly_fault, project=view.scope if private is None else None)
        record = dict(trigger=trigger, log_seq=view.log_seq, ledger_seq=view.ledger_seq, files=view.files, autonomous=PROFILE in view.files,
                      rules_version=version, segments=segments, context_hash=context_hash(messages), tools=tools,
                      script_sha256=view.script_sha256, accounting_version=view.accounting_version, note_paths=view.note_paths,
                      script_output=view.script_output, step_runs=view.step_runs, assembly_fault=view.assembly_fault,
                      assembly_timed_out=(view.assembly_fault or "").startswith("timeout:"))
        try:
            mode = "controls" if reason.get("controlsOnly") else bool(dialogue)
            result = self._infer(messages, tools, reason, record, dialogue=mode)
            if result is None: return False
        except Exception as exc:
            self.auth_failed = getattr(exc, "status_code", getattr(exc, "code", None)) in (401, 403)
            self.timed_out = not self.auth_failed and type(exc) is getattr(self.model, "inference_timeout", TimeoutError)
            self.events.append("model_error", {"error": type(exc).__name__}, KERNEL)
            return None
        call_id = self.next_call()
        record.update(call_id=call_id, ts=self.body.clock(), model=self.model.name, **result_details(result))
        # A superseded proposal is a citation, not authority to read or write via its source.
        prior = dict(callId=basis, pending=reason.get("unconfirmed"), paper=WORKSPACE in self.body.links)
        if mode and (update := relationship.change(result.get("continuity"), observation["user"], prior, call_id,
                                                    record["ts"], controls_only=not dialogue, acting=bool(tools))):
            record["continuity"] = dict(update, session=observation.get("sessionId") or "")
            if update.get("withheld"): basis = False
            if "decision" in update or update.get("forget"):
                current = call_id if "decision" in update else False
                self.body.bind(trigger["scope"], current)
                basis = basis or current
        if "driver_input" in result:
            record["driver_input"] = self.body.blob_put(result["driver_input"].encode(), KERNEL)
        if "claim" in reason: record["actions"] = result["actions"]
        record["response"] = self.body.blob_put(result["text"].encode(), KERNEL)
        self.body.write_json(f"calls/{call_id}.json", record, KERNEL)
        self.events.append("model_response", dict(call_id=call_id, text=result["text"] if private is None and not trigger.get("commission") else "", tool_calls=[c["name"] for c in record["tool_calls"]],
                                                  scope=view.scope if not (view.desk or private or trigger.get("commission")) else None,
                                                  **({"quiet": True} if "quietUntil" in record.get("continuity", {}) else {}),
                                                  receipt=sha256(canonical(record))), MIND)
        if private is not None: return call_id
        self._deliver(call_id, result["text"])
        if trigger.get("commission"): return call_id
        if not view.desk and self.body.exists(path := dirty_path(view.scope)):
            self.body.write_json(path, [], KERNEL)
        for index, action in enumerate(result["actions"]):
            receipt = dict(call_id=call_id, index=index, written={})
            try:
                self._evolve(action, project=trigger["scope"], receipt=receipt, basis=basis)
            except (BodyError, ValueError, OSError) as exc:
                receipt["error"] = type(exc).__name__
                self.pain("sandbox_fault", BODY, exc, project=view.scope)
            if "claim" in reason:
                self.body.write_json("wake/last-effect.json", receipt, KERNEL)
            self.events.append("action_result", receipt, KERNEL)
        return call_id
