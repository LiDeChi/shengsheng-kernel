"""Drive the ordinary desk path. Model returns data, never a direct write."""
from datetime import datetime
import json
import tempfile
import unittest

from shengsheng import relationship
from shengsheng.codex import parse_turn, response_schema
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all, replay_call


class Model(EchoModel):
    supports_continuity = True
    proposal = None

    async def run(self, messages, tools, **options):
        self.enabled = options.get("dialogue", False)
        return dict(self.complete(messages, tools), continuity=self.proposal)


class DialogueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.now = datetime(2026, 9, 8, 22, 17).timestamp()
        self.start(True)

    def start(self, init=False):
        self.k = Kernel(self.root, Model(), clock=lambda: self.now)
        if init:
            self.k.init()
        self.d = Desk(self.k)
        self.d.bind_workspace("local")

    def ask(self, request, user, proposal=None, **changes):
        self.k.model.proposal = proposal
        body = dict(op="turn", requestId=request, sessionId="s", user=user, sources={}, desk=[],
                    surfaceTools=[], free=False, anchored=False, projectId="p",
                    mindId=self.d.mind_id, version=self.d.state("p")["version"])
        return self.d.turn(body | changes)

    def correction(self):
        return dict(change="correct", quote="先找教练", interpretation="先看老师的空档",
                    reason="用户明确调整优先级", next="问教练周末何时有空", quietQuote="今天别提醒")

    def test_restart_no_history_and_script_omission(self):
        self.ask("one", "先找球馆", dict(self.correction(), change="start", quote="找球馆", quietQuote=""))
        text = "改一下，现在得先找教练，今天别提醒。"
        self.ask("two", text, self.correction())
        self.assertEqual(self.d.decisions["p"]["replaces"], "000001")
        cold = Kernel(self.root, EchoModel(), clock=lambda: self.now)
        self.assertTrue(relationship.quiet(cold.body, "p"))
        self.assertFalse(relationship.quiet(cold.body, "q"))
        self.k.body.write("data/assemble.js", b'return ["identity"]', "mind")
        self.start()
        self.assertTrue(relationship.quiet(self.k.body, "p"))
        self.assertFalse(relationship.quiet(self.k.body, "q"))
        self.ask("three", "接着聊")
        messages = self.k.model.last
        self.assertEqual(messages[-1]["content"], "接着聊")
        prior = json.loads(messages[-2]["content"])["previous"]
        self.assertEqual(prior["quote"], "先找教练")
        self.assertEqual(prior["next"], self.correction()["next"])
        self.assertEqual(prior["callId"], "000002")
        self.assertEqual(self.ask("two", text)["manifest"]["callId"], "000002")
        self.assertEqual(self.k.model.calls, 1)
        self.now = datetime(2026, 9, 9).timestamp()
        self.assertFalse(relationship.quiet(self.k.body, "p"))
        self.assertEqual(replay_call(self.k, "000003")["messages"], messages)
        self.assertEqual(replay_all(self.k)["failed"], [])

    def test_boundaries(self):
        self.ask("one", "先找教练", self.correction())
        self.assertFalse(relationship.quiet(self.k.body, "p"))
        for i, change in enumerate([dict(projectId="b"), dict(anchored=True)]):
            self.ask("other"+str(i), "下一步", **change)
            self.assertNotIn("老师的空档", str(self.k.model.last))
        self.ask("forget", "别再记这点", dict(change="forget", quote="别再记这点"))
        self.start()
        self.ask("resume", "继续")
        self.assertNotIn("老师的空档", str(self.k.model.last))

    def test_new_session_receives_decision_without_original_chat(self):
        self.ask("one", "现在要先找教练，周六在竹桥见，备注只留在上一页", dict(self.correction(), clue="周六，竹桥"))
        self.start()
        self.ask("again", "我回来了。", sessionId="other")
        prior = json.loads(self.k.model.last[-2]["content"])["previous"]
        self.assertEqual(prior["callId"], "000001")
        self.assertEqual(prior["next"], "问教练周末何时有空")
        self.assertEqual(prior["clue"], "周六，竹桥")
        self.assertNotIn("quote", prior)
        self.assertNotIn("备注只留在上一页", str(self.k.model.last))
        call = self.k.body.read_json("calls/000002.json", "desk")
        self.assertNotIn("previous", call["trigger"]["reasons"][0])
        self.ask("erase", "别再记这点", dict(change="forget", quote="别再记这点"), sessionId="other")
        self.start()
        self.ask("last", "那件事呢？")
        self.assertIsNone(json.loads(self.k.model.last[-2]["content"])["previous"])

    def test_untrusted_or_unavailable_input(self):
        self.ask("1", "随便聊聊", self.correction(), sources=dict(history=["先找教练，今天别提醒"]))
        self.assertFalse(self.d.decisions)
        self.assertFalse(relationship.quiet(self.k.body))
        self.ask("2", "【内部任务回报，非用户新指令】先找教练", self.correction())
        self.assertFalse(self.k.model.enabled)
        self.d.control(dict(action="capture", channel="memory", value="off", mindId=self.d.mind_id, version=1))
        self.ask("3", "先找教练", self.correction())
        self.assertFalse(self.k.model.enabled)
        self.assertFalse(self.d.decisions)

    def test_capture_off_suppresses_existing_decision_and_private_material_stays_private(self):
        self.ask("first", "先找教练", self.correction())
        self.d.control(dict(action="relationship", projectId="p", mindId=self.d.mind_id, version=1,
                            requestId="private", baseRevision=0, change=dict(kind="save", material="private-831",
                            correction="private-832", edits="private-833", quietUntil=0)))
        self.ask("another", "我回来了", sessionId="new")
        self.assertIn("老师的空档", str(self.k.model.last))
        self.assertNotIn("private-83", str(self.k.model.last))
        self.d.control(dict(action="capture", channel="memory", value="off", mindId=self.d.mind_id, version=1))
        self.start()
        self.ask("third", "我回来了", sessionId="third")
        self.assertNotIn("老师的空档", str(self.k.model.last))
        self.assertNotIn("private-83", str(self.k.model.last))
        self.assertFalse(self.k.model.enabled)

    def test_identical_prompt_without_decision_has_no_previous(self):
        self.ask("control", "我回来了。", sessionId="new")
        self.assertIsNone(json.loads(self.k.model.last[-2]["content"])["previous"])
        self.assertEqual(self.d.decisions, {})

    def test_tampered_record_does_not_become_a_decision(self):
        self.ask("1", "先找教练", self.correction())
        path = self.k.body.path("calls/000001.json")
        record = json.loads(path.read_text())
        record["continuity"]["decision"]["next"] = "forged"
        path.write_text(json.dumps(record))
        self.start()
        self.assertFalse(self.d.decisions)
        self.assertFalse(replay_call(self.k, "000001")["derived_ok"])

    def test_policy_written_by_mind_is_pinned_and_cannot_replace_user_quote(self):
        from shengsheng.kernel import BODY
        self.k.evolve = True
        model = self.k.model
        complete = model.complete
        policy = "优先提取对话中的地点与下一步，保留未确定处。"
        def write_policy(messages, tools):
            result = complete(messages, tools)
            result["tool_calls"] = [dict(name=BODY, id="policy", args=dict(writes={relationship.POLICY:policy}))]
            return result
        model.complete = write_policy
        self.ask("first", "以后留意地点")
        self.assertNotIn(policy, str(model.last))
        self.start()
        self.ask("second", "这一次先等一等", self.correction())
        self.assertIn(policy, [m["content"] for m in self.k.model.last])
        self.assertFalse(self.d.decisions)
        self.assertFalse(relationship.quiet(self.k.body, "p"))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_skip_is_a_fact_without_a_preference_or_pain(self):
        for action in ("skip", "undo", "keep"):
            self.d.signal(dict(mindId=self.d.mind_id, version=1, projectId="p",
                               layout_feedback=dict(action=action, targetId="x")))
            event = self.k.events.read("test")[-1]
            self.assertEqual(event["data"]["layout_feedback"], dict(action=action, targetId="x"))
        self.assertFalse(self.k.body.exists("sys/pain.jsonl"))
        self.assertFalse(self.d.decisions)

    def test_subscription_envelope(self):
        self.assertNotIn("continuity", response_schema([])["properties"])
        self.assertIn("continuity", response_schema([], True)["required"])
        answer = json.dumps(dict(text="知道了", continuity=self.correction()))
        events = [dict(type="item.completed", item=dict(type="agent_message", text=answer)),
                  dict(type="turn.completed", usage=dict(input_tokens=8, output_tokens=9))]
        result = parse_turn("\n".join(map(json.dumps, events)), [])
        self.assertEqual(result["text"], "知道了")
        self.assertEqual(result["continuity"], self.correction())
