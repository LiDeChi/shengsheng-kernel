"""Authenticated loopback Desk. Foreground turns have independent model flights."""

import json, os, re, secrets, tempfile, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .process import Tools, dereference
from .body import DESIGNER, BodyError, canonical, sha256
from .kernel import PRIVATE, SIGNAL, OUTBOX, CHANNELS, OBSERVATION, TRIGGERS, LISTENER, DEFAULTS
from .pulse import ROOT, pulse_payload
from .rules import schema

DESK, STATE, MIND_ID, LIMIT = "desk", "desk/state.json", "meta/mind.json", 1024 * 1024
TURN_FIELDS = ("format", "user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")


READING, STAGE = schema("reading"), schema("stage")
PROVENANCE = ("type", "appearance", "spec_path", "source_work", "history_pointer")


def valid_reading(item): return READING.is_valid(item) and all(e["tMs"] <= item["windowMs"] for e in item.get("events", []))


class DeskError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def require(condition, status=400, code="INVALID_REQUEST"):
    if not condition: raise DeskError(status, code)


class Desk:
    def __init__(self, kernel):
        self.kernel, self.body, self.lock, kernel.paired = kernel, kernel.body, kernel.lock, self
        kernel._commit()
        self.receipts, self.recent, self.cursor, self.stages = {}, {}, {}, {}
        self.pending, self.ready = set(), threading.Condition(self.lock)
        for path in self.body.glob("calls/*.json"): self._index(self.body.read_json(path, DESK))
        if "channels" not in self._channels()[1]: raise ValueError("Desk requires channel rules")
        if not self.body.exists(MIND_ID): self.body.write_json(MIND_ID, dict(mind_id=str(uuid.uuid4())), DESIGNER)
        self.mind_id = self.body.read_json(MIND_ID, DESK)["mind_id"]

    def bind_workspace(self, owner):
        identity = self.body.read_json(MIND_ID, DESK)
        require(identity.get("owner", owner) == owner, 403, "WORKSPACE_MISMATCH")
        if "owner" not in identity: self.body.write_json(MIND_ID, {**identity, "owner": owner}, DESIGNER)

    def _desk_state(self): return self.body.read_json(STATE, DESK, dict(paused=False, share=False, undo=[], log=[], signals=[]))

    def _channels(self, body=None):
        self.stages = {k:v for k,v in self.stages.items() if 0 <= self.body.clock() - v[0] < 120}
        version = self.kernel.rules.head(DESK)
        if body is not None:
            require(body.get("mindId") == self.mind_id, 409, "STALE_MIND")
            require(body.get("version") == int(version), 409, "STALE_VERSION")
        return version, self.kernel.rules.load(version, DESK)[1]

    def _index(self, call):
        for reason in call["trigger"]["reasons"]:
            if reason.get("kind") != "desk_turn": continue
            project, request = reason["project"], reason["request"]
            self.receipts[project, request] = (reason["digest"], call["call_id"], int(call["rules_version"]))
            trace = {"at": int(call["ts"] * 1000), "phase": "回合", "requestId": request,
                     "actions": [f"调用 {call['call_id']} 可重放"], "manifest": manifest(call)}
            self.recent[project] = [trace, *self.recent.get(project, [])[:7]]

    def favorite(self, body):
        self._channels(body)
        obj = body.get("object", {k: v for k, v in body.items() if k not in ("op","owner","mindId","version","favorite")})
        save, project = body.get("enabled", body.get("favorite", True)), body["projectId"]
        require(isinstance(obj, dict) and type(save) is bool and not ("enabled" in body and "favorite" in body))
        key, stage = obj["object_id"], obj.get("stageId", "")
        require(isinstance(key, str) and re.fullmatch(r"[\w-][\w.-]{0,95}", key))
        if "enabled" in body:
            require(re.fullmatch(r"[\w.-]{1,96}", stage) and stage not in (".","..") and project not in (".",".."))
            # Resolve references from the saved work. The untrusted snapshot cannot supply a path.
            record = self.body.read_json(f"data/stages/{project}/{stage}.json", DESK, {}).get(key, {}) if save else {}
            obj = {k:v for k,v in obj.items() if k not in PROVENANCE}
            obj["linked"] = all(isinstance(record.get(k), str) and record[k] for k in PROVENANCE) and all(
                dereference(record[k], Tools(self.kernel).read) for k in ("spec_path", "history_pointer"))
            if obj["linked"]: obj.update({k:record[k] for k in PROVENANCE})
            key = "~" + sha256(canonical([project, stage, key]))
        elif save:
            require(all(isinstance(obj.get(k), str) and obj[k] for k in PROVENANCE))
            self.body.private(obj["spec_path"])
        path = f"data/collection/{key}.json"
        require(self.body.read_json(path, DESK, {}).get("projectId", project) == project, 409, "PROJECT_CONFLICT")
        self.kernel.artifact("favorite", path, canonical(dict(obj, projectId=project)) if save else None, "user")

        self.kernel.on_signal(dict(project=project, favorite=dict(stageId=stage or key, enabled=save, path=path)))

    def jobs(self, project):
        # Read the append-only stream independently of the browser cursor. A stop,
        # unpin or newer order supersedes the whole previous production.
        latest = {(a.get("resident_id"),a.get("stageId")): item for row in self.body.read_json(OUTBOX,DESK,[])
                  if row["project"]==project for item in row["actions"] if (a:=item.get("args")) and "stageId" in a}
        return [j for j in latest.values() if j["args"].get("ticketId") and j["args"].get("phase") in ("outline","draft")]

    def seal(self, body):
        self._channels(body)
        project, ticket, phase, html = (body[k] for k in ("projectId", "ticketId", "phase", "html"))
        require(phase in ("draft","complete") and isinstance(html,str) and html.strip() and isinstance(body.get("scene",{}),dict))
        require((digest := sha256(html.encode())) == body["artifact_sha256"])
        key = sha256(canonical([project,ticket,phase,digest]))
        if any(row["callId"] == key and row["project"] == project for row in self.body.read_json(OUTBOX,DESK,[])): return
        job = next((j for j in self.jobs(project) if j["args"]["ticketId"] == ticket), None)
        require(job and job["args"]["phase"] == ("outline" if phase=="draft" else "draft"),409,"STALE_DELIVERY")
        args = dict(job["args"], phase=phase, html=html, scene=body.get("scene",{}), artifact_sha256=digest)
        require(self.kernel.publish(project,key,[dict(job,args=args,status="sealed")]),409,"STALE_DELIVERY")

    def state(self, project, cursor=None, poll=True):
        (version, params), desk = self._channels(), self._desk_state()
        share = desk["share"] and project == "proj-default"
        favorites = [obj for path in self.body.glob("data/collection/*.json")
                     if (obj := self.body.read_json(path, DESK))["projectId"] == project]
        actions = [a for a in self.body.read_json(OUTBOX, DESK, []) if a["project"] == project]
        start = self.cursor.get(project, 0) if cursor is None else cursor
        require(type(start) is int and start >= 0)
        if poll: self.cursor[project] = len(actions)
        for item in (a for row in actions[start:] for a in row["actions"] if a["name"] in ("stage_work","evolve_resident")):
            for key, values in item["args"].get("state",{}).get("objects",{}).items():
                values.update(self.body.read_json(f"data/souls/{project}/{key}.json",DESK,{}).get("state",{}))
        focus, book, brief = (self.body.read_json(p, DESK, {}) for p in ("data/habitat/focus.json", "data/habitat/residents.json", LISTENER))
        if focus.get("projectId", project) != project: focus = (self.body.read_json("wake/signal.json", DESK) or {}).get("p:"+project, {}).get("focus", {})
        status = dict(channels=params["channels"], listener=brief.get("pointers", []) if brief.get("project",project)==project else [],
                      granularity=focus.get("granularity","coarse"), granularityByStage=focus.get("granularityByStage",{}),
                      world=self.body.glob("data/world/*.md")[-8:], appearance=book.get("appearance",{}), residents=[r for r in book.get("items", []) if r.get("projectId")==project],
                      localStage=True, stageSignals=params["channels"]["component"]["capture"]=="on",
                      stage=self.stages.get(project,(None,None))[1], recentActions=[a for a in actions[-4:] if not a.get("stopped")],
                      residuals={t["id"]:t["residual"] for t in self.body.read_json(TRIGGERS, DESK)
                                                           if "residual" in t and t.get("enabled", True)})
        return dict(mindStatus=status, favorites=favorites, outbox=actions[start:], cursor=len(actions),
                    mindId=self.mind_id, projectId=project, model=self.kernel.model.name,
                    version=int(version), rules=params["channels"], pending=None, paused=desk["paused"],
                    canUndo=bool(desk["undo"]), log=desk["log"][:-21:-1], traces=self.recent.get(project, []),
                    share=share, sharedIds=[], lastShared=desk["signals"][-4:] if share else [])

    def control(self, body, actor="user"):
        version, params = self._channels(body if actor=="user" else None)
        action, project, desk, channels = body.get("action",body.get("control")), body["projectId"], self._desk_state(), params["channels"]
        if action in ("pin","unpin"):
            stage, obj = body["stageId"], body["object_id"]
            require(all(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", k) for k in (stage,obj)))
            args = dict(stageId=stage,object_id=obj,resident_id="pin-"+sha256(canonical([project,stage,obj])))
            return require(self.kernel.publish(project, uuid.uuid4().hex, [dict(name=action,args=args,status="done")]),409,"UNKNOWN_OBJECT")
        if action == "capture" or actor=="mind" and action=="budget":
            channel, value = body.get("channel"), body.get("value")
            require(channel in CHANNELS and (value in ("on","off") if action=="capture" else type(value) is int and 0<=value<=20000))
            before = channels[channel][action]
            if before != value:
                if channel == "component" and action=="capture": self.stages.clear()
                channels[channel][action] = value
                new = self.kernel.rules.set_param("channels", channels, actor)
                desk["undo"].append(version)
                desk["log"].append(dict(at=int(self.body.clock()*1000),version=int(new),status="已采用",field=action,
                    risk="用户操作" if actor=="user" else "心智",cost=0,evidence="来源",channel=channel,before=before,after=value,
                    reason=body.get("reason","用户在上下文面板中切换")))
        elif action == "undo":
            require(desk["undo"], 409, "DESK_BLOCKED")
            active = [row for row in desk["log"] if row["status"]=="已采用"][-len(desk["undo"]):]
            entry = next((r for r in reversed(active) if str(r["version"])==body.get("targetId",str(r["version"]))),None)
            require(entry and channels[entry["channel"]][entry["field"]] == entry["after"], 409, "DESK_BLOCKED")
            previous = desk["undo"].pop(active.index(entry))
            if int(version) == entry["version"] and "targetId" not in body:
                self.kernel.rules.checkout(previous["previous"] if isinstance(previous, dict) else previous, "user", "desk undo")
            else:
                channels[entry["channel"]][entry["field"]] = entry["before"]
                self.kernel.rules.set_param("channels", channels, "user")
            entry["status"] = "已撤销"
        elif action == "stop":
            if job := next((j for j in self.jobs(project) if j["args"]["ticketId"] == body["targetId"]),None):
                return self.kernel.publish(project,uuid.uuid4().hex,[dict(job,name="stop",status="done")])
            batches = self.body.read_json(OUTBOX, DESK, [])
            target = next((a for a in batches if a["project"] == body["projectId"] and a["callId"] == body["targetId"]), None)
            require(target and not any(a.get("args",{}).get("ticketId") for a in target["actions"]), 409, "STALE_DELIVERY")
            target.update(stopped=True, actions=[])
            self.body.write_json(OUTBOX, batches, DESK)
        elif action == "veto":
            require(body.get("targetId", "global") == "global")
            self.kernel.preempt()
            desk["paused"] = True
            triggers = self.body.read_json(TRIGGERS, DESK)
            self.kernel.set_triggers([dict(t, enabled=False) if t.get("origin") == "self" else t for t in triggers], DESK)
        elif action in ("pause", "resume"): desk["paused"] = action == "pause"
        elif action == "share":
            require(project == "proj-default" and body.get("value") in ("on", "off"))
            desk["share"] = body["value"] == "on"
            if not desk["share"]: desk["signals"] = []
        elif action in ("approve", "reject"): raise DeskError(409, "STALE_PROPOSAL")
        else: require(action == "dismiss")
        self.body.write_json(STATE, desk, DESK)
        if action in ("undo", "dismiss", "veto"):
            self.kernel.on_signal(dict(project=body["projectId"], layout_feedback=dict(action=action,targetId=body.get("targetId",version))))
            self.kernel.pain("veto" if action == "veto" else "human_friction", body.get("targetId", version), action, "human")
        self.kernel.events.append("desk_control", dict(action=action, **{k: body[k] for k in ("channel","value","targetId") if k in body}), actor)

    def signal(self, body):
        (_, params), project = self._channels(body), body["projectId"]
        require(sum(k in body for k in ("reading","component","stage","layout_feedback")) == 1)
        if (feedback := body.get("layout_feedback")) is not None:
            require(feedback["action"] in ("undo", "skip", "keep", "dismiss", "veto") and isinstance(feedback["targetId"], str))
            self.kernel.pain("human_friction", feedback["targetId"], "layout_feedback:" + feedback["action"], "human")
            return require(self.kernel.on_signal(dict(project=project, layout_feedback=feedback)) is not False,503,"SIGNAL_UNPROCESSED")
        require(params["channels"]["component"]["capture"] == "on", 409, "SHARING_DISABLED")
        if "reading" in body:
            require(valid_reading(r := body["reading"]) and "target_id" in r)
            return require(self.kernel.on_signal(dict(project=project,reading=r),queue=False) is not False,503,"SIGNAL_UNPROCESSED")
        if (stage := body.get("stage")) is not None:
            require(STAGE.is_valid(stage) and len({o["object_id"] for o in stage["objects"]}) == len(stage["objects"]))
            mark = dict(id=stage["id"], at=stage["at"])
            if self.stages.get(project,(None,None))[1] == mark: return
            # Only the local gate gets the window. Never queue or journal its object rows.
            require((delivery := self.kernel.on_signal(dict(project=project, stage=stage), queue=False)) is not False, 503, "STAGE_UNPROCESSED")
            if self.kernel.signal_wake: self.kernel.enqueue(dict(project=project, stage=sha256(canonical(stage))))
            if len(self.stages) >= 256: self.stages.pop(next(iter(self.stages)))
            self.stages[project] = self.body.clock(), mark
            return delivery
        require((desk := self._desk_state())["share"] and project == "proj-default", 409, "SHARING_DISABLED")
        require(isinstance(readings := body.get("component"), list) and all(map(valid_reading, readings)))
        desk["signals"] = (desk["signals"] + readings)[-16:]
        signal = dict(project=project, component=readings)
        require((delivery := self.kernel.on_signal(signal)) is not False, 503, "SIGNAL_UNPROCESSED")
        self.kernel.events.append("desk_signal", signal, DESK)
        self.body.write_json(STATE, desk, DESK)
        return delivery

    def turn(self, body):
        # The Python evaluator may address the mind directly before it delegates to a listener.
        with self.lock: return self._turn(body)

    def _turn(self, body, delta=None):
        (_, params), project, request = self._channels(body), body["projectId"], body.get("requestId")
        require(project not in ("all",".","..") and re.fullmatch(r"[\w.-]{1,120}", project))
        user, submitted = body.get("user"), body.get("sources")
        require(user and request and isinstance(request, str) and isinstance(submitted, dict))
        require(isinstance(user, str) or isinstance(user, list) and all(
            isinstance(part, dict) and part.get("type") in ("text", "image_url") for part in user))
        require(all(isinstance(submitted.get(k, []), list) for k in CHANNELS))
        require(not any(isinstance(x, dict) and x.get("kind") == "stage" and "objects" in x for x in submitted.get("component", [])))
        sources = {k: submitted.get(k, []) for k, rule in params["channels"].items()
                   if rule["capture"] == "on" and (not body.get("anchored") or k == "history")}
        observation = {k: body.get(k) for k in TURN_FIELDS} | dict(project=project, sources=sources)
        if "workspace" not in sources: observation.update(desk=[], free=False)
        digest = sha256(canonical(observation))
        reserved = PRIVATE.keys() | {SIGNAL,"pin","unpin","stop"} | {t["function"]["name"] for t in DEFAULTS["habitat"]}
        require(all(t.get("function", {}).get("name") not in reserved for t in observation["surfaceTools"] or []),400,"RESERVED_TOOL")
        key = project, request
        self.ready.wait_for(lambda: key not in self.pending)
        if receipt := self.receipts.get(key):
            previous_digest, call_id, version = receipt
            require(previous_digest == digest and version == body["version"], 409, "REQUEST_CONFLICT")
            return self._payload(self.body.read_json(f"calls/{call_id}.json", DESK), project)
        listener = bool(body.get("op") == "turn" or self.kernel.active or self.body.exists(LISTENER)
                        or self.kernel.listener_model or os.getenv("SHENGSHENG_LISTENER_MODEL"))
        event = self.kernel.events.append("user_message", dict(project=project, request=request, text=user), "user")
        reason = dict(kind="desk_turn", project=project, request=request, digest=digest, event=event["seq"])
        if "history" in sources and self.recent.get(project):
            path = f"desk/history/{self.recent[project][0]['manifest']['callId']}.json"
            if self.body.exists(path): reason["previous"] = path
        self.body.write_json(f"desk/surface/{project}.json", dict(surfaceTools=observation["surfaceTools"]), DESK)
        self.body.write_json(OBSERVATION, observation, DESK)
        self.pending.add(key)
        try: call_id = self.kernel._wake([reason], listener, delta)
        finally:
            self.body.write_json(OBSERVATION, {}, DESK)
            self.pending.remove(key)
            self.ready.notify_all()
        require(call_id is not False, 499, "PREEMPTED")
        if call_id is None:
            require(self.kernel.events.read(DESK)[-1]["type"] != "fuse_tripped", 409, "BUDGET_EXHAUSTED")
            raise DeskError(502, "DESK_MODEL_UNAVAILABLE")
        call = self.body.read_json(f"calls/{call_id}.json", DESK)
        self._index(call)
        payload = self._payload(call, project)
        if "history" in sources: self.body.write_json(f"desk/history/{call_id}.json", dict(project=project, user=user, output=payload["content"]), DESK)
        return payload

    def _payload(self, call, project):
        allowed = {t["function"]["name"] for t in call["tools"] or []}
        calls = [dict(c, status="done") for c in call["tool_calls"] if c["name"] in allowed - PRIVATE.keys() - {SIGNAL}]
        return dict(ok=True, mode="becoming", model=call["model"], manifest=manifest(call), state=self.state(project, poll=False),
                    content=self.body.blob_get(call["response"], DESK).decode(),
                    toolCalls=[c for c in calls if c["name"] != "pangye_move_desk"],
                    deskActions=[c for c in calls if c["name"] == "pangye_move_desk"])


def manifest(call):
    rows = next((s["audit"] for s in call["segments"] if "audit" in s), [])
    rows = [{**row, "evidence": f"{call['call_id']}:{row['channel']}"} for row in rows]
    history = next((r["delivered"] for r in rows if r["channel"] == "history"), 0)
    return dict(version=int(call["rules_version"]), callId=call["call_id"], contextHash=call["context_hash"],
                script_sha256=call.get("script_sha256"), optionalChars=sum(r["chars"] for r in rows),
                historyMessages=history, rows=rows, shared=[])


def make_server(kernel, port=0):
    desk, token, stopped = Desk(kernel), secrets.token_hex(32), threading.Event()

    class DeskServer(ThreadingHTTPServer):
        request_queue_size = 32

        slots = threading.BoundedSemaphore(32)

        def verify_request(self, request, client_address): return self.slots.acquire(blocking=False)

        def process_request_thread(self, request, client_address):
            try: super().process_request_thread(request, client_address)
            finally: self.slots.release()

        def server_close(self):
            stopped.set()
            with desk.lock: kernel.preempt()
            super().server_close()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, fmt, *args): pass

        streaming = False

        def emit(self, text=None, **event):
            self.reply(200,dict(type="content_delta",delta=text) if text is not None else event,True)

        def reply(self, status, payload, stream=False):
            if self.streaming and not stream: return self.emit(type="error", **payload)
            if not self.streaming:
                self.send_response(status)
                self.send_header("Content-Type","text/event-stream; charset=utf-8" if stream else "application/json")
                self.send_header("Cache-Control","no-store")
                self.end_headers()
                self.streaming = stream
            self.wfile.write(b"data: "+canonical(payload)+b"\n\n" if stream else canonical(payload))
            self.wfile.flush()

        def do_POST(self):
            try:
                require(secrets.compare_digest(self.headers.get("Authorization","").encode(), f"Bearer {token}".encode()),403,"UNAUTHORIZED")
                require(self.path == "/environment/desk", 404, "NOT_FOUND")
                require(0 < (length:=int(self.headers.get("Content-Length") or 0)) <= LIMIT)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                op, project, owner = (body[key] for key in ("op", "projectId", "owner"))
                require(op in ("state", "turn", "control", "signal", "pulse", "favorite", "jobs", "seal") and isinstance(owner, str) and owner)
                require(project not in ("all",".","..") and re.fullmatch(r"[\w.-]{1,120}", project))
                with desk.lock:
                    desk.bind_workspace(owner)
                    if op in ("control", "signal", "favorite","seal"): getattr(desk, op)(body)
                    if op == "jobs": payload = dict(mindId=desk.mind_id,version=int(kernel.rules.head(DESK)),projectId=project,jobs=desk.jobs(project))
                    elif op == "seal": payload = dict(ok=True)
                    elif op == "turn": payload = desk._turn(body,self.emit)
                    elif op != "pulse": payload = desk.state(project, body.get("cursor"), op == "state")
                if op == "turn":
                    if not self.streaming: self.emit(payload["content"])
                    return self.emit(type="done", payload=payload)
                self.reply(200, pulse_payload(ROOT) if op == "pulse" else payload)
            except DeskError as exc: self.reply(exc.status, {"error": exc.code})
            except (BodyError, ValueError, KeyError, TypeError, AttributeError): self.reply(400, {"error": "INVALID_REQUEST"})

    server = DeskServer(("127.0.0.1", port), Handler)
    server.desk, server.token, server.stopped = desk, token, stopped

    def schedule():
        for path in kernel.body.glob("desk/fetch/*.json"):
            if (job := kernel.body.read_json(path, DESK)).get("replay") == "safe":
                try: kernel.world_fetch(job["url"],job["slug"])
                except Exception as exc: kernel.pain("fetch_error",path,exc)
        while not stopped.wait(1):
            with desk.lock:
                if not stopped.is_set() and not kernel.active and not desk._desk_state()["paused"]: kernel._tick()

    threading.Thread(target=schedule, daemon=True).start()
    return server


def write_link(path, port, token):
    # Freestyle only accepts a 0600 regular file owned by the same user.
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "capabilities": ["desk"], "token": token}))
    os.replace(tmp.name, path)
