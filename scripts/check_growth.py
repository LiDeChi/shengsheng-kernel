"""Run the growth tests and a concurrency probe, then publish measurements for this checkout."""
import hashlib
import http.client
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from check_gates import FROZEN, ROOT, SPEC, git, loc, record, violations
from scripts.verify_archive import verify_archive
from shengsheng.desk import make_server
from shengsheng.kernel import Kernel
from shengsheng.pulse import format_agent_pulse
from tests.test_growth import GrowthTest, Listener, Worker


def static_checks():
    verify_archive()
    for rel, expected in FROZEN.items():
        path = ROOT / rel
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected or stat.S_IMODE(path.stat().st_mode) != 0o444:
            raise ValueError(f"Frozen file changed or not 0444: {rel}")
    kernel = {str(path) for path in Path("shengsheng").rglob("*.py")}
    tests = {str(path) for path in Path("tests").rglob("*.py")} - {"tests/test_codex.py"}
    prompts = set(filter(None, git("ls-files", "--", "*instruction.md").splitlines()))
    sources = {path: Path(path).read_text() for path in kernel | tests | prompts}
    mocks, hints = violations(sources, kernel | tests, prompts)
    return {"agent.kernel_loc": sum(loc(sources[p]) for p in kernel),
            "agent.mock_leak_rate": len(mocks) / len(kernel | tests), "agent.hint_violations": len(hints)}


def concurrency_probe(root):
    worker = Worker()
    kernel = Kernel(root, worker, evolve=True)
    kernel.init()
    kernel.listener_model = Listener()
    kernel._evolve(dict(writes={"data/summary": "private\nallowed", "data/on_signal.js": "return {wake:true}",
                               "data/listener.json": json.dumps({"brief": "test", "pointers": ["data/summary#L2-L2"]})}))
    with make_server(kernel) as server, ThreadPoolExecutor(5) as pool:
        desk = server.desk
        base = dict(projectId="proj-default", owner="probe", version=1, mindId=desk.mind_id)
        with desk.lock:
            desk.control(dict(base, action="pause"))
        threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True).start()

        def turn(index):
            conn = http.client.HTTPConnection(*server.server_address, timeout=5)
            data = json.dumps(dict(base, op="turn", user="test", sources={}, requestId=str(index)))
            start = time.monotonic()
            try:
                conn.request("POST", "/environment/desk", data, {"Authorization": "Bearer " + server.token})
                response = conn.getresponse()
                raw = response.read()
                if response.status == 409 and json.loads(raw)["error"] == "BUSY":
                    return True, 0
                if response.status != 200 or b'"type":"done"' not in raw:
                    raise ValueError(f"Unexpected Desk response {response.status}")
                return False, 1000 * (time.monotonic() - start)
            finally:
                conn.close()

        job = pool.submit(kernel.wake, [])
        try:
            if not worker.entered.wait(2):
                raise RuntimeError("Background model did not start")
            samples = list(pool.map(turn, range(12)))
            if job.done():
                raise RuntimeError("Background model interrupted")
        finally:
            worker.release.set()
            server.shutdown()
        if not job.result(2) or not kernel.tick():
            raise RuntimeError("Missing background completion or upward wake")
    # The CLI runs in a new interpreter, with no configured model or reusable tokenizer cache.
    cmd = [sys.executable, "-m", "shengsheng", "--body", root, "--model", "echo", "replay"]
    run = subprocess.run(cmd, capture_output=True, check=True, env=dict(os.environ, TIKTOKEN_CACHE_DIR=""))
    report = json.loads(run.stdout)
    if report["failed"] or not report["log_chain_ok"] or report["calls"] != len(samples) + 2:
        raise ValueError(report)
    return dict(desk_turns=len(samples), busy_409_pct=100*sum(b for b,_ in samples)/len(samples),
                listener_max_ms=round(max(t for _,t in samples), 2), replay=report)


def main():
    os.chdir(ROOT)
    readings = static_checks()
    reports = []

    class Audit(GrowthTest):
        def verify(self):
            report = super().verify()
            reports.append(report)
            return report

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Audit)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        return 1
    with tempfile.TemporaryDirectory() as root:
        probe = concurrency_probe(root)
    reports.append(probe["replay"])
    calls = sum(r["calls"] for r in reports)
    readings["runtime.replay_ok_pct"] = 100 * sum(r["calls"] - len(r["failed"]) for r in reports) / calls
    print(readings, probe, "verified calls", calls)
    if (readings["agent.kernel_loc"] > 1780 or readings["agent.hint_violations"] or readings["agent.mock_leak_rate"]
            or probe["busy_409_pct"] > SPEC["metrics"]["runtime.brake_p99_ms"]["busy_409_max_pct"]):
        return 1
    if "--publish" in sys.argv:
        if git("status", "--porcelain", "--", "shengsheng", "scripts", "tests", "pyproject.toml"):
            raise ValueError("Commit the measured sources before publishing their revision")
        row = record(ROOT, git("rev-parse","HEAD").strip(), readings, stage="runtime-checks", cohort="growth-local",
                     replay_calls=calls, replay_bodies=len(reports), **probe)
        print(format_agent_pulse(row))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
