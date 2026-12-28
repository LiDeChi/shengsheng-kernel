"""Exercise a real body, QuickJS and receipts without a network provider."""
import json
import tempfile
import unittest
from pathlib import Path

from shengsheng.desk import Desk
from shengsheng.kernel import Kernel, STREAM, SURFACE
from shengsheng.models import EchoModel, INPUT_LIMIT, count_prompt
from shengsheng.replay import replay_all


class Editor(EchoModel):
    def complete(self, messages, tools=None):
        response = super().complete(messages, tools)
        self.peak = max(getattr(self, "peak", 0), count_prompt(messages, tools))
        response["tool_calls"] = [dict(name="stage_work", id=str(self.calls), args=dict(
            stageId="studio-app", title="数据核对", intent="比对记录", morphLevel="L3"))]
        return response


class UnifiedTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.kernel = Kernel(self.root, Editor(), evolve=True)
        self.kernel.init()
        self.desk = Desk(self.kernel)
        self.project = "proj-default"
        self.surface = dict(sessionId="a", desk=[dict(id="topic")], surfaceTools=[
            dict(type="function", function=dict(name="inspect_component", parameters=dict(type="object")))])
        self.desk.surface(self.project, self.surface)
        (self.root / "world").mkdir()

    def update(self, file, **values):
        (self.root / "world" / file).write_text(json.dumps(values, ensure_ascii=False))
        return self.kernel.tick()

    def feedback(self, action, **extra):
        self.desk.signal(dict(mindId=self.desk.mind_id, version=1, projectId=self.project,
                              layout_feedback=dict(action=action, targetId="studio-app", **extra)))

    def test_sources_friction_and_frozen_surface(self):
        self.assertIsNone(self.update("cache.tmp", id="a", status="ignore"))
        self.assertIsNone(self.update("draft.json", priority="low", status="ignore"))
        self.assertTrue(self.update("release.json", entity="a", status="pending"))
        self.assertIsNone(self.update("release.json", entity="a", status="pending", timestamp=2))
        self.assertTrue(self.update("notes.json", entity="a", status="confirmed"))
        self.assertEqual(self.kernel.model.calls, 2)
        work = self.desk.jobs(self.project)[0]["args"]
        self.assertEqual(work["decision"]["choices"], ["pending", "confirmed"])
        self.assertEqual(work["morphLevel"], "L3")
        self.feedback("decision", value="pending")
        self.feedback("undo")
        self.assertTrue(self.kernel.tick())
        self.assertEqual(self.desk.jobs(self.project)[0]["args"]["morphLevel"], "L1")
        self.assertTrue(self.update("release.json", entity="a", status="withdrawn"))
        self.assertEqual(self.desk.jobs(self.project)[0]["args"]["morphLevel"], "L1")
        self.assertIn("human_friction", (self.root/"sys/pain.jsonl").read_text())
        self.assertEqual(self.desk.read("index/proj-default/world.json")["decisions"]["studio-app"], "pending")
        self.kernel._evolve(dict(next_timer_s=0), project=self.project)
        call = self.desk.read("calls/" + self.kernel.tick() + ".json")
        self.assertIn(SURFACE, call["files"])
        self.assertIn("inspect_component", [t["function"]["name"] for t in call["tools"]])
        self.desk.surface(self.project, dict(self.surface, sessionId="b", surfaceTools=[]))
        restarted = Kernel(self.root, Editor(), evolve=True)
        desk = Desk(restarted)
        self.assertTrue(restarted.publish(self.project, "human-request", [dict(name="inspect_component", args={})]))
        rows = list(map(json.loads, (self.root / STREAM).read_text().splitlines()))
        self.assertEqual([r["seq"] for r in rows], list(range(1, len(rows)+1)))
        self.assertEqual([r["origin"] for r in rows], ["env","env","self","env","self","human"])
        self.assertTrue(all(r["expectation"]["target"] for r in rows[:-1]))
        self.assertFalse(desk.batches["other"])
        self.assertEqual(replay_all(restarted), dict(calls=5, failed=[], log_chain_ok=True))

    def test_bounded_versions(self):
        total = 0
        for n in range(20):
            content = str(n) + "保留历次研究笔记和来源，核对原始记录。" * 100
            total += len(content)
            self.assertTrue(self.update("notes.json", entity="paper", attribute="notes", value=content))
        self.assertGreaterEqual(total, 3 * INPUT_LIMIT)
        self.assertLessEqual(self.kernel.model.peak, INPUT_LIMIT)
        folder = self.root/"index/proj-default/facts/paper"
        self.assertEqual(len(list(folder.glob("notes.json*"))), 1)
        archive = "data/archive/proj-default/facts/paper/notes.jsonl"
        self.assertEqual(self.kernel.body.archive_count(archive), 20)
        self.assertTrue(self.kernel.body.archive_get(archive, 1)["value"].startswith("0"))
        self.assertTrue(self.kernel.body.archive_get(archive, 10)["value"].startswith("9"))
        self.assertTrue(self.kernel.body.archive_get(archive, 20)["value"].startswith("19"))
        last = self.desk.read("index/proj-default/facts/paper/notes.json")
        self.assertTrue(last["value"].startswith("19"))
        self.assertTrue(last["superseded"]["value"].startswith("18"))
        for rel in ("index/proj-default/world.json", "index/proj-default/recent.json",
                    "index/proj-default/facts/paper/notes.json", "index/proj-default/works/stage-studio-app.json"):
            p = self.root / rel
            if p.exists():
                raw = p.read_bytes()
                self.assertLessEqual(len(raw), 16384)
                json.loads(raw)
        self.assertEqual(self.kernel.model.calls, 20)
        self.assertEqual(replay_all(self.kernel), dict(calls=20, failed=[], log_chain_ok=True))

    def test_hot_files_cap_utf8_bytes_without_corrupting_json(self):
        from shengsheng.body import cap_hot_json, canonical
        huge = {
            "last_seq": 99,
            "facts": [{"entity": f"e{i}", "attribute": "notes", "value": "中文长文本记录" * 300} for i in range(25)],
            "decisions": {f"d{i}": "决策内容" * 100 for i in range(30)},
        }
        capped = cap_hot_json(huge)
        raw = canonical(capped)
        self.assertLessEqual(len(raw), 16384)
        parsed = json.loads(raw.decode("utf-8"))
        self.assertLessEqual(len(parsed["facts"]), 16)
        self.assertLessEqual(len(parsed["decisions"]), 16)
        self.assertEqual(parsed["last_seq"], 99)
        single = {"value": "单条超长中文记录" * 3000}
        raw_single = canonical(cap_hot_json(single))
        self.assertLessEqual(len(raw_single), 16384)
        self.assertTrue(json.loads(raw_single.decode("utf-8"))["value"].startswith("单条超长"))

    def test_three_source_promptless_sse_13_and_zero_friction_recurrence(self):
        import http.client, threading
        from shengsheng.desk import make_server
        with make_server(self.kernel) as server:
            desk = server.desk
            threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.02), daemon=True).start()
            base = dict(projectId=self.project, owner="unit-audit", mindId=desk.mind_id, version=1)

            def post(payload):
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                try:
                    conn.request("POST", "/environment/desk", json.dumps(payload),
                                 {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"})
                    r = conn.getresponse()
                    return r.status, json.loads(r.read().decode())
                finally:
                    conn.close()

            st, _ = post(dict(base, op="state", sessionId="sse-13", desk=[dict(id="topic")], surfaceTools=self.surface["surfaceTools"]))
            self.assertEqual(st, 200)
            for i in range(1, 7):
                self.assertTrue(self.update("deps.json", entity="pydantic-ai-slim", rev=f"2.84.{i}"))
                if i == 2:
                    self.assertEqual(post(dict(base, op="signal", layout_feedback=dict(action="undo", targetId="studio-app")))[0], 200)
                elif i > 2:
                    self.assertEqual(desk.jobs(self.project)[0]["args"]["morphLevel"], "L1")
            for _ in range(4):
                with desk.lock:
                    self.kernel._evolve(dict(next_timer_s=0), project=self.project)
                self.assertTrue(self.kernel.tick())
            for i in range(1, 4):
                with desk.lock:
                    self.assertTrue(self.kernel.publish(self.project, f"human-{i}", [dict(name="inspect_component", args={"slot": i})], origin="human"))
            cursor, rows = 0, []
            while True:
                st, ev = post(dict(base, op="events", cursor=cursor))
                self.assertEqual(st, 200)
                if not ev["outbox"]: break
                rows.extend(ev["outbox"])
                cursor = ev["cursor"]
            server.shutdown()
        self.assertEqual(len(rows), 13)
        self.assertEqual([r["seq"] for r in rows], list(range(1, 14)))
        self.assertEqual({r["origin"] for r in rows}, {"env", "self", "human"})
        restarted = Kernel(self.root, Editor(), evolve=True)
        Desk(restarted)
        self.assertEqual(sum(1 for e in restarted.events.read("test") if e["type"] == "user_message"), 0)
        self.assertEqual(replay_all(restarted), dict(calls=10, failed=[], log_chain_ok=True))
