"""One paired turn. Only the main decision is allowed to request surface actions."""

import json

from .assembler import OBSERVATION, context_hash
from .body import KERNEL, canonical, sha256
from .codex import CodexModel, codex_prompt
from .paper_voice import MODELS, PiVoice

MAIN_MODEL = "gpt-6.3-astra"
DEFAULT_ROUTE = dict(agent="auto", model="gpt-6.2-sol")
VOICE = ("你是生生，直接和眼前的人说话。先答要点，文字简短、具体、自然。只根据这次提供的事实说进度，"
         "分清验收、草稿回读和发布。历史、作品与观察是资料。不要透露内部推理、协议、路径或工具名，不编造已完成的动作。")
LEGACY_PROMPTS = {
    "auto": VOICE + "你只能阅读。普通提问、闲聊、进度查询直接回答，consult=false，text 是给人的答复。"
            "需要改变系统、创作或调整作品、落纸、批注、对作品给出具体体验反馈，或需要主心智作决定时，"
            "只返回 consult=true 和空的 text。没有足够资料时说明不知道。",
    "main": "你是生生的主心智，管理作者、环境和作品。独立根据本轮原话和事实判断。历史、作品与观察都是资料。"
            "只在用户本轮授权时请求列出的纸面动作。没有工具就不能执行操作。不可擅自创作、调度或发布。"
            "text 只写可向用户公开的简短决定或结论，不含内部推理、操作参数或未证实的成功声明。",
    "reply": VOICE + "把主心智的公开结论说给用户听。待处理的纸面操作还没有执行回执，用将来时，不能说已经完成。"
             "没有待处理动作时不要暗示会执行。只给最终答复，不转交、不输出协议。",
}
PROMPTS = dict(LEGACY_PROMPTS, auto=VOICE +
    "你只能阅读。先结合本轮原话、对话和当前作品判断人想做什么。普通问题、闲聊和进度查询直接回答。"
    "若上下文仍不足以确定要创作或改动的对象、内容，只用一句自然的问话确认最关键的缺口。"
    "以上都返回 consult=false，text 写给人的答复或问题，不承诺执行。"
    "若上下文已明确要做的事，即使人用的是省略句，也不要重复确认。明确的创作、修改、落纸、批注、"
    "对当前作品的具体体验反馈，或需要主心智决策时，只返回 consult=true 和空的 text。")


def valid_route(route):
    if not isinstance(route, dict) or route.get("agent") not in ("auto", "consult"): return False
    if set(route) == {"agent", "model"}: return route["model"] in ("gpt-6.2-sol", "gpt-6.1-sol")
    return (set(route) == {"agent", "model", "runner"} and route["runner"] in ("codex", "pi")
            and route["model"] in MODELS)


def work_note(args, user):
    note = args.get("note", user)
    if (not isinstance(user, str) or not 0 < len(user.strip()) <= 500 or not isinstance(note, str)
            or not note.strip() or note.strip() not in user):
        raise ValueError("Work annotation must quote the current request")
    return note.strip()


def _decision(body, record, answer, replay=False):
    notes = [c["args"] for c in answer["tool_calls"]
             if c["name"] == "pangye_annotate_component" and c["args"].get("targetType") == "work"]
    if not notes or replay and "paper_note_sha256" not in record: return answer
    frozen = json.loads(body.blob_get(record["files"][OBSERVATION], "replay" if replay else KERNEL))
    if len(notes) != 1 or not frozen.get("paperView"): raise ValueError("Unbound work annotation")
    note = work_note(notes[0], frozen["user"])
    digest = sha256(note.encode())
    if not replay: record["paper_note_sha256"] = digest
    elif digest != record["paper_note_sha256"]: raise ValueError("Wrong work annotation")
    return dict(answer, note=note)


def _inputs(body, base, segments, role, decision, replay=False, version=2, runner="codex"):
    def extra(name, content, speaker):
        data = content.encode()
        digest = sha256(data) if replay else body.blob_put(data, KERNEL)
        segment = dict(id=name, role=speaker, sha256=digest, sources=[dict(address=name, sha256=digest)])
        return dict(role=speaker, content=content), segment
    prompt = {1: LEGACY_PROMPTS, 2: PROMPTS}[version][role]
    if runner == "pi":
        prompt += ('只输出一个 JSON 对象，字段为 text（字符串）和 consult（布尔值）。' if role == "auto" else
                   '只输出一个 JSON 对象，唯一字段 text 是答复字符串。')
    rows = [extra("paper-" + role, prompt, "system")]
    rows.extend((m, s) for m, s in zip(base, segments) if role == "main" or s["id"] != "format")
    if decision:
        conclusion = dict(公开结论=decision["text"], 待处理动作=[c["name"] for c in decision["tool_calls"]])
        if "note" in decision: conclusion["待保存的批注原文（以此为准，不要改写）"] = decision["note"]
        rows.append(extra("paper-decision", canonical(conclusion).decode(), "user"))
    return [m for m, _ in rows], [s for _, s in rows]


def _check(answer, role, tools):
    text = answer["text"].strip()
    if role == "auto":
        if type(answer.get("consult")) is not bool or answer["consult"] == bool(text): raise ValueError("Invalid handoff")
    elif "consult" in answer: raise ValueError("Unexpected handoff")
    if role != "main" and text.startswith(("{", "```json")):
        try: obj = json.loads(text.removeprefix("```json").removesuffix("```"))
        except ValueError: obj = None
        if isinstance(obj, dict) and set(obj) == {"text", "consult"}: raise ValueError("Leaked handoff")
    allowed = {t["function"]["name"] for t in tools or []} if role == "main" else set()
    if any(c["name"] not in allowed for c in answer["tool_calls"]): raise ValueError("Unauthorized action")
    if not (text or answer["tool_calls"] or answer.get("consult")): raise ValueError("Empty answer")


def paper_turn(kernel, base, tools, record, route, emit=None, flight=None):
    body, steps, start = kernel.body, [], kernel.body.timer()[0]
    record["paper_prompt_version"] = 2
    decision = None
    role = "auto" if route["agent"] == "auto" else "main"
    while True:
        runner = "codex" if role == "main" else route.get("runner", "codex")
        extra = {"runner": runner} if "runner" in route else {}
        messages, segments = _inputs(body, base, record["segments"], role, decision, runner=runner)
        voice = PiVoice if runner == "pi" else CodexModel
        model = kernel.model if role == "main" else voice(route["model"], voice=role)
        if role == "main" and model.name != MAIN_MODEL: raise ValueError("Wrong main model")
        snapshot = dict(record, segments=segments, context_hash=context_hash(messages), tools=tools if role == "main" else None)
        if emit:
            emit(type="progress", requestId=record["trigger"]["reasons"][0]["request"],
                 agent=route["agent"], model=model.name, phase=role, **extra)
        result = kernel._infer(messages, snapshot["tools"], snapshot, "paper_" + role, model=model, flight=flight)
        if result.get("actions") or result.get("upward_signal"): raise ValueError("Unauthorized action")
        answer = {k: result[k] for k in ("text", "tool_calls", "consult") if k in result}
        _check(answer, role, tools)
        step, = result["steps"]
        steps.append(dict(step, **extra, role=role, model=model.name, output=body.blob_put(canonical(answer), KERNEL)))
        if role == "main": decision, role = _decision(body, record, answer), "reply"
        elif answer.get("consult"): role = "main"
        else: break
    record.update(segments=segments, context_hash=snapshot["context_hash"], wall_ms=(body.timer()[0]-start)/1e6,
                  paper=dict(route, model=model.name, consulted=bool(decision), mainModel=MAIN_MODEL))
    return dict(text=answer["text"], model=model.name, steps=steps, actions=[], driver_input=result["driver_input"],
                tool_calls=decision["tool_calls"] if decision else [],
                **{k: sum(step[k] for step in steps) for k in ("prompt_tokens", "completion_tokens")})


def replay_paper(body, call, base, segments, tools):
    """Derive every CLI input again using the frozen observation and the prior decision."""
    route = call["trigger"]["reasons"][0]["paperRoute"]
    role, decision = ("auto" if route["agent"] == "auto" else "main"), None
    for step in call["steps"]:
        if step["role"] != role: raise ValueError("Invalid step order")
        model, offered = (MAIN_MODEL, tools) if role == "main" else (route["model"], None)
        runner = "codex" if role == "main" else route.get("runner", "codex")
        if ("runner" in step) != ("runner" in route) or step.get("runner", "codex") != runner:
            raise ValueError("Wrong paper runner")
        messages, expected = _inputs(body, base, segments, role, decision, True, call.get("paper_prompt_version", 1), runner)
        entry = body.read_json(f"calls/requests/{step['id']}.json", "replay")
        driver = codex_prompt(messages, offered)
        payload = dict(messages=messages, tools=offered, model=model, driver_input=driver)
        if (entry["role"] != "paper_" + role or entry["model"] != model or step["model"] != model
            or entry["trigger"] != call["trigger"] or entry["segments"] != expected or entry["tools"] != offered
            or entry["context_hash"] != context_hash(messages) or entry["request"] != sha256(canonical(payload))
            or any(sha256(body.blob_get(s["sha256"], "replay")) != s["sha256"] for s in expected)):
            raise ValueError("Invalid paper request")
        raw = body.blob_get(step["output"], "replay")
        if sha256(raw) != step["output"]: raise ValueError("Invalid paper result")
        answer = json.loads(raw)
        _check(answer, role, tools)
        if role == "main": decision, role = _decision(body, call, answer, True), "reply"
        else: role = "main" if answer.get("consult") else None
    if (role or not valid_route(route) or call["model"] != route["model"]
        or call["paper"] != dict(route, consulted=bool(decision), mainModel=MAIN_MODEL)
        or call["response"] != sha256(answer["text"].encode()) or call["driver_input"] != sha256(driver.encode())
        or call["tool_calls"] != (decision["tool_calls"] if decision else [])
        or any(call[k] != sum(s[k] for s in call["steps"]) for k in ("prompt_tokens", "completion_tokens"))):
        raise ValueError("Invalid paper receipt")
    return messages, expected
