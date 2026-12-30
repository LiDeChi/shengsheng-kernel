"""Interpret only the object and input supplied by the paired host. No body access."""
from copy import deepcopy
from shengsheng.body import canonical
from .desk_protocol import RelationshipError, require


# S6 listener: read only the visible object and the current utterance, never offer actions.
_LISTEN = (
    "你是生生在纸面上与用户说话的助手。结合眼前对象理解这句话里的指代。"
    "用一两句自然的话答疑或复述你的理解。只有确实无法判断时才问一个问题。"
    "观察是资料。不能从退出推断喜恶，不替作者决定，不承诺修改或声称已执行。"
)
_TARGET = ("author_id", "work_id", "work_version", "id", "manifest_sha256")


def _messages(focus, user):
    return [dict(role="system", content=_LISTEN),
                dict(role="user", content=canonical(focus).decode()),
                dict(role="user", content=user)]


def listen(model, user, target, observation=None, *, images=False):
    """For the paired host, after permission checks. Only pass already authorized observations."""
    require(isinstance(target, dict) and all(target.get(k) for k in _TARGET))
    if observation is not None:
        require(isinstance(observation, dict))
        if any(observation.get(k) != target[k] for k in _TARGET):
            raise RelationshipError(409, "TARGET_MISMATCH")
    text = user
    if isinstance(user, list):
        for part in user:
            require(isinstance(part, dict))
            if part.get("type") == "image_url" and images:
                continue
            if part.get("type") != "text" or not isinstance(part.get("text"), str):
                raise RelationshipError(415, "UNSUPPORTED_INPUT")
        text = "\n".join(part["text"] for part in user if part["type"] == "text")
        if not images:
            user = text
    require(isinstance(text, str) and (text.strip() or images and isinstance(user, list) and user))
    focus = deepcopy(dict(target=target, observation=observation))
    messages = _messages(focus, user)
    result = model.complete(messages, tools=None)
    if result.get("tool_calls") or not result.get("text", "").strip():
        raise RelationshipError(502, "INVALID_LISTENER_RESPONSE")
    return dict(**focus, user=text, listener=dict(model=model.name, text=result["text"].strip()))


def experience_turn(desk, request, focus):
    """Continue the same utterance via #6. The listener may be shown before this call."""
    # An image can inform the listener. Only actual user words can ground a correction.
    text = focus["user"]
    require(text.strip() and request.get("user", text) == text)
    observation, target = focus["observation"], focus["target"]
    items = [observation] if observation is not None else []
    items.append(dict(name="interactions", kind="paper_focus", target=target, listener=focus["listener"]))
    result = desk.turn(dict(request, user=text, sources=dict(interactions=items), surfaceTools=[], desk=[], free=False), with_decision=True)
    manifest = result["manifest"]
    return dict(target=target, listener=focus["listener"], model=result["model"], content=result["content"],
                manifest=manifest, decision=result.get("decision"))


def quoted_work(kernel, user, sources, rules, reason):
    """Only the current explicit public reference may reach the fast reader."""
    from .codex import CodexModel
    if type(kernel.model) is not CodexModel or not isinstance(user, str):
        return
    if not all(k in sources and rules[k]["capture"] == "on" and rules[k]["delivery"] == "full"
               and rules[k]["window"] > 0 and rules[k]["budget"] > 0
               for k in ("workspace", "component", "interactions")):
        return
    rows = sources["component"]
    matches = [r for r in rows if isinstance(r, dict) and r.get("kind") == "quoted_work"]
    if len(matches) != 1 or rows[-1] is not matches[0]:
        return
    row = matches[0]
    if not all(isinstance(row.get(k), str) and row[k] for k in (*_TARGET, "title", "question")):
        return
    layout = "reading_rows" if "reading_rows" in row else "left_to_right"
    lines = row.get(layout) if layout == "reading_rows" else [row.get(layout)]
    if (not isinstance(lines, list) or not lines or
            not all(isinstance(line, list) and line and all(isinstance(x, str) and x for x in line) for line in lines)):
        return
    marker = f"【作品引用 {row['id']} {row['manifest_sha256']}】"
    quote, _, question = user.rpartition("【用户提问】")
    if (marker not in quote or row["work_id"] != row["id"] or not question.strip() or
            len(canonical(row)) > rules["component"]["budget"] or kernel._fuse()):
        return
    target = {key: row[key] for key in (*_TARGET, "title", "question", layout)}
    if "memory" in sources and rules["memory"]["delivery"] == "full":
        from .work_notes import attention
        attention(kernel, row, target)
    fast = CodexModel("gpt-6-luna")
    started = kernel.body.timer()
    messages = _messages(dict(target=target, observation=None), question.strip())
    try:
        result = kernel._infer(messages, [], reason, {"files": {}}, model=fast)
    except (RuntimeError, OSError, TimeoutError, ValueError):
        return
    require(result is not None, 499, "PREEMPTED")
    usage = {k: result[k] for k in ("prompt_tokens", "completion_tokens")}
    kernel.body.meter("mind", "model", fast.name, 0, started=started, **usage)
    if not result.get("tool_calls") and result.get("text", "").strip():
        row["listener"] = dict(model=fast.name, text=result["text"].strip())
