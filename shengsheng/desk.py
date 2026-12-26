"""Freestyle desk protocol on loopback. Every turn is a metered, replayable wake."""

import json
import os
import re
import secrets
import threading
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .body import DESIGNER, canonical, sha256
from .kernel import BODY, CHANNELS, DEFAULT_ASSEMBLY, DEFAULT_PARAMS, OBSERVATION, TRIGGERS
from .pulse import ROOT, pulse_payload
from .rules import RuleError

DESK = "desk"
STATE = "desk/state.json"
MIND_ID = "meta/mind.json"
LIMIT = 1024 * 1024
TURN_FIELDS = ("format", "user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")


def valid_reading(item):
    if not isinstance(item, dict):
        return False
    if item.get("kind") == "stage":
        if set(item) != {"kind", "stageId", "revision", "at", "windowMs", "granularity", "events"}:
            return False
        events, window = item["events"], item["windowMs"]
        if not (isinstance(item["stageId"], str) and re.fullmatch(r"[\w.-]{1,96}", item["stageId"], re.ASCII)
                and all(type(item[k]) is int for k in ("revision", "at", "windowMs"))
                and item["revision"] >= 1 and item["at"] >= 0 and 1000 <= window <= 30000
                and item["granularity"] in ("coarse", "normal", "fine")
                and isinstance(events, list) and 1 <= len(events) <= 32):
            return False
        tokens = {"scene", "mood", "target", "weather"}
        numbers = {"light", "wind", "bpm", "value", "priority"}
        required = {"tMs", "scene", "type"}
        allowed = required | tokens | numbers | {"sceneMs"}
        kinds = ("hesitation", "retry_loop", "audio_skip", "creator_tune", "complete", "replay", "cue", "interact")
        for event in events:
            if not isinstance(event, dict) or not required <= event.keys() <= allowed:
                return False
            if "sceneMs" in event and not (type(event["sceneMs"]) is int and 0 <= event["sceneMs"] <= 10**9):
                return False
            if not (type(event["tMs"]) is int and 0 <= event["tMs"] <= window and event["type"] in kinds
                    and all(isinstance(event[k], str) and re.fullmatch(r"[\w.-]{1,64}", event[k], re.ASCII)
                            for k in tokens & event.keys())
                    and all(type(event[k]) in (int, float) and abs(event[k]) <= 1e9 for k in numbers & event.keys())):
                return False
        return True
    match item:
        case {"kind": "checklist", "name": "component", "type": "progress", "at": at, "sessionId": session,
              "blockId": block, "completed": completed, "total": total} if len(item) == 8:
            return (all(type(n) is int for n in (at, completed, total))
                    and all(re.fullmatch(r"[\w.-]{1,96}", key) for key in (session, block)))
        case {"softwareId": software, "revision": revision, "metrics": dict() as metrics} if len(item) == 3:
            return (re.fullmatch(r"[\w.-]{1,120}", software) and type(revision) is int
                    and metrics.keys() <= {"checked", "total", "passed", "failed", "value", "variant", "completed"}
                    and all(isinstance(v, (int, float)) and abs(v) <= 1e9 for v in metrics.values()))
    return False


class DeskError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def require(condition, status=400, code="INVALID_REQUEST"):
    if not condition:
        raise DeskError(status, code)


class Desk:
    def __init__(self, kernel):
        self.kernel, self.body, self.lock = kernel, kernel.body, kernel.lock
        kernel.paired = True
        self.receipts, self.recent = {}, {}
        for path in self.body.glob("calls/*.json"):
            self._index(self.body.read_json(path, DESK))
        old, params = kernel.rules.load(kernel.rules.head(DESK), DESK)
        if "channels" not in params:
            if old["steps"] != DEFAULT_ASSEMBLY["steps"][:-3]:
                raise ValueError("Custom assembly needs desk steps before pairing")
            kernel.rules.commit(DEFAULT_ASSEMBLY, {**DEFAULT_PARAMS, **params}, DESIGNER)
        if not self.body.exists(MIND_ID):
            self.body.write_json(MIND_ID, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

    def bind_workspace(self, owner):
        identity = self.body.read_json(MIND_ID, DESK)
        require(identity.get("owner", owner) == owner, 403, "WORKSPACE_MISMATCH")
        if "owner" not in identity:
            self.body.write_json(MIND_ID, {**identity, "owner": owner}, DESIGNER)

    def _desk_state(self):
        desk = self.body.read_json(STATE, DESK, default=dict(paused=False, share=False, undo=[], log=[], signals=[]))
        if any(isinstance(entry, str) for entry in desk["undo"]):
            self._migrate_undo(desk)
        return desk

    def _migrate_undo(self, desk):
        # A legacy undo could leave a stale adopted label after a parameter edit.
        changes = {row["version"]: row for row in desk["log"]}
        pending, last_undo = [], None
        for event in self.kernel.events.read(DESK):
            kind, data = event["type"], event["data"]
            if kind == "rule_change":
                last_undo = None
                if row := changes.get(int(data["version"])):
                    pending.append(dict(previous=data["prev"], adopted=data["version"],
                                        **{key: row[key] for key in ("channel", "before", "after")}))
            elif kind == "rule_rollback" and data["reason"] == "desk undo" and data["from"] != data["to"]:
                if not pending or pending[-1]["previous"] != data["to"]:
                    return
                last_undo = pending.pop()
        saved = desk["undo"]
        # An interrupted undo can leave the checked-out version ahead of desk state.
        if (last_undo and len(saved) == len(pending) + 1
                and saved[-1] == last_undo["previous"] == self.kernel.rules.head(DESK)):
            saved = saved[:-1]
        expected = [change["previous"] if isinstance(entry, str) else change for entry, change in zip(saved, pending)]
        if len(saved) != len(pending) or saved != expected:
            return
        active = {int(change["adopted"]) for change in pending}
        for version, row in changes.items():
            row["status"] = "已采用" if version in active else "已撤销"
        desk["undo"] = pending
        self.body.write_json(STATE, desk, DESK)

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
            self.receipts[project, request] = (reason["digest"], call["call_id"], int(call["rules_version"]))
            trace = {"at": int(call["ts"] * 1000), "phase": "回合", "requestId": request,
                     "actions": [f"调用 {call['call_id']} 可重放"], "manifest": manifest(call)}
            self.recent[project] = [trace, *self.recent.get(project, [])[:7]]

    def state(self, project):
        version, params = self._channels()
        desk = self._desk_state()
        share = desk["share"] and project == "proj-default"
        return dict(mindId=self.mind_id, projectId=project, model=self.kernel.model.name,
                    version=int(version), rules=params["channels"], pending=None, paused=desk["paused"],
                    canUndo=bool(desk["undo"]) and isinstance(desk["undo"][-1], dict),
                    log=desk["log"][-20:][::-1], traces=self.recent.get(project, []),
                    share=share, sharedIds=[], lastShared=desk["signals"][-4:] if share else [])

    def control(self, body):
        version, params = self._channels(body)
        action, desk = body.get("action"), self._desk_state()
        channels = params["channels"]
        if action == "capture":
            channel, value = body.get("channel"), body.get("value")
            require(channel in CHANNELS and value in ("on", "off"))
            before = channels[channel]["capture"]
            if before != value:
                channels[channel]["capture"] = value
                new = self.kernel.rules.set_param("channels", channels, "user")
                change = dict(channel=channel, before=before, after=value)
                desk["undo"].append(dict(previous=version, adopted=new, **change))
                desk["log"].append(dict(at=int(self.body.clock() * 1000), version=int(new), status="已采用",
                                        field="capture", risk="用户操作", cost=0, evidence="来源",
                                        reason="用户在上下文面板中切换", **change))
        elif action == "undo":
            entry = desk["undo"].pop() if desk["undo"] else None
            require(isinstance(entry, dict) and channels[entry["channel"]]["capture"] == entry["after"],
                    409, "DESK_BLOCKED")
            if version == entry["adopted"]:
                self.kernel.rules.checkout(entry["previous"], "user", "desk undo")
            else:
                channels[entry["channel"]]["capture"] = entry["before"]
                self.kernel.rules.set_param("channels", channels, "user")
            for change in reversed(desk["log"]):
                if change["version"] == int(entry["adopted"]):
                    change["status"] = "已撤销"
                    break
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
            self.kernel.pain("human_friction", feedback["targetId"], "layout_feedback:" + feedback["action"], "human")
            return self.kernel.on_signal({"layout_feedback": feedback})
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

    def turn(self, body):
        """One user turn = one wake. Returns the done payload."""
        with self.lock:
            return self._turn(body)

    def _turn(self, body):
        _, params = self._channels(body)
        project, request = body["projectId"], body.get("requestId")
        user, submitted = body.get("user"), body.get("sources")
        require(user and request and isinstance(request, str) and isinstance(submitted, dict))
        require(isinstance(user, str) or isinstance(user, list) and all(
            isinstance(part, dict) and part.get("type") in ("text", "image_url") for part in user))
        sources = {}
        for name in CHANNELS:
            values = submitted.get(name, [])
            require(isinstance(values, list))
            if params["channels"][name]["capture"] == "on" and (not body.get("anchored") or name == "history"):
                sources[name] = values
        observation = {k: body.get(k) for k in TURN_FIELDS} | dict(project=project, sources=sources)
        if "workspace" not in sources:
            observation.update(desk=[], free=False)
        digest = sha256(canonical(observation))
        require(all(t.get("function", {}).get("name") not in (BODY, "body_read") for t in observation["surfaceTools"] or []),
                400, "RESERVED_TOOL")
        if receipt := self.receipts.get((project, request)):
            previous_digest, call_id, version = receipt
            require(previous_digest == digest and version == body["version"], 409, "REQUEST_CONFLICT")
            return self._payload(self.body.read_json(f"calls/{call_id}.json", DESK), project)
        if self.kernel.active:
            current = self.kernel.active[0]
            if (current.get("project"), current.get("request")) == (project, request):
                raise DeskError(409, "BUSY" if current["digest"] == digest else "REQUEST_CONFLICT")
            self.kernel.preempt()
        reason = dict(trigger="desk", kind="desk_turn", project=project, request=request, digest=digest)
        if "history" in sources and self.recent.get(project):
            path = f"desk/history/{self.recent[project][0]['manifest']['callId']}.json"
            if self.body.exists(path):
                reason["previous"] = path
        self.body.write_json(OBSERVATION, observation, DESK)
        try:
            call_id = self.kernel._wake([reason])
        finally:
            if not self.kernel.active:
                self.body.write_json(OBSERVATION, {}, DESK)
        require(call_id is not False, 499, "PREEMPTED")
        if call_id is None:
            require(self.kernel.events.read(DESK)[-1]["type"] != "fuse_tripped", 409, "BUDGET_EXHAUSTED")
            raise DeskError(502, "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        self._index(call)
        payload = self._payload(call, project)
        if "history" in sources:
            self.body.write_json(f"desk/history/{call_id}.json", dict(project=project, user=user, output=payload["content"]), DESK)
        return payload

    def _payload(self, call, project):
        allowed = {t["function"]["name"] for t in call["tools"] or []}
        calls = [{"id": c["id"], "name": c["name"], "status": "done", "args": c["args"]}
                 for c in call["tool_calls"] if c["name"] in allowed and c["name"] != BODY]
        return dict(ok=True, mode="becoming", model=call["model"], manifest=manifest(call), state=self.state(project),
                    content=self.body.blob_get(call["response"], DESK).decode(),
                    toolCalls=[c for c in calls if c["name"] != "pangye_move_desk"],
                    deskActions=[c for c in calls if c["name"] == "pangye_move_desk"])


def manifest(call):
    """What Freestyle's context panel shows for a turn, derived from the replayable call record."""
    rows = next((s["audit"] for s in call["segments"] if "audit" in s), [])
    rows = [{**row, "evidence": f"{call['call_id']}:{row['channel']}"} for row in rows]
    history = next((r["delivered"] for r in rows if r["channel"] == "history"), 0)
    return dict(version=int(call["rules_version"]), callId=call["call_id"], contextHash=call["context_hash"],
                script_sha256=call.get("script_sha256"), optionalChars=sum(r["chars"] for r in rows),
                historyMessages=history, rows=rows, shared=[])


def make_server(kernel, port=0):
    desk, token = Desk(kernel), secrets.token_hex(32)
    stopped = threading.Event()
    connections = set()

    class DeskServer(ThreadingHTTPServer):
        request_queue_size = 32

        def verify_request(self, request, client_address):
            # The accept loop is the sole producer. Workers only discard sockets.
            if len(connections) >= 16:
                return False
            connections.add(request)
            return True

        def close_request(self, request):
            connections.discard(request)
            super().close_request(request)

        def server_close(self):
            if hasattr(self, "desk"):
                stopped.set()
                with desk.lock:
                    kernel.preempt()
            super().server_close()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, fmt, *args):
            pass

        def reply(self, status, payload, stream=False):
            if stream:
                events = (dict(type="content_delta", delta=payload["content"]), dict(type="done", payload=payload))
                data = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events)
            else:
                data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8" if stream else "application/json")
            self.send_header("Content-Length", str(len(data)))
            if stream:
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            try:
                auth = self.headers.get("Authorization", "").encode()
                require(secrets.compare_digest(auth, f"Bearer {token}".encode()), 403, "UNAUTHORIZED")
                require(self.path == "/environment/desk", 404, "NOT_FOUND")
                length = int(self.headers.get("Content-Length") or 0)
                require(0 < length <= LIMIT)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                op, project, owner = (body[key] for key in ("op", "projectId", "owner"))
                require(op in ("state", "turn", "control", "signal", "pulse") and isinstance(owner, str) and owner)
                require(project != "all" and re.fullmatch(r"[\w.-]{1,120}", project))
                with desk.lock:
                    desk.bind_workspace(owner)
                    if op in ("control", "signal"):
                        getattr(desk, op)(body)
                    payload = desk._turn(body) if op == "turn" else desk.state(project) if op != "pulse" else None
                self.reply(200, pulse_payload(ROOT) if op == "pulse" else payload, stream=op == "turn")
            except DeskError as exc:
                self.reply(exc.status, {"error": exc.code})
            except (RuleError, ValueError, KeyError, TypeError):
                self.reply(400, {"error": "INVALID_REQUEST"})

    server = DeskServer(("127.0.0.1", port), Handler)
    server.desk, server.token, server.stopped = desk, token, stopped

    def schedule():
        while not stopped.wait(1):
            with desk.lock:
                if not stopped.is_set() and not kernel.active and not desk._desk_state()["paused"]:
                    kernel._tick()

    threading.Thread(target=schedule, daemon=True).start()
    return server


def write_link(path, port, token):
    """Freestyle only accepts a 0600 regular file owned by the same user."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "capabilities": ["desk"], "token": token}))
    os.replace(tmp.name, path)
