"""The host, not a tool argument or an editable program, chooses every principal."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import BodyError
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class ToolProbe(EchoModel):
    action = None
    paths = ()

    async def run(self, messages, tools, *, read, evolve, **kw):
        self.contents = []
        for path in self.paths:
            try:
                self.contents.append(read(path))
            except (BodyError, ValueError):
                self.contents.append(None)
        result = self.complete(messages, tools)
        if self.action:
            result["tool_calls"] = [dict(name=BODY, id="action", args=self.action)]
        return result


class BoundaryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.model = ToolProbe()
        self.k = Kernel(self.root, self.model, evolve=True)
        self.k.init()
        self.desk = Desk(self.k)
        self.count = 0
        self.other = ["data/authors/alice/memo", "data/habitat/author.js", "index/beta/n",
                      "data/archive/beta/v1", "data/projects/beta/n", "data/../desk/state.json",
                      "sys/pain.jsonl", "desk/history/999999.json", "outbox/999999.txt", "inbox/draft.txt"]
        for path in self.other[:5] + self.other[7:]:
            self.k.body.write(path, b"other-material", "kernel")

    def ask(self, project="proj-default", session="one", action=None, user="sample"):
        self.count += 1
        self.model.action = action
        return self.desk.turn(dict(mindId=self.desk.mind_id, projectId=project, version=1,
                                   sessionId=session, requestId=str(self.count), sources={}, user=user))

    def test_read_and_write_reject_forged_author_and_project_before_first_effect(self):
        self.model.paths = self.other
        for target in self.other:
            with self.subTest(target=target):
                self.ask(action={"author_id":"alice", "project":"beta",
                                 "writes":{"data/partial":"early", target:"mine"}})
                self.assertFalse(any(self.model.contents))
                self.assertFalse(self.k.body.exists("data/partial"))
                self.assertIn("error", self.k.events.read("test")[-1]["data"])
        self.assertEqual((self.root / self.other[0]).read_text(), "other-material")

    def test_tool_storage_programs_and_signal_state_survive_only_in_their_project(self):
        for project in ("proj-default", "alpha", "beta"):
            body = "value-" + project
            script = 'return [{role:"user",content:view_file("data/piece") + "' + body + '"}]'
            handler = 'return {state:signal.key,writes:{"data/emit.txt":(state || "-")+read("data/piece")}}'
            self.ask(project, action={"writes":{"data/piece":body, "data/on_signal.js":handler, "data/assemble.js":script}})
        self.k = Kernel(self.root, self.model, evolve=True)
        self.desk = Desk(self.k)
        self.model.paths = ["data/piece"]
        for project in ("beta", "alpha", "proj-default"):
            body = "value-" + project
            self.ask(project)
            self.assertEqual(self.model.contents, [body])
            self.assertEqual(self.model.last[0]["content"], body * 2)
            delivery = self.k.on_signal(dict(key=project, project=project))
            self.assertEqual(self.k.body.read(delivery, "test"), ("-" + body).encode())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_subscriber_cannot_copy_private_records_or_retarget_itself(self):
        for path in self.other[:5] + self.other[7:]:
            code = 'return {writes:{"data/emit.txt":read(' + json.dumps(path) + ')}}'
            self.k._evolve(dict(writes={"data/on_signal.js": code}))
            self.assertIsNone(self.k.on_signal({"project":"proj-default"}))
        self.k._evolve(dict(writes={"data/on_signal.js":
            'return {project:"beta",writes:{"data/authors/alice/memo":"wrong"}}'}))
        self.k.on_signal({"project":"proj-default"})
        self.assertEqual((self.root / self.other[0]).read_text(), "other-material")

    def test_assembly_cannot_read_outbox_foreign_events_ledger_or_previous_session(self):
        self.ask("alpha", user="other-material")
        self.ask(user="other-material")
        code = 'return [{role:"user",content:JSON.stringify([view_events(100),view_ledger()])}]'
        self.k.body.write("data/assemble.js", code.encode(), "designer")
        self.ask(session="two")
        content = str(self.model.last)
        self.assertNotIn("other-material", content)
        self.assertNotIn("data/authors/alice", content)
        for path in self.other + ["desk/history/000002.json","log/events.jsonl","ledger/costs.jsonl"]:
            with self.subTest(path=path):
                code = 'return [{role:"user",content:view_file(' + json.dumps(path) + ') || "empty"}]'
                self.k.body.write("data/assemble.js", code.encode(), "designer")
                self.ask(session="two")
                self.assertNotIn("other-material", str(self.model.last))
                record = self.k.body.read_json(f"calls/{self.count:06d}.json", "test")
                self.assertNotIn(path, record["files"])
        self.assertFalse(replay_all(self.k)["failed"])

    def test_first_project_changes_do_not_change_other_project_seeds(self):
        self.ask(action={"writes":{"data/identity.md":"other-material",
                                   "data/assemble.js":'return [{role:"user",content:"other-material"}]'}})
        self.ask("another")
        self.assertNotIn("other-material", str(self.model.last))
        self.ask()
        self.assertIn("other-material", str(self.model.last))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_pending_reasons_and_pain_cannot_disclose_another_project(self):
        (self.root / "inbox/draft.txt").unlink()
        self.k._install("a","once",due=0,project="alpha")
        self.k._install("b","once",due=0,project="beta")
        self.k.pain("sandbox_fault","private","other-fault")
        for expected in ("alpha", "beta"):
            key = self.k.tick()
            call = self.k.body.read_json(f"calls/{key}.json", "test")
            self.assertEqual([r["project"] for r in call["trigger"]["reasons"]], [expected])
            self.assertNotIn("other-fault", str(self.model.last))
            self.assertEqual("other-material" in str(self.model.last), expected == "beta")
        self.assertFalse(self.k.tick())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_replay_uses_only_the_pinned_file_even_after_replacement_by_a_link(self):
        self.ask(action={"writes":{"data/assemble.js":'return ["identity"]'}})
        self.ask()
        path = self.root / "data/identity.md"
        path.unlink()
        path.symlink_to(self.root / self.other[0])
        self.assertFalse(replay_all(self.k)["failed"])
        with self.assertRaises(DeskError):
            self.ask()
        self.assertEqual(self.model.calls, 2)
        self.assertNotIn("other-material", str(self.model.last))
        self.assertEqual(json.loads(self.k.body.read("sys/pain.jsonl","test"))["kind"], "assembly_fault")

    def test_author_keeps_commission_program_and_manager_after_seed_change(self):
        class Author(EchoModel):
            def complete(self, messages, tools=None):
                return dict(super().complete(messages, tools), text="{}")
        self.k.model = Author()
        def seed(tag):
            code = """
if (!signal.answer) return {state:"TAG"}
return {kind:"trial",writes:{["data/authors/"+signal.author_id+"/"+signal.phase]:"TAG"}}
""".replace("TAG", tag)
            self.k.body.write("data/habitat/author.js",code.encode(),"designer")
            self.k.body.write("data/habitat/assembly.js", ('return {text:"'+tag+' "+signal.state}').encode(), "designer")
        seed("one")
        self.k.commission("start", "first")
        seed("two")
        self.k = Kernel(self.root,self.k.model,evolve=True)
        for author, expected in [("second","two"), ("first","one")]:
            self.k.commission("next", author)
            self.assertEqual(self.k.model.last[-1]["content"], expected+" "+expected)
            self.assertEqual((self.root/f"data/authors/{author}/next").read_text(), expected)
        self.assertFalse(replay_all(self.k)["failed"])
