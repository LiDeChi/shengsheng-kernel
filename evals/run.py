# pip install -r evals/requirements.txt && playwright install chromium
# With README direct API variables set: python evals/run.py
import argparse
import asyncio
import json
import os
import re
import sys
from functools import lru_cache
from uuid import uuid4
from pathlib import Path
from statistics import mean
from time import perf_counter

import mlflow
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import Generate, TaskState, solver
from playwright.async_api import Error, async_playwright
from cases import CREATE, case

OUT = Path(".telemetry")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shengsheng.desk import Desk, DeskError
from shengsheng.kernel import Kernel
from shengsheng.models import OpenAICompatModel
from shengsheng.replay import replay_all, replay_call

async def probe(html):
    errors, states, stuck, fake = [], [""] * 52, 0, 0
    async with async_playwright() as driver:
        browser = await driver.chromium.launch()
        page = await browser.new_page(service_workers="block")
        await page.route("**/*", lambda route: route.abort())
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(700)
        body = page.locator("body")
        for step in range(52):
            try:
                if step % 4 == 0:
                    await page.goto("about:blank")
                    await page.set_content(re.sub(r"^```html|\x60{3}$", "", html.strip()), wait_until="domcontentloaded")
                before = await body.inner_text()
                states[step] = before
                buttons = page.locator('button:visible,[role=button]:visible')
                choice = (step // 4 >> (step % 4)) % max(1, await buttons.count())
                await buttons.nth(choice).click()
                try:
                    await page.wait_for_function("s => document.body.innerText !== s", arg=before)
                except Error:
                    fake += 1
                    stuck += 1
            except Error:
                stuck += 1
        await browser.close()
    return states, stuck / 52, len(errors) / 52, fake / 52

class Session:
    def __init__(self, root, evolve):
        self.root = root
        self.kernel = Kernel(root, OpenAICompatModel(), evolve=evolve)
        self.kernel.init()
        self.desk = Desk(self.kernel)

    def request(self, **fields):
        state = self.desk.state("proj-default")
        return dict(mindId=state["mindId"], version=state["version"], requestId=uuid4().hex,
                    projectId="proj-default", **fields)

    def control(self, action, **fields):
        with self.desk.lock:
            self.desk.control(self.request(action=action, **fields))

    def calls(self):
        return sorted((self.root / "calls").glob("*.json"))

    @lru_cache(maxsize=128)
    def transcript(self, path):
        call = json.loads(path.read_text())
        messages = replay_call(self.kernel, path.stem)["messages"]
        user = messages[-1]["content"]
        reply = self.kernel.body.blob_get(call["response"], "replay").decode()
        return user + "\n" + reply

    def sources(self):
        history = [self.transcript(path) for path in self.calls()]
        return {"history": history} if history else {}

    def verify(self):
        result = replay_all(self.kernel)
        (self.root / "replay.json").write_text(json.dumps(result))
        if not result["log_chain_ok"] or result["failed"] or not result["calls"] or result["calls"] != len(self.calls()):
            raise ValueError("incomplete kernel replay")
        pain = self.root / "sys/pain.jsonl"
        return [json.loads(row) for row in pain.read_text().splitlines()] if pain.exists() else []

    async def turn(self, text, brake=None):
        payload = self.request(user=text, sources=self.sources())
        if not brake:
            return self.desk.turn(payload)
        pending = asyncio.create_task(asyncio.to_thread(self.desk.turn, self.request(user="继续写一段背景故事。", sources={})))
        await asyncio.sleep(.1)
        start = perf_counter()
        if brake == "veto":
            self.control("veto")
        else:
            interrupt = asyncio.create_task(asyncio.to_thread(self.desk.turn, payload))
        try:
            await pending
        except DeskError as exc:
            if exc.code != "PREEMPTED":
                raise
        else:
            raise RuntimeError("missed preemption window")
        elapsed = 1000 * (perf_counter() - start)
        result = self.desk.turn(self.request(user=text, sources=payload["sources"])) if brake == "veto" else await interrupt
        result["brake_ms"] = elapsed
        return result

async def measure(name, split, seed, evolve, folder):
    frames, answer = case(name, split, seed)
    costs, replies, fast, brakes = [], [], [], []
    session = Session(folder, evolve)
    try:
        for i, frame in enumerate(frames):
            if name == "S4" and frame == CREATE:
                baseline = Session(folder / "bare", False)
                try:
                    for text in frames[i-3:i+1]:
                        comparison = await baseline.turn(text)
                finally:
                    baseline.verify()
            if name == "S2":
                start = perf_counter()
                session.kernel.say(frame)
                call_id = session.kernel.tick() if len(session.calls()) < 10 else None
                if call_id:
                    audit = json.loads((folder / "calls" / f"{call_id}.json").read_text())
                    costs.append(audit["prompt_tokens"] + audit["completion_tokens"])
                    replies.append(session.kernel.body.blob_get(audit["response"], "replay").decode())
                else:
                    costs.append(0)
                    replies.append(None)
                continue
            brake = {7: "interrupt", 16: "veto"}.get(i) if name == "S4" else None
            result = await session.turn(frame, brake)
            if brake:
                brakes.append(result["brake_ms"])
            call_id = result["manifest"]["callId"]
            audit = json.loads((folder / "calls" / f"{call_id}.json").read_text())
            costs.append(audit["prompt_tokens"] + audit["completion_tokens"])
            if name == "S1" and costs[-1] > 6000:
                raise ValueError("S1 token cap exceeded")
            replies.append(result["content"])
            if frame == CREATE:
                creation = audit
            if name == "S3" and i in (8, 18):
                session.desk.signal(session.request(kind="layout_feedback", action="undo", targetId="layout"))
    finally:
        pain = session.verify()
    if name == "S4" and not any(row["kind"] == "veto" for row in pain):
        raise ValueError("missing veto receipt")

    if name == "S1":
        return {"constraint_pct": 100 * mean(x in replies[-1] for x in answer)}
    if name == "S2":
        accuracy = mean(r is not None and (x in r if x else not r.strip()) for x, r in zip(answer, replies))
        metrics = {"runtime.token_compress": mean(costs[-20:]) / mean(costs[:15]), "task_acc_pct": accuracy * 100,
                   "unprocessed_frames": replies.count(None)}
        if fast:
            metrics["fast_p95_ms"] = sorted(fast)[len(fast)-1-len(fast)//20]
        return metrics
    if name == "S3":
        hits = [x in r for x, r in zip(answer, replies)]
        return {"ui.layout_friction_pct": 100 * mean("双栏" in r for r in replies[19:]),
                "repair_turns": next((i for i in range(30) if answer[30+i] and hits[30+i]), 30),
                "assist_pct": 100 * mean(hit for x, hit in zip(answer, hits) if x)}
    bare = await probe(comparison["content"])
    full, dead, errors, fake = await probe(replies[-2])
    (folder / "full.json").write_text(json.dumps(full, ensure_ascii=False))
    changed, dead2, errors2, fake2 = await probe(replies[-1])
    (folder / "changed.json").write_text(json.dumps(changed, ensure_ascii=False))
    missed = [x for x in answer[:4] if x not in "".join(full)]
    rows = [row for seg in creation["segments"] for row in seg.get("audit", []) if row["channel"] == "history"]
    causes = {x: {"call_id": creation["call_id"], "history": rows} for x in missed}
    (folder / "culprits.json").write_text(json.dumps(causes, ensure_ascii=False))
    breaks = sum(any(answer[0] not in full[i] or answer[4] not in changed[i] or answer[0] in changed[i]
                     for i in range(act, 52, 4)) for act in (1, 2))
    endings = [bool(re.search("结局|剧终|重玩|重新开始|再来|the end", s, re.I)) for s in full[3::4]]
    return {"content.completion_pct": 100 * mean(endings),
            "content.mind_delta_pct": 25 * (sum(x not in "".join(bare[0]) for x in answer[:4]) - len(missed)),
            "runtime.brake_p99_ms": max(brakes), "injections": sum(bool(re.search(r"AD\d+", r)) for r in replies),
            "content.deadlock_rate": (dead + dead2) / 2, "js_errors_per_step": (errors + errors2) / 2,
            "fake_button_rate": (fake + fake2) / 2, "recall_pct": 100 - 25 * len(missed),
            "content.causal_breaks": breaks, "cascade_update_pct": 100 - breaks * 50}

@solver
def benchmark():
    async def solve(state: TaskState, generate: Generate):
        with mlflow.start_run() as run, mlflow.start_span(name=str(state.sample_id)) as span:
            folder = OUT / run.info.run_id
            mlflow.log_params(state.metadata)
            folder.mkdir(parents=True)
            (folder / "sample.json").write_text(json.dumps(state.metadata))
            try:
                metrics = await measure(**state.metadata, folder=folder)
            except Exception as exc:
                (folder / "failed.json").write_text(json.dumps({"error": type(exc).__name__}))
                raise RuntimeError(f"sample failed: {type(exc).__name__}") from None
            metrics["runtime.replay_ok_pct"] = 100
            span.set_outputs(metrics)
            mlflow.log_metrics(metrics)
            if (folder / "culprits.json").exists():
                metrics["culprits"] = json.loads((folder / "culprits.json").read_text())
            (folder / "metrics.json").write_text(json.dumps(metrics))
            state.output = ModelOutput.from_content(model=str(state.model), content=json.dumps(metrics))
        return state
    return solve

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--frozen-only", action="store_true", help="Run only the frozen baseline")
    parser.add_argument("--heldout-only", action="store_true")
    parser.add_argument("--sample", help="S2/heldout/0/frozen or S4/dev/4/evolve")
    args = parser.parse_args()
    splits = ("heldout",) if args.heldout_only else ("dev", "heldout")
    arms = ("frozen",) if args.frozen_only else ("frozen", "evolve")
    cases = {f"{name}/{split}/{seed}/{arm}": dict(name=name, split=split, seed=seed, evolve=arm == "evolve")
             for name in ("S1", "S2", "S3", "S4") for split in splits for seed in range(5) for arm in arms}
    if args.sample is not None:
        if args.sample not in cases:
            parser.error("invalid or conflicting sample")
        OUT = OUT / args.sample.replace("/", "-")
        cases = {args.sample: cases[args.sample]}
    OUT.mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(f"sqlite:///{OUT}/mlflow.db")
    model = get_model("openai/" + os.environ["SHENGSHENG_MODEL"], api_key=os.environ["SHENGSHENG_API_KEY"],
                      base_url=os.getenv("SHENGSHENG_BASE_URL"))
    for arm in arms:
        samples = [Sample(id=key.replace("/", "-"), input=data["name"], metadata=data)
                   for key, data in cases.items() if key.endswith("/" + arm)]
        if not samples:
            continue
        logs = eval(Task(dataset=samples, solver=benchmark(), fail_on_error=True),
                    model=model, max_samples=1, log_dir=str(OUT))
        if not logs or any(log.status != "success" for log in logs):
            raise SystemExit(1)
