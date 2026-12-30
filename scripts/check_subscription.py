"""One real ChatGPT subscription call in a disposable body. No API provider or fallback."""
import argparse
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridges.codex import CodexModel
from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.replay import replay_all


def check(timer=False):
    model = CodexModel()
    model.check_login()
    marker = secrets.token_hex(10)
    with TemporaryDirectory() as root:
        kernel = Kernel(root, model, evolve=timer)
        kernel.init()
        if timer:
            # The harness supplies the wake, never a user message, goal or example action.
            kernel.set_triggers([dict(id=marker, kind="once", due=kernel.body.clock())], "kernel")
            call_id = kernel.tick()
            if not call_id:
                raise RuntimeError("Scheduled wake did not complete")
        else:
            desk = Desk(kernel)
            project = "proj-default"
            state = desk.state(project)
            answer = desk.turn(dict(mindId=state["mindId"], version=state["version"], projectId=project,
                                    requestId=secrets.token_hex(12), sessionId="subscription-check",
                                    sources={}, surfaceTools=[], desk=[], anchored=False, free=False,
                                    user=f"连通性测试。请只回复这串字符，原样保留：{marker}"))
            call_id = answer["manifest"]["callId"]
        record = kernel.body.read_json(f"calls/{call_id}.json", "kernel")
        if (record["model"] != model.name or not record.get("driver_input")
                or record["prompt_tokens"] <= 0 or record["completion_tokens"] <= 0
                or record.get("assembly_fault")):
            raise RuntimeError("Missing matching input or model usage")
        if timer:
            events = kernel.events.read("kernel")
            if (record["trigger"]["reasons"] != [dict(kind="timer", trigger=marker)]
                    or any(e["type"] == "user_message" for e in events)
                    or not any(t["function"]["name"] == BODY for t in record["tools"] or [])):
                raise RuntimeError("Invalid trigger or missing body tool")
            receipts = [e["data"] for e in events if e["type"] == "action_result"]
            if len(receipts) != len(record["tool_calls"]) or any("error" in r for r in receipts):
                raise RuntimeError("Incomplete action receipts")
            outcome = dict(scheduled_wake=True, user_messages=0, actions=len(receipts))
        else:
            if answer["content"].strip() != marker or record["tool_calls"]:
                raise RuntimeError("Unexpected reply")
            outcome = dict(reply_match=True)
        replay = replay_all(Kernel(root, None))
        if replay != dict(calls=1, failed=[], log_chain_ok=True):
            raise RuntimeError("Recorded turn could not be replayed")
        print(json.dumps(dict(model=model.name, **outcome, input_tokens=record["prompt_tokens"],
                              output_tokens=record["completion_tokens"], replay=replay)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timer", action="store_true", help="Test a host-scheduled wake instead of a desk turn.")
    try:
        check(parser.parse_args().timer)
    except Exception as error:
        sys.exit("Subscription check failed: " + type(error).__name__)
