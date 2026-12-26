import http.client
import json
import os
import stat
import tempfile
import threading
import unittest

from shengsheng.assembler import _channel
from shengsheng.rules import RuleError
from shengsheng.desk import make_server, write_link
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

TOOL = {"type": "function", "function": {"name": "pangye_create_component", "parameters": {"type": "object"}}}


class ToolModel(EchoModel):
    """Calls every tool it is offered, plus one it was not offered."""

    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        self.tools = tools
        names = [t["function"]["name"] for t in tools or []] + ["not_offered"]
        result["tool_calls"] = [{"id": f"c{i}", "name": n, "args": {"kind": "game"}} for i, n in enumerate(names)]
        return result


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.model = ToolModel()
        self.kernel = Kernel(os.path.join(self.tmp.name, "body"), self.model)
        self.kernel.init()
        self.server = make_server(self.kernel)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, body, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", "/environment/desk", json.dumps({"owner": "workspace", "projectId": "proj-default", **body}).encode(),
                     {"Authorization": f"Bearer {token or self.server.token}", "Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode()
        if resp.getheader("Content-Type", "").startswith("text/event-stream"):
            return resp.status, [json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")]
        return resp.status, json.loads(raw)

    def state(self):
        return self.post({"op": "state"})[1]

    def turn(self, state, user="做一个小游戏", **over):
        sources = {name: [] for name in state["rules"]}
        sources["history"] = [{"role": "user", "content": f"第{i}句"} for i in range(20)]
        sources["interactions"] = [{"name": "interactions", "type": "open", "id": "article:a", "at": 1}]
        body = {"op": "turn", "mindId": state["mindId"], "version": state["version"], "requestId": "r1",
                "sessionId": "s1", "user": user, "free": False, "anchored": False, "sources": sources,
                "desk": [], "surfaceTools": [TOOL], **over}
        return self.post(body)

    def test_wrong_token_is_refused(self):
        self.assertEqual(self.post({"op": "state"}, token="0" * 64)[0], 403)

    def test_state_matches_what_freestyle_validates(self):
        s = self.state()
        self.assertEqual((s["projectId"], s["version"], s["pending"], s["traces"]), ("proj-default", 1, None, []))
        self.assertTrue(all(s["rules"][c]["capture"] == "on" for c in
                            ("history", "memory", "workspace", "environment", "interactions", "component", "tools")))
        self.assertNotIn(self.server.token, json.dumps(s))

    def test_turn_wakes_once_and_is_replayable(self):
        status, events = self.turn(self.state())
        self.assertEqual(status, 200)
        self.assertEqual([e["type"] for e in events], ["content_delta", "done"])
        payload = events[-1]["payload"]
        self.assertEqual((payload["ok"], payload["mode"]), (True, "becoming"))
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(replay_all(self.kernel), {"calls": 1, "failed": [], "log_chain_ok": True})
        self.assertEqual(payload["state"]["traces"][0]["requestId"], "r1")
        sent = self.kernel.body.read_json("calls/000001.json", "test")
        self.assertEqual(payload["manifest"]["contextHash"], sent["context_hash"])

    def test_manifest_explains_what_was_delivered(self):
        payload = self.turn(self.state())[1][-1]["payload"]
        rows = {r["channel"]: r for r in payload["manifest"]["rows"]}
        self.assertEqual((rows["history"]["candidates"], rows["history"]["delivered"]), (20, 12))
        self.assertEqual(rows["history"]["excluded"], [1, 8, "窗口外"])
        self.assertEqual(rows["interactions"]["delivered"], 1)
        self.assertEqual(payload["manifest"]["historyMessages"], 12)
        context = "\n".join(m["content"] for m in self.model.last)
        self.assertIn("第19句", context)
        self.assertNotIn("第7句", context)
        self.assertEqual(self.model.last[-1], {"role": "user", "content": "做一个小游戏"})

    def test_only_offered_tools_reach_the_surface(self):
        payload = self.turn(self.state())[1][-1]["payload"]
        self.assertEqual(self.model.tools, [TOOL])
        self.assertEqual([c["name"] for c in payload["toolCalls"]], ["pangye_create_component"])
        self.assertEqual(payload["toolCalls"][0]["status"], "done")

    def test_capture_off_is_a_new_rule_version_and_undo_restores(self):
        s = self.state()
        status, s2 = self.post({"op": "control", "action": "capture", "channel": "interactions", "value": "off",
                                "mindId": s["mindId"], "version": s["version"]})
        self.assertEqual((status, s2["version"], s2["canUndo"]), (200, 2, True))
        self.assertEqual(s2["rules"]["interactions"]["capture"], "off")
        self.assertEqual(self.turn(s)[0:2], (409, {"error": "STALE_VERSION"}))
        rows = {r["channel"]: r for r in self.turn(s2)[1][-1]["payload"]["manifest"]["rows"]}
        self.assertEqual((rows["interactions"]["delivered"], rows["interactions"]["reason"]), (0, "停采"))
        legacy = self.kernel.body.read_json("desk/state.json", "test")
        legacy["undo"] = ["0001"]
        self.kernel.body.write_json("desk/state.json", legacy, "test", origin="env")
        status, s3 = self.post({"op": "control", "action": "undo", "mindId": s2["mindId"], "version": 2})
        self.assertEqual((status, s3["version"], s3["canUndo"]), (200, 1, False))
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_legacy_undo_skips_stale_adopted_label(self):
        control = {"op": "control", "mindId": self.state()["mindId"]}
        self.post({**control, "action": "capture", "channel": "history", "value": "off", "version": 1})
        self.kernel.rules.set_param("recent_events_n", 5, "user")
        self.kernel.rules.checkout("0001", "user", "desk undo")
        self.kernel.events.append("desk_control", {"action": "undo"}, "user")
        self.post({**control, "action": "capture", "channel": "interactions", "value": "off", "version": 1})
        legacy = self.kernel.body.read_json("desk/state.json", "test")
        legacy["undo"] = ["0001"]
        self.kernel.body.write_json("desk/state.json", legacy, "test", origin="env")
        status, state = self.post({**control, "action": "undo", "version": 4})
        self.assertEqual(status, 200)
        self.assertEqual(state["rules"]["interactions"]["capture"], "on")
        self.assertFalse(state["canUndo"])

    def test_legacy_undo_interrupted_before_control_event(self):
        control = {"op": "control", "mindId": self.state()["mindId"]}
        for version, channel in enumerate(("history", "memory"), 1):
            self.post({**control, "action": "capture", "channel": channel, "value": "off", "version": version})
        self.kernel.rules.checkout("0002", "user", "desk undo")
        self.kernel.rules.checkout("0002", "user", "desk undo")
        legacy = self.kernel.body.read_json("desk/state.json", "test")
        legacy["undo"] = ["0001"]
        legacy["log"][-1]["status"] = "已撤销"
        self.kernel.body.write_json("desk/state.json", legacy, "test", origin="env")
        status, state = self.post({**control, "action": "undo", "version": 2})
        self.assertEqual(status, 200)
        self.assertEqual(state["rules"]["history"]["capture"], "on")
        self.assertFalse(state["canUndo"])

    def test_signal_does_not_wake_and_needs_sharing(self):
        s = self.state()
        ids = {"mindId": s["mindId"], "version": s["version"]}
        reading = {"softwareId": "x", "revision": 1, "metrics": {"passed": 3}}
        self.assertEqual(self.post({"op": "signal", "component": [reading], **ids}), (409, {"error": "SHARING_DISABLED"}))
        self.assertTrue(self.post({"op": "control", "action": "share", "value": "on", **ids})[1]["share"])
        self.assertEqual(self.post({"op": "signal", "component": [reading], **ids})[1]["lastShared"], [reading])
        self.assertEqual(self.model.calls, 0)

    def test_a_later_inbox_wake_does_not_see_the_desk_turn_as_current(self):
        self.turn(self.state(), user="只属于这一轮")
        self.kernel.say("收件箱里的话")
        self.kernel.tick()
        self.assertNotEqual(self.model.last[-1]["content"], "只属于这一轮")
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_retry_and_isolated_history(self):
        state = self.state()
        self.turn(state, "private")
        self.turn(state, "private")
        self.assertEqual(self.model.calls, 1)
        self.assertEqual(self.turn(state, "different")[0], 409)
        status, events = self.turn(state, projectId="another", requestId="r2", sources={}, format="FORMAT")
        self.assertEqual(status, 200)
        self.assertNotIn("private", str(self.model.last))
        self.assertIn("FORMAT", str(self.model.last))
        self.assertEqual(len(events[-1]["payload"]["state"]["traces"]), 1)
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_workspace_binding_and_image_replay(self):
        state = self.state()
        self.assertEqual(self.post({"op": "state", "owner": "other"})[0], 403)
        parts = [{"type": "text", "text": "图片"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]
        self.assertEqual(self.turn(state, user=parts)[0], 200)
        self.assertEqual(self.model.last[-1]["content"], parts)
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_undo_preserves_later_param_and_validates_channels(self):
        state = self.state()
        with self.assertRaises(RuleError):
            self.kernel.rules.set_param("channels", {"history": state["rules"]["history"]}, "user")
        rule = {**state["rules"]["history"], "budget": 2}
        text, row = _channel("history", rule, ["a", "b"])
        self.assertEqual((text, row["chars"]), ("a", 1))
        self.assertEqual(_channel("history", dict(rule, budget=3), ["a", "b"])[0], "a\nb")
        self.post({"op": "control", "action": "capture", "channel": "history", "value": "off",
                   "version": 1, "mindId": state["mindId"]})
        version = self.kernel.rules.set_param("recent_events_n", 5, "user")
        status, result = self.post({"op": "control", "action": "undo", "version": int(version),
                                    "mindId": state["mindId"]})
        self.assertEqual(status, 200)
        self.assertEqual(result["rules"]["history"]["capture"], "on")
        self.assertEqual(self.server.desk._channels()[1]["recent_events_n"], 5)

    def test_link_file_is_private(self):
        path = os.path.join(self.tmp.name, "link.json")
        write_link(path, self.port, self.server.token)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            link = json.load(f)
        self.assertEqual(link, {"port": self.port, "environment": "freestyle", "capabilities": ["desk"], "token": self.server.token})

    def test_stage_signal_reaches_gatekeeper_and_replays(self):
        self.kernel.evolve = True
        script = "const r = signal.component[0]; return {state: {id: r.stageId, events: r.events}};"
        self.kernel._evolve({"writes": {"data/on_signal.js": script}})
        s = self.state()
        ids = {"mindId": s["mindId"], "version": s["version"]}
        primitives = ("dwell", "backtrack", "morph", "draft_abort", "anchor_select",
                      "interact", "tune", "retry_loop", "hesitation", "complete")
        events = [dict(tMs=1420+i, sceneMs=34120+i, scene="courtyard", type=kind, target="gate",
                       fromTarget="bridge", value=.35, priority=1) for i, kind in enumerate(primitives)]
        event = events[0]
        reading = {"kind": "stage", "stageId": "courtyard", "revision": 2, "at": 1766658000000,
                   "windowMs": 30000, "granularity": "fine", "events": events}
        signal = {"op": "signal", "component": [reading], **ids}
        self.assertEqual(self.post(signal)[0], 409)
        self.assertTrue(self.post({"op": "control", "action": "share", "value": "on", **ids})[1]["share"])
        for bad in [{"unknown": 1}, {"windowMs": 1000}, {"revision": True}, {"events": [event] * 33},
                    {"events": [{**event, "type": "unknown"}]}, {"events": [{**event, "value": True}]},
                    *({"events": [{**event, key: value}]} for key, value in
                      (("weather", "rain"), ("light", .35), ("wind", .55), ("bpm", 84), ("mood", "tense"))),
                    {"events": [{**event, "note": "私有草稿"}]}, {"events": [{**event, "extra": "x"}]}]:
            self.assertEqual(self.post({**signal, "component": [{**reading, **bad}]})[0], 400)
        self.assertEqual(self.post(signal)[1]["lastShared"], [reading])
        self.assertEqual(self.kernel.body.read_json("wake/signal.json", "test"),
                         {"id": reading["stageId"], "events": events})
        self.assertEqual(self.model.calls, 0)
        self.assertEqual(self.turn(s, sources={"component": [reading]}, surfaceTools=[])[0], 200)
        self.assertEqual(replay_all(self.kernel), {"calls": 1, "failed": [], "log_chain_ok": True})
