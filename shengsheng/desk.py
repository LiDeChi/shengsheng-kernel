"""The mind's side of Freestyle's paired-desk protocol (POST /environment/desk on loopback).

Freestyle owns observations and the surface; the kernel owns rules, ledger and history.
Every turn is an ordinary wake, so it is metered and replayable like any other.
"""

import hmac
import json
import os
import secrets
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .body import DESIGNER
from .kernel import CHANNELS, KERNEL, OBSERVATION
from .rules import RuleError

DESK = "desk"
STATE = "desk/state.json"
MIND_ID = "meta/mind.json"
LIMIT = 1024 * 1024
TURN_FIELDS = ("user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")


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
        if not self.body.exists(MIND_ID):
            self.body.write_json(MIND_ID, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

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
            "lastShared": desk["signals"][-4:] if desk["share"] else [],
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
            if desk["log"]:
                desk["log"][-1]["status"] = "已撤销"
        elif action in ("pause", "resume"):
            desk["paused"] = action == "pause"
        elif action == "share":
            if body.get("projectId") != "proj-default" or body.get("value") not in ("on", "off"):
                raise DeskError(400, "INVALID_REQUEST")
            desk["share"] = body["value"] == "on"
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
        if not desk["share"]:
            raise DeskError(409, "SHARING_DISABLED")
        readings = body.get("component")
        if not isinstance(readings, list):
            raise DeskError(400, "INVALID_REQUEST")
        self.kernel.events.append("desk_signal", {"project": body["projectId"], "component": readings}, DESK)
        desk["signals"] = (desk["signals"] + readings)[-16:]
        self.body.write_json(STATE, desk, DESK)

    def turn(self, body):
        """One user turn = one wake. Returns the done payload."""
        self._check(body)
        if not isinstance(body.get("user"), str) or not isinstance(body.get("sources"), dict):
            raise DeskError(400, "INVALID_REQUEST")
        project, request = body["projectId"], str(body.get("requestId"))
        self.body.write_json(OBSERVATION, {"project": project, **{k: body.get(k) for k in TURN_FIELDS}}, DESK)
        event = self.kernel.events.append(
            "user_message", {"address": f"file:{OBSERVATION}", "text": body["user"], "project": project}, DESK)
        call_id = self.kernel.wake([{"trigger": "desk", "kind": "desk_turn", "project": project,
                                     "request": request, "event": event["seq"]}])
        # The observation belongs to this turn only; later wakes must not see it as current.
        self.body.write_json(OBSERVATION, {}, DESK)
        if call_id is None:
            last = self.kernel.events.read(DESK)[-1]["type"]
            raise DeskError(409 if last == "fuse_tripped" else 502,
                            "BUDGET_EXHAUSTED" if last == "fuse_tripped" else "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        allowed = {t["function"]["name"] for t in body.get("surfaceTools") or []}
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
            except RuleError:
                self._json(400, {"error": "INVALID_REQUEST"})
            finally:
                desk.lock.release()

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.desk, server.token = desk, token
    return server


def write_link(path, port, token):
    """Freestyle only accepts a 0600 regular file owned by the same user."""
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps({"port": port, "environment": "freestyle", "token": token}).encode())
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
