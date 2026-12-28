import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from shengsheng.codex import CodexModel, LoginRequired, parse_turn
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all


def reply(calls):
    text = json.dumps({"text": "已整理", "calls": calls})
    return "\n".join(map(json.dumps, [
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 41, "output_tokens": 9}},
    ]))


class SubscriptionTest(unittest.TestCase):
    @patch("shengsheng.codex.subprocess.run")
    def test_login_required_before_sending_input(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "Logged in using an API key")
        with self.assertRaises(LoginRequired):
            CodexModel().complete([{"role": "user", "content": "private"}])
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(run.call_args.kwargs["input"])

    @patch("shengsheng.codex.subprocess.run")
    @patch.dict("os.environ", {"SHENGSHENG_CODEX_MODEL": ""})
    def test_cli_turn_and_offline_replay(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT"),
            subprocess.CompletedProcess([], 0, reply([]), ""),
        ]
        with tempfile.TemporaryDirectory() as root:
            kernel = Kernel(root, CodexModel())
            kernel.init()
            kernel.say("整理任务")
            call = kernel.tick()
            record = kernel.body.read_json(f"calls/{call}.json", "test")
            self.assertEqual((record["prompt_tokens"], record["completion_tokens"]), (41, 9))
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.3-astra")
            self.assertEqual(record["model"], "gpt-6.3-astra")
            prompt = run.call_args.kwargs["input"]
            self.assertIn("整理任务", prompt)
            self.assertEqual(kernel.body.blob_get(record["driver_input"], "test").decode(), prompt)
            self.assertEqual(replay_all(kernel)["failed"], [])
            self.assertEqual(run.call_count, 2)

    @patch.dict("os.environ", {"SHENGSHENG_CODEX_MODEL": "subscription-model"})
    def test_explicit_experiment_model_takes_precedence(self):
        self.assertEqual(CodexModel().name, "subscription-model")
        self.assertEqual(CodexModel("trial-model").name, "trial-model")

    def test_surface_tools(self):
        output = reply([{"name": "create", "arguments": '{"kind":"checklist"}'}])
        self.assertEqual(parse_turn(output, ["create"])["tool_calls"][0]["args"], {"kind": "checklist"})
        with self.assertRaises(ValueError):
            parse_turn(output, [])
        with self.assertRaises(ValueError):
            parse_turn("", [])

    def test_provider_refusals_are_not_replies(self):
        from shengsheng.codex import CodexRefused, UsageLimitReached, _result
        for message, exc in (("HTTP 429",UsageLimitReached),("HTTP 401",LoginRequired),("rejected",CodexRefused)):
            raw = json.dumps(dict(type="turn.failed", error=dict(message=message)))
            for code in (0,1):
                with self.assertRaises(exc):
                    _result(code, raw, "", [], "unit")

    @patch("shengsheng.codex.subprocess.run")
    def test_delegate_sees_only_task_and_refusal_cannot_be_adopted(self, run):
        from bridges.studio import delegate
        from bridges.research import receipts
        from shengsheng.codex import CodexRefused
        task = dict(call="unit", task="unit-task", topic="private-sentinel")
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT"),
            subprocess.CompletedProcess([], 0, reply([]), ""),
        ]
        with tempfile.TemporaryDirectory() as root:
            k = Kernel(root, None, evolve=True)
            k.init()
            with self.assertRaises(CodexRefused):
                delegate(k, "unit", task)
            self.assertEqual(receipts(k, "unit", "agent_result"), [])
            self.assertIn("unit-task", run.call_args.kwargs["input"])
            self.assertNotIn("private-sentinel", run.call_args.kwargs["input"])
            self.assertFalse(replay_all(k)["failed"])

    @patch("bridges.research.article")
    @patch.object(CodexModel, "complete")
    def test_supplement_only_unused_hits_and_reuse_previous_pages(self, complete, article):
        from bridges.research import collect
        from shengsheng.body import canonical
        from shengsheng.codex import UsageLimitReached
        with tempfile.TemporaryDirectory() as root:
            k = Kernel(root, CodexModel(), evolve=True)
            k.init()
            plan = dict(call="unit", question="unit", queries=["unit"])
            search = dict(kind="web_search", author_id="a", inquiry="unit", query="unit",
                          hits=[dict(title=t) for t in ("lost", "retained", "unused")])
            ref = k.observe("search", search)["data"]["path"]
            k.observe("search", dict(search, inquiry="other", hits=[dict(title="wrong-inquiry")]))
            path = "data/authors/a/selection.json"
            sel = dict(call="select", pages=[dict(hit, source=ref) for hit in search["hits"][:2]])
            k.artifact("facts", path, canonical(sel), "mind")
            saved = k.observe("search", dict(kind="web_page", selection="select", title="retained", author_id="a"))
            article.side_effect = [ValueError("unavailable"), ValueError("unavailable"), dict(title="unused")]
            complete.side_effect = [UsageLimitReached(), dict(text=json.dumps(dict(titles=["unused"])),
                                                               prompt_tokens=10, completion_tokens=4, tool_calls=[])]
            self.assertRaises(UsageLimitReached, collect, k, "a", plan, path, 2)
            self.assertEqual(complete.call_count, 1)
            self.assertEqual(k.body.read_json(path, "test"), sel)
            pages = collect(k, "a", plan, path, 2)
            self.assertEqual(pages[0], saved["data"]["path"])
            self.assertEqual(k.body.read_json(pages[1], "test")["title"], "unused")
            self.assertNotIn("wrong-inquiry", str(complete.call_args))
            self.assertEqual(k.body.read_json(path, "test")["pages"][:2], sel["pages"])
            self.assertEqual(k.body.read_json(path, "test")["pages"][-1]["source"], ref)
            self.assertEqual(collect(k, "a", plan, path, 2), pages)
            self.assertEqual((complete.call_count, article.call_count), (2, 3))
            self.assertFalse(replay_all(k)["failed"])
