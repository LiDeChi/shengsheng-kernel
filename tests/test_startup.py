"""Offline exercise of explicit autonomy, stop controls and interrupted commits."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from shengsheng.desk import Desk
from shengsheng.assembler import PROFILE
from shengsheng.body import BodyError, DESIGNER
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Halt(BaseException):
    pass


class Planner(EchoModel):
    action = None
    wait = None
    failure = None

    def complete(self, messages, tools=None):
        result = super().complete(messages, tools)
        self.tools = tools
        if self.wait:
            self.ready.set()
            if not self.wait.wait(4):
                raise AssertionError("control did not arrive")
        if self.failure:
            raise self.failure
        if self.action:
            result["tool_calls"] = [dict(name=BODY, id="once", args=self.action)]
        return result


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1800000000
        self.model = Planner()
        self.start()

    def start(self, evolve=True):
        self.k = Kernel(self.root, self.model, clock=lambda:self.now, evolve=evolve)

    def events(self, kind):
        return [e["data"] for e in self.k.events.read("test") if e["type"]==kind]

    def control(self, desk, action, **extra):
        return desk.dispatch(dict(op="control", projectId="proj-default", owner="fixture", version=1,
                                  mindId=desk.mind_id, action=action, **extra))

    def test_blank_start_once_even_when_model_just_waits(self):
        self.k.init(autonomous=True)
        self.assertEqual(self.model.calls,0)
        self.start(False)
        self.assertIsNone(self.k.tick())
        self.start()
        self.assertEqual(self.k.tick(), "000001")
        reason, = self.events("wake")[0]["reasons"]
        self.assertEqual(reason["kind"], "initial")
        self.assertTrue(reason["trigger"])
        self.assertFalse(self.events("user_message"))
        self.assertFalse(self.k.body.glob("inbox/*"))
        self.assertFalse(self.events("action_result"))
        self.assertEqual([t["function"]["name"] for t in self.model.tools],[BODY])
        self.now += 864000
        self.start()
        self.assertIsNone(self.k.tick())
        self.assertEqual(self.model.calls,1)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_without_grant_even_an_inbox_response_cannot_arm_an_auto_call(self):
        self.k.init()
        self.model.action = dict(next_timer_s=1)
        self.k.say("synthetic")
        self.assertTrue(self.k.tick())
        self.now += 100
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)

    def test_pause_quiet_and_veto_persist(self):
        self.k.init(autonomous=True)
        desk = Desk(self.k)
        self.control(desk,"pause")
        self.start()
        self.assertFalse(self.k.tick())
        desk = Desk(self.k)
        self.control(desk,"resume")
        self.control(desk,"relationship",requestId="pause",baseRevision=0,
                     change=dict(kind="save",material="x",correction="",edits="",quietUntil=(self.now+2)*1000))
        self.assertFalse(self.k.tick())
        self.now += 3
        self.model.action = dict(next_timer_s=1,writes={"data/on_signal.js":'return {wake:true,writes:{"data/emit.txt":"X"}}'})
        self.assertTrue(self.k.tick())
        self.control(desk,"veto")
        self.now += 120
        self.start()
        self.assertFalse(self.k.on_signal({"kind":"news"}))
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)
        self.assertFalse(self.k.body.glob("outbox/signal*"))

    def test_stop_during_inference_cannot_commit_or_rearm(self):
        self.k.init(autonomous=True)
        desk = Desk(self.k)
        self.model.ready, self.model.wait = Event(), Event()
        self.model.action = dict(writes={"data/late":"not authorized"}, next_timer_s=0)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.k.tick)
            self.assertTrue(self.model.ready.wait(3))
            try:
                self.control(desk,"veto")
            finally:
                self.model.wait.set()
            self.assertFalse(future.result(4))
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)
        self.assertFalse(self.k.body.exists("data/late"))
        self.assertFalse(self.events("model_response"))

    def test_budget_before_start_and_authentication_failure(self):
        self.k.init(autonomous=True)
        self.k.body.meter("mind","model","synthetic",0,prompt_tokens=2000000)
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,0)
        self.now += 86401
        class SignedOut(Exception):
            code = 401
        self.model.failure = SignedOut()
        self.assertFalse(self.k.tick())
        self.now += 86401
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.events("model_error"),[dict(error="SignedOut")])
        self.assertEqual(self.model.calls,1)

    def test_self_timer_receipt_and_actual_read_after_restart(self):
        self.k.init(autonomous=True)
        self.model.action = dict(writes={"index/first":"evidence-brief"},next_timer_s=12)
        self.assertTrue(self.k.tick())
        self.model.action = None
        self.now += 11
        self.start()
        self.assertFalse(self.k.tick())
        self.now += 1
        self.assertTrue(self.k.tick())
        self.assertIn("evidence-brief",str(self.model.last))
        self.assertIn("000001",str(self.model.last))
        self.assertIn("written",str(self.model.last))
        self.start()
        self.now += 20
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,2)
        self.assertFalse(replay_all(self.k)["failed"])

    def interrupt(self):
        self.k.init(autonomous=True)
        self.model.action = dict(writes={"data/attempt":"first"})
        append = self.k.events.append
        def before_receipt(kind,*args,**options):
            if kind=="action_result":
                raise Halt()
            return append(kind,*args,**options)
        self.k.events.append = before_receipt
        with self.assertRaises(Halt):
            self.k.tick()
        self.assertTrue(self.k.body.exists("data/attempt"))
        self.assertFalse(self.events("action_result"))

    def test_only_missing_receipt_recovers_no_action_is_repeated(self):
        self.interrupt()
        for _ in range(2):
            self.start()
            self.assertFalse(self.k.tick())
            self.assertEqual(len(self.events("action_result")),1)
        self.assertEqual(self.model.calls,1)
        rows = self.k.body.ledger_rows()
        self.assertEqual(sum(r["op"]=="write" and r["path"]=="data/attempt" for r in rows),1)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_changed_effect_must_never_receive_an_acknowledgement(self):
        self.interrupt()
        target = self.root/"data/attempt"
        target.write_bytes(b"other")
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(target.read_bytes(),b"other")
        self.assertFalse(self.events("action_result"))
        self.assertEqual(self.model.calls,1)
        self.assertTrue(self.events("recovery_blocked"))

    def test_tampered_call_must_never_restore_effects(self):
        self.interrupt()
        path = self.root/"calls/000001.json"
        data = json.loads(path.read_bytes())
        path.write_text(json.dumps(dict(data,model="tampered")))
        self.start()
        self.assertFalse(self.k.tick())
        self.assertFalse(self.events("action_result"))
        self.assertEqual(self.model.calls,1)
        self.assertTrue(replay_all(self.k)["failed"])

    def test_preexisting_identical_content_is_not_proof_of_a_new_write(self):
        self.k.init(autonomous=True)
        self.k.body.write("data/attempt",b"same",DESIGNER)
        self.model.action = dict(writes={"data/attempt":"same"})
        def before_effect(*args, **kwargs):
            raise Halt()
        self.k._evolve = before_effect
        with self.assertRaises(Halt):
            self.k.tick()
        self.start()
        self.assertFalse(self.k.tick())
        self.assertFalse(self.events("action_result"))
        self.assertTrue(self.events("recovery_blocked"))
        self.assertEqual(self.model.calls,1)

    def test_watch_and_directory_never_reveal_another_project(self):
        self.k.init(autonomous=True)
        self.k.set_triggers([dict(id="notes",kind="file_changed",glob="index/**/*")],DESIGNER)
        self.k.body.write("index/another/private",b"secret",DESIGNER)
        self.assertTrue(self.k.tick())
        self.assertNotIn("another",str(self.model.last))
        self.k.body.write("index/another/new",b"secret",DESIGNER)
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)

    def test_invalid_authority_cannot_start_an_automatic_call(self):
        self.k.init()
        for invalid in (True, "false", 1, {"allow": False}, ""):
            with self.subTest(value=invalid):
                self.k.body.write_json("wake/autonomy.json",invalid,"kernel")
                with self.assertRaises(BodyError):
                    self.start()
        self.assertEqual(self.model.calls,0)

    def test_requested_read_is_pinned_when_replacing_the_assembly(self):
        self.k.init(autonomous=True)
        script = 'return [{role:"user",content:"my choice"}]'
        self.model.action = dict(writes={"data/assemble.js":script,"data/check":"abcdef"},inspect="data/check",
                                 offset=2,next_timer_s=10,timer_id="study")
        self.assertTrue(self.k.tick())
        self.start()
        self.now += 10
        self.model.action = None
        self.assertTrue(self.k.tick())
        record = self.k.body.read_json("calls/000002.json","test")
        page = json.loads(self.k.body.blob_get(record["files"][PROFILE],"test"))
        self.assertEqual(page["directory"]["text"], "cdef")
        self.assertEqual(page["actions"][0]["timer"],"self_timer/study")
        self.assertIn("my choice",str(self.model.last))
        self.assertIn("cdef",str(self.model.last))
        self.k.body.write("data/check",b"replaced",DESIGNER)
        self.assertFalse(replay_all(self.k)["failed"])


class Driver(Planner):
    paths = ()

    async def run(self, messages, tools=None, *, read, **options):
        self.inputs = []
        for path in self.paths:
            try:
                self.inputs.append(read(path))
            except BodyError:
                self.inputs.append(None)
        return self.complete(messages, tools)


class AuthorityTest(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.model = Driver()
        self.now = 1_800_000_000
        self.restart(first=True)
        self.project = "proj-default"

    def restart(self, first=False):
        self.k = Kernel(self.root, self.model, clock=lambda:self.now, evolve=True)
        if first:
            self.k.init(autonomous=True)
        self.desk = Desk(self.k)

    def events(self, kind):
        return [e["data"] for e in self.k.events.read("test") if e["type"] == kind]

    def send(self, op, **fields):
        return self.desk.dispatch(dict(op=op, mindId=self.desk.mind_id, projectId=self.project,
                                       owner="owner", version=int(self.k.rules.head("test")), **fields))

    def install(self, program, **action):
        self.model.action = dict(writes={"data/on_signal.js":program}, **action)
        self.assertTrue(self.k.tick())
        self.model.action = None

    def test_old_component_cannot_wake_or_reappear_after_revocation(self):
        self.install('return {wake:true,state:signal,writes:{"index/derived":JSON.stringify(signal)}}')
        self.send("control",action="share",value="on")
        self.send("signal",component=[dict(softwareId="paper",revision=1,metrics=dict(value=22333))])
        self.send("control",action="share",value="off")
        self.send("control",action="share",value="on")
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)
        self.assertFalse(self.k.body.exists("index/derived"))
        self.assertFalse(self.desk.state(self.project)["lastShared"])
        self.assertNotIn("22333",str(self.k.body.read_json("wake/signal.json","test")))

    def test_component_stop_capture_invalidates_cached_readings(self):
        self.send("control",action="share",value="on")
        self.send("signal",component=[dict(softwareId="paper",revision=1,metrics=dict(value=22333))])
        self.send("control",action="capture",channel="component",value="off")
        self.restart()
        self.assertFalse(self.desk.state(self.project)["lastShared"])

    def test_disabled_memory_blocks_direct_tools_and_timed_program(self):
        self.install('return {wake:true,writes:{"data/emit.txt":read("index/secret")}}',next_timer_s=30)
        self.k.body.write("index/secret",b"synthetic-secret","designer")
        self.send("control",action="capture",channel="memory",value="off")
        self.model.paths = ["index/secret"]
        self.model.action = dict(writes={"index/alias":"secret-copy"})
        self.now += 31
        self.restart()
        self.assertTrue(self.k.tick())
        self.assertFalse(self.k.body.glob("outbox/signal*"))
        self.assertFalse(self.k.body.exists("index/alias"))
        self.assertEqual(self.model.inputs,[None])
        self.assertNotIn("synthetic-secret",str(self.model.last))

    def test_owner_projections_cannot_be_forged_by_a_handler_or_tool(self):
        for project in (self.project, "beta"):
            for suffix in ("world.json", "facts/x/y.json"):
                with self.subTest(project=project, suffix=suffix):
                    with self.assertRaises(BodyError):
                        self.k._evolve(dict(writes={"data/part":"draft", f"index/{project}/{suffix}":"{}"}), project=project)
                    self.assertFalse(self.k.body.exists("data/part"))
        with self.assertRaises(BodyError):
            self.k._evolve(dict(writes={"index/world.json":"{}"}), project="beta")
        self.k.observe("feedback",dict(kind="annotation",work_id="paper"),project="beta")
        self.assertTrue(self.k.body.read_json("index/beta/world.json","test")["facts"])

    def test_paused_first_call_records_explicit_cancellation_without_retry(self):
        self.model.ready, self.model.wait = Event(), Event()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.k.tick)
            self.assertTrue(self.model.ready.wait(3))
            try:
                self.send("control",action="pause")
            finally:
                self.model.wait.set()
            self.assertFalse(future.result(4))
        cancellation, = self.events("wake_cancelled")
        self.assertEqual(cancellation["claim"],self.events("wake")[0]["reasons"][0]["claim"])
        self.assertEqual(cancellation["reason"],"pause")
        self.send("control",action="resume")
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,1)

    def test_failed_signal_cannot_swallow_only_due_timer(self):
        self.install('throw Error("test")',next_timer_s=30)
        self.now += 31
        self.assertTrue(self.k.tick())
        self.assertIn("sandbox_fault",str(self.model.last))
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls,2)

    def test_after_delivery_before_final_checkpoint_never_runs_program_twice(self):
        self.install('return {state:1,writes:{"data/emit.txt":"sent"}}',next_timer_s=30)
        self.now += 31
        deliver = self.k._deliver
        def loss(key,text):
            deliver(key,text)
            raise Halt()
        self.k._deliver = loss
        with self.assertRaises(Halt):
            self.k.tick()
        self.restart()
        self.assertFalse(self.k.tick())
        self.assertEqual(len(self.k.body.glob("outbox/signal-*")),1)
        self.assertEqual(self.model.calls,1)
        self.assertTrue(self.events("recovery_blocked"))

    def test_missing_local_outbox_recovers_from_committed_response(self):
        def loss(key,text):
            raise Halt()
        self.k._deliver = loss
        with self.assertRaises(Halt):
            self.k.tick()
        self.restart()
        self.assertFalse(self.k.tick())
        call = self.k.body.read_json("calls/000001.json","test")
        self.assertEqual(self.k.body.read("outbox/000001.txt","test"), self.k.body.blob_get(call["response"],"test"))
        self.assertEqual(self.model.calls,1)
        self.assertFalse(replay_all(self.k)["failed"])
