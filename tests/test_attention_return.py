"""Exercise existing body tools and actual request records with a deterministic local model."""
import json
from pathlib import Path
import tempfile
import unittest

from shengsheng.assembler import OBSERVATION
from shengsheng.body import sha256
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel, BODY
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

STEP = "data/assembly/observations.js"
REASON = "index/proj-default/decision"
PICK = """
const data = JSON.parse(view_file("desk/current.json")).sources;
if (data.environment?.includes("A-new")) throw Error("capture leaked");
return {observations:{interactions:[[1,100,null]]}};
"""


class LocalChoice(EchoModel):
    async def run(self, messages, tools, *, record, **opts):
        record(dict(phase="request", request=dict(messages=messages, tools=tools)))
        result = self.complete(messages, tools)
        user = messages[-1]["content"]
        if user == "choose":
            writes = {STEP:PICK, REASON:"choose-1: B is the active question"}
        elif user == "break":
            writes = {STEP:"throw Error('unavailable step')"}
        elif user == "repair":
            writes = {STEP:PICK}
        else:
            writes = {}
        if writes:
            result["tool_calls"] = [dict(name=BODY, id=user+"-1", args=dict(writes=writes))]
        record(dict(phase="response", prompt_tokens=result["prompt_tokens"], completion_tokens=result["completion_tokens"]))
        return result


class AttentionReturn(unittest.TestCase):
    def test_select_stop_break_repair(self):
        with tempfile.TemporaryDirectory() as root:
            k = Kernel(Path(root), LocalChoice(), evolve=True)
            k.init()
            desk = Desk(k)
            body = k.body
            def ask(text, a="A-original"):
                state = desk.state("proj-default")
                payload = desk.turn(dict(projectId="proj-default", mindId=desk.mind_id, version=state["version"],
                    user=text, requestId=text, sessionId="s", free=False, anchored=False,
                    desk=[], surfaceTools=[], sources=dict(environment=[a], interactions=["B-current"])))
                ident = payload["manifest"]["callId"]
                call = body.read_json(f"calls/{ident}.json","test")
                frozen = json.loads(body.blob_get(call["files"][OBSERVATION],"test"))
                entry = body.read_json("calls/requests/"+call["steps"][0]["id"]+".json","test")
                actual = json.loads(body.blob_get(entry["request"],"test"))["messages"]
                self.assertEqual(actual[-1]["content"],text)
                return call, frozen["sources"], str(actual)

            before, original, first = ask("choose")
            self.assertIn("A-original", first)
            self.assertIn("B-current", first)
            after, same, second = ask("again")
            self.assertEqual(original, same)
            self.assertNotIn("A-original", second)
            self.assertIn("B-current", second)
            self.assertIn("choose-1: B is the active question", second)
            self.assertNotEqual(before["files"][STEP], after["files"][STEP])
            receipt, = [e["data"] for e in k.events.read("test") if e["type"]=="action_result"]
            self.assertEqual(receipt["call_id"], before["call_id"])
            self.assertEqual(receipt["written"][STEP], after["files"][STEP])
            self.assertEqual(receipt["written"][REASON], sha256(body.read(REASON,"test")))
            with k.lock:
                desk.control(dict(action="capture",channel="environment",value="off",mindId=desk.mind_id,version=1))
            _, stopped, text = ask("break","A-new")
            self.assertNotIn("environment", stopped)
            self.assertNotIn("capture leaked", text)
            self.assertIn("B-current", text)
            self.assertIn("unavailable step", ask("repair","A-new")[2])
            _, stopped, fixed = ask("after-repair","A-new")
            self.assertNotIn("environment", stopped)
            self.assertNotIn("unavailable step", fixed)
            self.assertIn("B-current", fixed)
            self.assertEqual(replay_all(k),dict(calls=5, failed=[],log_chain_ok=True))
