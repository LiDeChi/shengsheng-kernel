import json
import tempfile
import unittest
from pathlib import Path

from shengsheng.assembler import SCRIPT
from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all, replay_call


class AssemblyProgramTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = Kernel(tmp.name, EchoModel(), evolve=True)
        self.kernel.init()
        self.script = self.root / SCRIPT

    def turn(self, desk, key):
        state = desk.state("proj-default")
        return desk.turn(dict(mindId=state["mindId"], projectId="proj-default", version=state["version"],
                              requestId=key, sources={"history": ["prior"]}, user=key))

    def test_mind_moves_one_step_without_rebuilding_the_rest(self):
        initial = self.script.read_text()
        modified = initial.replace('  "assembly/notes.js",\n', '').replace('\n];', '\n  "assembly/notes.js",\n];')
        self.assertNotEqual(initial, modified)
        self.assertLessEqual(len(initial.encode()), 4096)
        desk, model = Desk(self.kernel), self.kernel.model
        complete = model.complete

        def edit(messages, tools):
            self.assertIn(initial, messages[1]["content"])
            result = complete(messages, tools)
            result["tool_calls"] = [dict(name=BODY, id="edit", args=dict(writes={SCRIPT: modified, "index/a": "remember"}))]
            return result

        model.complete = edit
        first = self.turn(desk, "first")
        model.complete = complete
        self.assertEqual(model.last[-1]["content"], "first")
        self.assertEqual(self.script.read_text(), modified)
        second = self.turn(desk, "second")
        self.assertNotEqual(first["manifest"]["script_sha256"], second["manifest"]["script_sha256"])
        self.assertEqual(second["manifest"]["historyMessages"], 1)
        self.assertEqual(model.last[-2]["content"], "second")
        self.assertIn("remember", model.last[-1]["content"])
        self.script.unlink()
        self.assertEqual(replay_all(self.kernel)["failed"], [])
        self.assertFalse(self.script.exists())

    def test_missing_script_seeded_only_on_live_wake(self):
        initial = self.script.read_bytes()
        self.script.unlink()
        self.kernel.say("inbox-unique")
        call = self.kernel.tick()
        self.assertEqual(self.script.read_bytes(), initial)
        stored = json.loads((self.root / f"calls/{call}.json").read_text())
        self.assertEqual(stored["segments"][-1]["id"], "trigger")
        self.assertTrue(replay_call(self.kernel, call)["derived_ok"])

    def test_omission_and_invalid_steps_preserve_user(self):
        desk = Desk(self.kernel)
        for i, plan in enumerate((["costs"], ["unknown"], ["notes", "notes"])):
            script = "return " + json.dumps(plan)
            self.script.write_text(script)
            self.turn(desk, str(i))
            messages = self.kernel.model.last
            self.assertEqual(messages[-1], dict(role="user", content=str(i)))
            self.assertEqual(messages[0]["content"].startswith("Repair "), i != 0)
            self.assertEqual(self.script.read_text(), script)
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_change_source_transform_and_order_through_body_tool(self):
        model = self.kernel.model
        complete = model.complete
        desk = Desk(self.kernel)

        def edit(messages, tools):
            result = complete(messages, tools)
            writes = {SCRIPT: 'return ["assembly/select.js","assembly/user.js","assembly/notes.js"]',
                      "data/assembly/select.js": 'return [{role:"user", content:view_file("data/choice").toUpperCase()}]',
                      "data/choice": "from-file", "index/n": "last-note"}
            result["tool_calls"] = [dict(name=BODY, id="edit", args=dict(writes=writes))]
            return result

        model.complete = edit
        self.turn(desk, "start")
        model.complete = complete
        self.turn(desk, "next")
        self.assertEqual([m["content"] for m in model.last[:2]], ["FROM-FILE", "next"])
        self.assertIn("last-note", model.last[-1]["content"])
        (self.root / "data/assembly/select.js").write_text('return [{role:"user",content:view_events(1)[0].type}]')
        (self.root / "data/choice").unlink()
        self.turn(desk, "again")
        self.assertEqual(model.last[0]["content"], "wake")
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_isolation_timeout_and_budget_keep_later_steps_and_user(self):
        desk = Desk(self.kernel)
        files = {
            "first": 'globalThis.secret = "from-first"; return [{role:"user",content:"first"}]',
            "timeout": "while(true){}",
            "bad": 'return ["identity", "missing"]',
            "large": 'return [{role:"user",content:" hello".repeat(6500)}]',
            "empty": "return []",
            "last": 'return [{role:"user",content:typeof secret}]',
        }
        for name, code in files.items():
            (self.root / f"data/assembly/{name}.js").write_text(code)
        plan = [f"assembly/{name}.js" for name in files] + ["assembly/gone.js", "assembly/../assemble.js"]
        self.script.write_text("return " + json.dumps(plan))
        self.turn(desk, "required")
        contents = [m["content"] for m in self.kernel.model.last]
        self.assertEqual(contents[0], "first")
        self.assertIn("undefined", contents)
        self.assertIn("timeout: 50ms", str(contents))
        self.assertIn("token ceiling", str(contents))
        self.assertIn("expected assembly/name.js", str(contents))
        self.assertEqual(contents[-1], "required")
        self.assertEqual(len(contents), 8)
        (self.root / "data/assembly/timeout.js").write_text("return []")
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_path_and_size_limits(self):
        with self.assertRaises(ValueError):
            self.kernel._checked({"writes": {"data/assembly/test.js": "界" * 1400}})
        self.script.write_text('return ["assembly/observations.js", "assembly/user.js"]')
        desk = Desk(self.kernel)
        result = self.turn(desk, "original")
        self.assertEqual(result["manifest"]["historyMessages"], 1)
        self.assertEqual(self.kernel.model.last[-1]["content"], "original")

    def test_step_can_read_and_transform_filtered_source(self):
        self.script.write_text('return ["assembly/choose.js"]')
        (self.root / "data/assembly/choose.js").write_text(
            'const text = view_source("observations"); return [{role:"user",content:text.toUpperCase()}];')
        self.turn(Desk(self.kernel), "question")
        self.assertIn("PRIOR", self.kernel.model.last[0]["content"])
        self.assertEqual(self.kernel.model.last[-1]["content"], "question")
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_entry_limit_and_untrusted_step_results(self):
        self.script.write_text('return Array(17).fill("assembly/identity.js")')
        desk = Desk(self.kernel)
        self.turn(desk, "question")
        self.assertIn("maximum 16", self.kernel.model.last[0]["content"])
        self.assertEqual(self.kernel.model.last[-1]["content"], "question")
        self.script.write_text('return ["assembly/user.js"]')
        self.turn(desk, "next")
        path = self.root / "calls/000002.json"
        record = json.loads(path.read_text())
        record["step_runs"]["0"]["output"] = [{"role": "user", "content": "forged"}]
        path.write_text(json.dumps(record))
        result = replay_call(self.kernel, "000002")
        self.assertFalse(result["derived_ok"])
        self.assertNotIn("forged", str(result["messages"]))

    def test_failed_step_notice_does_not_overflow_successful_context(self):
        from shengsheng.models import count_prompt
        from unittest.mock import patch
        self.script.write_text('return ["assembly/one.js","assembly/missing.js","assembly/user.js"]')
        (self.root / "data/assembly/one.js").write_text('return [{role:"user",content:"kept"}]')
        desk = Desk(self.kernel)
        self.turn(desk, "baseline")
        tools = self.kernel.body.read_json("calls/000001.json", "test")["tools"]
        expected = [dict(role="user", content=text) for text in ("kept", "question")]
        with patch("shengsheng.assembler.INPUT_LIMIT", count_prompt(expected, tools)):
            self.turn(desk, "question")
            self.assertEqual(self.kernel.model.last, expected)
            self.assertTrue(replay_call(self.kernel, "000002")["derived_ok"])

    def test_scoped_note_candidates_and_step_cannot_reintroduce_foreign_text(self):
        desk = Desk(self.kernel)
        for path in ("index/proj-default/current", "index/other/newer"):
            self.kernel.body.write(path, path.encode(), "mind")
        self.turn(desk, "current")
        self.assertIn("index/proj-default/current", str(self.kernel.model.last))
        self.assertNotIn("index/other/newer", str(self.kernel.model.last))
        self.kernel.body.write("data/assembly/notes.js", b'return {notes:["index/other/newer"]}', "mind")
        self.turn(desk, "repair")
        self.assertNotIn("index/other/newer", str(self.kernel.model.last))
        self.assertEqual(self.kernel.model.last[-1]["content"], "repair")
        self.assertFalse(replay_all(self.kernel)["failed"])

    def test_signal_controls_wake_and_delay_without_dropping_user_input(self):
        self.kernel._evolve(dict(writes={"data/on_signal.js":
            'return {wake:signal.go,next_timer_s:25,state:{seen:signal.go}}'}))
        self.kernel.on_signal(dict(go=False,project="proj-default"))
        self.assertFalse(self.kernel.signal_wake)
        self.assertFalse(self.kernel.body.exists("wake/signals.jsonl"))
        timer, = [t for t in self.kernel.body.read_json("wake/triggers.json","desk") if t["id"]=="self_timer"]
        self.assertAlmostEqual(timer["due"], self.kernel.body.clock()+25, delta=1)
        self.kernel.on_signal(dict(go=True,project="proj-default"))
        self.assertTrue(self.kernel.signal_wake)
        self.turn(Desk(self.kernel), "direct")
        self.assertEqual(self.kernel.model.last[-1]["content"], "direct")
