"""Run real commissions and provenance checks without a model, web or renderer."""
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridges import studio
from shengsheng.kernel import Kernel
from shengsheng.sandbox import SandboxFault
from s6_media import committed_spec


def environment(detail):
    rows = [dict(id=str(i), name="test", state=detail) for i in range(3)]
    return dict(zones=rows, instruments=rows, current_zone="0", sensory_apertures=["test"],
                causal_wires=["test"], patrol="test", rules=dict(intro_seconds=0, guidance_steps=1, detail=detail))


def work(speed):
    return dict(works=[dict(genre="game", title="test", logline="test", notes="test", mechanic="catch",
                            player="a", entity="b", hazard="c", goal=3, lives=2, speed=speed, tone=300,
                            controls="arrows", visual="grid")])


class LocalStudio(unittest.TestCase):
    name = "offline"

    def complete(self, messages, tools=None):
        self.prompts.append(messages[-1]["content"])
        return dict(text=json.dumps(self.answers.pop(0)), prompt_tokens=1, completion_tokens=1, tool_calls=[])

    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.k = Kernel(self.out/"body", self, evolve=True)
        self.k.init()
        self.prompts = []
        self.answers = [dict(question="question", task="task", queries=list("abcd")), dict(status="ok", result="long"*200),
                        dict(env=environment("a"), profile=dict(pen_name="n", experiences=["a"], genres=["b"],
                             refusals=["c"], questions=["q"]), threshold=.5, adoption="checked"),
                        dict(reason="test", env=environment("b")), work(100),
                        dict(reason="change", env=environment("c")), work(90)]
        self.enterContext(patch.object(studio, "CodexModel", return_value=self))
        self.web = self.enterContext(patch.object(studio, "discover", side_effect=AssertionError("unexpected web")))
        self.enterContext(patch.object(studio, "collect", side_effect=AssertionError("unexpected web")))
        self.enterContext(patch.object(studio, "build", side_effect=self.check_spec))
        self.promo = self.enterContext(patch("src.works_promo.promote_s6", return_value=self.out/"draft"))

    def check_spec(self, k, aid, bundles, version):
        spec, = k.body.read_json(f"data/authors/{aid}/specs/{version}.json", "desk")
        committed_spec(k, spec, k.events.read("desk"))
        self.spec = spec
        return [bundles/spec["work_id"]]

    def isolate(self, project="proj-default"):
        self.k.observe("feedback", dict(kind="studio_isolated", author_id="qa"), project)

    def create(self):
        self.isolate()
        studio.create_local_author(self.k, "qa", "unit")

    def cli(self, *args):
        argv = ["studio", "--body", str(self.k.body.root), "--out", str(self.out), "--author", "qa", *args]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=StringIO) as out, patch("sys.stderr", StringIO()), \
                patch.dict(os.environ), patch.object(studio, "open_body", return_value=self.k):
            studio.main()
            return out.getvalue().strip()

    def test_local_cli_from_empty_then_resume(self):
        self.k = Kernel(self.out/"new", self, evolve=True)
        flags = ("--isolated", "--local-author")
        bundles = self.out/"bundles"/"qa"
        with patch.object(studio, "advance", side_effect=AssertionError("unexpected advance")):
            self.assertEqual(self.cli(*flags, "--topic", "unit"), str(bundles))
            self.assertEqual(self.cli(*flags), str(bundles))
        self.assertEqual(list(bundles.iterdir()), [])
        self.assertEqual([v for v, _ in self.k.author_history("qa")], ["v0001"])
        self.assertEqual(len(self.prompts), 3)
        with patch.object(studio, "advance", wraps=studio.advance) as advance:
            self.cli("--isolated")
            self.assertTrue(advance.call_args.kwargs["local_only"])
        self.assertEqual(self.spec["env_version"], "v0002")

    def test_local_cli_rejects_wrong_arguments_and_reuses_inquiry(self):
        self.isolate()
        flags = ("--isolated", "--local-author")
        for args in (("--local-author", "--topic", "unit"), (*flags, "--feedback", "note"), flags):
            with self.subTest(args=args), self.assertRaises(SystemExit) as err:
                self.cli(*args)
            self.assertEqual(err.exception.code, 2)
        self.assertFalse(self.prompts)
        self.k.commission("search", "qa", topic="unit", local_author=True)
        with self.assertRaisesRegex(ValueError, "verified local author"):
            self.cli("--isolated")
        with self.assertRaises(SystemExit):
            self.cli(*flags, "--topic", "other")
        self.cli(*flags)
        self.assertEqual(len(self.prompts), 3)

    def test_isolated_cli_alone_keeps_web_path(self):
        self.isolate()
        self.web.side_effect = ValueError("web unavailable")
        with self.assertRaisesRegex(ValueError, "web unavailable"):
            self.cli("--isolated", "--topic", "unit")
        self.web.assert_called_once()
        self.assertFalse(studio.is_local_author(self.k, "qa"))

    def note(self, project="proj-default"):
        fields = {key:self.spec[key] for key in ("author_id", "work_id", "env_event", "env_version")}
        fields["manifest_sha256"] = "b"*64
        self.k.observe("feedback", dict(kind="work_accepted", **fields))
        return self.k.observe("feedback", dict(kind="annotation", source="freestyle-paper", target="test",
                              text="test", input_source="playwright", **fields), project)["data"]["path"]

    def test_resume_and_revise_without_web(self):
        k = self.k
        self.isolate()
        k.commission("search", "qa", topic="unit")
        ref = studio.delegate(k, "qa", k.body.read_json("data/authors/qa/research.json", "desk"))
        for _ in range(2):
            self.assertEqual(studio.create_local_author(k, "qa")[0], "v0001")
        self.assertEqual(len(self.prompts), 3)
        self.assertEqual(len(k.author_history("qa")), 1)
        card = dict(kind="agent_result", title="同行意见（未经外部核实）", quote="long"*200, source=ref)
        for _ in range(2):
            self.assertEqual(studio.advance(k, "qa", self.out, local_only=True), [self.out/"draft"])
        self.assertTrue(studio.is_local_author(k, "qa"))
        self.assertEqual(self.spec["speed"], 100)
        self.assertTrue(self.promo.call_args.kwargs["local_only"])
        note = self.note()
        for _ in range(2):
            studio.advance(k, "qa", self.out, note, local_only=True)
        self.assertEqual(self.spec["speed"], 90)
        self.assertEqual(len(self.prompts), 7)
        self.assertEqual(len(k.author_history("qa")), 3)
        for v, _ in k.author_history("qa"):
            self.assertEqual(k.body.read_json(f"data/authors/qa/env/{v}.json", "desk")["pinned_artifacts"], [card])
        self.assertFalse(k.body.glob("data/authors/qa/research/*"))
        self.web.assert_not_called()

    def test_unmarked_and_cross_project_bodies_are_blocked(self):
        for project in (None, "other"):
            if project:
                self.isolate(project)
            with self.assertRaises(ValueError):
                studio.create_local_author(self.k, "qa", "unit")
            for note in (None, "unknown"):
                with self.assertRaises(ValueError):
                    studio.advance(self.k, "qa", self.out, note, local_only=True)
        self.assertFalse(self.prompts)

    def test_late_marker_and_different_author_are_blocked(self):
        self.k.commission("search", "qa", topic="unit")
        self.isolate()
        for aid in ("qa", "other"):
            with self.assertRaises(ValueError):
                studio.create_local_author(self.k, aid, "unit")
        self.assertEqual(len(self.prompts), 1)

    def test_web_author_does_not_switch_on_error(self):
        self.isolate()
        self.k.commission("search", "qa", topic="unit")
        self.web.side_effect = ValueError("web unavailable")
        with self.assertRaisesRegex(ValueError, "web unavailable"):
            studio.advance(self.k, "qa", self.out)
        self.assertFalse(studio.is_local_author(self.k, "qa"))
        self.k.body.write_json("data/authors/qa/selection.json", {}, "mind")
        with self.assertRaisesRegex(ValueError, "new author"):
            studio.create_local_author(self.k, "qa")
        self.assertEqual(len(self.prompts), 1)

    def test_reject_unbacked_result_instead_of_inventing_source(self):
        self.isolate()
        self.k.commission("search", "qa", topic="unit")
        self.k.observe("search", dict(kind="agent_result", author_id="qa", inquiry="000001", task="task",
                                      request_id="invented", result="unverified"))
        with self.assertRaises(ValueError):
            studio.create_local_author(self.k, "qa")
        self.assertEqual(len(self.prompts), 1)

    def test_changed_material_blocks_both_advance_and_build(self):
        self.create()
        k = self.k
        studio.advance(k, "qa", self.out)
        path, row = studio.receipts(k, "qa", "agent_result")[0]
        for rel in (path, "data/authors/qa/research.json", f"calls/requests/{row['request_id']}.json",
                    "data/authors/qa/env/v0001.json"):
            file = k.body.path(rel)
            original = file.read_bytes()
            file.write_bytes(json.dumps(dict(json.loads(original), inquiry="changed")).encode())
            with self.subTest(rel=rel):
                with self.assertRaises(ValueError):
                    committed_spec(k, self.spec, k.events.read("desk"))
                with self.assertRaises(ValueError):
                    studio.advance(k, "qa", self.out, local_only=True)
            file.write_bytes(original)
        self.assertEqual(len(self.prompts), 5)

    def test_wrong_receipt_scope_and_binding_are_rejected(self):
        self.create()
        k = self.k
        _, result = studio.receipts(k, "qa", "agent_result")[0]
        events = k.events.read("desk")
        before = events[:next(e["seq"] for e in events if e["data"].get("kind") == "agent_result")-1]
        for change in (dict(author_id="other"), dict(task="other"), dict(inquiry="000002"), dict(project="other"),
                       dict(model="other"), dict(request_id="other"), dict(url="https://invalid/")):
            event = k.observe("search", dict(result, **change), change.get("project", "proj-default"))
            with self.subTest(change=change), self.assertRaises(ValueError):
                studio._local_card(k, "qa", [*before, event], event["data"]["path"])
        ref = k.observe("search", dict(result, result="different"))["data"]["path"]
        with self.assertRaises(ValueError):
            studio._local_card(k, "qa", k.events.read("desk"), ref)

    def test_feedback_requires_bound_project_and_rendered_change(self):
        self.create()
        k = self.k
        studio.advance(k, "qa", self.out)
        with self.assertRaises(ValueError):
            studio.advance(k, "qa", self.out, self.note("other"), local_only=True)
        self.assertEqual(len(self.prompts), 5)
        note = self.note()
        self.answers[1:1] = [dict(works=[dict(genre="music", title="n", logline="n", notes="n")]), work(100)]
        for reason in ("wrong revision medium", "no rendered change"):
            with self.assertRaisesRegex(SandboxFault, reason):
                studio.advance(k, "qa", self.out, note, local_only=True)
        studio.advance(k, "qa", self.out, note, local_only=True)
        self.assertEqual(self.spec["speed"], 90)
        self.assertEqual(len(k.author_history("qa")), 3)

    def test_scoped_author_assembly_can_decline_without_running_the_model(self):
        self.create()
        k = self.k
        k.body.write("data/authors/other/secret", b"foreign-source", "mind")
        k.body.write("data/identity.md", b"private-main-mind", "mind")
        program = "data/authors/qa/assembly.js"
        code = b'''
if (typeof read !== "undefined" || typeof view_events !== "undefined" ||
    typeof view_file !== "undefined") throw Error("ambient read");
if (signal.phase === "feedback") return {adjust:false, reason:"hold-test"};
return {text:"qa-only " + JSON.stringify(signal.materials)};
'''
        k._evolve(dict(writes={program: code.decode()}))
        studio.advance(k, "qa", self.out, local_only=True)
        self.assertTrue(self.prompts[-1].startswith("qa-only "))
        self.assertNotIn("foreign-source", str(self.prompts))
        self.assertNotIn("private-main-mind", str(self.prompts))
        before = len(self.prompts)
        note = self.note()
        self.assertEqual(studio.advance(k, "qa", self.out, note, local_only=True), [])
        self.assertEqual(studio.advance(k, "qa", self.out, note, local_only=True), [])
        event, = [e for e in k.events.read("test") if e["type"] == "feedback_held"]
        self.assertEqual(event["type"], "feedback_held")
        self.assertEqual(event["data"]["decision"], dict(source=note, reason="hold-test"))
        self.assertEqual(len(self.prompts), before)
        self.assertEqual(k.author_history("qa")[-1][0], "v0002")
        k._evolve(dict(writes={program:"throw Error('new version')"}))
        from shengsheng.replay import replay_all
        result = replay_all(k)
        self.assertGreater(result["calls"],0)
        self.assertFalse(result["failed"])

    def test_world_can_withhold_an_eligible_receipt(self):
        self.k._evolve(dict(writes={"data/habitat/world.js":"return {wake:true,forward:false,writes:{}}"}))
        with patch.object(self.k, "commission", side_effect=AssertionError):
            e=self.k.observe("feedback",dict(kind="creator_csv",author_id="qa",eligible=True))
        self.assertFalse(e["data"]["forward"])
        self.assertTrue(self.k.body.exists(e["data"]["path"]))
