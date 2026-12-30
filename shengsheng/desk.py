"""Freestyle desk protocol on loopback. Every turn is a metered, replayable wake."""

from collections import deque
import uuid

from . import relationship
from bridges import desk_protocol as wire, listener
from bridges.loopback import listen, write_link
from bridges.desk_protocol import RelationshipError as DeskError, require, manifest, valid_reading
from .body import DEFAULT_PROJECT, DESIGNER, SHARE, WORKSPACE, canonical, require as ensure, sha256
from .kernel import BODY, CHANNELS, DEFAULT_ASSEMBLY, DEFAULT_PARAMS, OBSERVATION, WAKE_STATE

DESK, STATE, MIND_ID = "desk", "desk/state.json", "meta/mind.json"


class Desk:
    def __init__(self, kernel):
        self.kernel, self.body, self.lock = kernel, kernel.body, kernel.lock
        kernel.paired, self.schedule = True, kernel.tick if WORKSPACE not in self.body.links else lambda stopped: None
        self.body.write(OBSERVATION, b"{}", DESK)
        self.receipts, self.recent, self.public, self.boundaries = {}, {}, {}, {}
        events = kernel.events.verified(DESK)
        require(events is not None, 409, "INVALID_HISTORY")
        self.cancelled = kernel.cancelled = {e["data"]["digest"] for e in events if e["type"] == "desk_cancel"}
        self.decisions, self.body.chat_pauses, self.history = {}, {}, {}
        latest = {}
        for event in events:
            if event["type"] == "workspace_consent":
                self.boundaries[DEFAULT_PROJECT] = event["data"]["cut"]
                keep = {o["id"] for o in self.body.links.get(SHARE, {}).get("originals", [])}
                if (prior := self.decisions.pop(DEFAULT_PROJECT, None)) and prior["callId"] in keep:
                    self.decisions[DEFAULT_PROJECT] = {k:prior[k] for k in ("callId", "session", "quote", "change")}
                for key, rows in self.history.items():
                    if key[0] == DEFAULT_PROJECT: self.history[key] = deque((r for r in rows if r[0] in keep), maxlen=32)
            if not (call := kernel.events.response(DESK, event)): continue
            self._index(call)
            if "relationshipRevision" in call["trigger"]:
                latest[call["trigger"]["reasons"][0]["project"]] = call
        # A completed reply may still need its interpretation after a crash.
        for project, call in latest.items():
            if relationship.active(relationship.state(self.body, project), call["trigger"]["relationshipRevision"]):
                self._answer(call, project, remember=True)
        old, params = kernel.rules.load(kernel.rules.head(DESK), DESK)
        if "channels" not in params:
            ensure(old["steps"] == DEFAULT_ASSEMBLY["steps"][:-3], "Custom assembly needs desk steps before pairing", ValueError)
            kernel.rules.commit(DEFAULT_ASSEMBLY, {**DEFAULT_PARAMS, **params}, DESIGNER)
        if not self.body.exists(MIND_ID):
            self.body.write_json(MIND_ID, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

    def stop(self):
        with self.lock: self.kernel.preempt()

    def dispatch(self, body):
        op, project, owner = wire.envelope(body)
        with self.lock:
            self.bind_workspace(owner)
            if op == "pulse": return
            if op == "control": return self.control(body) or self.state(project, choices=body)
            if op == "state" and "requestId" in body: return self.state(project, public=True, request=body)
            if op in ("turn", "encounter"): return self._turn(body)
            if op == "signal": self.signal(body)
            return self.state(project, choices=body if op == "state" else None)

    def bind_workspace(self, owner):
        identity = self.body.read_json(MIND_ID, DESK)
        require(identity.get("owner", owner) == owner, 403, "WORKSPACE_MISMATCH")
        if "owner" not in identity: self.body.write_json(MIND_ID, dict(identity, owner=owner), DESIGNER)

    def _desk_state(self):
        desk = self.body.read_json(STATE, DESK, default=dict(paused=False, share=False, undo=[], log=[], signals=[]))
        if any(isinstance(entry, str) for entry in desk["undo"]):
            events = (e for e in self.kernel.events.read(DESK) if e["type"] in ("rule_change", "rule_rollback"))
            if wire.restore_undo(desk, events, self.kernel.rules.head(DESK)):
                self.body.write_json(STATE, desk, DESK)
        return desk

    def _channels(self, body=None):
        version = self.kernel.rules.head(DESK)
        if body is not None:
            require(body.get("mindId") == self.mind_id, 409, "STALE_MIND")
            require(type(body.get("version")) is int and body["version"] == int(version), 409, "STALE_VERSION")
        return version, self.kernel.rules.load(version, DESK)[1]

    def _index(self, call):
        reason = next(iter(call["trigger"]["reasons"]), {})
        if reason.get("kind") not in ("desk_turn", "encounter"): return
        project, request, call_id = reason["project"], reason["request"], call["call_id"]
        self.receipts[project, request] = (reason["digest"], call_id, int(call["rules_version"]))
        if reason["kind"] == "encounter": return
        update = call.get("continuity", {})
        if update.keys() & {"decision", "forget", "withheld"} or reason.get("oneUse") or reason.get("historyDisabled"):
            self.boundaries[project] = call_id
        if update.keys() & {"decision","forget"}:
            self.decisions.pop(project, None)
            if "decision" in update and self.body.links.get(project,call_id) == call_id:
                self.decisions[project] = dict(update["decision"], session=update["session"])
        if "quietUntil" in update: self.body.chat_pauses[project] = update["quietUntil"]
        trace = wire.trace(call["ts"], request, manifest(call))
        self.recent[project] = [trace, *self.recent.get(project, [])[:7]]
        if "relationshipRevision" not in call["trigger"]:
            self.public[project] = [trace, *self.public.get(project, [])[:7]]
            recent = self.history.setdefault((project, reason.get("sessionId","")), deque(maxlen=32))
            pin = None if reason.get("historyDisabled") else call["files"].get(OBSERVATION)
            recent.append((call_id, pin, call["response"], wire.history_class(call)))

    def state(self, project, *, public=False, request=None, choices=False):
        version, params = self._channels(request)
        traces = (self.public if public else self.recent).get(project, [])
        desk = self._desk_state()
        grant = self.body.links.get(SHARE) if project == DEFAULT_PROJECT else None
        result = wire.state(self.mind_id, project, self.kernel.model.name, version, params["channels"], desk, traces,
                            self.boundaries.get(project), WORKSPACE in self.body.links,
                            [o["item"]["request"] for o in grant.get("originals", [])] if grant is not None else None)
        if choices and (key := self._offer(desk, project, version)):
            if desk["paused"]: result["interruptedWake"] = key
            elif isinstance(choices,dict) and choices.get("wakeChoices"): result["deferredWake"] = key
        if not public: result["relationship"] = relationship.state(self.body, project)
        # Reconnection recovers only a retained, current reply. Never execute the action again.
        if request and result["rules"]["history"]["capture"] == "on":
            session, rid = request["sessionId"], request["requestId"]
            receipt, recent = self.receipts.get((project, rid)), self.history.get((project, session))
            if (receipt and receipt[2] == result["version"] and recent and recent[-1][1]
                    and recent[-1][0] == receipt[1] and int(receipt[1]) >= int(result.get("recallAfter", 0))):
                call = self.body.read_json(f"calls/{receipt[1]}.json", DESK)
                result["lastPaperReply"] = dict(sessionId=session, requestId=rid, manifest=manifest(call),
                                                content=self._answer(call, project, False))
        return result

    def _offer(self, desk, project, version):
        if project != DEFAULT_PROJECT or not self.kernel.grant or desk.get("wakeClosed"): return
        state = self.body.read_json(WAKE_STATE,DESK,{})
        if not state.get("held"): return desk.get("interruptedWake", {}).get(version) if desk["paused"] else None
        if state.get("started") == self.kernel.grant and (key := state["held"].get(self.kernel.rules.activation())):
            return sha256(canonical([key,desk["paused"]]))[:32]

    def control(self, body):
        version, params = self._channels(body)
        action, project = body.get("action"), body.get("projectId")
        active = self.kernel.active[0] if self.kernel.active else {}
        if action == "cancel":
            scope = wire.cancel_scope(body)
            require((scope[0], scope[2]) not in self.receipts, 409, "TURN_COMMITTED")
            self.kernel.cancel_turn(scope, "user")
            if wire.matches_turn(active, scope): self.kernel.preempt()
            return wire.cancel_receipt(body)
        if action == "relationship":
            updated = relationship.apply(self.body, project, body)
            obsolete = active.get("project")==project and active.get("relationshipRevision",updated["revision"]) != updated["revision"]
            if obsolete or active and active.get("kind") not in ("desk_turn","encounter","inbox") and relationship.quiet(self.body,active.get("project")):
                self.kernel.preempt()
            return
        channels, desk = params["channels"], self._desk_state()
        if action in ("resumeWake","dismissWake"):
            offer = self._offer(desk, project, version)
            require(offer and offer == body.get("wakeId") and (action=="resumeWake" or not desk["paused"]), 409, "STALE_WAKE")
            desk["wakeClosed"] = True
        elif action == "resume" and not desk["paused"]: return
        elif action == "resume" and self._offer(desk, DEFAULT_PROJECT, version): desk["wakeClosed"] = True
        edit = wire.plan_control(body, desk, channels, version)
        if edit or action in ("resume", "resumeWake", "veto"):
            desk.pop("interruptedWake", None)
            desk["resumeWake"] = {self.kernel.rules.activation(): sha256(offer.encode())} if action == "resumeWake" else None
        if edit and edit.get("checkout"):
            self.kernel.rules.checkout(edit["checkout"], "user", "desk undo")
        elif edit:
            channels[edit["channel"]]["capture"] = edit["after"]
            new = self.kernel.rules.set_param("channels", channels, "user")
            if action == "capture":
                wire.captured(desk, version, new, edit, self.body.clock())
        if edit and SHARE in self.body.links:
            self.decisions.pop(DEFAULT_PROJECT, None)
            self.history = {k:v for k,v in self.history.items() if k[0] != DEFAULT_PROJECT}
        if action=="preempt" or action=="pause" and "claim" in active or edit or action=="share" and not desk["share"]:
            self.kernel.preempt(action)
            if action=="pause" and active.get("kind")=="resumed": desk["wakeClosed"] = False
        if action == "veto": self.kernel.disable_autonomous()
        self.body.write_json(STATE, desk, DESK)
        if action in ("undo", "dismiss", "veto"):
            self.kernel.pain("veto" if action == "veto" else "human_friction", body.get("targetId", version), action, "human")
        self.kernel.events.append("desk_control", {k: body[k] for k in ("action", "channel", "value") if k in body}, "user")

    def signal(self, body):
        """Component readings arrive without waking the mind."""
        _, params = self._channels(body)
        desk, signal = self._desk_state(), wire.signal(body)
        if "component" in signal:
            require(desk["share"] and signal["project"] == "proj-default"
                    and params["channels"]["component"]["capture"] == "on", 409, "SHARING_DISABLED")
            desk["signals"] = (desk["signals"] + signal["component"])[-16:]
        self.kernel.events.append("desk_signal", signal, DESK if "component" in signal else "user")
        active = self.kernel.grant and not desk["paused"] and not relationship.quiet(self.body, signal["project"])
        delivery = self.kernel.on_signal(signal, stream=desk if "component" in signal else None) if active else None
        if "component" in signal: self.body.write_json(STATE, desk, DESK)
        return delivery

    def turn(self, body, *, with_decision=False):
        """One user turn = one wake. Returns the done payload."""
        with self.lock:
            payload = self._turn(body)
            decision = self.decisions.get(body["projectId"]) if with_decision else None
            if decision and decision["callId"] == payload["manifest"]["callId"]:
                payload["decision"] = {k: v for k, v in decision.items() if k != "session"}
            return payload

    def _turn(self, body):
        channels = self._channels(body)[1]["channels"]
        meeting = dialogue = private = observation = None
        active = self.kernel.active[0] if self.kernel.active else {}
        if body.get("op") == "encounter":
            action, project, subject = body["action"], body["projectId"], body["subject"]
            current = relationship.state(self.body,project,subject)
            allowed = wire.enabled(channels["memory"], max(1,len(current["note"]),len(body.get("note",""))))
            require(allowed or action in ("read","withdraw"), 409, "MEMORY_DISABLED")
            if action in ("save","withdraw"):
                key = project, body["requestId"]
                require(key not in self.receipts and key != (active.get("project"), active.get("request")), 409, "REQUEST_CONFLICT")
            entry = current if action == "read" else relationship.apply(self.body, project, body, subject)
            meeting = wire.meeting(body, entry, allowed)
            if action != "ask":
                if (active.get("project"), active.get("subject")) == (project,subject) and active["revision"] != entry["revision"]:
                    self.kernel.preempt()
                return meeting
            request, session = body["requestId"], "encounter-" + subject
            private = dict(entry, subject=subject, question=body["user"])
        else:
            enabled = [n for n in CHANNELS if channels[n]["capture"] == "on" and (not body.get("anchored") or n == "history")]
            project, request, session, user, revision, observation = wire.parse_turn(
                body, enabled, {BODY, "body_read"}, paper_sources={"history"} if WORKSPACE in self.body.links else None)
            private = relationship.private_input(self.body, project, revision, user) if revision else None
        digest = sha256(canonical([body, entry] if meeting else observation))
        boundary = None if private else self.boundaries.get(project)
        if receipt := self.receipts.get((project, request)):
            previous_digest, call_id, version = receipt
            require(not boundary or int(call_id) >= int(boundary), 409, "STALE_REQUEST")
            require(previous_digest == digest and version == body["version"], 409, "REQUEST_CONFLICT")
            return self._payload(self.body.read_json(f"calls/{call_id}.json", DESK), project, meeting=meeting)
        require(sha256(canonical([project, session, request])) not in self.cancelled, 409, "TURN_CANCELLED")
        if (active.get("project"), active.get("request")) == (project, request):
            raise DeskError(409, "BUSY" if active["digest"] == digest else "REQUEST_CONFLICT")
        self.kernel.preempt("user_turn")
        reason = dict(trigger="desk", kind="desk_turn", project=project, request=request, digest=digest, sessionId=session)
        if meeting:
            reason.update(kind="encounter", subject=subject, revision=entry["revision"])
        elif private:
            reason["relationshipRevision"] = revision
        else:
            sources = observation["sources"]
            keep = "history" in sources and wire.enabled(channels["history"])
            recent = self.history.get((project, session), ()) if keep else ()
            reason.update(wire.input_origin(observation, keep, project not in self.decisions, recent))
            if boundary:
                pins = ((c, d, self.body.blob_get(d, DESK), r if int(c) > int(boundary) else None)
                        for c, d, r, tag in recent if d and (int(c) > int(boundary) or tag == "direct" and not body.get("anchored")))
                wire.after_change(observation, pins)
                if recent and int(recent[-1][0]) <= int(boundary): recent = ()
            if recent and not body.get("anchored") and self.body.exists(path := f"desk/history/{recent[-1][0]}.json"):
                reason["previous"] = path
            if (getattr(self.kernel.model, "supports_continuity", False) and isinstance(user, str)
                    and not user.startswith("【内部任务回报") and not body.get("anchored")):
                if "memory" in sources and self.body.notes_allowed and not reason.get("oneUse"):
                    quiet = relationship.chat_quiet_until(self.body, project)
                    prior = self.decisions.get(project)
                    if prior and not self.body.available(project, prior["callId"]): prior = None
                    dialogue = wire.continuity_input(prior, session, quiet, self.kernel.evolve or observation["surfaceTools"])
                else:
                    reason["controlsOnly"] = True
            if sources.get("component") and not self._desk_state()["paused"]:
                listener.quoted_work(self.kernel, user, sources, channels, reason)
                self._channels(body)
        call_id = self.kernel._wake([reason], private=private, observation=None if private else observation, dialogue=dialogue)
        require(call_id is not False, 499, "PREEMPTED")
        require(call_id or self.kernel.events.read(DESK)[-1]["type"] != "fuse_tripped", 409, "BUDGET_EXHAUSTED")
        require(call_id, 502, "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        self._index(call)
        payload = self._payload(call, project, remember=True, meeting=meeting)
        if not private and "history" in sources and self.boundaries.get(project) != call_id:
            self.body.write_json(f"desk/history/{call_id}.json", dict(project=project, user=user, output=payload["content"]), DESK)
        return payload

    def _answer(self, call, project, remember):
        raw = self.body.blob_get(call["response"], DESK)
        require(sha256(raw) == call["response"], 409, "INVALID_RESPONSE")
        content = raw.decode()
        if revision := call["trigger"].get("relationshipRevision"):
            content, interpretation = wire.private_reply(content)
            if remember and interpretation:
                relationship.remember(self.body, project, revision, call["call_id"], dict(interpretation, callId=call["call_id"]))
        return content

    def _payload(self, call, project, remember=False, meeting=None):
        content = self._answer(call, project, remember)
        if meeting: return wire.answered(meeting, call, content)
        allowed = {t["function"]["name"] for t in call["tools"] or []}
        state = self.state(project, public="relationshipRevision" not in call["trigger"])
        return wire.reply(state, call, content, allowed - {BODY})


def make_server(kernel, port=0):
    return listen(Desk(kernel), port)
