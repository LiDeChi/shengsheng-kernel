import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from shengsheng.assembler import file_counts
from shengsheng.desk import Desk, make_server
from shengsheng.kernel import Kernel, DEFAULT_IDENTITY
from shengsheng.models import EchoModel, OpenAICompatModel
from shengsheng.replay import replay_all, replay_call

SURFACE = dict(type="function", function=dict(name="draw", parameters={"type":"object"}))
DOCUMENT = "first\n原始文本\nthird\n".encode()
FAVORITE = dict(object_id="item-1", type="person", appearance="外形记录", spec_path="data/item.js",
                source_work="work-7", history_pointer="data/history.md#L2-L3", instance={"visits": 5})


class DocumentStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield DOCUMENT


class Documents(httpx.AsyncBaseTransport):
    def __init__(self):
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/markdown; charset=utf-8"}, stream=DocumentStream())


class Worker(EchoModel):
    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()

    def complete(self, messages, tools=None):
        self.entered.set()
        if not self.release.wait(8):
            raise TimeoutError("worker never released")
        reply = super().complete(messages, tools)
        reply["tool_calls"] = [dict(id="card", name="draw", args={"x": 3})]
        return reply


class Listener(EchoModel):
    name = "quick"

    def complete(self, messages, tools=None):
        reply = super().complete(messages, tools)
        return dict(reply, text="received", upward_signal={"request": "review"})


class GrowthTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = Kernel(self.root, EchoModel(), evolve=True)
        self.kernel.init()
        self.body, self.desk = self.kernel.body, Desk(self.kernel)
        self.ids = dict(projectId="proj-default", mindId=self.desk.mind_id, version=1)
        self.request = dict(self.ids, op="turn", user="question", sources={}, requestId="r1", surfaceTools=[SURFACE])

    def env(self, key, value):
        old = os.environ.get(key)
        if old is None:
            self.addCleanup(os.environ.pop, key, None)
        else:
            self.addCleanup(os.environ.__setitem__, key, old)
        os.environ[key] = value

    def verify(self):
        report = replay_all(Kernel(self.root, EchoModel()))
        self.assertTrue(report["log_chain_ok"])
        self.assertEqual(report["failed"], [])
        return report

    def brief(self, gate="return {wake:!!signal.upward_signal}"):
        self.kernel._evolve(dict(writes={
            "data/context": "hidden\nvisible\nsecond\nsecret",
            "data/listener.json": json.dumps(dict(brief="brief", pointers=["data/context#L2-L3"])),
            "data/on_signal.js": gate
        }))
        self.kernel.listener_model = Listener()

    def test_concurrent_listener_and_outbox(self):
        self.brief()
        worker = self.kernel.model = Worker()
        with ThreadPoolExecutor(2) as pool:
            task = pool.submit(self.kernel.wake, [])
            try:
                self.assertTrue(worker.entered.wait(2))
                started = time.monotonic()
                reply = self.desk.turn(self.request)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertFalse(task.done())
                self.assertIsNotNone(self.kernel.active)
                self.assertEqual(reply["content"], "received")
                self.assertEqual(reply["model"], "quick")
                messages = self.kernel.listener_model.last
                self.assertEqual([m["content"] for m in messages], ["brief", "visible\nsecond", "question"])
                self.assertEqual(self.desk.turn(self.request)["manifest"], reply["manifest"])
                self.assertEqual(self.kernel.listener_model.calls, 1)
                self.assertIn("review", self.body.read("wake/signals.jsonl", "test").decode())
            finally:
                worker.release.set()
            self.assertTrue(task.result(3))
        self.assertTrue(self.kernel.tick())
        self.assertIn("review", str(worker.last))
        events = self.kernel.events.read("test")
        self.assertEqual([e["origin"] for e in events if e["type"] == "user_message"], ["human"])
        state = self.desk.state("proj-default")
        self.assertEqual(state["outbox"][0]["actions"][0]["id"], "card")
        self.assertEqual(state["mindStatus"]["listener"], ["data/context#L2-L3"])
        self.assertFalse(self.desk.state("proj-default")["outbox"])
        self.assertFalse(self.desk.state("another")["outbox"])
        self.assertEqual(self.desk.state("proj-default", 0)["outbox"], state["outbox"])
        self.body.path("data/context").unlink()
        self.assertEqual(self.verify()["calls"], 3)

    def test_delayed_gate_and_veto(self):
        self.brief("return {wake:false,next_timer_s:15}")
        self.body.clock = lambda: 10
        self.desk.turn(self.request)
        self.assertIsNone(self.kernel.tick())
        self.body.clock = lambda: 26
        self.assertTrue(self.kernel.tick())
        self.assertIn("review", str(self.kernel.model.last))
        self.assertIsNone(self.kernel.tick())
        worker = self.kernel.model = Worker()
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(self.kernel.wake, [])
            try:
                self.assertTrue(worker.entered.wait(2))
                with self.desk.lock:
                    self.desk.control(dict(self.ids, action="veto"))
                self.assertFalse(task.result(.5))
            finally:
                worker.release.set()
        self.verify()

    def test_monitor_residual_and_adoption(self):
        self.body.clock = lambda: 1
        self.body.write("data/raw", b"1\n2\n3", "mind")
        self.body.write("data/monitor.js", b"""
            const pointer = 'data/raw#L2-L2';
            return {states:{known:1-params.r},residual:params.r,pointer,count:(state?.count||0)+1};
        """, "mind")
        run = self.kernel.body_run_process
        run("data/monitor.js", dict(r=.5, threshold=.5), "data/out")
        self.assertIsNone(self.kernel.tick())
        run("data/monitor.js", dict(r=.75, threshold=.5, interval_s=5), "data/out")
        self.assertEqual(self.desk.state("proj-default")["mindStatus"]["residuals"], {"data/out":.75})
        call = self.kernel.tick()
        self.assertTrue(call)
        self.assertIn("data/raw#L2-L2", str(self.kernel.model.last))
        self.assertEqual(file_counts(self.body.ledger_rows())["data/raw"], dict(write=1, read=0))
        self.body.write("data/assemble.js", b'return [{role:"user",content:view_file("data/out")}]', "mind")
        self.body.clock = lambda: 7
        self.kernel.tick()
        self.assertEqual(self.body.read_json("data/out","test")["count"], 3)
        self.assertIsNone(self.kernel.tick())
        self.kernel.wake([])
        self.assertEqual(file_counts(self.body.ledger_rows())["data/out"], dict(write=3, read=1))
        self.body.write("data/bad.js", b'return {states:{a:.7},residual:.8,pointer:"data/raw"}', "mind")
        with self.assertRaises(ValueError):
            run("data/bad.js", {"threshold":.5}, "data/bad")
        self.assertFalse(self.body.exists("data/bad"))
        self.verify()
        self.assertEqual(file_counts(self.body.ledger_rows())["data/out"]["read"], 1)

    def test_local_model_steps_have_separate_context(self):
        prefix = "data/worlds/a/"
        self.body.write(prefix + "place", b"private\nhere", "mind")
        spec = dict(mode="model", brief="local", pointers=[prefix+"place#L2-L2"], steps=["one", "two", "three"])
        self.body.write_json(prefix+"agent.json", spec, "mind")
        self.kernel.body_run_process(prefix+"agent.json", {"k":3}, prefix+"work")
        messages = self.kernel.model.last
        self.assertIn("here", str(messages))
        self.assertNotIn("private", str(messages))
        self.assertNotIn(DEFAULT_IDENTITY, str(messages))
        self.assertEqual([m["role"] for m in messages].count("assistant"), 2)
        self.assertEqual(len(self.body.window(60, "model")), 3)
        self.assertEqual(len(self.body.glob("calls/requests/*.json")), 4)
        self.assertTrue(self.body.read(prefix+"work", "test").startswith(b"echo:"))
        self.body.write_json(prefix+"agent.json", dict(spec,pointers=["data/worlds/b/x"]), "mind")
        with self.assertRaises(ValueError):
            self.kernel.body_run_process(prefix+"agent.json", {}, prefix+"work")
        self.verify()

    def test_world_and_favorites_restore_without_io(self):
        self.env("SHENGSHENG_WORLD_HOSTS","93.184.216.34,127.0.0.1")
        transport = self.kernel.transport = Documents()
        url = "https://93.184.216.34/resource"
        for denied in ("http://93.184.216.34/", "https://127.0.0.1/", "https://example.org/", "https://a@93.184.216.34/"):
            with self.assertRaises(ValueError):
                self.kernel.world_fetch(denied, "x")
        path = self.kernel.world_fetch(url, "note")
        self.assertEqual([r.method for r in transport.requests], ["GET"])
        self.assertEqual(path, "data/world/note.md")
        self.assertEqual(self.body.read(path, "test"), DOCUMENT)
        self.assertEqual([r["origin"] for r in self.body.ledger_rows() if r["op"]=="write" and r["path"]==path],["env"])
        with self.assertRaises(ValueError):
            self.kernel._evolve({"writes": {path:"forged"}})
        self.assertEqual(self.body.glob("data/collection/*"), [])
        self.desk.favorite(dict(self.ids, object=FAVORITE))
        self.assertEqual(self.desk.state("proj-default")["favorites"][0]["instance"], FAVORITE["instance"])
        self.assertFalse(self.desk.state("other")["favorites"])
        self.body.write_json("data/listener.json", dict(brief="document", pointers=[path+"#L2-L2"]), "mind")
        reply = self.desk.turn(self.request)
        self.assertIn("原始文本", str(self.kernel.model.last))
        self.assertNotIn("first", str(self.kernel.model.last))
        self.body.path(path).unlink()
        self.kernel.transport = None
        restored = {}
        self.assertFalse(replay_all(self.kernel, restored)["failed"])
        saved = "data/collection/item-1.json"
        self.assertEqual(restored[path], DOCUMENT)
        self.assertEqual(json.loads(restored[saved]), dict(FAVORITE, projectId="proj-default"))
        self.assertTrue(replay_call(self.kernel, reply["manifest"]["callId"])["derived_ok"])
        self.desk.favorite(dict(self.ids, object_id="item-1", favorite=False))
        self.assertFalse(self.body.exists(saved))
        after = {}
        self.assertFalse(replay_all(self.kernel, after)["failed"])
        self.assertEqual(after, {path:DOCUMENT})
        self.verify()
        archive = next(p for p in (self.root / "blobs").iterdir() if p.read_bytes()==DOCUMENT)
        archive.write_bytes(b"modified")
        self.assertTrue(replay_all(self.kernel)["failed"])

    def server(self, server):
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True).start()
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_http_stream_and_favorite(self):
        received, release = [], threading.Event()
        self.addCleanup(release.set)

        class Streaming(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def send(delta, finish_reason=None, usage=None):
                    event = dict(id="stream", object="chat.completion.chunk", created=1, model="fast",
                                 choices=[dict(index=0, delta=delta, finish_reason=finish_reason)], usage=usage)
                    self.wfile.write(b"data: "+json.dumps(event).encode()+b"\n\n")
                    self.wfile.flush()

                send(dict(role="assistant", content="first"))
                release.wait(5)
                send(dict(content=" reply"))
                call = dict(name="upward_signal",arguments=json.dumps({"request":"context"}))
                send(dict(tool_calls=[dict(id="signal",index=0,type="function",function=call)]))
                send({}, "tool_calls", dict(prompt_tokens=37, completion_tokens=9, total_tokens=46))
                self.wfile.write(b"data: [DONE]\n\n")

        self.brief()
        port = self.server(ThreadingHTTPServer(("127.0.0.1", 0), Streaming))
        self.env("SHENGSHENG_LISTENER_MODEL", "fast")
        self.kernel.model = OpenAICompatModel("local", f"http://127.0.0.1:{port}/v1", "slow")
        self.kernel.listener_model = None
        server = make_server(self.kernel)
        desk_port = self.server(server)

        def post(**args):
            conn = http.client.HTTPConnection("127.0.0.1", desk_port, timeout=4)
            self.addCleanup(conn.close)
            data = json.dumps(dict(self.ids, owner="local") | args)
            conn.request("POST", "/environment/desk", data, {"Authorization": "Bearer "+server.token})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            return response

        post(op="control", action="pause").read()
        try:
            response = post(**self.request)
            self.assertEqual(json.loads(response.readline()[5:]), {"type":"content_delta", "delta":"first"})
            self.assertFalse(release.is_set())
        finally:
            release.set()
        events = [json.loads(line[5:]) for line in response.read().splitlines() if line.startswith(b"data:")]
        self.assertEqual(events[-1]["payload"]["content"], "first reply")
        self.assertEqual(events[-1]["payload"]["toolCalls"], [])
        self.assertEqual(received[0]["model"], "fast")
        self.assertTrue(received[0]["stream"])
        self.assertNotIn("hidden", str(received))
        self.assertEqual(self.body.window(60, "model")[0]["prompt_tokens"], 37)
        self.assertIn("context", self.body.read("wake/signals.jsonl", "test").decode())
        state = json.loads(post(op="favorite", object=FAVORITE).read())
        self.assertEqual(state["favorites"][0]["spec_path"], "data/item.js")
        self.assertEqual(json.loads(post(op="favorite", favorite=False, object_id="item-1").read())["favorites"], [])
        self.verify()

    def test_private_tools_on_the_wire_and_timer_bill(self):
        requests = []
        self.env("SHENGSHENG_WORLD_HOSTS", "93.184.216.34")
        self.kernel.transport = Documents()
        template = "data/worlds/local/agent.json"
        artifact = "data/worlds/local/work"
        spec = dict(mode="model", brief="local", pointers=[], steps=["step-a","step-b"])

        class Requests(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(request)
                actions, text = [], "done"
                if len(requests) == 1:
                    actions = [
                        ("body_write_or_evolve", dict(writes={template:json.dumps(spec)},next_timer_s=1)),
                        ("world_fetch", dict(url="https://93.184.216.34/resource",slug="source")),
                        ("body_run_process", dict(template_path=template, params={"value":1}, output_path=artifact)),
                        ("body_read", dict(path="data/world/source.md#L2-L2")),
                    ]
                elif not request.get("tools"):
                    text = "from-local-" + request["messages"][-1]["content"]
                message = dict(role="assistant", content=None if actions else text)
                if actions:
                    message["tool_calls"] = [
                        dict(type="function", id=name, function=dict(name=name, arguments=json.dumps(args)))
                        for name,args in actions
                    ]
                choice = dict(index=0, message=message, finish_reason="tool_calls" if actions else "stop")
                reply = dict(id="reply", model="local", created=1, object="chat.completion", choices=[choice],
                             usage=dict(prompt_tokens=51,completion_tokens=3,total_tokens=54))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

        port = self.server(ThreadingHTTPServer(("127.0.0.1", 0), Requests))
        self.kernel.model = OpenAICompatModel("local", f"http://127.0.0.1:{port}/v1", "local")
        self.body.clock = lambda: 20
        self.kernel.say("top-secret")
        call = self.kernel.tick()
        self.assertTrue(call, self.kernel.events.read("test")[-1])
        self.assertEqual(len(requests), 4)
        self.assertNotIn("top-secret", str(requests[1:3]))
        self.assertIn("from-local-step-a", str(requests[2]))
        self.assertIn("原始文本", str(requests[3]))
        self.assertEqual(self.body.read(artifact,"test"), b"from-local-step-b")
        self.assertEqual(file_counts(self.body.ledger_rows())["data/world/source.md"], dict(write=1,read=1))
        self.body.clock = lambda: 22
        timer = self.kernel.tick()
        self.assertTrue(timer)
        costs = next(m["content"] for m in requests[-1]["messages"] if "资源消耗" in m["content"])
        summary = json.loads(costs.split("\n",1)[1])
        self.assertEqual(summary["files"][artifact], {"write":1,"read":0})
        self.assertEqual(summary["model"]["prompt_tokens"], 51*4)
        receipts = [self.body.read_json(p,"test") for p in self.body.glob("calls/requests/*.json")]
        records = [json.loads(self.body.blob_get(r["request"],"test")) for r in receipts if r.get("role")]
        self.assertCountEqual(records,requests)
        self.verify()

    def test_invalid_pointers_and_untrusted_overwrites(self):
        for pointer in ["data/../meta/guard.json", "calls/000001.json", "data/f#L0-L2", "data/f#L9-L2"]:
            with self.subTest(pointer=pointer), self.assertRaises(ValueError):
                self.kernel._evolve(dict(writes={"data/listener.json": json.dumps({"pointers":[pointer]})}))
        for path in ("data/world/x.md","data/collection/object.json"):
            with self.assertRaises(ValueError):
                self.kernel._evolve(dict(writes={path:"forged"}))
        self.assertFalse(self.body.exists("data/listener.json"))
        self.assertFalse(self.body.glob("calls/requests/*.json"))

    def test_redirect_nontext_and_large_response_are_not_imported(self):
        self.env("SHENGSHENG_WORLD_HOSTS", "93.184.216.34")

        class Oversize(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"x" * (512 * 1024)
                yield b"x"

        class Reject(httpx.AsyncBaseTransport):
            def __init__(self):
                self.requests = 0

            async def handle_async_request(self, request):
                self.requests += 1
                if request.url.path == "/redirect":
                    return httpx.Response(302, headers={"Location":"https://127.0.0.1/"})
                content_type = "image/png" if request.url.path == "/image" else "text/plain"
                return httpx.Response(200, headers={"Content-Type":content_type}, stream=Oversize())

        transport = self.kernel.transport = Reject()
        for suffix, error in [("redirect", httpx.HTTPStatusError), ("image", ValueError), ("large", ValueError)]:
            with self.subTest(suffix=suffix), self.assertRaises(error):
                self.kernel.world_fetch("https://93.184.216.34/" + suffix, "not-saved")
        self.assertEqual(transport.requests, 3)
        self.assertFalse(self.body.exists("data/world/not-saved.md"))

    def test_gate_can_decline_and_does_not_count_listener_reads(self):
        self.brief("return {wake:false,state:{seen:signal.upward_signal}}")
        self.desk.turn(self.request)
        self.assertFalse(self.body.exists("wake/signals.jsonl"))
        self.assertIsNone(self.kernel.tick())
        self.assertEqual(file_counts(self.body.ledger_rows())["data/context"], dict(write=1,read=0))
        self.assertEqual(self.body.read_json("wake/signal.json","test")["seen"], {"request":"review"})
        self.assertEqual(self.kernel.model.calls, 0)
        self.verify()
