"""Freestyle desk protocol on loopback. Every turn is a metered, replayable wake."""

import hmac
import json
import os
import re
import secrets
import threading
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .body import DESIGNER, canonical, sha256
from .kernel import CHANNELS, DEFAULT_ASSEMBLY, DEFAULT_PARAMS, OBSERVATION, TRIGGERS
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
    if item.get("kind") == "checklist":
        return (set(item) == {"kind", "name", "type", "at", "sessionId", "blockId", "completed", "total"}
                and item["name"] == "component" and item["type"] == "progress"
                and all(type(item[key]) is int for key in ("at", "completed", "total"))
                and all(re.fullmatch(r"[\w.-]{1,96}", item[key]) for key in ("sessionId", "blockId")))
    metrics = item.get("metrics")
    return (set(item) == {"softwareId", "revision", "metrics"}
            and re.fullmatch(r"[\w.-]{1,120}", item["softwareId"]) and type(item["revision"]) is int
            and isinstance(metrics, dict)
            and metrics.keys() <= {"checked", "total", "passed", "failed", "value", "variant", "completed"}
            and all(isinstance(value, (int, float)) and abs(value) <= 1e9 for value in metrics.values()))


class DeskError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


class Desk:
    def __init__(self, kernel):
        self.kernel = kernel
        self.body = kernel.body
        self.lock = kernel.lock
        kernel.paired = True
        self.receipts = {}
        self.recent = {}
        for path in self.body.glob("calls/*.json"):
            self._index(self.body.read_json(path, DESK))
        version, params = self._channels()
        if "channels" not in params:
            old, _ = kernel.rules.load(version, DESK)
            if old["steps"] != DEFAULT_ASSEMBLY["steps"][:-3]:
                raise ValueError("Custom assembly needs desk steps before pairing")
            kernel.rules.commit(DEFAULT_ASSEMBLY, {**DEFAULT_PARAMS, **params}, DESIGNER)
        if not self.body.exists(MIND_ID):
            self.body.write_json(MIND_ID, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

    def bind_workspace(self, owner):
        identity = self.body.read_json(MIND_ID, DESK)
        if "owner" not in identity:
            self.body.write_json(MIND_ID, {**identity, "owner": owner}, DESIGNER)
        elif identity["owner"] != owner:
            raise DeskError(403, "WORKSPACE_MISMATCH")

    def _desk_state(self):
        desk = self.body.read_json(STATE, DESK, default={"paused": False, "share": False, "undo": [], "log": [], "signals": []})
        if any(isinstance(entry, str) for entry in desk["undo"]):
            self._migrate_undo(desk)
        return desk

    def _migrate_undo(self, desk):
        # A legacy undo could leave a stale adopted label after a parameter edit.
        changes = {row["version"]: row for row in desk["log"]}
        pending = []
        last_undo = None
        for event in self.kernel.events.read(DESK):
            data = event["data"]
            if event["type"] == "rule_change":
                last_undo = None
                row = changes.get(int(data["version"]))
                if row:
                    pending.append({"previous": data["prev"], "adopted": data["version"],
                                    "channel": row["channel"], "before": row["before"], "after": row["after"]})
            # Legacy undo always checked out the saved version before writing
            # desk state. The subsequent desk_control event may be missing.
            elif event["type"] == "rule_rollback" and data["reason"] == "desk undo":
                if data["from"] == data["to"]:
                    continue
                if not pending or pending[-1]["previous"] != data["to"]:
                    return
                last_undo = pending.pop()
        saved_stack = desk["undo"]
        # Checkout may have committed just before the legacy state write was interrupted.
        if (last_undo and len(saved_stack) == len(pending) + 1
                and saved_stack[-1] == last_undo["previous"] == self.kernel.rules.head(DESK)):
            saved_stack = saved_stack[:-1]
        if len(pending) != len(saved_stack):
            return
        for saved, change in zip(saved_stack, pending):
            expected = change["previous"] if isinstance(saved, str) else change
            if saved != expected:
                return
        active = {int(change["adopted"]) for change in pending}
        for version, row in changes.items():
            row["status"] = "已采用" if version in active else "已撤销"
        desk["undo"] = pending
        self.body.write_json(STATE, desk, DESK)

    def _channels(self):
        version = self.kernel.rules.head(DESK)
        _, params = self.kernel.rules.load(version, DESK)
        return version, params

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

    def _check(self, body):
        if body.get("mindId") != self.mind_id:
            raise DeskError(409, "STALE_MIND")
        if body.get("version") != int(self.kernel.rules.head(DESK)):
            raise DeskError(409, "STALE_VERSION")

    def control(self, body):
        self._check(body)
        action, desk = body.get("action"), self._desk_state()
        version, params = self._channels()
        if action == "capture":
            channel, value = body.get("channel"), body.get("value")
            if channel not in CHANNELS or value not in ("on", "off"):
                raise DeskError(400, "INVALID_REQUEST")
            before = params["channels"][channel]["capture"]
            if before != value:
                channels = {**params["channels"], channel: {**params["channels"][channel], "capture": value}}
                new = self.kernel.rules.set_param("channels", channels, "user")
                desk["undo"].append({"previous": version, "adopted": new, "channel": channel, "before": before, "after": value})
                desk["log"].append({"at": int(self.body.clock() * 1000), "version": int(new), "status": "已采用",
                                    "channel": channel, "field": "capture", "before": before, "after": value,
                                    "risk": "用户操作", "cost": 0, "evidence": "来源", "reason": "用户在上下文面板中切换"})
        elif action == "undo":
            if not desk["undo"]:
                raise DeskError(409, "DESK_BLOCKED")
            entry = desk["undo"].pop()
            if not isinstance(entry, dict):
                raise DeskError(409, "DESK_BLOCKED")
            channel = entry["channel"]
            rule = params["channels"][channel]
            if rule["capture"] != entry["after"]:
                raise DeskError(409, "DESK_BLOCKED")
            if version == entry["adopted"]:
                self.kernel.rules.checkout(entry["previous"], "user", "desk undo")
            else:
                params["channels"][channel]["capture"] = entry["before"]
                self.kernel.rules.set_param("channels", params["channels"], "user")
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
            if body.get("projectId") != "proj-default" or body.get("value") not in ("on", "off"):
                raise DeskError(400, "INVALID_REQUEST")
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
        self._check(body)
        if "layout_feedback" in body:
            feedback = body["layout_feedback"]
            if feedback["action"] not in ("undo", "skip", "keep") or not isinstance(feedback["targetId"], str):
                raise DeskError(400, "INVALID_REQUEST")
            self.kernel.pain("human_friction", feedback["targetId"], "layout_feedback:" + feedback["action"], "human")
            return self.kernel.on_signal({"layout_feedback": feedback})
        desk = self._desk_state()
        if (not desk["share"] or body["projectId"] != "proj-default"
                or self._channels()[1]["channels"]["component"]["capture"] != "on"):
            raise DeskError(409, "SHARING_DISABLED")
        readings = body.get("component")
        if not isinstance(readings, list) or not all(valid_reading(item) for item in readings):
            raise DeskError(400, "INVALID_REQUEST")
        signal = {"project": body["projectId"], "component": readings}
        self.kernel.on_signal(signal)
        self.kernel.events.append("desk_signal", signal, DESK)
        desk["signals"] = (desk["signals"] + readings)[-16:]
        self.body.write_json(STATE, desk, DESK)

    def turn(self, body):
        """One user turn = one wake. Returns the done payload."""
        with self.lock:
            return self._turn(body)

    def _turn(self, body):
        self._check(body)
        user = body.get("user")
        if isinstance(user, list):
            for part in user:
                if not isinstance(part, dict) or part.get("type") not in ("text", "image_url"):
                    raise DeskError(400, "INVALID_REQUEST")
        if not user or not isinstance(user, (str, list)) or not isinstance(body.get("sources"), dict):
            raise DeskError(400, "INVALID_REQUEST")
        project, request = body["projectId"], body.get("requestId")
        if not isinstance(request, str) or not request:
            raise DeskError(400, "INVALID_REQUEST")
        rules = self._channels()[1]["channels"]
        sources = {}
        for name in CHANNELS:
            values = body["sources"].get(name, [])
            if not isinstance(values, list):
                raise DeskError(400, "INVALID_REQUEST")
            if rules[name]["capture"] == "on" and (not body.get("anchored") or name == "history"):
                sources[name] = values
        observation = {k: body.get(k) for k in TURN_FIELDS}
        observation.update(project=project, sources=sources)
        if "workspace" not in sources:
            observation.update(desk=[], free=False)
        digest = sha256(canonical(observation))
        receipt = self.receipts.get((project, request))
        if receipt:
            previous_digest, call_id, version = receipt
            if previous_digest != digest or version != body["version"]:
                raise DeskError(409, "REQUEST_CONFLICT")
            return self._payload(self.body.read_json(f"calls/{call_id}.json", DESK), project)
        if self.kernel.active:
            current = self.kernel.active[0]
            if (current.get("project"), current.get("request")) == (project, request):
                raise DeskError(409, "BUSY" if current["digest"] == digest else "REQUEST_CONFLICT")
            self.kernel.preempt()
        if self.kernel.evolve and observation["surfaceTools"]:
            def compact(schema):
                if isinstance(schema.get("description"), str):
                    del schema["description"]
                return schema
            observation["surfaceTools"] = json.loads(canonical(observation["surfaceTools"]), object_hook=compact)
        self.body.write_json(OBSERVATION, observation, DESK)
        try:
            call_id = self.kernel._wake([{"trigger": "desk", "kind": "desk_turn", "project": project,
                                         "request": request, "digest": digest}])
        finally:
            if not self.kernel.active:
                self.body.write_json(OBSERVATION, {}, DESK)
        if call_id is False:
            raise DeskError(499, "PREEMPTED")
        if call_id is None:
            last = self.kernel.events.read(DESK)[-1]["type"]
            raise DeskError(409 if last == "fuse_tripped" else 502,
                            "BUDGET_EXHAUSTED" if last == "fuse_tripped" else "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        self._index(call)
        return self._payload(call, project)

    def _payload(self, call, project):
        allowed = {t["function"]["name"] for t in call["tools"] or []}
        calls = [{"id": c["id"], "name": c["name"], "status": "done", "args": c["args"]}
                 for c in call["tool_calls"] if c["name"] in allowed]
        return {
            "ok": True,
            "mode": "becoming",
            "model": call["model"],
            "content": self.body.blob_get(call["response"], DESK).decode(),
            "toolCalls": [c for c in calls if c["name"] != "pangye_move_desk"],
            "deskActions": [c for c in calls if c["name"] == "pangye_move_desk"],
            "manifest": manifest(call),
            "state": self.state(project),
        }


def manifest(call):
    """What Freestyle's context panel shows for a turn, derived from the replayable call record."""
    rows = next((s["audit"] for s in call["segments"] if "audit" in s), [])
    rows = [{**row, "evidence": f"{call['call_id']}:{row['channel']}"} for row in rows]
    history = next((r for r in rows if r["channel"] == "history"), None)
    return {
        "version": int(call["rules_version"]),
        "callId": call["call_id"],
        "contextHash": call["context_hash"],
        "script_sha256": call.get("script_sha256"),
        "optionalChars": sum(r["chars"] for r in rows),
        "historyMessages": history["delivered"] if history else 0,
        "rows": rows,
        "shared": [],
    }


class DeskServer(ThreadingHTTPServer):
    request_queue_size = 32

    def server_close(self):
        if hasattr(self, "desk"):
            self.stopped.set()
            with self.desk.lock:
                self.desk.kernel.preempt()
        super().server_close()

    def __init__(self, *args):
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(10)
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(kernel, port=0):
    desk = Desk(kernel)
    token = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, status, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
                return self._json(403, {"error": "UNAUTHORIZED"})
            if self.path != "/environment/desk":
                return self._json(404, {"error": "NOT_FOUND"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= LIMIT:
                    raise ValueError
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                op, project = body["op"], body["projectId"]
                if not isinstance(project, str) or op not in ("state", "turn", "control", "signal", "pulse"):
                    raise ValueError
                owner = body.get("owner")
                if not isinstance(owner, str) or not owner or not re.fullmatch(r"[\w.-]{1,120}", project) or project == "all":
                    raise DeskError(400, "INVALID_REQUEST")
                with desk.lock:
                    desk.bind_workspace(owner)
                    if op == "turn":
                        payload = desk._turn(body)
                    elif op != "pulse":
                        if op != "state":
                            getattr(desk, op)(body)
                        payload = desk.state(project)
                if op == "turn":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    for event in ({"type": "content_delta", "delta": payload["content"]}, {"type": "done", "payload": payload}):
                        self.wfile.write(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
                        self.wfile.flush()
                    return
                self._json(200, pulse_payload(ROOT) if op == "pulse" else payload)
            except DeskError as exc:
                self._json(exc.status, {"error": exc.code})
            except (RuleError, ValueError, KeyError, TypeError):
                self._json(400, {"error": "INVALID_REQUEST"})

    server = DeskServer(("127.0.0.1", port), Handler)
    server.desk, server.token = desk, token
    server.stopped = threading.Event()

    def schedule():
        while not server.stopped.wait(1):
            with desk.lock:
                if not server.stopped.is_set() and not kernel.active and not desk._desk_state()["paused"]:
                    kernel._tick()

    threading.Thread(target=schedule, daemon=True).start()
    return server


def write_link(path, port, token):
    """Freestyle only accepts a 0600 regular file owned by the same user."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "capabilities": ["desk"], "token": token}))
    os.replace(tmp.name, path)
