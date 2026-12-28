"""Offline paper turns, including the real parser, command schema, replay and loopback transport."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from shengsheng.codex import CodexModel, UsageLimitReached, parse_turn
from shengsheng.body import sha256
from shengsheng.desk import Desk, DeskError, make_server
from shengsheng.kernel import GUARD, Kernel
from shengsheng.replay import replay_all

SOL, ASTRA, SMALL = "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-sol"
ANNOTATE = "pangye_annotate_component"


class OfflineKernel(Kernel):
    """Replace only the process boundary with recorded CLI events in a disposable body."""
    def _infer(self, messages, tools, snapshot, role, delta=None, *, model=None, flight=None):
        async def run(cwd, names=None, prompt=None):
            if names is None: return
            argv, _, _ = model._command(cwd, names)
            schema = json.loads(Path(argv[-2]).read_bytes())
            self.executions.append((model.name, prompt, names, schema, argv))
            self.entered.set()
            if not await asyncio.to_thread(self.release.wait, 5): raise TimeoutError
            answer = self.outputs.get(role, dict(text="final"))
            if isinstance(answer, Exception): raise answer
            events = [dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(answer))),
                      dict(type="turn.completed", usage=dict(input_tokens=42, output_tokens=6))]
            return dict(parse_turn("\n".join(map(json.dumps, events)), names), driver_input=prompt)
        model._async_run = run
        return super()._infer(messages, tools, snapshot, role, delta, model=model, flight=flight)


class PaperRouteTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.k = k = OfflineKernel(temp.name, CodexModel(ASTRA), evolve=True)
        k.init()
        self.desk = Desk(k, studio_paper=True)
        self.request = dict(op="turn", studioPaper=True, projectId="proj-default", sessionId="one",
                            mindId=self.desk.mind_id, version=1, requestId="r", user="frozen-question",
                            format="tool-format", sources=dict(history=["same-session"], component=["component-sentinel"]),
                            paperFacts=["accepted-work"], paperView=dict(index=1),
                            surfaceTools=[dict(type="function", function=dict(name=ANNOTATE))])
        k.outputs = dict(paper_auto=dict(text="answer", consult=False),
                         paper_main=dict(text="public-decision", calls=[dict(name=ANNOTATE, arguments='{"targetType":"work"}')]))
        k.executions = []
        k.release, k.entered = threading.Event(), threading.Event()
        k.release.set()

    def call(self, body=None):
        result = self.desk.turn(body or self.request)
        call = self.desk.read(f"calls/{result['manifest']['callId']}.json")
        self.assertEqual(result["manifest"], result["state"]["traces"][0]["manifest"])
        self.assertEqual(call["commit"]["entry"], call["call_id"])
        self.assertFalse(replay_all(self.k)["failed"])
        return result, call

    def test_default_one_read_only_fast_turn_and_recovered_receipt(self):
        k, request = self.k, self.request
        k.on_signal(dict(project="proj-default"), queue=False)
        self.assertTrue(k.body.exists("data/listener.json"))
        self.desk.surface("proj-default", request)
        result, call = self.call()
        self.assertEqual((result["agent"], result["model"], result["consulted"], result["mainModel"]), ("auto", SOL, False, ASTRA))
        self.assertEqual((result["toolCalls"], result["deskActions"], result["content"]), ([], [], "answer"))
        (model, prompt, tools, schema, argv), = k.executions
        self.assertEqual((model, tools, set(schema["required"])), (SOL, [], {"text", "consult"}))
        for field in ("生生", "same-session", "accepted-work", "component-sentinel", "frozen-question"):
            self.assertIn(field, prompt)
        for field in ("tool-format", ANNOTATE, "upward_signal", "data/listener.json"):
            self.assertNotIn(field, prompt)
        for flag in ("--no-read-memories", "--no-subagents", 'model_reasoning_effort="low"', "read-only", "shell_tool"):
            self.assertIn(flag, argv)
        self.assertEqual([s["id"] for s in call["segments"]], ["paper-auto", "observations", "user"])
        self.assertNotIn("data/listener.json", call["files"])
        self.assertGreater(call["wall_ms"], 0)
        self.assertEqual(len(k.body.glob("desk/history/**/*.json")), 1)
        self.assertEqual((call["prompt_tokens"], call["completion_tokens"]), (42, 6))
        desk = Desk(k, studio_paper=True)
        same = desk.turn(dict(request, paperFacts=["progress has changed"], paperRoute=dict(agent="auto", model=SOL)))
        self.assertEqual(result["manifest"], same["manifest"])
        for change in (dict(studioPaper=False), dict(user="changed"), dict(paperView=dict(index=2)),
                       dict(paperRoute=dict(agent="consult", model=SOL)), dict(paperRoute=dict(agent="auto", model=SMALL))):
            with self.assertRaisesRegex(DeskError, "REQUEST_CONFLICT"): desk.turn(dict(request, **change))
        self.assertEqual(len(k.executions), 1)

    def test_handoff_is_one_turn_and_only_main_can_request_actions(self):
        k = self.k
        k.outputs["paper_auto"] = dict(text="", consult=True)
        result, call = self.call()
        self.assertEqual([s["role"] for s in call["steps"]], ["auto", "main", "reply"])
        self.assertEqual([r[0] for r in k.executions], [SOL, ASTRA, SOL])
        self.assertEqual([r[2] for r in k.executions], [[], [ANNOTATE], []])
        self.assertTrue(all("frozen-question" in r[1] and "accepted-work" in r[1] for r in k.executions))
        self.assertIn("tool-format", k.executions[1][1])
        self.assertIn("public-decision", k.executions[-1][1])
        self.assertEqual(call["paper_note_sha256"], sha256(self.request["user"].encode()))
        self.assertIn("待保存的批注原文", k.executions[-1][1])
        self.assertNotIn("targetType", k.executions[-1][1])
        self.assertTrue(result["consulted"])
        self.assertEqual(result["toolCalls"][0]["name"], ANNOTATE)
        self.assertEqual((result["content"], call["prompt_tokens"], call["completion_tokens"]), ("final", 126, 18))
        self.assertEqual(len(k.body.glob("calls/*.json")), 1)
        self.assertEqual(len(k.body.glob("desk/history/**/*.json")), 1)
        self.assertFalse(k.body.exists("wake/signals.jsonl"))
        self.assertNotIn("public-decision", json.dumps(result))
        self.assertEqual(self.desk.turn(self.request)["content"], "final")
        self.assertEqual(len(k.executions), 3)
        k.body.path("blobs/" + call["steps"][1]["output"]).write_bytes(b"tampered")
        self.assertEqual(replay_all(k)["failed"], [call["call_id"]])

    def test_work_annotation_is_checked_before_the_final_reply(self):
        original, note = "只把「转场太快了」留在这里。", "转场太快了"
        request = dict(self.request, user=original, paperRoute=dict(agent="consult", model=SOL))
        def choose(text):
            self.k.outputs["paper_main"]["calls"][0]["arguments"] = json.dumps(dict(targetType="work", note=text))
        for text in ("改写的意见", "", "转场快了", None):
            choose(text)
            with self.assertRaisesRegex(DeskError, "DESK_MODEL_UNAVAILABLE"): self.desk.turn(request)
        choose(note)
        with self.assertRaisesRegex(DeskError, "DESK_MODEL_UNAVAILABLE"):
            self.desk.turn(dict(request, paperView=None))
        self.assertTrue(all(r[0] == ASTRA for r in self.k.executions))
        reply, call = self.call(request)
        self.assertEqual(call["paper_note_sha256"], sha256(note.encode()))
        self.assertEqual(reply["toolCalls"][0]["args"]["note"], note)
        last = json.loads(self.k.executions[-1][1].split("\n",1)[1])["messages"][-1]["content"]
        self.assertIn(note, last)
        self.assertNotIn(original, last)
        self.assertEqual(self.desk.read(self.k.body.glob("desk/history/**/*.json")[0])["user"], original)

    def test_explicit_consult_and_one_public_reply(self):
        response, call = self.call(dict(self.request, paperRoute=dict(agent="consult", model=SMALL)))
        self.assertEqual([s["model"] for s in call["steps"]], [ASTRA, SMALL])
        self.assertEqual((response["agent"], response["model"], response["consulted"]), ("consult", SMALL, True))
        self.assertEqual(response["state"]["model"], ASTRA)
        self.assertEqual(self.k.model.name, ASTRA)
        self.assertEqual(self.k.body.blob_get(call["driver_input"], "test").decode(), self.k.executions[-1][1])

    def test_pi_voice_uses_one_history_and_never_runs_main_actions(self):
        from shengsheng.paper_voice import PiVoice, PiLoginRequired
        async def respond(model, messages, tools):
            from shengsheng.codex import codex_prompt
            self.assertIsNone(tools)
            self.assertIn("JSON", messages[0]["content"])
            return dict(text="" if model.voice == "auto" else "done", tool_calls=[], prompt_tokens=11,
                        completion_tokens=5, driver_input=codex_prompt(messages, tools),
                        **({"consult": True} if model.voice == "auto" else {}))
        route = dict(agent="auto", runner="pi", model="gpt-6-luna")
        request = dict(self.request, paperRoute=route)
        with patch.object(PiVoice, "run", respond):
            result, call = self.call(request)
            self.assertEqual([s["runner"] for s in call["steps"]], ["pi", "codex", "pi"])
            self.assertEqual([s["model"] for s in call["steps"]], [route["model"], ASTRA, route["model"]])
            self.assertEqual((result["runner"], result["manifest"]["runner"]), ("pi", "pi"))
            self.assertEqual(len(self.k.executions), 1)
            self.assertEqual(len(self.k.body.glob("desk/history/**/*.json")), 1)
            self.assertEqual(result["toolCalls"][0]["name"], ANNOTATE)
            with self.assertRaisesRegex(DeskError, "REQUEST_CONFLICT"):
                self.desk.turn(dict(request, paperRoute=dict(route, runner="codex")))
        with patch.object(PiVoice, "run", side_effect=PiLoginRequired()):
            with self.assertRaisesRegex(DeskError, "PI_LOGIN_REQUIRED"):
                self.desk.turn(dict(request, requestId="more"))
        self.assertEqual(len(self.k.executions), 1)
        self.assertFalse(replay_all(self.k)["failed"])

    @patch("shengsheng.paper_voice._rejected_login", None)
    def test_rejected_login_survives_restart_but_does_not_follow_a_new_login(self):
        from shengsheng import paper_voice as voice
        def expired(*args):
            voice.reject_pi_login(voice.pi_login_state()[0])
            raise voice.PiLoginRequired()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, HOME=temp):
            route = dict(agent="auto", runner="pi", model=SOL)
            with patch.object(voice.PiVoice, "run", side_effect=expired):
                with self.assertRaisesRegex(DeskError, "PI_LOGIN_REQUIRED"):
                    self.desk.turn(dict(self.request, paperRoute=route))
            voice._rejected_login = None
            Desk(self.k, studio_paper=True)
            self.assertTrue(voice.pi_login_state()[1])
            auth = Path(temp)/".pi/agent/auth.json"
            auth.parent.mkdir(parents=True)
            auth.touch()
            Desk(self.k, studio_paper=True)
            self.assertFalse(voice.pi_login_state()[1])

    def test_main_or_reply_failure_never_issues_an_action_or_falls_back(self):
        k = self.k
        k.outputs["paper_auto"] = dict(consult=True, text="")
        k.outputs["paper_main"] = UsageLimitReached()
        with self.assertRaisesRegex(DeskError, "CODEX_USAGE_LIMIT"): self.desk.turn(self.request)
        self.assertEqual([r[0] for r in k.executions], [SOL, ASTRA])
        k.outputs["paper_main"] = dict(text="decision", calls=[dict(name=ANNOTATE, arguments="{}")])
        k.outputs["paper_reply"] = dict(text="forged", calls=[dict(name=ANNOTATE, arguments="{}")])
        with self.assertRaisesRegex(DeskError, "DESK_MODEL_UNAVAILABLE"): self.desk.turn(dict(self.request, requestId="second"))
        self.assertEqual(k.body.glob("calls/*.json"), [])
        self.assertEqual(k.body.glob("desk/history/**/*.json"), [])
        self.assertFalse(self.desk.pending)
        self.assertFalse(k.inflight)
        self.assertFalse(replay_all(k)["failed"])

    def test_handoff_fails_closed_and_plain_json_is_text(self):
        k = self.k
        for index, malformed in enumerate([dict(text="yes"), dict(consult="no", text="x"), dict(consult=True, text="args"),
                                           dict(consult=False, text="x", upward_signal={}),
                                           dict(consult=False, text="", calls=[dict(name=ANNOTATE, arguments="{}")]),
                                           dict(consult=False, text='{"consult":true,"text":""}')]):
            k.outputs["paper_auto"] = malformed
            with self.assertRaisesRegex(DeskError, "DESK_MODEL_UNAVAILABLE"):
                self.desk.turn(dict(self.request, requestId=str(index)))
        k.outputs["paper_auto"] = dict(consult=False, text='{"hello":"world"}')
        self.assertEqual(self.call()[0]["content"], '{"hello":"world"}')
        self.assertTrue(all(r[0] == SOL for r in k.executions))
        self.assertFalse(k.body.exists("wake/signals.jsonl"))

    def test_budget_across_steps_and_invalid_route(self):
        for bad in (None, {}, dict(agent="codex", model=SOL), dict(agent="auto", model=ASTRA), dict(agent="auto", model=SOL, x=1)):
            self.assertRaises(DeskError, self.desk.turn, dict(self.request, paperRoute=bad))
        for change in (dict(projectId="other"), dict(mindId="other"), dict(version=0), dict(op="other"),
                       dict(surfaceTools=[dict(function=dict(name="upward_signal"))])):
            self.assertRaises(DeskError, self.desk.turn, dict(self.request, **change))
        self.assertRaises(DeskError, Desk(self.k).turn, self.request)
        self.desk = Desk(self.k, studio_paper=True)
        self.assertFalse(self.k.executions)
        guard = self.desk.read(GUARD)
        guard["budget"]["max_model_calls"] = 1
        self.k.body.write_json(GUARD, guard, "designer")
        self.k.outputs["paper_auto"] = dict(consult=True, text="")
        with self.assertRaisesRegex(DeskError, "BUDGET_EXHAUSTED"): self.desk.turn(self.request)
        self.assertEqual([r[0] for r in self.k.executions], [SOL])
        self.assertEqual(self.k.inflight, 0)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_busy_main_and_concurrent_sessions_keep_separate_frozen_inputs(self):
        k = self.k
        k.active = object()
        k.release.clear()
        other = dict(self.request, sessionId="two", user="second-user", paperFacts=["second-work"],
                     sources={}, paperRoute=dict(agent="auto", model=SMALL))
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.desk.turn, self.request)
            try:
                self.assertTrue(k.entered.wait(2))
                with self.assertRaisesRegex(DeskError, "REQUEST_CONFLICT"):
                    self.desk.turn(dict(other, sessionId="one"))
                same = pool.submit(self.desk.turn, self.request)
                separate = pool.submit(self.desk.turn, other)
            finally: k.release.set()
            self.assertEqual(first.result()["manifest"], same.result()["manifest"])
            self.assertEqual(separate.result()["model"], SMALL)
        self.assertEqual(len(k.executions), 2)
        self.assertNotIn("second-work", k.executions[0][1])
        self.assertNotIn("accepted-work", k.executions[1][1])
        self.assertNotIn("same-session", k.executions[1][1])
        self.assertTrue(k.active)
        self.assertFalse(self.desk.pending)
        self.assertFalse(k.inflight)
        self.assertFalse(replay_all(k)["failed"])

    def test_overlapping_duplicates_share_a_failed_main_decision(self):
        k = self.k
        k.release.clear()
        k.outputs["paper_main"] = UsageLimitReached()
        request = dict(self.request, paperRoute=dict(agent="consult", model=SOL))
        waiting = threading.Event()
        def duplicate():
            with self.desk.lock:
                waiting.set()
                return self.desk._turn(request)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.desk.turn, request)
            try:
                self.assertTrue(k.entered.wait(2))
                second = pool.submit(duplicate)
                self.assertTrue(waiting.wait(2))
            finally: k.release.set()
            for flight in (first, second):
                with self.assertRaisesRegex(DeskError, "CODEX_USAGE_LIMIT"): flight.result()
        self.assertEqual([r[0] for r in k.executions], [ASTRA])
        self.assertFalse(self.desk.pending)

    def test_budget_and_scoped_facts_are_checked_before_delivery(self):
        k = self.k
        channels = k.rules.load("0001", "desk")[1]["channels"]
        channels["workspace"]["delivery"] = "off"
        channels["component"]["budget"] = 8
        k.rules.set_param("channels", channels, "desk")
        request = dict(self.request, paperFacts=["private"], version=2,
                       sources=dict(component=["too-large-to-fit", "included"],
                                    history=[dict(sessionId="other", text="wrong-session"),
                                             dict(projectId="other", text="wrong-project"), "allowed-history"]))
        result, _ = self.call(request)
        prompt = k.executions[0][1]
        for blocked in ("wrong-session", "wrong-project", "too-large-to-fit", "private"):
            self.assertNotIn(blocked, prompt)
        self.assertIn("included", prompt)
        self.assertIn("allowed-history", prompt)
        self.assertEqual(next(r for r in result["manifest"]["rows"] if r["channel"] == "component")["chars"], 8)

    def test_automated_questions_honor_capture_and_cannot_set_personal_memory(self):
        self.desk = Desk(self.k, studio_paper=True, studio_source="playwright")
        self.desk.control(dict(self.request, action="capture", channel="component", value="off"))
        self.call(dict(self.request, version=2, user="我的名字是unit", input_source="browser"))
        self.assertNotIn("accepted-work", self.k.executions[0][1])
        self.assertNotIn("component-sentinel", self.k.executions[0][1])
        event, = [e for e in self.k.events.read("test") if e["type"] == "user_message"]
        self.assertEqual((event["origin"], event["data"]["input_source"]), ("env", "playwright"))
        self.assertFalse(self.k.body.exists("data/facts_global.json"))
        self.assertFalse(self.k.body.glob("data/projects/proj-default/history/*.json"))
        self.assertFalse(self.k.body.exists("data/listener.json"))

    def test_paper_capability_does_not_depend_on_recovery_or_polling(self):
        ordinary = Desk(self.k)
        for poll in (True, False):
            self.assertIs(self.desk.state("proj-default", poll=poll)["studioPaper"], True)
            self.assertNotIn("studioPaper", self.desk.state("other", poll=poll))
            self.assertNotIn("studioPaper", ordinary.state("proj-default", poll=poll))

    def test_clarification_is_one_read_only_decision_and_recovery_is_scoped(self):
        request = dict(self.request, user="做一份", paperView=None)
        self.k.outputs["paper_auto"] = dict(text="你想做一份什么？", consult=False)
        result, call = self.call(request)
        self.assertIn("只用一句自然的问话", self.k.executions[0][1])
        self.assertEqual((len(self.k.executions), result["toolCalls"], call["paper_prompt_version"]), (1, [], 2))
        desk = Desk(self.k, studio_paper=True)
        recovered = desk.state("proj-default", session="one")["lastPaperReply"]
        self.assertEqual((recovered["requestId"], recovered["sessionId"], recovered["user"], recovered["content"]),
                         ("r", "one", request["user"], result["content"]))
        self.assertNotIn("toolCalls", recovered)
        for project, session in (("proj-default", "two"), ("other", "one"), ("proj-default", None)):
            self.assertIsNone(desk.state(project, session=session)["lastPaperReply"])
        self.assertEqual(len(self.k.executions), 1)

    def test_cancel_only_interrupts_one_session_and_never_starts_the_handoff(self):
        k = self.k
        k.release.clear()
        k.outputs["paper_auto"] = dict(text="", consult=True)
        other = dict(self.request, sessionId="two", paperRoute=dict(agent="auto", model=SMALL))
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.desk.turn, self.request)
            try:
                self.assertTrue(k.entered.wait(2))
                k.entered.clear()
                second = pool.submit(self.desk.turn, other)
                self.assertTrue(k.entered.wait(2))
                with self.desk.lock:
                    self.assertRaises(DeskError, self.desk.cancel, dict(self.request, mindId="stale"))
                    self.assertEqual(self.desk.cancel(self.request)["cancelStatus"], "stopped")
                with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"): first.result(2)
                self.assertFalse(second.done())
            finally: k.release.set()
            self.assertTrue(second.result(2)["consulted"])
        self.assertEqual([r[0] for r in k.executions], [SOL, SMALL, ASTRA, SMALL])
        self.assertFalse(self.desk.pending)
        self.assertFalse(k.inflight)
        self.assertFalse(replay_all(k)["failed"])
        self.assertNotIn(("proj-default", "one"), self.desk.recent)
        self.assertIsNone(self.desk.state("proj-default", session="two")["lastPaperReply"])

    def test_cancel_reaps_the_actual_process_before_acknowledging(self):
        with tempfile.TemporaryDirectory() as folder:
            k = Kernel(folder, CodexModel(ASTRA))
            k.init()
            desk = Desk(k, studio_paper=True)
            request = dict(self.request, mindId=desk.mind_id)
            pid = Path(folder) / "dummy.pid"
            command = [sys.executable, "-c", "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(10)", str(pid)]
            with patch.object(CodexModel, "_command", return_value=(command, {}, 12)), ThreadPoolExecutor(1) as pool:
                running = pool.submit(desk.turn, request)
                for _ in range(200):
                    if pid.exists() and pid.stat().st_size: break
                    time.sleep(.01)
                self.assertTrue(pid.exists())
                with desk.lock: desk.cancel(request)
                self.assertRaises(ProcessLookupError, os.kill, int(pid.read_text()), 0)
                with self.assertRaisesRegex(DeskError, "TURN_CANCELLED"): running.result(2)
                self.assertFalse(k.body.glob("calls/*.json"))
                self.assertFalse(k.body.glob("desk/history/**/*.json"))
                self.assertFalse(k.running)

    def test_loopback_sse_has_exactly_one_final_text_and_owner_is_enforced(self):
        server = make_server(self.k, studio_paper=True)
        server.stopped.set()
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        def post(body):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("POST", "/environment/desk", json.dumps(body), {"Authorization": "Bearer " + server.token})
            return conn.getresponse()
        for agent in ("auto", "consult"):
            route = dict(agent=agent, model=SOL)
            request = dict(self.request, owner="workspace", requestId=agent, paperRoute=route)
            response = post(request)
            self.assertEqual(response.status, 200)
            *progress, delta, done = [json.loads(line[5:]) for line in response.read().splitlines() if line.startswith(b"data:")]
            self.assertEqual(progress, [dict(agent=agent, requestId=agent, type="progress", phase=phase, model=model)
                                        for phase, model in ([("auto", SOL)] if agent == "auto" else [("main", ASTRA), ("reply", SOL)])])
            self.assertEqual(delta, dict(route, type="content_delta", delta=done["payload"]["content"]))
            self.assertEqual(done["type"], "done")
            self.assertEqual(done["payload"]["consulted"], agent=="consult")
        self.assertEqual(post(dict(request, owner="wrong")).status, 403)
        self.assertEqual(len(self.k.executions), 3)
        cancel = dict(op="cancel", owner="workspace", projectId="proj-default", sessionId="one", requestId="stop",
                      mindId=self.desk.mind_id, version=1)
        self.assertEqual(json.load(post(cancel))["cancelStatus"], "stopped")
        self.assertEqual(post(dict(request, requestId="stop")).status, 409)
        self.assertEqual(post(dict(cancel, owner="wrong")).status, 403)
        self.assertEqual(len(self.k.executions), 3)
