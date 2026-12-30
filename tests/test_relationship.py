import os
import tempfile
import unittest
from unittest.mock import patch

from shengsheng import relationship as rel
from shengsheng.body import Body, BodyError


def save(**fields):
    return {"kind": "save", "material": "旧城区", "correction": "想了解搬走的人", "edits": "小王在南街",
            "quietUntil": 11000, **fields}


def control(key="r1", base=0, project="甲", change=None):
    return dict(op="control", action="relationship", projectId=project, owner="workspace",
                mindId="mind", version=1, requestId=key, baseRevision=base,
                change=save() if change is None else change)


class RelationshipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 10
        self.restart()

    def restart(self):
        self.body = Body(self.tmp.name, lambda: self.now)

    def apply(self, request):
        return rel.apply(self.body, request["projectId"], request)

    def error(self, request, status=400, code="INVALID_REQUEST"):
        with self.assertRaises(rel.RelationshipError) as caught:
            self.apply(request)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def test_restart_withdraw_retry_and_late_decision(self):
        initial = dict(v=1, revision=0, material="", correction="", edits="", quietUntil=0, withdrawn=False)
        self.assertEqual(rel.state(self.body, "甲"), initial)
        self.assertFalse(rel.quiet(self.body))
        self.assertFalse(rel.remember(self.body, "甲", 0, "000000", {}))
        first = control()
        current = self.apply(first)
        self.assertEqual(current, dict(initial, revision=1, material="旧城区", correction="想了解搬走的人",
                                       edits="小王在南街", quietUntil=11000))
        thought = dict(judgment="比较迁移路线", reason="用户纠正了我的建筑猜想")
        self.assertTrue(rel.remember(self.body, "甲", 1, "000001", thought))
        self.restart()
        self.assertTrue(rel.quiet(self.body))
        self.assertEqual(self.apply(first), current)
        self.assertEqual(rel.decision(self.body, "甲", 1), thought)
        self.assertEqual(rel.state(self.body, "甲"), current)
        self.assertIsNone(rel.decision(self.body, "甲", True))
        withdraw = control("w", 1, change={"kind": "withdraw"})
        removed = self.apply(withdraw)
        self.assertEqual(removed, dict(initial, revision=2, withdrawn=True, quietUntil=11000))
        self.restart()
        self.assertEqual(self.apply(first), removed)
        for revision in (1, 2):
            self.assertFalse(rel.remember(self.body, "甲", revision, "000002", thought))
            self.assertIsNone(rel.decision(self.body, "甲", revision))
        self.assertTrue(rel.quiet(self.body))
        for path in self.body.root.rglob("*"):
            if path.is_file():
                for text in ("旧城区", "想了解搬走的人", "小王在南街", *thought.values()):
                    self.assertNotIn(text, path.read_text())
        self.now = 11
        self.assertFalse(rel.quiet(self.body))
        new = self.apply(control("n", 2, change=save(material="新话题", quietUntil=0)))
        self.assertEqual(self.apply(withdraw), new)
        self.assertIsNone(rel.decision(self.body, "甲", 3))

    def test_conflict_and_stale_save(self):
        first = control()
        self.apply(first)
        self.error(dict(first, change=save(edits="不同")), 409, "REQUEST_CONFLICT")
        self.error(dict(first, baseRevision=1), 409, "REQUEST_CONFLICT")
        self.error(control("other"), 409, "STALE_RELATIONSHIP")
        self.assertEqual(rel.state(self.body, "甲")["revision"], 1)
        self.assertEqual(self.apply(control("other", 1))["revision"], 2)

    def test_projects_share_only_quiet_and_edits_invalidate_decisions(self):
        self.apply(control())
        self.apply(control(project="乙", change=save(material="乙资料", quietUntil=12000)))
        self.assertTrue(rel.remember(self.body, "甲", 1, "000001", {"reason": "只给甲"}))
        self.assertIsNone(rel.decision(self.body, "乙", 1))
        self.assertFalse(rel.remember(self.body, "甲", 1, "000001", {"reason": "另一份"}))
        self.assertEqual(rel.decision(self.body, "甲", 1), {"reason": "只给甲"})
        self.apply(control("edit", 1, change=save(correction="另一个问题", quietUntil=0)))
        self.assertFalse(rel.remember(self.body, "甲", 1, "000002", {"reason": "迟到"}))
        self.assertIsNone(rel.decision(self.body, "甲", 2))
        self.assertEqual(rel.state(self.body, "乙")["material"], "乙资料")
        self.assertTrue(rel.quiet(self.body))
        self.now = 12
        self.assertFalse(rel.quiet(self.body))
        self.assertNotIn("旧城区", str(self.body.ledger_rows()))
        for path in self.body.glob("desk/relationship/*.json"):
            with self.assertRaises(BodyError):
                self.body.write_json(path, {}, "mind")

    def test_old_call_retry_cannot_replace_newer_decision(self):
        self.apply(control())
        first = {"hypothesis": "想看建筑", "reason": "照片里有旧街"}
        latest = {"hypothesis": "想了解居民", "reason": "用户补充了人名"}
        self.assertTrue(rel.remember(self.body, "甲", 1, "000001", first))
        self.assertTrue(rel.remember(self.body, "甲", 1, "000002", latest))
        self.restart()
        self.assertFalse(rel.remember(self.body, "甲", 1, "000001", first))
        self.assertEqual(rel.decision(self.body, "甲", 1), latest)

    def test_atomic_replace_and_lost_acknowledgement(self):
        old = self.apply(control())
        withdraw = control("w", 1, change={"kind": "withdraw"})
        with patch.object(os, "replace", side_effect=OSError("before replace")):
            with self.assertRaises(OSError):
                self.apply(withdraw)
        self.restart()
        self.assertEqual(rel.state(self.body, "甲"), old)
        meter = self.body.meter

        def fail_after_write(actor, op, *args, **kwargs):
            if op == "write":
                raise OSError("after replace")
            return meter(actor, op, *args, **kwargs)

        with patch.object(self.body, "meter", fail_after_write):
            with self.assertRaises(OSError):
                self.apply(withdraw)
        self.restart()
        self.assertEqual(self.apply(withdraw)["revision"], 2)
        self.assertTrue(self.apply(control())["withdrawn"])

    def test_wire_limits(self):
        for key in ("", "a" * 97, "中", "bad.", "a\n", 1, None):
            self.error(control(key))
        for bad in (-1, True, 0.5, 2**53, None):
            self.error(control(base=bad))
            self.error(control(change=save(quietUntil=bad)))
        for change in ([], {}, {"kind": "withdraw", "material": ""}, save(kind="other"),
                       save(extra=True), save(material="   "), save(material="\ud800"),
                       save(correction=0), save(edits=None), save(material="字" * 2001),
                       save(correction="字" * 801), save(edits="字" * 1201)):
            self.error(control(change=change))
        for field in save():
            change = save()
            del change[field]
            self.error(control(change=change))
        self.assertEqual(rel.state(self.body, "甲")["revision"], 0)
        change = save(material="🌊" * 2000, correction="字" * 800, edits="字" * 1200, quietUntil=2**53-1)
        self.assertEqual(self.apply(control("A-_0" * 24, change=change))["material"], change["material"])


class FocusTest(unittest.TestCase):
    target = dict(author_id="chen_yu", work_id="last_lamp_game_001", work_version="1.0.0",
                  id="wraith", manifest_sha256="e83d09934281121d6755b98eac2c4efa3e1c6227b46ac70a11fc727abe5bfb03",
                  label="普通幽灵船", artifact_ref="deliverable/assets/wraith.jpg")

    def test_exit_correction_and_next_interaction(self):
        import json
        from shengsheng.desk import Desk
        from shengsheng.kernel import Kernel
        from shengsheng.models import EchoModel

        class Listener(EchoModel):
            name = "test-listener"

            def complete(self, messages, tools=None):
                self.tools = tools
                return dict(super().complete(messages), text="你说的是这艘普通幽灵船。")

        class Main(EchoModel):
            name = "test-main"
            supports_continuity = True

            async def run(self, messages, tools, **options):
                return dict(self.complete(messages, tools), continuity=self.proposal)

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        listener, main = Listener(), Main()
        kernel = Kernel(root.name, main)
        kernel.init()
        desk = Desk(kernel)
        desk.bind_workspace("test")
        request = dict(op="turn", mindId=desk.mind_id, version=1, projectId="p", sessionId="paper", anchored=False)
        event = dict(self.target, kind="playback_session", action="exit", event_id="exit-test",
                     elapsed_ms=8000, input_source="synthetic-test")
        user = "刚才它从哪里冒出来的？"
        focus = rel.listen(listener, user, self.target, event)
        self.assertIsNone(listener.tools)
        self.assertEqual(listener.last[-1]["content"], user)
        main.proposal = dict(change="start", quote=user, interpretation="可能想看它出现的位置",
                             reason="用户问出现在哪里", next="询问是否想重看出现的瞬间")
        first = rel.experience_turn(desk, dict(request, requestId="one", user=user), focus)
        self.assertEqual((listener.calls, main.calls), (1, 1))
        self.assertIn("exit-test", str(main.last))
        self.assertIn(focus["listener"]["text"], str(main.last))
        self.assertEqual(first["decision"]["callId"], first["manifest"]["callId"])
        correction = "不是想重看，我要接着刚才的位置玩。"
        main.proposal = dict(change="correct", quote="接着刚才的位置玩", interpretation="希望接续之前的进度",
                             reason="本人纠正了重看猜想", next="先提供继续入口", clue="普通幽灵船")
        second = rel.experience_turn(desk, dict(request, requestId="two", user=correction),
                                     rel.listen(listener, correction, self.target))
        self.assertEqual(second["decision"]["replaces"], first["decision"]["callId"])
        main.proposal = None
        desk.turn(dict(request, requestId="three", user="回来了", sources={}))
        prior = json.loads(main.last[-2]["content"])["previous"]
        self.assertEqual((prior["next"], prior["clue"]), ("先提供继续入口", "普通幽灵船"))

    def test_listener_accepts_only_bound_observations_and_supported_input(self):
        from shengsheng.models import EchoModel
        listener = EchoModel()
        with self.assertRaisesRegex(rel.RelationshipError, "TARGET_MISMATCH"):
            rel.listen(listener, "它呢？", self.target, dict(self.target, id="another"))
        parts = [dict(type="text", text="图里是它吗？"), dict(type="image_url", image_url=dict(url="data:image/png;base64,AA=="))]
        with self.assertRaisesRegex(rel.RelationshipError, "UNSUPPORTED_INPUT"):
            rel.listen(listener, parts, self.target)
        self.assertEqual(listener.calls, 0)
        rel.listen(listener, parts, self.target, images=True)
        self.assertEqual(listener.last[-1]["content"], parts)
