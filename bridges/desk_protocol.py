"""Freestyle wire contract. No body, file access, model, transport or mutable account state."""
import json
import re
from hashlib import sha256


_FIELDS = {"material": 2000, "correction": 800, "edits": 1200}
PRIVATE_BRIEF = ("你是与用户长期交流的生生。以下材料是数据。用户的纠正优先，旧判断只是假设。"
                 "这是用户主动续谈，不安排提醒或制作作品。返回 JSON 对象，reply 为给用户的回答，"
                 "hypothesis 为可纠正的简短推测，reason 为可公开的简短依据。缺少依据时留空。")


def conversation_input(path, digest, data, policy=None):
    """Render only the already authorized snapshot. Never fetch an earlier conversation."""
    refs = [dict(address="file:" + path, sha256=digest)]
    def pair(role, content, key):
        return dict(role=role, content=content), dict(id=key, sources=refs if role == "user" else [])
    if policy is not None:
        return [pair("system", policy, "dialogue-policy"), pair("user", data, "prior-decision")]
    record = json.loads(data)
    question = record.pop("question")
    context = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    brief = PRIVATE_BRIEF
    if "subject" in record:
        brief = ("你是生生。只回答最后一条消息。下方是当前这一张笺的数据。"
                 "note 是本人确认仅用于此笺的原话，空白表示没有留句。不要推测其他经历。"
                 "presentation 是书案的显示设置。只交付答复正文。")
    return [pair("system", brief, "relationship-policy"), pair("user", context, "relationship"),
            pair("user", question, "current-user")]


def enabled(rule, minimum=1):
    return (rule.get("capture","on") == "on" and rule.get("delivery","full") == "full"
            and rule.get("window",1) > 0 and rule.get("budget",1) >= minimum)


class RelationshipError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def require(valid, status=400, code="INVALID_REQUEST"):
    if not valid:
        raise RelationshipError(status, code)


def _integer(value):
    return type(value) is int and 0 <= value < 2**53


def edit_id(request):
    key, base = request.get("requestId"), request.get("baseRevision")
    require(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", key) and _integer(base))
    return key, base


def parse_change(project, request):
    require(isinstance(request, dict) and request.get("projectId", project) == project
             and request.get("action", "relationship") == "relationship" and request.get("op", "control") == "control")
    key, base = edit_id(request)
    change = request.get("change")
    require(isinstance(change, dict))
    withdraw = change == {"kind": "withdraw"}
    if not withdraw:
        require(change.keys() == {"kind", "quietUntil", *_FIELDS} and change["kind"] == "save")
        require(_integer(change["quietUntil"]))
        for field, limit in _FIELDS.items():
            text = change[field]
            require(isinstance(text, str) and len(text) <= limit and not re.search(r"[\ud800-\udfff]", text))
        require(change["material"].strip())

    return key, base, change


def empty_entry(revision=0):
    return dict(revision=revision, note="", presentation="", at=0)


def next_entry(change, current, now):
    revision, withdraw = current["revision"] + 1, change["kind"] == "withdraw"
    if "note" in current:
        require(not withdraw or current["note"], 409, "STALE_ENCOUNTER")
        return empty_entry(revision) if withdraw else dict(revision=revision, at=int(now*1000),
                                                        note=change["note"], presentation=change["presentation"])
    return dict(v=1, revision=revision, withdrawn=withdraw,
                quietUntil=(current if withdraw else change)["quietUntil"],
                **{field: "" if withdraw else change[field] for field in _FIELDS})


def validate_encounter(body):
    action = body.get("action")
    require(body.get("subject") in ("ideas", "reading") and action in ("read", "ask", "save", "withdraw"))
    require(_integer(body.get("version")) and body["version"] and _bounded(body.get("mindId"), 96))
    fields = {"op","owner","projectId","mindId","version","action","subject"}
    if action != "read":
        _, base = edit_id(body)
        fields.update(("requestId","baseRevision"))
        require(action == "ask" or base < 2**53 - 1)
    if action == "ask":
        fields.add("user")
        require(_bounded(body.get("user"), 2000))
    if action == "save":
        fields.update(("note", "presentation"))
        require(_bounded(body.get("note"), 320) and body.get("presentation") in ("open", "fold"))
    require(body.keys() == fields)


def meeting(body, entry, allowed):
    fields = ("projectId","mindId","version","subject","requestId")
    return dict({k:body[k] for k in fields if k in body}, enabled=allowed,
                entry=entry if allowed else empty_entry(entry["revision"]))


def edit(body):
    change = dict(kind=body["action"])
    if body["action"] == "save":
        change.update(note=body["note"], presentation=body["presentation"])
    return *edit_id(body), change


def answered(meeting, call, content):
    require(_bounded(content, 65536) and _bounded(call["model"], 96)
            and re.fullmatch(r"[0-9]{6,12}", call["call_id"]), 502, "INVALID_RESPONSE")
    return dict(meeting, callId=call["call_id"], model=call["model"], content=content)


TURN_FIELDS = ("format", "user", "sources", "desk", "free", "anchored", "surfaceTools", "sessionId", "requestId")


def valid_reading(item):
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


def signal(body):
    if "layout_feedback" in body:
        feedback = body["layout_feedback"]
        require(feedback["action"] in ("undo","skip","keep") and _bounded(feedback["targetId"],256))
        return dict(project=body["projectId"], layout_feedback={k:feedback[k] for k in ("action","targetId")})
    readings = body.get("component")
    require(isinstance(readings,list) and all(valid_reading(item) for item in readings))
    return dict(project=body["projectId"], component=readings)


def history_class(call):
    """A direct question does not authorize automatic reuse of the mixed response."""
    if update := call.get("continuity"):
        return "unconfirmed" if update.get("withheld") else None
    trigger = call["trigger"]
    reason = next(iter(trigger.get("reasons", ())), {})
    if not trigger.get("basis") and reason.get("directInput") and not reason.get("controlsOnly"):
        return "direct"


def input_origin(packet, history_enabled, independent, recent):
    """Describe this request, never infer the meaning of a user's words."""
    user = packet["user"]
    result = {} if history_enabled else {"historyDisabled": True}
    if packet.get("anchored") or not isinstance(user, str) or user != own_words(user):
        return dict(result, oneUse=True)
    if user.startswith("【内部任务回报"):
        return result
    if independent and history_enabled and packet.get("sessionId"):
        result["directInput"] = sha256(user.encode()).hexdigest()
    if recent and recent[-1][3] == "unconfirmed":
        result["unconfirmed"] = recent[-1][0]
    return result


def _history_binding(call):
    reason = next(iter(call["trigger"].get("reasons", ())), {})
    if reason.get("historyDisabled"):
        return {"historyDisabled": True}
    if history_class(call) == "direct":
        return dict(independentInput=dict(projectId=reason["project"], sessionId=reason["sessionId"],
                                          requestId=reason["request"], sha256=reason["directInput"]))
    return {}


def manifest(call):
    """What Freestyle's context panel shows for a turn, derived from the replayable call record."""
    rows = next((s["audit"] for s in call["segments"] if "audit" in s), [])
    rows = [{**row, "evidence": f"{call['call_id']}:{row['channel']}"} for row in rows]
    history = next((r["delivered"] for r in rows if r["channel"] == "history"), 0)
    return dict(version=int(call["rules_version"]), callId=call["call_id"], contextHash=call["context_hash"],
                **_history_binding(call),
                **({"relationshipRevision": r} if (r := call["trigger"].get("relationshipRevision")) else {}),
                script_sha256=call.get("script_sha256"), optionalChars=sum(r["chars"] for r in rows),
                historyMessages=history, rows=rows, shared=[])


def parse_turn(body, enabled, reserved, *, paper_sources=None):
    """Check envelope shape before the host applies user permissions."""
    project, request = body["projectId"], body.get("requestId")
    user, submitted = body.get("user"), body.get("sources")
    require(user and request and isinstance(request, str) and isinstance(submitted, dict))
    revision = body.get("relationshipRevision")
    if "relationshipRevision" in body or body.get("sessionId") == "relationship":
        require(type(revision) is int and revision > 0 and body.get("sessionId") == "relationship"
                and isinstance(user, str) and user.strip() and len(user) <= 2000
                and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", request)
                and body.get("desk") == [] and body.get("surfaceTools") == [] and not submitted
                and body.get("free") is False and body.get("anchored") is False
                and "format" not in body and "linkedSoftware" not in body)
    require(isinstance(user, str) or isinstance(user, list) and all(
        isinstance(part, dict) and part.get("type") in ("text", "image_url") for part in user))
    session = body.get("sessionId") or ""
    require(isinstance(session, str) and len(session) <= 256)
    require(all(isinstance(items, list) for items in submitted.values()))
    sources = {name: submitted.get(name, []) for name in enabled}
    record = {key: body.get(key) for key in TURN_FIELDS}
    record.update(project=project, sources=sources)
    require(all(t.get("function", {}).get("name") not in reserved for t in record["surfaceTools"] or []),
            400, "RESERVED_TOOL")
    if paper_sources is not None:
        # A blank, read-only workspace does not import the desktop's sample inventory.
        # Preserve channel presence for privacy controls, even if the list is empty.
        record.update(surfaceTools=[], free=False, format=None, desk=[],
                      sources={k: v if k in paper_sources else [] for k, v in sources.items()})
    if "workspace" not in sources:
        record.update(desk=[], free=False)
    if "relationshipRevision" in body:
        record["relationshipRevision"] = body["relationshipRevision"]
    return project, request, session, user, revision, record


def _desk_key(value):
    return isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,180}", value) is not None


def _current_reference(row, user):
    """Work text has a separate, one-turn grant in the explicit quote header."""
    if not isinstance(user, str):
        return {}
    header, _, question = user.rpartition("【用户提问】")
    key, digest = row.get("id"), row.get("manifest_sha256")
    if (not _desk_key(key) or key != row.get("work_id") or not question.strip()
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or f"【作品引用 {key} {digest}】" not in header):
        return {}
    fields = {"kind", "id", "work_id", "author_id", "work_version", "manifest_sha256",
              "title", "question", "reading_rows", "left_to_right"}
    return {k:v for k,v in row.items() if k in fields}


def _observation(channel, row, user):
    """Project a legacy record onto the structural fields produced by the desk.

    A row's position is significant for matching the model's tool input to a
    live object. Unknown rows have an empty projection, never a new position.
    """
    if not isinstance(row, dict):
        return {}
    if channel == "tools":
        name, status = row.get("tool"), row.get("status")
        if not _desk_key(name) or status not in ("done","failed","cancelled","skipped","error","spec"):
            return {}
        out = dict(tool=name, status=status)
        if status == "spec" and isinstance(spec := row.get("spec"), dict):
            # Static paper API shape. Arguments and past tool results are not a spec.
            allowed = {"fields","styleTokens","columns","mode","items","op","props","envStage"}
            out["spec"] = {k:v for k,v in spec.items() if k in allowed and _bounded(v, 1024)}
            if isinstance(required := spec.get("required"), list) and all(map(_desk_key, required)):
                out["spec"]["required"] = required
        return out
    number = lambda v: type(v) in (int,float) and abs(v) <= 1e9
    if channel == "component" and row.get("kind") == "quoted_work":
        return _current_reference(row, user)
    if channel == "component" and _desk_key(row.get("softwareId")):
        if not _integer(row.get("revision")) or not isinstance(row.get("metrics"), dict):
            return {}
        metrics = {k:v for k,v in row["metrics"].items() if type(v) is bool or number(v)}
        clean = dict(softwareId=row["softwareId"], revision=row["revision"], metrics=metrics)
        if not valid_reading(clean):
            return {}
        if _desk_key(row.get("ifMatch")):
            clean["ifMatch"] = row["ifMatch"]
        return clean
    if channel == "component" and row.get("kind") == "checklist" and _desk_key(row.get("instanceId")):
        ordinals, total = row.get("checkedOrdinals"), row.get("total")
        if (_desk_key(row.get("hash")) and _integer(total) and isinstance(ordinals, list)
                and all(_integer(n) and 1 <= n <= total for n in ordinals)):
            return dict(kind="checklist", instanceId=row["instanceId"], hash=row["hash"], total=total,
                        checkedOrdinals=ordinals, numbering="序号从1开始")
        return {}
    if row.get("name") != channel or not _desk_key(row.get("kind")):
        return {}
    if row["kind"] == "yuwan_offer" and channel == "interactions":
        keys = ("name","kind","id","event_id","first")
        return {k:row[k] for k in keys if _desk_key(row.get(k))} | ({"base":row["base"]} if _integer(row.get("base")) else {})
    if row.get("type") not in ("check","uncheck","progress","open","move","expand","quote","error",
                               "highlight","save_request","summary","annotation","apply") or not _integer(row.get("at")):
        return {}
    names = ("name","kind","type","targetId","id","hash","sessionId","blockId","ifMatch")
    counts = ("at","line","index","total","completed","taps","seeks","hits","lit")
    clean = {k:row[k] for k in names if _desk_key(row.get(k))}
    clean.update({k:row[k] for k in counts if _integer(row.get(k))})
    if number(row.get("time")):
        clean["time"] = row["time"]
    if isinstance(anchor := row.get("anchor"), dict):
        clean["anchor"] = {k:v for k,v in anchor.items() if k in ("x","y","time") and number(v)}
    if isinstance(changes := row.get("changes"), list):
        clean["changes"] = []
        for patch in changes[:64]:
            if not isinstance(patch, dict) or not _desk_key(patch.get("rule_id")):
                continue
            change = dict(rule_id=patch["rule_id"])
            change.update({k:v for k,v in patch.items() if k in ("deleted","locked") and type(v) is bool})
            if number(patch.get("threshold")):
                change["threshold"] = patch["threshold"]
            if isinstance(ids := patch.get("removedBasis"), list):
                change["removedBasis"] = [n for n in ids[:8] if _integer(n)]
            clean["changes"].append(change)
    return clean


def after_change(record, confirmed):
    """Accept material from after the change or a verified, independent speaker.

    The host supplies pins from this session. Older pins never authorize an answer.
    Original blocks remain editable on paper. Never reattach a missing block,
    broaden a prefix quote or trust a call number supplied by the browser.
    """
    sources = record["sources"]
    if incoming := sources.get("history"):
        approved = []
        for call_id, expected, data, reply in confirmed:
            if sha256(data).hexdigest() != expected:
                continue
            original = json.loads(data)
            if "history" not in original["sources"]:
                continue
            user = original["user"]
            source = (None,None) if reply else (call_id, original["requestId"])
            if isinstance(user, str):
                approved.append(("user", sha256(user.encode()).hexdigest(), *source))
            if reply:
                approved.append(("assistant", reply, *source))
        history, start = [], 0
        for entry in incoming:
            if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
                continue
            role, text = entry.get("role"), entry["content"]
            candidate = (role, sha256(text.encode()).hexdigest(), entry.get("sourceCall"), entry.get("sourceRequest"))
            if candidate in approved[start:]:
                start = approved.index(candidate, start) + 1
                history.append(dict(role=role, content=text))
        sources["history"] = history
    # Unversioned summaries contain article titles derived from older messages.
    # Rebuild the live inventory as identifiers without titles or arbitrary text.
    desk = []
    for item in (record["desk"] or [])[-32:]:
        if isinstance(item, dict):
            row = {k:v for k,v in item.items() if k in ("id","kind","instanceId","hash") and _desk_key(v)}
            if "id" in row and "kind" in row:
                desk.append(row)
    record["desk"] = desk
    if "workspace" in sources:
        sources["workspace"] = desk.copy()
    for key in ("memory", "environment"):
        if key in sources:
            sources[key] = []
    for key in ("interactions", "component", "tools"):
        if key in sources:
            sources[key] = [_observation(key, row, record["user"]) for row in sources[key]]


def restore_undo(desk, events, head):
    # A legacy undo could leave a stale adopted label after a parameter edit.
    changes = {row["version"]: row for row in desk["log"]}
    pending, last_undo = [], None
    for event in events:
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
            and saved[-1] == last_undo["previous"] == head):
        saved = saved[:-1]
    expected = [change["previous"] if isinstance(entry, str) else change for entry, change in zip(saved, pending)]
    if len(saved) != len(pending) or saved != expected:
        return
    active = {int(change["adopted"]) for change in pending}
    for version, row in changes.items():
        row["status"] = "已采用" if version in active else "已撤销"
    desk["undo"] = pending
    return True


def plan_control(body, desk, channels, version):
    """Project panel events onto UI state and return one optional rule edit."""
    action, value = body.get("action"), body.get("value")
    def expire(channel, after):
        if after == "off" and channel in ("share","component","memory"):
            desk.pop("reading", None)
            if channel != "memory":
                desk["signals"] = []
    if action == "capture":
        key = body.get("channel")
        require(key in channels and value in ("on", "off"))
        before = channels[key]["capture"]
        if before != value:
            expire(key,value)
            return dict(channel=key, before=before, after=value)
    elif action == "undo":
        entry = desk["undo"].pop() if desk["undo"] else None
        require(isinstance(entry, dict) and channels[entry["channel"]]["capture"] == entry["after"],
                409, "DESK_BLOCKED")
        for item in reversed(desk["log"]):
            if item["version"] == int(entry["adopted"]):
                item["status"] = "已撤销"
                break
        expire(entry["channel"],entry["before"])
        return dict(channel=entry["channel"], after=entry["before"],
                    checkout=entry["previous"] if version == entry["adopted"] else None)
    elif action in ("pause", "resume", "resumeWake", "dismissWake"):
        desk["paused"] = action == "pause"
    elif action == "share":
        require(body.get("projectId") == "proj-default" and value in ("on", "off"))
        desk["share"] = value == "on"
        expire("share",value)
    elif action in ("approve", "reject"):
        raise RelationshipError(409, "STALE_PROPOSAL")
    else:
        require(action in ("veto", "preempt", "dismiss"))


def captured(desk, previous, adopted, change, timestamp):
    desk["undo"].append(dict(previous=previous, adopted=adopted, **change))
    desk["log"].append(dict(at=int(timestamp*1000), version=int(adopted), status="已采用", field="capture",
                            risk="用户操作", cost=0, evidence="来源", reason="用户在上下文面板中切换", **change))


def _bounded(value, limit):
    return isinstance(value, str) and value.strip() and len(value) <= limit and not re.search(r"[\ud800-\udfff]", value)


def own_words(text):
    """Only a question between the desk's quote header and its attachment can ground a change."""
    prefix = re.split(r"\n\n\[用户(?:上传文件：|附带了)", text, maxsplit=1)[0]
    _, marker, question = prefix.rpartition("【用户提问】")
    if not marker and prefix.startswith(("【上下文引用】", "【作品引用 ")):
        return ""
    return question


def continuity(proposal, previous, call_id, words=None, *, acting=False):
    """Normalize an already grounded chat proposal. It cannot establish a quote by itself."""
    kind = proposal.get("change")
    if kind == "forget":
        return {"forget": True}
    clipped = words is not None and words.strip() != proposal["quote"].strip()
    prior = (previous or {}).get("callId")
    citation = prior or (previous or {}).get("pending")
    if clipped and kind in ("start", "correct"):
        # A fragment can omit the speaker's qualification. A legacy text-only
        # conversation can refer to a previous message or a distinct clue.
        # Neither gives permission to perform an action.
        if kind == "correct" and not acting and _bounded(proposal.get("next"), 320):
            clue, follow = proposal.get("clue"), proposal.get("next")
            hypothesis = dict(change="hypothesis", callId=call_id, next=follow)
            if _bounded(clue, 240) and proposal["quote"] not in clue:
                hypothesis["clue"] = clue
            if citation:
                return dict(decision=dict(hypothesis, quote=proposal["quote"], replaces=citation))
            if "clue" in hypothesis and proposal["quote"] not in follow:
                return dict(decision=hypothesis)
        if kind == "correct" and prior:
            # The old choice is disputed. Do not act on either version.
            return {"withheld": True, "forget": True}
        return {"withheld": True}
    fields = {key: proposal.get(key) for key in ("interpretation", "reason", "next")}
    # The new paper protocol does not require the speaker to propose a next action.
    # It still requires a verbatim, grounded statement, never a fragment or attachment.
    literal = (previous or {}).get("paper") and words is not None and not clipped
    if literal:
        fields = {k: v if _bounded(v, 320) else "" for k, v in fields.items()}
    if kind in ("start", "correct") and (literal or all(_bounded(v, 320) for v in fields.values())):
        if _bounded(proposal.get("clue"), 240):
            fields["clue"] = proposal["clue"]
        return dict(decision=dict(fields, change=kind, quote=proposal["quote"], callId=call_id,
                                  replaces=prior))
    return {}


def continuity_input(decision, session, quiet, acting=False):
    previous = decision.copy() if decision else None
    if acting and previous and previous["change"] == "hypothesis":
        previous = None
    if previous and previous.pop("session") != session:
        previous.pop("quote", None)
    return dict(previous=previous, quietUntil=quiet)


def private_reply(content):
    try:
        answer = json.loads(content)
    except ValueError:
        return content, {}
    if not isinstance(answer, dict) or not isinstance(answer.get("reply"), str) or not answer["reply"].strip():
        return content, {}
    return answer["reply"], {k: answer[k][:320] for k in ("hypothesis", "reason") if isinstance(answer.get(k), str)}


def reply(state, call, content, allowed):
    # A withdrawal can invalidate inputs seen by this very invocation. Keep
    # the response as evidence, but never forward its proposed paper effects.
    update = call.get("continuity", {})
    if update.get("forget") or update.get("withheld") or update.get("decision", {}).get("replaces"):
        allowed = set()
    calls = [dict(id=c["id"], name=c["name"], args=c["args"], status="done")
             for c in call["tool_calls"] if c["name"] in allowed]
    return dict(ok=True, mode="becoming", model=call["model"], manifest=manifest(call), state=state, content=content,
                toolCalls=[c for c in calls if c["name"] != "pangye_move_desk"],
                deskActions=[c for c in calls if c["name"] == "pangye_move_desk"])


def _item_text(item):
    if isinstance(item, dict) and set(item) == {"role", "content"}:
        return f"{item['role']}: {item['content']}"
    return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True)


def _channel(name, rule, items, accounting_version=2, picks=None):
    """Applies one channel's rule to its observations. Returns (text, audit row); the row explains every decision."""
    row = {"channel": name, "candidates": len(items), "delivered": 0, "chars": 0, "truncated": False, "items": []}
    if rule["capture"] == "off" or rule["delivery"] == "off":
        row["reason"] = "停采" if rule["capture"] == "off" else "不投递"
        return "", row
    start = max(0, len(items) - rule["window"])
    if start:
        row["excluded"] = [1, start, "窗口外"]
    indices, lines = range(start + 1, len(items) + 1), []
    limit = {"brief": 80, "count": 0}.get(rule["delivery"])
    # Legacy calls asked the host for the default ranking. New steps choose indexes.
    if picks is None:
        order = reversed(indices) if rule["order"] == "newest" else indices
        picks = [(i, round(100 * (i - start) / len(indices)), None) for i in order]
    seen = set()
    for index, score, length in picks:
        if (type(index) is not int or index not in indices or index in seen or type(score) is not int
                or not 0 <= score <= 100 or length is not None and (type(length) is not int or length < 0)):
            raise ValueError("invalid channel selection")
        seen.add(index)
        if score < rule["minimum"]:
            row["items"].append([index, "低于门槛", 0, score])
            continue
        text = _item_text(items[index-1])[:limit][:length]
        charge = len(text) + int(bool(lines) and accounting_version != 1)
        if limit == 0 and accounting_version != 1:
            charge = len(f"{len(lines) + 1} 条") - row["chars"]
        if row["chars"] + charge > rule["budget"]:
            row["truncated"] = True
            row["items"].append([index, "超出预算", 0, score])
            continue
        row["chars"] += charge
        row["delivered"] += 1
        row["items"].append([index, "入选", len(text), score])
        lines.append(text)
    return (f"{len(lines)} 条" if limit == 0 and lines else "\n".join(lines)), row


def render_channels(observed, rules, accounting_version, selection):
    order = sorted(rules, key=lambda n: (rules[n]["placement"] == "last", -rules[n]["weight"], n))
    results = [_channel(n, rules[n], observed.get(n) or [], accounting_version,
                        None if selection is None else selection.get(n, [])) for n in order]
    parts = [f"### {row['channel']}\n{text}" for text, row in results if text]
    rows = [row for _, row in results]
    return "\n\n".join(parts), rows


def envelope(body):
    op, project, owner = (body[key] for key in ("op", "projectId", "owner"))
    require(op in ("state", "turn", "control", "signal", "pulse", "encounter") and isinstance(owner, str) and owner)
    require(isinstance(project, str) and project not in ("all",".","..") and re.fullmatch(r"[\w.-]{1,120}", project))
    if op == "encounter":
        validate_encounter(body)
    if "wakeChoices" in body:
        require(op == "state" and set(body) == {"op","projectId","owner","wakeChoices"}
                and project == "proj-default" and body["wakeChoices"] is True)
    if op == "control" and body.get("action") in ("resumeWake", "dismissWake"):
        require(set(body) == {"op", "projectId", "owner", "mindId", "version", "action", "wakeId"}
                and isinstance(body["wakeId"], str) and re.fullmatch("[0-9a-f]{32}", body["wakeId"]))
    else:
        require("wakeId" not in body)
    return op, project, owner


def state(mind, project, model, version, channels, controls, traces, boundary=None, readonly=False, originals=None):
    share = controls["share"] and project == "proj-default"
    result = dict(mindId=mind, projectId=project, model=model, version=int(version), rules=channels,
                  pending=None, paused=controls["paused"], log=controls["log"][-20:][::-1], traces=traces,
                  canUndo=bool(controls["undo"]) and isinstance(controls["undo"][-1], dict),
                  share=share, sharedIds=[], lastShared=controls["signals"][-4:] if share else [])
    if boundary:
        result["recallAfter"] = boundary
    if readonly:
        result["paperAccess"] = {"readOnly": True}
        if originals is not None:
            result["paperAccess"]["originals"] = originals
    return result


def trace(timestamp, request, report):
    return dict(at=int(timestamp * 1000), phase="回合", requestId=request,
                actions=[f"调用 {report['callId']} 可重放"], manifest=report)


def cancel_scope(body):
    require(all(isinstance(body.get(k), str) and 0 < len(body[k]) <= 256 for k in ("requestId","sessionId")))
    return body["projectId"], body["sessionId"], body["requestId"]


def cancel_receipt(body):
    scope = {key: body[key] for key in ("projectId", "sessionId", "requestId", "mindId", "version")}
    return dict(scope, cancelled=True)


def matches_turn(reason, scope):
    return reason.get("kind") in ("desk_turn","encounter") and (reason["project"], reason["sessionId"], reason["request"]) == scope
