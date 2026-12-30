"""Synthetic public receipts and Echo inputs. No subscribed model or HTTP access."""
import json
from tempfile import TemporaryDirectory
import unittest

from bridges import research
from shengsheng.body import sha256
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.sandbox import SandboxFault


class SelectionEcho(EchoModel):
    def complete(self, messages, tools=None):
        return dict(super().complete(messages, tools), text=json.dumps(self.answer))


def environment(detail):
    rows = [dict(id=str(i), name="test", state=detail) for i in range(3)]
    return dict(zones=rows, instruments=rows, current_zone="0", sensory_apertures=["x"],
                causal_wires=["x"], patrol="x", rules=dict(intro_seconds=0, guidance_steps=1, detail=detail))


class SelectionScope(unittest.TestCase):
    path = "data/authors/qa/selection.json"

    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.echo = SelectionEcho()
        self.k = Kernel(self.root, self.echo, evolve=True)
        self.k.init()
        self.fetched = []
        self.addCleanup(setattr, research, "article", research.article)
        research.article = self.article

    def article(self, search, page):
        title = page["title"]
        self.fetched.append(title)
        if title in ("A", "B"):
            raise ValueError("missing")
        return dict(title=title, query=search["query"], query_sha256=search["sha256"], status=200,
                    url="https://example.invalid/" + title, quote="quote " + title, sha256=sha256(title.encode()))

    def search(self, titles, aid="qa", project="proj-default", inquiry=None):
        item = dict(kind="web_search", author_id=aid, inquiry=inquiry or self.plan["call"], query="a",
                    sha256=sha256("".join(titles).encode()), hits=[dict(pageid=i, title=t) for i, t in enumerate(titles)])
        return self.k.observe("search", item, project)["data"]["path"]

    def select(self):
        self.echo.answer = dict(question="unit", queries=list("abcd"), task="task")
        self.k.commission("search", "qa", topic="test")
        self.plan = self.k.body.read_json("data/authors/qa/research.json", "test")
        self.ref = self.search(list("ABCDEFG"))
        self.echo.answer = dict(titles=list("ABCD"))
        self.k.commission("select", "qa", searches=[self.ref])
        self.original = self.k.body.read(self.path, "test")
        self.base = json.loads(self.original)["call"]
        self.prefix = f"data/authors/qa/supplements/{self.base}/"

    def collect(self):
        return research.collect(self.k, "qa", self.plan, self.path, 4)

    def supplement(self, answer):
        state = research._selection(self.k, "qa", self.plan, self.path)
        self.echo.answer = answer
        self.k.commission("supplement", "qa", searches=[self.ref], selection=self.base,
                          previous=state["previous"], version=state["version"] + 1)

    def delegate(self):
        return self.k.observe("search", dict(kind="agent_result", author_id="qa", inquiry=self.plan["call"],
                                             task=self.plan["task"], result="unit"))["data"]["path"]

    def test_pinned_author_appends_and_create_and_evolve_read_the_same_sources(self):
        self.select()
        for seed in ("author", "assembly"):
            self.k.body.write(f"data/habitat/{seed}.js", b'throw Error("replacement")', "designer")
        self.supplement(dict(titles=["E", "E"]))
        with self.assertRaisesRegex(ValueError, "subscribed Codex model required"):
            self.collect()
        self.assertEqual(self.fetched, list("ABCDE"))
        self.k = Kernel(self.root, self.echo, evolve=True)
        self.supplement(dict(titles=["F"]))
        pages = self.collect()
        self.fetched.clear()
        self.assertEqual(self.collect(), pages)
        self.assertFalse(self.fetched)
        self.assertEqual(self.k.body.read(self.path, "test"), self.original)
        calls = list(self.k.events.responses("test"))
        self.assertEqual(len(calls), 4)
        first = calls[0]["trigger"]["reasons"][0]
        previous = self.base
        for version, call in enumerate(calls[2:], 1):
            trigger = call["trigger"]
            self.assertTrue(trigger["author"] and trigger["commission"])
            self.assertFalse(trigger["body_tool"])
            self.assertEqual(trigger["scope"], "proj-default")
            reason, = trigger["reasons"]
            self.assertEqual((reason["phase"], reason["author_id"]), ("supplement", "qa"))
            for key in ("program", "manager"):
                self.assertEqual(reason[key], first[key])
            row = self.k.body.read_json(f"{self.prefix}{version}.json", "test")
            self.assertEqual((row["selection"], row["previous"], row["version"]), (self.base, previous, version))
            self.assertEqual(row["call"], call["call_id"])
            self.assertEqual(row["pages"][0]["source"], self.ref)
            page = self.k.body.read_json(pages[version + 1], "test")
            self.assertEqual((page["selection"], page["selected_by"]), (self.base, row["call"]))
            previous = row["call"]
        self.echo.answer = dict(env=environment("first"), threshold=.5, adoption="unit",
                                profile=dict(pen_name="qa", experiences=["a"], genres=["b"],
                                             refusals=["c"], questions=["d"]))
        self.k.commission("create", "qa", sources=pages[:3], delegate=self.delegate())
        self.echo.answer = dict(env=environment("second"), reason="unit")
        self.k.commission("evolve", "qa", sources=pages[3:])
        env = self.k.body.read_json("data/authors/qa/env/v0002.json", "test")
        self.assertEqual([s["source"] for s in env["pinned_artifacts"]], pages)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_foreign_or_reused_hits_never_become_author_choices(self):
        self.select()
        foreign = [self.search(["peer-only"], aid="peer"), self.search(["project-only"], project="other"),
                   self.search(["another-inquiry"], inquiry="123456")]
        for ref in foreign:
            with self.assertRaises(SandboxFault):
                self.k.commission("supplement", "qa", selection=self.base, previous=self.base, version=1, searches=[ref])
        self.assertEqual(self.echo.calls, 2)
        for answer in (dict(titles=["E", "C"]), dict(titles=["peer-only"]), None):
            with self.assertRaisesRegex(SandboxFault, "invalid supplementary selection"):
                self.supplement(answer)
            self.assertEqual(json.loads(self.echo.last[-1]["content"].split("\n")[-1])["hits"], list("EFG"))
            self.assertFalse(self.k.body.glob(self.prefix + "*"))
            self.assertFalse(self.k.body.exists("desk/author.json"))
            self.assertEqual(self.k.body.read(self.path, "test"), self.original)

    def test_wrong_plan_path_project_or_page_version_cannot_hit_the_cache(self):
        self.select()
        for aid, plan in (("peer", self.plan), ("qa", dict(self.plan, call="123456"))):
            with self.assertRaises(ValueError):
                research.collect(self.k, aid, plan, self.path, 4)
        self.assertFalse(self.fetched)
        self.supplement(dict(titles=["E", "F"]))
        pages = self.collect()
        with self.assertRaisesRegex(SandboxFault, "selection changed"):
            self.k.commission("supplement", "qa", selection=self.base, previous=self.base, version=1, searches=[self.ref])
        row = self.k.body.read_json(pages[2], "test")
        delegate = self.delegate()
        for override in (dict(project="other"), dict(author_id="peer"), dict(selection="123456"),
                         dict(selected_by=self.base), dict(query="b"), dict(status=500)):
            bad = self.k.observe("search", dict(row, **override), override.get("project", "proj-default"))
            self.assertEqual(self.collect(), pages)
            with self.assertRaises(SandboxFault):
                self.k.commission("create", "qa", sources=[*pages[:2], bad["data"]["path"]], delegate=delegate)
        self.assertEqual(self.echo.calls, 3)
        self.k.body.write_json(self.prefix + "1.json", dict(row, call="123456"), "kernel")
        with self.assertRaisesRegex(ValueError, "changed author selection"):
            self.collect()

    def test_unsupported_pinned_manager_and_provider_are_not_bypassed(self):
        path = "data/habitat/author.js"
        self.k._seed(path)
        seed = self.k.body.read(path, "test")
        self.k.body.write(path, b'if(signal.phase==="supplement") throw Error("old manager")\n' + seed, "designer")
        self.select()
        self.k.body.write(path, seed, "designer")
        with self.assertRaisesRegex(ValueError, "subscribed Codex model required"):
            self.collect()
        with self.assertRaisesRegex(SandboxFault, "old manager"):
            self.supplement(dict(titles=["E"]))
        self.assertEqual(self.echo.calls, 2)
        self.assertEqual(self.k.body.read(self.path, "test"), self.original)
        self.assertFalse(self.k.body.glob(self.prefix + "*"))
