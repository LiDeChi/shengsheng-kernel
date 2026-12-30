"""Freestyle desk protocol on loopback. Every turn is a metered, replayable wake."""

from collections import deque
import uuid

from . import relationship
from bridges import desk_protocol as wire, listener
from bridges.loopback import listen, write_link
from bridges.desk_protocol import RelationshipError as DeskError, require, manifest, valid_reading
from .body import DESIGNER, canonical, sha256
from .kernel import BODY, CHANNELS, DEFAULT_ASSEMBLY, DEFAULT_PARAMS, OBSERVATION, TRIGGERS

DESK = "desk"
STATE = "desk/state.json"
MIND_ID = "meta/mind.json"


class Desk:
    def __init__(self, kernel):
        self.kernel, self.body, self.lock = kernel, kernel.body, kernel.lock
        kernel.paired = True
        self.receipts, self.recent, self.public = {}, {}, {}
        self.cancelled = deque(maxlen=1024)
        self.decisions, self.body.chat_pauses, self.history = {}, {}, {}
        latest = {}
        for call in kernel.events.responses(DESK):
            self._index(call)
            if "relationshipRevision" in call["trigger"]:
                latest[call["trigger"]["reasons"][0]["project"]] = call
        # A completed reply may still need its interpretation after a crash.
        for project, call in latest.items():
            if relationship.active(relationship.state(self.body, project), call["trigger"]["relationshipRevision"]):
                self._answer(call, project, remember=True)
        old, params = kernel.rules.load(kernel.rules.head(DESK), DESK)
        if "channels" not in params:
            if old["steps"] != DEFAULT_ASSEMBLY["steps"][:-3]:
                raise ValueError("Custom assembly needs desk steps before pairing")
            kernel.rules.commit(DEFAULT_ASSEMBLY, {**DEFAULT_PARAMS, **params}, DESIGNER)
        if not self.body.exists(MIND_ID):
            self.body.write_json(MIND_ID, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

    def stop(self):
        with self.lock:
            self.kernel.preempt()

    def schedule(self, stopped):
        with self.lock:
            if not stopped.is_set() and not self.kernel.active and not self._desk_state()["paused"]:
                self.kernel._tick()

    def dispatch(self, body):
        op, project, owner = wire.envelope(body)
        with self.lock:
            self.bind_workspace(owner)
            if op == "control":
                return self.control(body) or self.state(project)
            if op == "signal":
                self.signal(body)
            if op == "state" and "requestId" in body:
                return self._recover(body)
            return self._turn(body) if op == "turn" else self.state(project) if op != "pulse" else None

    def _recover(self, body):
        """Return only a committed ordinary reply. Never replay an action on reconnect."""
        project, session, request = (body[k] for k in ("projectId", "sessionId", "requestId"))
        state = self.state(project, public=True, request=body)
        receipt = self.receipts.get((project, request))
        if (not receipt or receipt[2] != state["version"] or self.history.get((project, session)) != receipt[1]
                or state["rules"]["history"]["capture"] != "on"):
            return state
        call = self.body.read_json(f"calls/{receipt[1]}.json", DESK)
        state["lastPaperReply"] = dict(sessionId=session, requestId=request, manifest=manifest(call),
                                        content=self._answer(call, project, False))
        return state

    def bind_workspace(self, owner):
        identity = self.body.read_json(MIND_ID, DESK)
        require(identity.get("owner", owner) == owner, 403, "WORKSPACE_MISMATCH")
        if "owner" not in identity:
            self.body.write_json(MIND_ID, {**identity, "owner": owner}, DESIGNER)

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
            require(body.get("version") == int(version), 409, "STALE_VERSION")
        return version, self.kernel.rules.load(version, DESK)[1]

    def _index(self, call):
        for reason in call["trigger"]["reasons"]:
            if reason.get("kind") != "desk_turn":
                continue
            project, request = reason["project"], reason["request"]
            if update := call.get("continuity"):
                if update.get("forget"):
                    self.decisions.pop(project, None)
                elif "decision" in update:
                    self.decisions[project] = dict(update["decision"], session=update["session"])
                if "quietUntil" in update:
                    self.body.chat_pauses[project] = update["quietUntil"]
            self.receipts[project, request] = (reason["digest"], call["call_id"], int(call["rules_version"]))
            trace = wire.trace(call["ts"], request, manifest(call))
            self.recent[project] = [trace, *self.recent.get(project, [])[:7]]
            if "relationshipRevision" not in call["trigger"]:
                self.public[project] = [trace, *self.public.get(project, [])[:7]]
                self.history[project, reason.get("sessionId", "")] = call["call_id"]

    def state(self, project, *, public=False, request=None):
        version, params = self._channels(request)
        traces = (self.public if public else self.recent).get(project, [])
        result = wire.state(self.mind_id, project, self.kernel.model.name, version, params["channels"], self._desk_state(), traces)
        if not public:
            result["relationship"] = relationship.state(self.body, project)
        return result

    def control(self, body):
        version, params = self._channels(body)
        action = body.get("action")
        if action == "cancel":
            scope = wire.cancel_scope(body)
            require((scope[0], scope[2]) not in self.receipts, 409, "TURN_COMMITTED")
            self.cancelled.append(scope)
            if self.kernel.active and wire.matches_turn(self.kernel.active[0], scope):
                self.kernel.preempt()
            return wire.cancel_receipt(body)
        if action == "relationship":
            project = body["projectId"]
            updated = relationship.apply(self.body, project, body)
            if self.kernel.active:
                active = self.kernel.active[0]
                obsolete = (active.get("project") == project and "relationshipRevision" in active
                            and active["relationshipRevision"] != updated["revision"])
                if obsolete or (active.get("kind") not in ("desk_turn", "inbox")
                                and relationship.quiet(self.body, active.get("project"))):
                    self.kernel.preempt()
            return
        channels, desk = params["channels"], self._desk_state()
        if action == "capture":
            channel, value = body.get("channel"), body.get("value")
            require(channel in CHANNELS and value in ("on", "off"))
            before = channels[channel]["capture"]
            if before != value:
                channels[channel]["capture"] = value
                new = self.kernel.rules.set_param("channels", channels, "user")
                change = dict(channel=channel, before=before, after=value)
                desk["undo"].append(dict(previous=version, adopted=new, **change))
                desk["log"].append(wire.capture_log(new, change, self.body.clock()))
        elif action == "undo":
            entry = desk["undo"].pop() if desk["undo"] else None
            require(isinstance(entry, dict) and channels[entry["channel"]]["capture"] == entry["after"],
                    409, "DESK_BLOCKED")
            if version == entry["adopted"]:
                self.kernel.rules.checkout(entry["previous"], "user", "desk undo")
            else:
                channels[entry["channel"]]["capture"] = entry["before"]
                self.kernel.rules.set_param("channels", channels, "user")
            wire.withdrawn(desk["log"], entry["adopted"])
        elif action in ("veto", "preempt", "dismiss"):
            if action != "dismiss":
                self.kernel.preempt()
            if action == "veto":
                triggers = self.body.read_json(TRIGGERS, DESK)
                for t in triggers:
                    if t.get("origin") == "self":
                        t["enabled"] = False
                self.kernel.set_triggers(triggers, DESK)
        elif action in ("pause", "resume"):
            desk["paused"] = action == "pause"
        elif action == "share":
            require(body.get("projectId") == "proj-default" and body.get("value") in ("on", "off"))
            desk["share"] = body["value"] == "on"
            if not desk["share"]:
                desk["signals"] = []
        elif action in ("approve", "reject"):
            raise DeskError(409, "STALE_PROPOSAL")
        else:
            raise DeskError(400, "INVALID_REQUEST")
        self.body.write_json(STATE, desk, DESK)
        if action in ("undo", "dismiss", "veto"):
            self.kernel.pain("veto" if action == "veto" else "human_friction", body.get("targetId", version), action, "human")
        self.kernel.events.append("desk_control", {k: body[k] for k in ("action", "channel", "value") if k in body}, "user")

    def signal(self, body):
        """Component readings arrive without waking the mind."""
        _, params = self._channels(body)
        if "layout_feedback" in body:
            feedback = body["layout_feedback"]
            require(feedback["action"] in ("undo", "skip", "keep") and isinstance(feedback["targetId"], str))
            signal = dict(project=body["projectId"], layout_feedback={k: feedback[k] for k in ("action", "targetId")})
            self.kernel.events.append("desk_signal", signal, "user")
            return self.kernel.on_signal(signal)
        desk = self._desk_state()
        require(desk["share"] and body["projectId"] == "proj-default"
                and params["channels"]["component"]["capture"] == "on", 409, "SHARING_DISABLED")
        readings = body.get("component")
        require(isinstance(readings, list) and all(valid_reading(item) for item in readings))
        signal = {"project": body["projectId"], "component": readings}
        delivery = self.kernel.on_signal(signal)
        self.kernel.events.append("desk_signal", signal, DESK)
        desk["signals"] = (desk["signals"] + readings)[-16:]
        self.body.write_json(STATE, desk, DESK)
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
        _, params = self._channels(body)
        project, request, session, user, revision = wire.parse_turn(body)
        private = relationship.private_input(self.body, project, revision, user) if revision else None
        enabled = [n for n in CHANNELS if params["channels"][n]["capture"] == "on"
                   and (not body.get("anchored") or n == "history")]
        observation = wire.observation(body, enabled)
        sources = observation["sources"]
        digest = sha256(canonical(observation))
        require(all(t.get("function", {}).get("name") not in (BODY, "body_read") for t in observation["surfaceTools"] or []),
                400, "RESERVED_TOOL")
        if receipt := self.receipts.get((project, request)):
            previous_digest, call_id, version = receipt
            require(previous_digest == digest and version == body["version"], 409, "REQUEST_CONFLICT")
            return self._payload(self.body.read_json(f"calls/{call_id}.json", DESK), project)
        require((project, session, request) not in self.cancelled, 409, "TURN_CANCELLED")
        if self.kernel.active:
            current = self.kernel.active[0]
            if (current.get("project"), current.get("request")) == (project, request):
                raise DeskError(409, "BUSY" if current["digest"] == digest else "REQUEST_CONFLICT")
            self.kernel.preempt()
        reason = dict(trigger="desk", kind="desk_turn", project=project, request=request, digest=digest, sessionId=session)
        dialogue = None
        if revision:
            reason["relationshipRevision"] = revision
        elif "history" in sources and (last := self.history.get((project, session))):
            path = f"desk/history/{last}.json"
            if self.body.exists(path):
                reason["previous"] = path
        if not revision:
            memory = params["channels"]["memory"]
            if (getattr(self.kernel.model, "supports_continuity", False) and isinstance(user, str)
                    and not user.startswith("【内部任务回报")
                    and "memory" in sources and memory["delivery"] != "off" and memory["budget"]):
                previous = self.decisions.get(project, {}).copy() or None
                if previous and previous.pop("session") != session:
                    previous.pop("quote", None)
                dialogue = dict(previous=previous, quietUntil=relationship.chat_quiet_until(self.body, project))
            if sources.get("component") and not self._desk_state()["paused"]:
                listener.quoted_work(self.kernel, user, sources, params["channels"], reason)
                self._channels(body)
            self.body.write_json(OBSERVATION, observation, DESK)
        try:
            call_id = self.kernel._wake([reason], private=private, dialogue=dialogue)
        finally:
            if not revision and not self.kernel.active:
                self.body.write_json(OBSERVATION, {}, DESK)
        require(call_id is not False, 499, "PREEMPTED")
        if call_id is None:
            require(self.kernel.events.read(DESK)[-1]["type"] != "fuse_tripped", 409, "BUDGET_EXHAUSTED")
            raise DeskError(502, "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        self._index(call)
        payload = self._payload(call, project, remember=True)
        if not revision and "history" in sources:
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

    def _payload(self, call, project, remember=False):
        content = self._answer(call, project, remember)
        allowed = {t["function"]["name"] for t in call["tools"] or []}
        calls = [{"id": c["id"], "name": c["name"], "status": "done", "args": c["args"]}
                 for c in call["tool_calls"] if c["name"] in allowed and c["name"] != BODY]
        state = self.state(project, public="relationshipRevision" not in call["trigger"])
        return wire.reply(state, call["model"], manifest(call), content, calls)


def make_server(kernel, port=0):
    return listen(Desk(kernel), port)
