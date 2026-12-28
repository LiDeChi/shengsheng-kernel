"""One public display decision from the paired main mind. No desk turn or tools."""
import json

from shengsheng.codex import CodexModel
from shengsheng.paper import MAIN_MODEL


def facts(observation, genres):
    counts = {kind: genres.count(kind) for kind in ("movie", "game", "music") if kind in genres}
    if (not counts or sum(counts.values()) != len(genres) or not isinstance(observation, dict)
            or set(observation) != {"width", "height", "author", "environment", "featured", "reducedMotion"}
            or type(observation["reducedMotion"]) is not bool
            or not isinstance(featured := observation["featured"], dict) or featured.keys() != counts.keys()
            or any(type(n) is not int or n not in range(64, 8193, 64)
                   for n in (observation["width"], observation["height"]))
            or any(type(n) is not int or n not in range(0, 101, 5)
                   for n in (observation["author"], observation["environment"], *featured.values()))):
        raise ValueError("Invalid paper observation")
    return dict(observation, counts=counts)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Repeated decision field")
    return dict(pairs)


def decide(kernel, observation, genres):
    state = facts(observation, genres)
    prompt = ("你是生生的主心智。请独立判断这张纸是否便于阅读与体验，权衡留白与可见内容。"
              "width、height 是当前可见区域的像素分档，author、environment、featured 分别是作者、环境、"
              "各体裁首件作品卡可见面积的百分比分档，counts 是各体裁总数。当前无人操作。"
              "你只能选 keep 保持现状，或 compact 试着缩小区块的纵向间距。页面将自行实测，可撤销。"
              "text 只填一个 JSON 对象，字段 basis 是一句可公开的观察和依据（80 字内），action 是选项。"
              "不猜测读者意图，不预报测量结果，不给出内部推理。")
    messages = [dict(role="system", content=prompt), dict(role="user", content=json.dumps(state, sort_keys=True))]
    with kernel.lock:
        if (not kernel.paired or not kernel.paired.studio_paper or type(kernel.model) is not CodexModel
                or kernel.model.name != MAIN_MODEL or kernel.model.voice or kernel.running):
            raise ValueError("Main mind unavailable")
        result = kernel._infer(messages, None, {}, "paper_check")
    if result["tool_calls"] or result["actions"] or result.get("upward_signal") or result["model"] != MAIN_MODEL:
        raise ValueError("Invalid paper response")
    choice = json.loads(result["text"], object_pairs_hook=_unique)
    if (not isinstance(choice, dict) or set(choice) != {"action", "basis"}
            or choice["action"] not in ("keep", "compact") or not isinstance(basis := choice["basis"], str)
            or not 0 < len(basis.strip()) <= 80 or not basis.isprintable()):
        raise ValueError("Invalid paper decision")
    return dict(choice, model=MAIN_MODEL)
