"""The mind's side of Freestyle's paired-desk protocol (POST /environment/desk on loopback).

Freestyle owns observations and the surface; the kernel owns rules, ledger and history.
Every turn is an ordinary wake, so it is metered and replayable like any other.
"""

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
from .kernel import CHANNELS, DEFAULT_ASSEMBLY, DEFAULT_PARAMS, OBSERVATION
from .rules import RuleError

DESK = "desk"
STATE = "desk/state.json"
MIND_ID = "meta/mind.json"
LIMIT = 1024 * 1024
TURN_FIELDS = ("format", "user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")


def valid_reading(item):
    if not isinstance(item, dict):
        return False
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
        self.lock = threading.Lock()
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
        return self.body.read_json(STATE, DESK, default={"paused": False, "share": False, "undo": [], "log": [], "signals": []})

    def _channels(self):
        version = self.kernel.rules.head(DESK)
        _, params = self.kernel.rules.load(version, DESK)
        return version, params

    def _traces(self, project):
        traces = []
        for rel in reversed(self.body.glob("calls/*.json")):
            call = self.body.read_json(rel, DESK)
            reason = next((r for r in call["trigger"]["reasons"] if r.get("kind") == "desk_turn"), None)
            if not reason or reason["project"] != project:
                continue
            traces.append({"at": int(call["ts"] * 1000), "phase": "回合", "requestId": reason["request"],
                           "actions": [f"调用 {call['call_id']} 可重放"], "manifest": manifest(call)})
            if len(traces) == 8:
                break
        return traces

    def state(self, project):
        version, params = self._channels()
        desk = self._desk_state()
        return {
            "mindId": self.mind_id,
            "projectId": project,
            "model": self.kernel.model.name,
            "version": int(version),
            "rules": {name: params["channels"][name] for name in CHANNELS},
            "pending": None,
            "paused": desk["paused"],
            "canUndo": bool(desk["undo"]),
            "log": desk["log"][-20:][::-1],
            "share": desk["share"] and project == "proj-default",
            "traces": self._traces(project),
            "sharedIds": [],
            "lastShared": desk["signals"][-4:] if desk["share"] and project == "proj-default" else [],
        }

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
                desk["undo"].append(version)
                desk["log"].append({"at": int(self.body.clock() * 1000), "version": int(new), "status": "已采用",
                                    "channel": channel, "field": "capture", "before": before, "after": value,
                                    "risk": "用户操作", "cost": 0, "evidence": "来源", "reason": "用户在上下文面板中切换"})
        elif action == "undo":
            if not desk["undo"]:
                raise DeskError(409, "DESK_BLOCKED")
            self.kernel.rules.checkout(desk["undo"].pop(), "user", "desk undo")
            for change in reversed(desk["log"]):
                if change["version"] == int(version):
                    change["status"] = "已撤销"
                    break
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
        self.kernel.events.append("desk_control", {k: body[k] for k in ("action", "channel", "value") if k in body}, "user")

    def signal(self, body):
        """Component readings arrive without waking the mind."""
        self._check(body)
        desk = self._desk_state()
        if (not desk["share"] or body["projectId"] != "proj-default"
                or self._channels()[1]["channels"]["component"]["capture"] != "on"):
            raise DeskError(409, "SHARING_DISABLED")
        readings = body.get("component")
        if not isinstance(readings, list) or not all(valid_reading(item) for item in readings):
            raise DeskError(400, "INVALID_REQUEST")
        self.kernel.events.append("desk_signal", {"project": body["projectId"], "component": readings}, DESK)
        desk["signals"] = (desk["signals"] + readings)[-16:]
        self.body.write_json(STATE, desk, DESK)

    def turn(self, body):
        """One user turn = one wake. Returns the done payload."""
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
        for rel in reversed(self.body.glob("calls/*.json")):
            previous = self.body.read_json(rel, DESK)
            for reason in previous["trigger"]["reasons"]:
                if reason.get("project") == project and reason.get("request") == request:
                    if reason.get("digest") != digest or int(previous["rules_version"]) != body["version"]:
                        raise DeskError(409, "REQUEST_CONFLICT")
                    return self._payload(previous, project)
        self.body.write_json(OBSERVATION, observation, DESK)
        try:
            call_id = self.kernel.wake([{"trigger": "desk", "kind": "desk_turn", "project": project,
                                         "request": request, "digest": digest}])
        finally:
            self.body.write_json(OBSERVATION, {}, DESK)
        if call_id is None:
            last = self.kernel.events.read(DESK)[-1]["type"]
            raise DeskError(409 if last == "fuse_tripped" else 502,
                            "BUDGET_EXHAUSTED" if last == "fuse_tripped" else "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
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
        "optionalChars": sum(r["chars"] for r in rows),
        "historyMessages": history["delivered"] if history else 0,
        "rows": rows,
        "shared": [],
    }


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
                if not isinstance(project, str) or op not in ("state", "turn", "control", "signal"):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._json(400, {"error": "INVALID_REQUEST"})
            # One mind, one body: a turn in flight makes everything else wait briefly, then report BUSY.
            if not desk.lock.acquire(timeout=0 if op == "turn" else 5):
                return self._json(409, {"error": "BUSY"})
            try:
                owner = body.get("owner")
                if not isinstance(owner, str) or not owner:
                    raise DeskError(400, "INVALID_REQUEST")
                if not re.fullmatch(r"[\w.-]{1,120}", project) or project == "all":
                    raise DeskError(400, "INVALID_REQUEST")
                desk.bind_workspace(owner)
                if op == "turn":
                    payload = desk.turn(body)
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
                if op == "control":
                    desk.control(body)
                elif op == "signal":
                    desk.signal(body)
                self._json(200, desk.state(project))
            except DeskError as exc:
                self._json(exc.status, {"error": exc.code})
            except (RuleError, ValueError, KeyError, TypeError):
                self._json(400, {"error": "INVALID_REQUEST"})
            finally:
                desk.lock.release()

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.desk, server.token = desk, token
    return server


def write_link(path, port, token):
    """Freestyle only accepts a 0600 regular file owned by the same user."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "token": token}))
    os.replace(tmp.name, path)
