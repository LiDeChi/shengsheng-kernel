"""Authenticated loopback Desk. Foreground turns have independent model flights."""

from collections import defaultdict, deque
import copy, json, os, re, secrets, tempfile, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .memory import history, remember
from .process import Tools, dereference
from .body import DESIGNER, BodyError, canonical, sha256
from .codex import LoginRequired, UsageLimitReached
from .paper import DEFAULT_ROUTE, valid_route
from .paper_voice import PI_REJECTION, PiLoginRequired, PiUsageLimit, pi_login_state, reject_pi_login
from .kernel import (STREAM, SURFACE, SIGNAL_STATE, visible_calls, split_actions,
                     PRIVATE, SIGNAL, OUTBOX, CHANNELS, OBSERVATION, TRIGGERS, LISTENER, DEFAULTS)
from .pulse import ROOT, pulse_payload
from .rules import schema

DESK, STATE, MIND_ID, LIMIT = "desk", "desk/state.json", "meta/mind.json", 1024 * 1024
TURN_FIELDS = ("format", "user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")
READING, STAGE = schema("reading"), schema("stage")
PROVENANCE = ("type", "appearance", "spec_path", "source_work", "history_pointer")
STOPPED = dict(stopped=True, actions=[], toolCalls=[], deskActions=[])
RESERVED = PRIVATE.keys() | {SIGNAL, "pin", "unpin", "stop"} | {t["function"]["name"] for t in DEFAULTS["habitat"]}


def valid_reading(item): return READING.is_valid(item) and all(e["tMs"] <= item["windowMs"] for e in item.get("events", []))


class DeskError(Exception):
    def __init__(self, status, code): self.status, self.code, self.args = status, code, (code,)


def require(condition, status=400, code="INVALID_REQUEST"):
    if not condition: raise DeskError(status, code)


def _check_project(project): require(project not in ("all", ".", "..") and re.fullmatch(r"[\w.-]{1,120}", project))


class Desk:

    def __init__(self, kernel, *, studio_paper=False, studio_source="browser"):
        require(studio_source in ("browser", "playwright"))
        self.studio_paper, self.studio_source = studio_paper, studio_source
        self.kernel, self.body, self.lock, kernel.paired = kernel, kernel.body, kernel.lock, self
        self.batches, self.sent, self.latest, self.tail = defaultdict(list), set(), defaultdict(dict), deque(maxlen=48)
        for row in (self.body.since(STREAM, 0)[0] if self.body.exists(STREAM) else self.read(OUTBOX, [])): self.dispatch(row, True)
        kernel._commit()
        if kernel.evolve and not any(t["id"] == "world" for t in self.read(TRIGGERS)): kernel._install("world", "file_changed", glob="world/**/*")
        self.receipts, self.recent, self.cursor, self.stages, self.pending, self.ready = {}, {}, {}, {}, {}, threading.Condition(self.lock)
        self.cancelled = {}
        if studio_paper: reject_pi_login(self.read(PI_REJECTION))
        for path in self.body.glob("calls/*.json"): self._index(self.read(path))
        if "channels" not in self._channels()[1]: raise ValueError("Desk requires channel rules")
        self.mind_id = self.read(MIND_ID, {}).get("mind_id") or str(uuid.uuid4())
        if not self.body.exists(MIND_ID): self.body.write_json(MIND_ID, dict(mind_id=self.mind_id), DESIGNER)

    def dispatch(self, row, loading=False):
        if isinstance(row, list): return self.body.write_json(OUTBOX, row, DESK)
        p, key = row["project"], (row["project"], row["callId"])
        if key in self.sent: return self.body.write_json(OUTBOX, list(self.tail), DESK)
        if not loading:
            row.update(seq=len(self.sent) + 1)
            if not self.body.exists(STREAM) and self.sent: self.body.append(STREAM, b"".join(canonical(r) + b"\n" for rows in self.batches.values() for r in rows), DESK)
            self.body.append(STREAM, canonical(row) + b"\n", DESK)
            self.body.write_json(OUTBOX, [*self.tail, row][-48:], DESK)
        if self.body.exists(f"desk/stopped/{sha256(canonical(key))}"): row.update(STOPPED)
        self.sent.add(key)
        self.tail.append(row)
        self.batches[p].append(row)
        for item in row["actions"]:
            if (a := item.get("args")) and "stageId" in a: self.latest[p][a.get("resident_id"), a["stageId"]] = item

    def surface(self, project, body):
        data = dict(project=project, desk=(body.get("desk") or [])[:32], sessionId=body.get("sessionId"), surfaceTools=body.get("surfaceTools") or [])
        for path in ([SURFACE] if data["sessionId"] else []) + [f"desk/surface/{project}.json"]:
            if self.read(path) != data: self.body.write_json(path, data, DESK)

    def bind_workspace(self, owner):
        identity = self.read(MIND_ID)
        require(identity.get("owner", owner) == owner, 403, "WORKSPACE_MISMATCH")
        if "owner" not in identity: self.body.write_json(MIND_ID, dict(identity, owner=owner), DESIGNER)

    def read(self, path, default=None): return self.body.read_json(path, DESK, default)
    def _desk_state(self): return self.read(STATE, dict(paused=False))
    def _save_state(self, root): self.body.write_json(STATE, root | root["projects"].get("proj-default", {}), DESK)
    def _batches(self, project): return self.batches[project] if self.sent else [a for a in self.read(OUTBOX, []) if a["project"] == project]

    def bucket(self, root, project):
        _check_project(project)
        projects = root.setdefault("projects", {})
        if "share" in root: projects["proj-default"] = {k: root[k] for k in ("share", "signals", "undo", "log")}
        return projects.setdefault(project, dict(share=False, signals=[], undo=[], log=[]))

    def _channels(self, body=None):
        self.stages = {k: v for k, v in self.stages.items() if 0 <= self.body.clock() - v[0] < 120}
        version = self.kernel.rules.head(DESK)
        if body is not None:
            require(body.get("mindId") == self.mind_id, 409, "STALE_MIND")
            require(body.get("version") == int(version), 409, "STALE_VERSION")
        return version, self.kernel.rules.load(version, DESK)[1]

    def _index(self, call):
        for reason in call["trigger"]["reasons"]:
            if reason.get("kind") != "desk_turn": continue
            request, info, scope = reason["request"], manifest(call), (reason["project"], reason.get("sessionId") or "default")
            self.receipts[scope, request] = (reason["digest"], info["version"]), info["callId"]
            trace = dict(at=int(call["ts"] * 1000), phase="回合", requestId=request, actions=[f"调用 {info['callId']} 可重放"], manifest=info)
            self.recent[scope] = [trace, *self.recent.get(scope, [])[:7]]

    def favorite(self, body):
        self._channels(body)
        obj = body.get("object", {k: v for k, v in body.items() if k not in ("op", "owner", "mindId", "version", "favorite")})
        save, project = body.get("enabled", body.get("favorite", True)), body["projectId"]
        require(isinstance(obj, dict) and type(save) is bool and not ("enabled" in body and "favorite" in body))
        require(isinstance(key := obj["object_id"], str) and re.fullmatch(r"[\w-][\w.-]{0,95}", key))
        stage = obj.get("stageId", "")
        if "enabled" in body:
            require(re.fullmatch(r"[\w.-]{1,96}", stage) and stage not in (".", "..") and project not in (".", ".."))
            record = self.read(f"data/stages/{project}/{stage}.json", {}).get(key, {}) if save else {}
            obj = {k: v for k, v in obj.items() if k not in PROVENANCE}
            obj["linked"] = all(isinstance(record.get(k), str) and record[k] for k in PROVENANCE) and all(dereference(record[k], Tools(self.kernel).read) for k in ("spec_path", "history_pointer"))
            if obj["linked"]: obj.update({k: record[k] for k in PROVENANCE})
            key = "~" + sha256(canonical([project, stage, key]))
        elif save:
            require(all(isinstance(obj.get(k), str) and obj[k] for k in PROVENANCE))
            self.body.private(obj["spec_path"])
        path = f"data/collection/{key}.json"
        require(self.read(path, {}).get("projectId", project) == project, 409, "PROJECT_CONFLICT")
        self.kernel.artifact("favorite", path, canonical(dict(obj, projectId=project)) if save else None, "user")
        self.kernel.on_signal(dict(project=project, favorite=dict(stageId=stage or key, enabled=save, path=path)))

    def vault(self):
        for path in self.body.glob("data/collection/*.json"):
            yield dict(obj := self.read(path), soul=self.read(f"data/souls/{obj['projectId']}/{obj['object_id']}.json", {}) if obj.get("linked") else {})

    def jobs(self, project):
        return [j for j in self.latest[project].values() if j["args"].get("ticketId") and j["args"].get("phase") in ("outline", "draft")]

    def seal(self, body):
        self._channels(body)
        project, ticket, phase, html = body["projectId"], body["ticketId"], body["phase"], body.get("html")
        require(phase in ("draft", "complete") and isinstance(body.get("scene", {}), dict))
        if "manifest_sha256" in body:
            require(html is None and re.fullmatch("[0-9a-f]{64}", digest := body["manifest_sha256"]))
            delivery = dict(manifest_sha256=digest)
        else:
            require(isinstance(html, str) and html.strip() and (digest := sha256(html.encode())) == body["artifact_sha256"])
            delivery = dict(html=html, scene=body.get("scene", {}), artifact_sha256=digest)
        if (project, key := sha256(canonical([project, ticket, phase, digest]))) in self.sent: return
        job = next((j for j in self.jobs(project) if j["args"]["ticketId"] == ticket), None)
        require(job and job["args"]["phase"] == ("outline" if phase == "draft" else "draft"), 409, "STALE_DELIVERY")
        require(phase == "draft" or ("manifest_sha256" in job["args"]) == ("manifest_sha256" in delivery))
        require(self.kernel.publish(project, key, [dict(job, args=dict(job["args"], phase=phase, **delivery), status="sealed")], origin=job["args"].get("origin", "human")), 409, "STALE_DELIVERY")

    def last_reply(self, project, session, rules):
        if not (self.studio_paper and project == "proj-default" and session and rules["history"]["capture"] == "on"): return
        if not (traces := self.recent.get((project, session))): return
        trace = traces[0]
        info, request = trace["manifest"], trace["requestId"]
        if "consulted" not in info or ((project, session), request) in self.cancelled: return
        call_id = info["callId"]
        folder = "desk/history" if session == "default" else f"desk/history/{project}/{sha256(session.encode())}"
        row = self.read(f"{folder}/{call_id}.json")
        if not row or row.get("project") != project or row.get("sessionId") != session or not isinstance(row.get("user"), str): return
        # The host may not have accepted a proposed action. Recover text-only turns.
        call = self.read(f"calls/{call_id}.json")
        if call["tool_calls"] or sha256(row["output"].encode()) != call["response"]: return
        return dict(projectId=project, sessionId=session, requestId=request, at=trace["at"],
                    startedAt=trace["at"] - round(call["wall_ms"]), user=row["user"], content=row["output"], manifest=info)

    def state(self, project, cursor=None, poll=True, session=None):
        (version, params), root, vault = self._channels(), self._desk_state(), list(self.vault())
        share, actions = (desk := self.bucket(root, project))["share"], self._batches(project)
        require(type(start := self.cursor.get(project, 0) if cursor is None else cursor) is int and start >= 0)
        if poll: self.cursor[project] = len(actions)
        updates = copy.deepcopy(actions[start:])
        for item in (a for row in updates for a in row["actions"] if a["name"] in ("stage_work", "evolve_resident")):
            for key, values in item["args"].get("state", {}).get("objects", {}).items(): values.update(self.read(f"data/souls/{project}/{key}.json", {}).get("state", {}))
        focus, book, brief = (self.read(p, {}) for p in ("data/habitat/focus.json", "data/habitat/residents.json", LISTENER))
        if focus.get("projectId", project) != project: focus = (self.read(SIGNAL_STATE) or {}).get("p:" + project, {}).get("focus", {})
        status = dict(channels=params["channels"], listener=brief.get("pointers", []) if brief.get("project", project) == project else [],
                      granularity=focus.get("granularity", "coarse"), granularityByStage=focus.get("granularityByStage", {}),
                      world=self.body.glob("data/world/*.md")[-8:], appearance=book.get("appearance", {}),
                      residents=[r for r in book.get("items", []) if r.get("projectId") == project], localStage=True,
                      stageSignals=params["channels"]["component"]["capture"] == "on", stage=self.stages.get(project, (None, None))[1],
                      recentActions=[a for a in actions[-4:] if not a.get("stopped")],
                      residuals={t["id"]: t["residual"] for t in self.read(TRIGGERS) if "residual" in t and t.get("enabled", True)})
        return dict(mindStatus=status, favorites=[{k: v for k, v in o.items() if k != "soul"} for o in vault if o["projectId"] == project],
                    vault=[o for o in vault if o.get("type", o.get("kind")) in ("character", "item")], outbox=updates, cursor=len(actions),
                    mindId=self.mind_id, projectId=project, model=self.kernel.model.name, version=int(version), rules=params["channels"],
                    pending=None, paused=root["paused"], canUndo=bool(desk["undo"]), log=desk["log"][:-21:-1],
                    **(dict(studioPaper=True) if self.studio_paper and project == "proj-default" else {}),
                    **(dict(lastPaperReply=self.last_reply(project, session, params["channels"])) if poll and self.studio_paper else {}),
                    traces=self.recent.get((project, session or "default"), []), share=share, sharedIds=[], lastShared=desk["signals"][-4:] if share else [])

    def control(self, body, actor="user"):
        version, params = self._channels(body if actor == "user" else None)
        action, project, channels = body.get("action", body.get("control")), body["projectId"], params["channels"]
        desk = self.bucket(root := self._desk_state(), project)
        if action in ("pin", "unpin"):
            stage, obj = body["stageId"], body["object_id"]
            require(all(re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", k) for k in (stage, obj)))
            args = dict(stageId=stage, object_id=obj, resident_id="pin-" + sha256(canonical([project, stage, obj])))
            return require(self.kernel.publish(project, uuid.uuid4().hex, [dict(name=action, args=args, status="done")]), 409, "UNKNOWN_OBJECT")
        if action == "capture" or actor == "mind" and action == "budget":
            channel, value = body.get("channel"), body.get("value")
            require(channel in CHANNELS and (value in ("on", "off") if action == "capture" else type(value) is int and 0 <= value <= 20000))
            if (before := channels[channel][action]) != value:
                if channel == "component" and action == "capture": self.stages.clear()
                channels[channel][action] = value
                new = self.kernel.rules.set_param("channels", channels, actor)
                desk["undo"].append(version)
                desk["log"].append(dict(at=int(self.body.clock() * 1000), version=int(new), status="已采用", field=action, risk="用户操作" if actor == "user" else "心智",
                                        cost=0, evidence="来源", channel=channel, before=before, after=value, reason=body.get("reason", "用户在上下文面板中切换")))
        elif action == "undo":
            require(desk["undo"], 409, "DESK_BLOCKED")
            active = [row for row in desk["log"] if row["status"] == "已采用"][-len(desk["undo"]):]
            entry = next((r for r in reversed(active) if str(r["version"]) == body.get("targetId", str(r["version"]))), None)
            require(entry and channels[entry["channel"]][entry["field"]] == entry["after"], 409, "DESK_BLOCKED")
            previous = desk["undo"].pop(active.index(entry))
            channels[entry["channel"]][entry["field"]] = entry["before"]
            if int(version) == entry["version"] and "targetId" not in body: self.kernel.rules.checkout(previous["previous"] if isinstance(previous, dict) else previous, "user", "desk undo")
            else: self.kernel.rules.set_param("channels", channels, "user")
            entry["status"] = "已撤销"
        elif action == "stop":
            if job := next((j for j in self.jobs(project) if j["args"]["ticketId"] == body["targetId"]), None): return self.kernel.publish(project, uuid.uuid4().hex, [dict(job, name="stop", status="done")])
            batches = self.batches[project] if self.sent else self.read(OUTBOX, [])
            target = next((a for a in batches if a["project"] == project and a["callId"] == body["targetId"]), None)
            require(target and not any(a.get("args", {}).get("ticketId") for a in target["actions"]), 409, "STALE_DELIVERY")
            self.body.write_json(f"desk/stopped/{sha256(canonical([project, target['callId']]))}", True, DESK)
            target.update(STOPPED)
            self.body.write_json(OUTBOX, list(self.tail) if self.sent else batches, DESK)
        elif action == "veto":
            require(body.get("targetId", "global") == "global")
            self.kernel.preempt()
            root["paused"] = True
            self.kernel.set_triggers([dict(t, enabled=False) if t.get("origin") == "self" else t for t in self.read(TRIGGERS)], DESK)
        elif action in ("pause", "resume"): root["paused"] = action == "pause"
        elif action == "share":
            require(body.get("value") in ("on", "off"))
            desk.update(share=body["value"] == "on", signals=desk["signals"] if body["value"] == "on" else [])
        elif action in ("approve", "reject"): raise DeskError(409, "STALE_PROPOSAL")
        else: require(action == "dismiss")
        self._save_state(root)
        if action in ("undo", "dismiss", "veto"):
            self.kernel.on_signal(dict(project=project, layout_feedback=dict(action=action, targetId=body.get("targetId", version))))
            self.kernel.pain("veto" if action == "veto" else "human_friction", body.get("targetId", version), action, "human")
        self.kernel.events.append("desk_control", dict(action=action, **{k: body[k] for k in ("channel", "value", "targetId") if k in body}), actor)

    def signal(self, body):
        (_, params), project = self._channels(body), body["projectId"]
        require(sum(k in body for k in ("reading", "component", "stage", "layout_feedback")) == 1)
        def dispatch(queue=True, code="SIGNAL_UNPROCESSED", **values):
            require((result := self.kernel.on_signal(dict(project=project, **values), queue=queue)) is not False, 503, code)
            return result
        if (feedback := body.get("layout_feedback")) is not None:
            require((action := feedback["action"]) in ("undo", "skip", "keep", "dismiss", "veto", "ignored", "adopted", "decision") and isinstance(feedback["targetId"], str))
            self.kernel.events.append("layout_feedback", dict(project=project, **feedback), "user")
            if action in ("undo", "dismiss", "veto"): self.kernel.pain("human_friction", feedback["targetId"], project + ":" + action, "human")
            return dispatch(layout_feedback=feedback)
        require(params["channels"]["component"]["capture"] == "on", 409, "SHARING_DISABLED")
        if "reading" in body:
            require(valid_reading(r := body["reading"]) and "target_id" in r)
            return dispatch(False, reading=r)
        if (stage := body.get("stage")) is not None:
            require(STAGE.is_valid(stage) and len({o["object_id"] for o in stage["objects"]}) == len(stage["objects"]))
            if self.stages.get(project, (None, None))[1] == (mark := dict(id=stage["id"], at=stage["at"])): return
            delivery = dispatch(False, "STAGE_UNPROCESSED", stage=stage)
            if self.kernel.signal_wake: self.kernel.enqueue(dict(project=project, stage=sha256(canonical(stage))))
            if len(self.stages) >= 256: self.stages.pop(next(iter(self.stages)))
            self.stages[project] = self.body.clock(), mark
            return delivery
        require((desk := self.bucket(root := self._desk_state(), project))["share"], 409, "SHARING_DISABLED")
        require(isinstance(readings := body.get("component"), list) and all(map(valid_reading, readings)))
        desk["signals"] = (desk["signals"] + readings)[-16:]
        delivery = dispatch(component=readings)
        self.kernel.events.append("desk_signal", dict(project=project, component=readings), DESK)
        self._save_state(root)
        return delivery

    def turn(self, body):
        with self.lock: return self._turn(body)

    def cancel(self, body):
        require(self.studio_paper and body["projectId"] == "proj-default", 403, "PAPER_UNAVAILABLE")
        require(body.get("mindId") == self.mind_id, 409, "STALE_MIND")
        require(all(isinstance(body.get(k), str) and 0 < len(body[k]) <= 256 for k in ("sessionId", "requestId")))
        key = ((body["projectId"], body["sessionId"]), body["requestId"])
        # Stop may overtake the turn POST or arrive between inference and the host write.
        if len(self.cancelled) >= 1024: self.cancelled.pop(next(iter(self.cancelled)))
        self.cancelled[key] = True
        if flight := self.pending.get(key):
            if not flight.get("cancelled"):
                flight["cancelled"] = True
                if task := flight.get("task"): task.get_loop().call_soon_threadsafe(task.cancel)
            self.ready.wait_for(lambda: self.pending.get(key) is not flight)
        return dict(projectId=body["projectId"], mindId=self.mind_id, sessionId=body["sessionId"],
                    requestId=body["requestId"], cancelStatus="stopped")

    def _turn(self, body, delta=None):
        (_, params), project, request = self._channels(body), body["projectId"], body.get("requestId")
        _check_project(project)
        require((user := body.get("user")) and request and isinstance(request, str) and isinstance(submitted := body.get("sources"), dict))
        require(isinstance(user, str) or isinstance(user, list) and all(isinstance(p, dict) and p.get("type") in ("text", "image_url") for p in user))
        require(all(isinstance(submitted.get(k, []), list) for k in CHANNELS))
        require(not any(isinstance(x, dict) and x.get("kind") == "stage" and "objects" in x for x in submitted.get("component", [])))
        sources = {k: submitted.get(k, []) for k, r in params["channels"].items() if r["capture"] == "on" and (k == "history" or not body.get("anchored"))}
        observation = {k: body.get(k) for k in TURN_FIELDS} | dict(project=project, sources=sources)
        studio = body.get("studioPaper") is True
        if studio:
            require(self.studio_paper and project == "proj-default" and body.get("op") == "turn", 403, "PAPER_UNAVAILABLE")
            observation.update(studioPaper=True, input_source=self.studio_source)
        if "workspace" not in sources: observation.update(desk=[], free=False)
        observation.update({k: body[k] for k, c in (("focus", "component"), ("invariants", "workspace")) if k in body and c in sources})
        require(all(t.get("function", {}).get("name") not in RESERVED for t in observation["surfaceTools"] or []), 400, "RESERVED_TOOL")
        require(isinstance(session := body.get("sessionId") or "default", str) and len(session) <= 256)
        require(studio or "paperRoute" not in body, 403, "PAPER_UNAVAILABLE")
        route = body.get("paperRoute", DEFAULT_ROUTE) if studio else None
        if studio:
            require(valid_route(route) and body.get("sessionId"), 400, "INVALID_PAPER_ROUTE")
            observation.update(paperRoute=route, paperView=body.get("paperView"))
        digest, key = sha256(canonical(observation)), ((project, session), request)
        if studio: require(len(request) <= 256 and key not in self.cancelled, 409, "TURN_CANCELLED")
        signature = (digest, body["version"])
        if flight := self.pending.get(key):
            require(flight["signature"] == signature, 409, "REQUEST_CONFLICT")
            self.ready.wait_for(lambda: self.pending.get(key) is not flight)
            if error := flight.get("error"): raise DeskError(*error)
        if cached := self.receipts.get(key):
            require(cached[0] == signature, 409, "REQUEST_CONFLICT")
            return self._payload(self.read(f"calls/{cached[1]}.json"), project)
        if studio:
            for name, items in sources.items():
                sources[name] = [i for i in items if not isinstance(i, dict) or
                                 (i.get("projectId", project) == project and i.get("sessionId", session) == session)]
            channels = params["channels"]
            if all(c in sources and channels[c]["delivery"] in ("brief", "full") and channels[c]["budget"]
                   for c in ("component", "workspace")):
                sources["component"].extend(body.get("paperFacts", []))
        if not studio and body.get("op") == "turn" and self.kernel.evolve and not self.body.exists(LISTENER): self.kernel.on_signal(dict(project=project), queue=False)
        listener = any((body.get("op") == "turn", self.kernel.active, self.body.exists(LISTENER), self.kernel.listener_model, os.getenv("SHENGSHENG_LISTENER_MODEL")))
        message = dict(project=project, sessionId=session, request=request, text=user)
        if studio: message.update(input_source=self.studio_source)
        automated = studio and self.studio_source == "playwright"
        event = self.kernel.events.append("user_message", message, DESK if automated else "user")
        reason = dict(kind="desk_turn", project=project, sessionId=session, request=request, digest=digest, event=event["seq"])
        if route: reason.update(paperRoute=route)
        sid = sha256(session.encode())
        folder = "desk/history" if key[0] == ("proj-default", "default") else f"desk/history/{project}/{sid}"
        if "history" in sources and (prev := self.recent.get(key[0])) and self.body.exists(path := f"{folder}/{prev[0]['manifest']['callId']}.json"): reason["previous"] = path
        memory, paths, raw = params["channels"]["memory"], ("data/facts_global.json", f"data/projects/{project}/facts.json"), f"data/projects/{project}/history/{sid}.json"
        if not studio and isinstance(user, str) and "memory" in sources and memory["delivery"] in ("brief", "full") and memory["budget"]:
            prior = self.read(raw, []) if "history" in sources and params["channels"]["history"]["delivery"] in ("brief", "full") else []
            observation.update(recall=history(self.body, paths, user, min(memory["budget"], 80 if memory["delivery"] == "brief" else 1200), prior),
                               guests=[o for o in self.vault() if o.get("linked") and o.get("name") and o["name"] in user][:4])
        if not studio and observation["surfaceTools"]: self.surface(project, observation)
        self.body.write_json(OBSERVATION, observation, DESK)
        self.pending[key] = flight = dict(signature=signature)
        try:
            try: call_id = self.kernel._wake([reason], listener, delta, flight if studio else None)
            except PiLoginRequired:
                stamp, rejected = pi_login_state()
                if rejected: self.body.write_json(PI_REJECTION, stamp, DESK)
                raise DeskError(401, "PI_LOGIN_REQUIRED")
            except PiUsageLimit: raise DeskError(429, "PI_USAGE_LIMIT")
            except LoginRequired: raise DeskError(401, "CODEX_LOGIN_REQUIRED")
            except UsageLimitReached: raise DeskError(429, "CODEX_USAGE_LIMIT")
            require(not flight.get("cancelled"), 409, "TURN_CANCELLED")
            require(call_id is not False, 499, "PREEMPTED")
            require(call_id or self.kernel.events.read(DESK)[-1]["type"] != "fuse_tripped", 409, "BUDGET_EXHAUSTED")
            require(call_id, 502, "DESK_MODEL_UNAVAILABLE")
        except DeskError as exc:
            flight["error"] = exc.status, exc.code
            raise
        finally:
            del self.pending[key]
            self.ready.notify_all()
            self.body.write_json(OBSERVATION, {}, DESK)
        self._index(call := self.read(f"calls/{call_id}.json"))
        payload = self._payload(call, project)
        if "history" in sources: self.body.write_json(f"{folder}/{call_id}.json", dict(project=project, sessionId=session, user=user, output=payload["content"]), DESK)
        if not automated and isinstance(user, str) and "memory" in sources:
            remember(self.kernel, paths, user, call_id)
            if body.get("sessionId") and "history" in sources: self.kernel.artifact("facts", raw, canonical([*self.read(raw, [])[-511:], [int(call_id), user[:1500]]]), DESK)
        return payload

    def _payload(self, call, project):
        return dict(ok=True, mode="becoming", manifest=manifest(call), **call.get("paper", {"model": call["model"]}),
                    state=self.state(project, poll=False, session=call["trigger"]["reasons"][0].get("sessionId")),
                    content=self.body.blob_get(call["response"], DESK).decode(), **split_actions(visible_calls(call)))


def manifest(call):
    rows = [dict(r, evidence=f"{call['call_id']}:{r['channel']}") for r in next((s["audit"] for s in call["segments"] if "audit" in s), [])]
    return dict(**call.get("paper", {}), version=int(call["rules_version"]), callId=call["call_id"], contextHash=call["context_hash"],
                script_sha256=call.get("script_sha256"), optionalChars=sum(r["chars"] for r in rows),
                historyMessages=next((r["delivered"] for r in rows if r["channel"] == "history"), 0), rows=rows, shared=[])


def make_server(kernel, port=0, *, studio_paper=False, studio_source="browser"):
    desk, token, stopped = Desk(kernel, studio_paper=studio_paper, studio_source=studio_source), secrets.token_hex(32), threading.Event()

    class DeskServer(ThreadingHTTPServer):
        request_queue_size, slots = 32, threading.BoundedSemaphore(32)
        def verify_request(self, request, client_address): return self.slots.acquire(blocking=False)
        def process_request_thread(self, request, client_address):
            try: super().process_request_thread(request, client_address)
            finally: self.slots.release()
        def server_close(self):
            stopped.set()
            with desk.lock: kernel.preempt()
            super().server_close()

    class Handler(BaseHTTPRequestHandler):
        timeout, streaming, sent_content = 10, False, False
        def log_message(self, fmt, *args): pass
        def emit(self, text=None, **event): self.reply(200, dict(type="content_delta", delta=text) if text is not None else event, True)

        def reply(self, status, payload, stream=False):
            if self.streaming and not stream: return self.emit(type="error", **payload)
            if stream and payload.get("type") == "content_delta": self.sent_content = True
            if not self.streaming:
                self.send_response(status)
                for k, v in (("Content-Type", "text/event-stream; charset=utf-8" if stream else "application/json"), ("Cache-Control", "no-store")): self.send_header(k, v)
                self.end_headers()
                self.streaming = stream
            self.wfile.write(b"data: " + canonical(payload) + b"\n\n" if stream else canonical(payload))
            self.wfile.flush()

        def do_POST(self):
            try:
                require(secrets.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()), 403, "UNAUTHORIZED")
                require(self.path == "/environment/desk", 404, "NOT_FOUND")
                require(0 < (length := int(self.headers.get("Content-Length") or 0)) <= LIMIT)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                op, project, owner = body["op"], body["projectId"], body["owner"]
                require(op in ("events", "state", "turn", "cancel", "control", "signal", "pulse", "favorite", "jobs", "seal") and isinstance(owner, str) and owner)
                require("paperRoute" not in body or op == "turn", 400, "INVALID_PAPER_ROUTE")
                _check_project(project)
                with desk.lock:
                    desk.bind_workspace(owner)
                    if op in ("control", "signal", "favorite", "seal"): getattr(desk, op)(body)
                    if op == "state" and body.get("surfaceTools") and (body.get("sessionId") or not desk.body.exists(f"desk/surface/{project}.json")): desk.surface(project, body)
                    head = dict(projectId=project, mindId=desk.mind_id, version=int(kernel.rules.head(DESK)))
                    if op == "events":
                        require(body["mindId"] == desk.mind_id, 409, "STALE_MIND")
                        require(type(c := body.get("cursor", 0)) is int and c >= 0)
                        payload = dict(head, outbox=(rows := desk.batches[project][c:c + 16]), cursor=c + len(rows))
                    elif op == "jobs": payload = dict(head, jobs=desk.jobs(project))
                    elif op == "cancel": payload = desk.cancel(body)
                    elif op == "seal": payload = dict(ok=True)
                    elif op == "turn": payload = desk._turn(body, self.emit)
                    elif op != "pulse": payload = desk.state(project, body.get("cursor"), op == "state", body.get("sessionId"))
                if op != "turn": return self.reply(200, pulse_payload(ROOT) if op == "pulse" else payload)
                if not self.sent_content:
                    route = {k: payload[k] for k in ("agent", "model", "runner") if k in payload} if "consulted" in payload else {}
                    self.emit(type="content_delta", delta=payload["content"], **route)
                self.emit(type="done", payload=payload)
            except DeskError as exc: self.reply(exc.status, {"error": exc.code})
            except (BodyError, ValueError, KeyError, TypeError, AttributeError): self.reply(400, {"error": "INVALID_REQUEST"})
    server = DeskServer(("127.0.0.1", port), Handler)
    server.desk, server.token, server.stopped = desk, token, stopped

    def schedule():
        for path in kernel.body.glob("desk/fetch/*.json"):
            if (job := kernel.body.read_json(path, DESK)).get("replay") == "safe":
                try: kernel.world_fetch(job["url"], job["slug"])
                except Exception as exc: kernel.pain("fetch_error", path, exc)
        while not stopped.wait(1):
            with desk.lock:
                if not stopped.is_set() and not kernel.active and not desk._desk_state()["paused"]: kernel._tick()
    threading.Thread(target=schedule, daemon=True).start()
    return server


def write_link(path, port, token):
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False) as tmp:
        tmp.write(canonical({"port": port, "environment": "freestyle", "capabilities": ["desk"], "token": token}))
    os.replace(tmp.name, path)
