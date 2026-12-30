"""Owner-approved, edition-scoped handoff on a local paired desk."""
import json
import os
from pathlib import Path
import re
import threading

from shengsheng.body import canonical, sha256
from shengsheng.sandbox import run_author_script, SandboxFault
from .desk_protocol import require

_jobs = set()
_serial = threading.Lock()


def _library():
    base = os.environ.get("SHENGSHENG_STUDIO")
    if not base:
        return {}
    path = Path(base) / "library.json"
    require(path.is_file() and not path.is_symlink() and not path.stat().st_mode & 0o077, 403, "LOCAL_ONLY")
    return {item["id"]: item for item in json.loads(path.read_bytes())}


def _path(work):
    return "desk/notes/" + work["id"] + ".json"


def _granted(desk, rules):
    return not desk._desk_state()["paused"] and all(
        rules[key]["capture"] == "on" and rules[key]["delivery"] == "full" and rules[key]["window"] > 0
        and rules[key]["budget"] > 0 for key in ("component", "interactions", "workspace", "memory"))


def _current(desk, work):
    saved = desk.body.read_json(_path(work), "desk", default={})
    decision = desk.decisions.get("proj-default")
    if decision and decision["callId"] != saved.get("callId"):
        call = desk.body.read_json("calls/" + decision["callId"] + ".json", "desk")
        digest = call["files"].get("desk/current.json")
        if digest:
            raw = desk.body.blob_get(digest, "desk")
            require(sha256(raw) == digest)
            obs = json.loads(raw)
            text = obs.get("user")
            marker = f"【作品引用 {work['id']} {work['digest']}】"
            if isinstance(text, str) and marker in text.partition("【用户提问】")[0]:
                return dict(callId=decision["callId"], status="ready",
                            summary=decision["interpretation"], answer="")
    return saved or dict(callId="", status="empty", summary="", answer="")


def _ask(root, actor, prompt, material):
    from .codex import CodexModel
    from shengsheng.kernel import Kernel
    from shengsheng.replay import replay_call
    k = Kernel(root / actor, CodexModel(), exclusive=True)
    with k.body.writer:
        ref = k.wake([dict(kind="commission", actor=actor, text=prompt, materials=material)])
        if not ref or not replay_call(k, ref)["derived_ok"]:
            raise ValueError("no replayable response")
        raw = k.body.read(f"outbox/{ref}.txt", "desk").decode().strip()
        return ref, json.loads(raw.removeprefix("```json").removesuffix("```"))


def _indices(code, lines, body):
    allowed = [s for line in lines for s in line]
    result = run_author_script("return {indices:(()=>{"+code+"\n})()}", {"labels": allowed}, body)["indices"]
    if not isinstance(result, list) or not result or any(type(x) is not int or not 0 <= x < len(allowed) for x in result):
        raise ValueError("no valid selection")
    return [allowed[i] for i in dict.fromkeys(result)]


def attention(kernel, row, target):
    """Apply only a currently authorized rule to this edition's public labels."""
    if not re.fullmatch(r"work-[0-9a-f]{16}", row["id"]):
        return
    note = kernel.body.read_json(_path(row), "desk", default={})
    if (note.get("status") != "answered" or note.get("digest") != row["manifest_sha256"]
            or not note.get("program")):
        return
    try:
        chosen = _indices(note["program"], row.get("reading_rows") or [row["left_to_right"]], kernel.body)
    except (SandboxFault, ValueError, TypeError, KeyError):
        row["attention_error"] = "选材未成功，保留原画面"
        return
    row["attention"] = target["attention"] = dict(labels=chosen, source=note["callId"], reason=note["reason"])


def _deliver(desk, work, note, version, key):
    root = Path(os.environ["SHENGSHENG_STUDIO"]) / "world"

    def active():
        current, params = desk._channels()
        return (int(current) == version and _granted(desk, params["channels"])
                and _current(desk, work)["callId"] == note["callId"]
                and desk.body.read_json(_path(work), "desk")["status"] == "thinking")

    def finish(**update):
        with desk.lock:
            if active():
                desk.body.write_json(_path(work), dict(note, **update), "desk")

    try:
        with _serial:
            with desk.lock:
                if not active():
                    return
            share = dict(work=work, approved_observation=note["summary"])
            ref, relay = _ask(root,"mind",
                "你是生生。这是用户确认可转达的本次理解。只有这一条观察可以考虑交给作者，你自主决定是否值得转达。"
                "不得暴露身份，不把退出解释成好恶，不替作者决定。为自己判断以后遇到新的图中文字该先看什么，"
                "可选择写一个简短纯 JS 函数体，输入 signal.labels 是当前作品公开文字数组，只返回需要留意的从零开始的下标数组。"
                "不要写死作品名或对白，不能访问文件、网络或时钟。也可不写。只回 JSON {forward:布尔,reason:短中文说明,program:字符串}。",share)
            if relay.get("forward") is not True:
                finish(status="withheld", answer=str(relay["reason"])[:600], mindCall=ref)
                return
            with desk.lock:
                if not active():
                    return
            author_ref, choice = _ask(root,work["actor"],
                "你是这件作品的作者。收到一条经允许转达的匿名观察。你可以拒绝、维持做法或调整今后的选择。"
                "请用自己的口吻给出决定与依据，并说明下一次你愿意实际怎样试。不要声称已经改稿。"
                "只回 JSON {reply:给体验者的短答复,action:下一次的具体选择}。",share)
            reply = choice["reply"].strip() + "\n" + choice["action"].strip()
            code = relay.get("program")
            finish(status="answered",answer=reply[:1600],mindCall=ref,authorCall=author_ref,
                   reason=str(relay["reason"])[:320],program=code if isinstance(code,str) and len(code)<=1500 else "")
    except Exception as exc:
        finish(status="failed",failure=type(exc).__name__)
    finally:
        with desk.lock:
            _jobs.discard(key)


def work_note(desk, body):
    from .codex import CodexModel
    require(set(body) == {"op","projectId","owner","mindId","version","action","workId","digest","callId"})
    require(body["projectId"] == "proj-default" and type(desk.kernel.model) is CodexModel,403,"LOCAL_ONLY")
    action = body["action"]
    require(action in ("read","share","withdraw"))
    work = _library().get(body["workId"])
    require(work and work["digest"] == body["digest"] and work["actor"] in ("A","B","game","music"),409,"TARGET_MISMATCH")
    with desk.lock:
        desk.bind_workspace(body["owner"])
        _, params = desk._channels(body)
        if action != "withdraw":
            require(_granted(desk,params["channels"]),403,"NOT_CAPTURED")
        note = _current(desk,work)
        key = (desk.body.root,work["id"],note["callId"])
        require(body["callId"] == "" if action == "read" else note["callId"] and body["callId"] == note["callId"],409,"STALE_VERSION")
        if note["status"] == "thinking" and key not in _jobs:
            note = dict(note,status="failed")
        if action == "withdraw":
            note = dict(callId=note["callId"],status="withdrawn",summary="",answer="")
            desk.body.write_json(_path(work),note,"desk")
        elif action == "share" and note["status"] == "ready":
            note = dict(note,status="thinking",digest=work["digest"])
            desk.body.write_json(_path(work),note,"desk")
            _jobs.add(key)
            threading.Thread(target=_deliver,args=(desk,work,note,body["version"],key),daemon=True).start()
        return dict(workId=work["id"],digest=work["digest"],
                    **{k:note[k] for k in ("callId","status","summary","answer")})
