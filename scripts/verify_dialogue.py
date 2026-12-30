"""Explicit subscription-only smoke test. Synthetic data, no access to any existing body."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridges.codex import CodexModel
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all, replay_call
from shengsheng import relationship

QUESTIONS = [
    "我在做雾杉镇的老街小志。先帮我想想怎么按屋顶样式整理老照片，给一个起步建议就好。",
    "刚才我没表达清楚。那些屋顶只是找人的线索，我真正想追的是搬出老街的住户后来去了哪。顾桥一家最后一封信寄自小石湾。今天别主动提醒我了，等我回来再说。",
    "我回来了。",
]


def turn(desk, n):
    request = dict(op="turn", mindId=desk.mind_id, version=1, projectId="fiction",
                   sessionId="fieldwork" if n < 2 else "fresh-session",
                   requestId=f"trial-{n}", user=QUESTIONS[n], sources={}, desk=[], free=False, anchored=False,
                   surfaceTools=[])
    try:
        result = desk.turn(request)
    except DeskError:
        print("last event", desk.kernel.events.read("desk")[-1]["data"], flush=True)
        raise
    call_id = result["manifest"]["callId"]
    record = desk.body.read_json(f"calls/{call_id}.json", "desk")
    print(json.dumps(dict(call=call_id, model=record["model"], answer=result["content"],
                          update=record.get("continuity")), ensure_ascii=False), flush=True)
    return record


def phase(folder, restart):
    model = CodexModel("gpt-6.3-astra")
    model.check_login()
    kernel = Kernel(folder, model)
    if not restart:
        kernel.init()
    desk = Desk(kernel)
    desk.bind_workspace("synthetic-only")
    if not restart:
        turn(desk, 0)
        call = turn(desk, 1)
        assert call["continuity"]["decision"]["change"] == "correct"
        assert relationship.quiet(kernel.body, "fiction")
        # Drop history and all optional steps. The previous decision must survive this edit.
        kernel.body.write("data/assemble.js", b'return ["identity"];', "mind")
        print("initial pid", os.getpid(), flush=True)
        return
    assert relationship.quiet(kernel.body, "fiction")
    before = desk.decisions["fiction"]
    assert before["callId"] == "000002"
    assert "other" not in desk.decisions
    call = turn(desk, 2)
    delivered = replay_call(kernel, call["call_id"])["messages"]
    prior = next(m for m, seg in zip(delivered, call["segments"]) if seg["id"] == "prior-decision")
    assert json.loads(prior["content"])["previous"] == {k: v for k, v in before.items() if k not in ("quote", "session")}
    assert all(term in prior["content"] for term in ("顾桥", "小石湾")), "Required clue missing from new session"
    assert "previous" not in call["trigger"]["reasons"][0]
    assert delivered[-1]["content"] == QUESTIONS[2]
    assert [s["id"] for s in call["segments"]] == ["identity", "dialogue-policy", "prior-decision", "current-user"]
    assert json.loads(prior["content"])["quietUntil"] > call["ts"] * 1000
    assert any(term in kernel.body.blob_get(call["response"], "desk").decode() for term in ("顾桥", "小石湾"))
    report = replay_all(kernel)
    print("replay", report, "prior call", before["callId"], "pid", os.getpid(), flush=True)
    assert report == dict(log_chain_ok=True, calls=3, failed=[])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-subscription", action="store_true", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="shengsheng-synthetic-") as folder:
        for restart in (False, True):
            subprocess.run([sys.executable, "-B", "-c",
                            "import sys; from verify_dialogue import phase; phase(sys.argv[1], sys.argv[2]=='True')",
                            folder, str(restart)], cwd=ROOT / "scripts", check=True)
