"""Run with python -m unittest examples.chenyu.perception.test_perception."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from shengsheng.assembler import file_counts
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from examples.chenyu import perception as probe

P = "proj-default"
PAIR = ("source_a", "source_b")
ROOT = "data/perception/p-proj-default/"


def window(at, *targets, scene="time", stage="sources", revision=1):
    events = []
    for i, token in enumerate(targets):
        event = {"tMs": i, "scene": scene}
        if token in {"retry_loop", "hesitation", "complete", "replay"}:
            event.update(type=token)
        else:
            event.update(type="interact", target=token)
        events.append(event)
    return dict(kind="stage", stageId=stage, revision=revision, at=at, windowMs=1000,
                granularity="normal", events=events)


def paper(at, *targets, clicks=1):
    entries = [dict(object_id=t, kind="item", visits=1, triggers=clicks,
                    dwellMs=300, lastAction="click" if clicks else "hover") for t in targets]
    return dict(name="component", kind="stage", type="summary", id="sources", hash="v1-sample",
                at=at, time=0, taps=0, seeks=0, lit=0, hits=0, total=2, objects=entries)


class LocalMind(EchoModel):
    """Local, deterministic main-model adapter. No external service and no human outcome claims."""
    def __init__(self):
        self.decisions = []

    def complete(self, messages, tools=None):
        reply = super().complete(messages, tools)
        reason = next(m["content"] for m in messages if m["content"].startswith("## 本次唤醒原因"))
        project = json.loads(reason.split("\n", 1)[1])["project"]
        answer = probe.decide(self.kernel, project)
        self.decisions.append(answer)
        if answer["action"] == "compare" and any(t["function"]["name"] == "compare" for t in tools):
            reply["tool_calls"] = [dict(name="compare", id=answer["id"], args={"collapsible": True})]
        return reply


class ReadingProbeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.now = tmp.name, 0

    def open(self, *, learn=True, retract=False, again=False):
        self.model = LocalMind()
        self.k = self.model.kernel = Kernel(self.root, self.model, clock=lambda: self.now, evolve=True)
        if not again:
            self.k.init()
        probe.install(self.k, learn=learn, retract=retract)
        self.desk = Desk(self.k)
        self.ids = dict(projectId=P, mindId=self.desk.mind_id, version=1)
        if not again:
            self.desk.control(dict(self.ids, action="share", value="on"))

    def tearDown(self):
        if not hasattr(self, "k"):
            return
        self.assertTrue(self.k.events.verify("test"))
        report = replay_all(self.k)
        self.assertEqual(report["failed"], [])
        if self.k.body.exists("sys/pain.jsonl"):
            for row in self.k.body.read("sys/pain.jsonl", "test").splitlines():
                self.assertIn(json.loads(row)["kind"], ("veto", "human_friction"), row)

    def send(self, at, *targets, **kwargs):
        self.desk.signal(dict(self.ids, component=[window(at, *targets, **kwargs)]))
        return self.k.tick()

    def repeat(self, at, scene="time"):
        self.assertIsNone(self.send(at, *PAIR, scene=scene))
        self.assertIsNone(self.send(at + 1, *PAIR, scene=scene))
        return self.send(at + 2, *PAIR, scene=scene)

    def test_first_window_has_a_forecast_but_no_model_or_residual_wake(self):
        self.open()
        self.send(0, "hesitation")
        self.assertIsNone(probe.inspect(self.k)["prediction"])
        self.send(1, *PAIR, *PAIR, "retry_loop")
        first = probe.inspect(self.k)["prediction"]
        self.assertEqual(set(first["expected"]), {"checking", "stuck"})
        self.assertEqual(self.k.body.read_json(ROOT + "forecast.json", "test"), first)
        self.send(1, *PAIR)
        self.send(2, "hesitation")
        self.send(3, "complete")
        saved = probe.inspect(self.k)
        self.assertEqual(saved["history"][0]["prediction"], first)
        self.assertIsNone(saved["history"][0]["action"])
        self.assertFalse(self.desk.state(P)["mindStatus"]["residuals"])
        self.assertEqual(self.k.body.window(100, "model"), [])
        self.assertFalse(self.k.body.exists("wake/signals.jsonl"))

    def test_retract_once_restart_same_context_then_direct_help_and_new_context(self):
        self.open(retract=True)
        self.k.listener_model = EchoModel()
        self.k._evolve(dict(writes={"data/listener.json": '{"brief":"仅限前台","pointers":[]}'}))
        self.desk.turn(dict(self.ids, op="turn", user="prepare", requestId="registration", sources={},
                            surfaceTools=[{"type":"function", "function":{"name":"compare"}}]))
        self.assertTrue(self.repeat(1))
        first = self.model.decisions[-1]
        self.assertTrue(first["reversible"])
        self.assertEqual(first["channel"], "repeat")
        self.assertEqual(self.desk.state(P)["outbox"][0]["actions"][0]["id"], first["id"])
        self.assertIsNone(self.send(4, *PAIR))
        prior_events = self.k.events.read("test")
        self.assertEqual([e["type"] for e in prior_events].count("expectation"), 1)
        self.assertTrue(self.send(5, "checking"))
        self.assertEqual(self.model.decisions[-1]["action"], "quiet")
        self.assertIsNone(self.send(6, "checking"))
        self.assertFalse(self.desk.state(P)["outbox"])
        closed = probe.inspect(self.k)["history"][-1]
        self.assertEqual((closed["result"], closed["after"]), ("checking", "checking"))
        self.assertEqual(closed["action"]["id"], first["id"])
        self.assertTrue(closed["action"]["read"])
        self.open(retract=True, again=True)
        self.assertIsNone(self.repeat(7))
        self.assertEqual(probe.inspect(self.k)["prediction"]["prior"], "checking")
        self.assertTrue(self.send(10, "help"))
        self.assertEqual(self.model.decisions[-1]["channel"], "help")
        self.send(11, "keep")
        self.assertIsNone(self.repeat(12))
        self.send(15, "continue")
        self.assertTrue(self.repeat(16, scene="causes"))
        self.assertEqual(self.model.decisions[-1]["channel"], "repeat")
        self.assertEqual(len(self.desk.state(P, 0)["outbox"]), 3)

    def test_frozen_arm_keeps_outcomes_without_applying_them(self):
        self.open(learn=False)
        for n in (1, 5):
            self.assertTrue(self.repeat(n))
            self.send(n + 3, "checking")
        saved = probe.inspect(self.k)
        self.assertEqual(len(saved["history"]), 2)
        self.assertEqual(saved["calibration"], {})
        self.assertTrue(probe.review(self.k)["channels"]["repeat"]["enabled"])
        self.assertTrue(self.repeat(10))

    def test_idle_review_rejects_repeat_alone_and_is_reversible(self):
        self.open()
        for at, scene, outcome in [(1, "one", "checking"), (5, "two", "undo")]:
            self.assertTrue(self.repeat(at, scene=scene))
            self.send(at + 3, outcome, scene=scene)
        self.now = 601
        self.assertIsNone(self.k.tick())
        self.assertEqual(self.model.calls, 2)
        channels = probe.inspect(self.k)["channels"]
        self.assertFalse(channels["repeat"]["enabled"])
        self.assertEqual((channels["repeat"]["read"], channels["repeat"]["corrected"],
                          channels["repeat"]["undone"]), (2, 1, 1))
        self.assertTrue(channels["help"]["enabled"])
        self.assertIsNone(self.repeat(10, scene="three"))
        self.assertTrue(self.send(13, "help", scene="three"))
        self.send(14, "keep", scene="three")
        self.assertTrue(probe.restore(self.k)["channels"]["repeat"]["enabled"])
        self.now += 601
        self.assertIsNone(self.k.tick())
        self.assertTrue(self.repeat(15, scene="four"))
        self.send(18, "continue", scene="four")
        self.assertIsNone(self.repeat(19, scene="one"))

    def test_keep_and_silence_are_different_outcomes(self):
        self.open()
        for i, answer in enumerate(["continue", "keep", "checking", "undo"]):
            self.assertTrue(self.repeat(i * 4, scene=str(i)))
            self.send(i * 4 + 3, answer, scene=str(i))
        review = probe.review(self.k)["channels"]["repeat"]
        self.assertEqual((review["kept"], review["undone"], review["corrected"]), (1, 1, 1))
        self.assertTrue(review["enabled"])

    def test_zero_reads_and_unused_tool_proposals_cannot_suspend(self):
        self.open()
        for scene in ("a", "b"):
            for at in (1, 2, 3):
                self.desk.signal(dict(self.ids, component=[window(at, *PAIR, scene=scene)]))
            self.k.body_run_process(**probe.job())
            self.desk.signal(dict(self.ids, component=[window(4, "checking", scene=scene)]))
        report = probe.review(self.k)
        self.assertTrue(report["channels"]["repeat"]["enabled"])
        self.assertEqual(report["channels"]["repeat"]["proposed"], 2)
        self.assertEqual(report["readsAtLastAudit"], 0)
        probe.inspect(self.k)
        self.assertEqual(file_counts(self.k.body.ledger_rows())[probe.job()["output_path"]]["read"], 0)

    def test_stale_pending_request_and_non_interact_events(self):
        self.open()
        self.send(1, *PAIR)
        self.desk.signal(dict(self.ids, component=[window(2, "retry_loop")]))
        self.assertTrue(probe.inspect(self.k)["pending"])
        self.send(3, "complete")
        self.assertEqual(self.model.decisions, [{"action":"quiet", "reason":"no_current_request"}])
        self.assertFalse(probe.inspect(self.k)["history"][-1]["action"])
        self.send(4, *PAIR)
        self.assertIsNone(self.send(200000, "retry_loop"))
        self.assertIsNone(self.send(200001, *PAIR))
        self.assertTrue(self.send(200002, "retry_loop"))

    def test_project_stage_summaries_ignore_order_and_hover_and_do_not_require_share(self):
        self.open()
        self.desk.control(dict(self.ids, action="share", value="off"))
        def submit(at, *targets, project="private", clicks=1):
            self.desk.signal(dict(self.ids, projectId=project, stage=paper(at, *targets, clicks=clicks)))
            return self.k.tick()
        self.assertIsNone(submit(1, *PAIR, "help", clicks=0))
        self.assertFalse(self.k.body.glob("data/perception/p-private/*"))
        self.assertIsNone(submit(2, *PAIR, clicks=50))
        self.assertEqual(probe.inspect(self.k, "private")["evidence"]["pairs"], 1)
        self.assertIsNone(submit(2, *PAIR))
        self.assertIsNone(submit(3, *reversed(PAIR)))
        self.assertIsNone(submit(4, *PAIR, project="other"))
        self.assertTrue(submit(5, *PAIR))
        self.assertFalse(probe.inspect(self.k, "other")["pending"])
        self.assertIsNone(probe.inspect(self.k)["evidence"])
        self.assertEqual(self.desk.state(P)["lastShared"], [])
        self.desk.control(dict(self.ids, action="capture", channel="component", value="off"))
        with self.assertRaises(DeskError):
            self.desk.signal(dict(self.ids, version=2, projectId="private", stage=paper(6, "checking")))
        self.assertFalse(probe.inspect(self.k, "private")["history"])

    def test_single_source_switches_and_ambiguous_windows(self):
        self.open()
        self.send(1, "source_a")
        self.send(2, "source_a")
        self.send(3, "source_b")
        self.send(4, "source_a")
        self.assertEqual(self.model.calls, 0)
        self.assertTrue(self.send(5, "source_b"))
        self.assertEqual(self.model.decisions[-1]["evidence"]["pairs"], 3)
        self.send(6, "undo")
        self.assertIsNone(self.repeat(7))
        self.send(10, "continue")
        self.assertIsNone(self.send(11, "source_a", "help", "complete"))
        self.assertIsNone(probe.inspect(self.k)["prediction"])

    def test_concurrent_retries_issue_once_and_feedback_needs_the_right_target(self):
        self.open()
        self.desk.signal(dict(self.ids, component=[window(1, *PAIR), window(2, "help")]))
        with ThreadPoolExecutor(max_workers=2) as pool:
            actions = list(pool.map(probe.decide, [self.k, self.k]))
        self.assertCountEqual([a["action"] for a in actions], ["compare", "quiet"])
        target = next(a["id"] for a in actions if a["action"] == "compare")
        for key in ("another-card", target, target):
            self.desk.signal(dict(self.ids, layout_feedback={"action":"undo", "targetId":key}))
        self.assertEqual([h["result"] for h in probe.inspect(self.k)["history"]], ["undo"])

    def test_reinstall_does_not_overwrite_another_gate_or_rearm_global_veto(self):
        self.open()
        self.send(1, *PAIR)
        self.desk.control(dict(self.ids, action="veto"))
        probe.install(self.k)
        self.send(2, "help")
        self.assertEqual(probe.decide(self.k)["reason"], "veto")
        with self.assertRaises(ValueError):
            probe.restore(self.k)
        other = "return {wake: false};"
        self.k._evolve(dict(writes={"data/on_signal.js": other}))
        with self.assertRaises(ValueError):
            probe.install(self.k)
        self.assertEqual(self.k.body.read("data/on_signal.js", "test").decode(), other)
