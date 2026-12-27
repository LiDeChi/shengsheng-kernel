"""Scope, provenance, archival and replay tests, without a provider."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile, threading, unittest
from shengsheng.assembler import LiveView
from shengsheng.body import sha256
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.memory import recall
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all, replay_call
from shengsheng.sandbox import run_assemble_script


class Projects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.k = Kernel(temp.name, EchoModel())
        self.k.init()
        self.d = Desk(self.k)

    def req(self, project, session, request, text):
        return dict(projectId=project, sessionId=session, requestId=request, mindId=self.d.mind_id, version=1,
                    user=text, sources={}, op="turn")

    def test_system_budget_includes_dispatch(self):
        script = (Path(__file__).parents[1]/"shengsheng/seed/assemble.js").read_text()
        self.k.body.write("data/identity.md", ("纸"*300).encode(), "test")
        trigger = dict(project="p", paper=True, reasons=[dict(signal=dict(upward_signal="go"))])
        messages = run_assemble_script(script, trigger, LiveView(self.k.body,self.k.events,trigger), {})
        system = "".join(row["content"] for row in messages if row["role"]=="system")
        self.assertLessEqual(len(system),300)
        self.assertIn("stage_work",system)

    def test_nine_flights_and_restart(self):
        gate = threading.Barrier(9, timeout=10)
        class Simultaneous(EchoModel):
            def complete(self, *args):
                gate.wait()
                return super().complete(*args)
        self.k.listener_model = Simultaneous()
        requests = [self.req(p, s, "same", p+"-"+s) for p in ("一","二","三") for s in ("a","b","c")]
        with ThreadPoolExecutor(9) as pool:
            calls = list(pool.map(self.d.turn, requests))
        self.assertEqual(len({result["manifest"]["callId"] for result in calls}), 9)
        self.k.listener_model = None
        self.d = Desk(self.k)
        for req, reply in zip(requests, calls):
            self.assertEqual(reply["manifest"], self.d.turn(req)["manifest"])
            second = self.d.turn(dict(req, requestId="next", user="other"))
            call = self.d.read("calls/"+second["manifest"]["callId"]+".json")
            prev = self.d.read(call["trigger"]["reasons"][0]["previous"])
            self.assertEqual((prev["sessionId"], prev["user"]), (req["sessionId"], req["user"]))
            self.assertEqual(len(second["state"]["traces"]), 2)
        self.assertEqual(replay_all(self.k), dict(calls=18,failed=[],log_chain_ok=True))

    def test_default_and_other_signals(self):
        self.k.body.write_json("desk/state.json",dict(paused=False,share=True,signals=[],log=[],undo=[]),"desk")
        req = self.req("丙", "s", "1", "msg")
        body = dict(req, component=[dict(softwareId="x",revision=1,metrics={"passed":1})])
        self.assertRaises(DeskError,self.d.signal,body)
        self.d.control(dict(req, action="share", value="on"))
        self.d.signal(body)
        self.assertEqual(self.d.state("丙")["lastShared"], body["component"])
        self.assertTrue(self.d.state("proj-default")["share"])
        self.assertFalse(self.d.state("proj-default")["lastShared"])
        self.assertFalse(self.d.state("甲")["share"])
        self.assertRaises(DeskError, self.d.state, "..")

    def test_fact_update_and_privacy(self):
        for i,text in enumerate(("我的职业是记者","我的职业改为导演","项目的配色是靛青","取景时记录了灰雁的迁徙。")):
            self.d.turn(self.req("paper","s",str(i),text))
        prior = self.d.read("data/facts_global.json")["我.职业"]
        self.assertEqual(prior["value"],"导演")
        self.assertEqual(prior["superseded"],[dict(call_id="000001",seq=1,value="记者")])
        def context(project,session,query):
            reply = self.d.turn(self.req(project,session,query,query))
            return str(replay_call(self.k,reply["manifest"]["callId"])["messages"][:-1])
        common = context("new","s","我的职业和项目的配色？")
        self.assertIn("[当前有效 · 第 2 轮更新]",common)
        self.assertIn("[历史旧记录 · 已被第 2 轮更新替代]",common)
        self.assertLess(common.index("记者"),common.index("导演"))
        self.assertNotIn("靛青",common)
        self.assertIn("导演",context("new","s","我还是记者吗？"))
        self.assertIn("靛青",context("paper","t","项目的配色？"))
        self.assertNotIn("迁徙",context("paper","t","灰雁？"))
        cited = context("paper","s","灰雁？")
        self.assertIn("迁徙",cited)
        self.assertIn("指令已过期",cited)
        self.assertEqual(recall("海拔高度", [("1","灯光色温")]),"")
        restored = {}
        self.assertFalse(replay_all(self.k,restored)["failed"])
        self.assertEqual(restored["data/facts_global.json"],self.k.body.read("data/facts_global.json","desk"))
        path = "data/projects/paper/history/" + sha256(b"s") + ".json"
        self.assertEqual(restored[path],self.k.body.read(path,"desk"))

    def test_capture_and_delivery(self):
        first = self.req("paper","s","1","我的职业是记者")
        self.d.turn(first)
        self.d.control(dict(first,action="capture",channel="memory",value="off"))
        reply = self.d.turn(dict(first,version=2,user="我的职业改为导演",requestId="2"))
        self.assertEqual(self.d.read("data/facts_global.json")["我.职业"]["value"],"记者")
        call = self.d.read(f"calls/{reply['manifest']['callId']}.json")
        self.assertNotIn("memory",[s["id"] for s in call["segments"]])

    def test_replay_with_memory_before_script(self):
        self.d.turn(self.req("paper","s","1","我的职业是记者"))
        self.k.body.write("data/assemble.js",b"return [{role:'user',content:'hi'}]","mind")
        self.d.turn(dict(self.req("paper","s","2","我的职业？"),op=None))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_manifest_only(self):
        self.k.evolve = True
        args = dict(stageId="studio-app",intent="编辑作品",sessionId="s",requestId="r",invariants=["不删原文"])
        self.k.publish("p","c",[dict(name="stage_work",args=args,status="done")])
        job = self.d.jobs("p")[0]["args"]
        self.assertEqual(job["requestId"],"r")
        seal = dict(projectId="p",version=1,mindId=self.d.mind_id,ticketId=job["ticketId"])
        for phase in ("draft","complete"):
            digest = sha256(phase.encode())
            self.d.seal(dict(seal,phase=phase,manifest_sha256=digest))
        final = self.d.state("p")["outbox"][-1]["actions"][0]["args"]
        self.assertNotIn("html",final)
        self.assertEqual(final["manifest_sha256"],digest)
        self.assertEqual(final["invariants"],args["invariants"])
        self.assertFalse(replay_all(self.k)["failed"])
