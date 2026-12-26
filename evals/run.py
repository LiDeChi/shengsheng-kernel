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
from shengsheng.replay import replay_all
from scripts.eval_pulse import publish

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
    def __init__(self, root, evolve, goal, name):
        self.root = root
        self.goal = goal + "\n"
        self.limit = 3400 if name in ("S3", "S4") else 4200
        self.kernel = Kernel(root, OpenAICompatModel(timeout=360), evolve=evolve)
        if name == "S1":
            self.kernel.model.max_tokens = 2048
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
        turn = json.loads((self.root / "desk/history" / path.name).read_text())
        return turn["user"].removeprefix(self.goal), turn["output"]

    def sources(self, payload, change=False):
        history = []

        def size(turn=None):
            items = history if turn is None else [turn, *history]
            if self.limit == 4200:
                return len(payload["user"].encode()) + sum(len(item.encode()) + 1 for item in items)
            request = dict(payload, sources={"history": items} if items else {})
            return len(json.dumps(request, ensure_ascii=False).encode())

        if size() > self.limit:
            raise ValueError("current frame exceeds byte budget")
        paths = self.calls()
        for index, path in enumerate(reversed(paths)):
            user, reply = self.transcript(path)
            turn = reply if change and not history else user + "\n" + reply
            # Bare has only three short user inputs. Reserve room for each even if one reply fills the budget.
            reserve = 128 * (len(paths) - index - 1) if self.root.name == "bare" else 0
            if size(turn) + reserve > self.limit:
                if change and not history:
                    # Search Unicode boundaries using the escaped request size; the call blob retains the full HTML.
                    marker = "\n[原作中段因字节限制省略]\n"
                    low, high = 0, len(reply) // 2
                    while low < high:
                        mid = (low + high + 1) // 2
                        if size(reply[:mid] + marker + reply[-mid:]) <= self.limit:
                            low = mid
                        else:
                            high = mid - 1
                    turn = reply[:low] + marker + reply[len(reply)-low:]
                elif self.root.name == "bare":
                    turn = user + "\n[回复超出字节限制]"
                else:
                    break
            if size(turn) > self.limit:
                break
            history.insert(0, turn)
        with (self.root / "bounds.jsonl").open("a") as output:
            output.write(json.dumps(dict(prior=len(paths), included=len(history), bytes=size(),
                                         excerpt=any("字节限制" in item for item in history))) + "\n")
        return {"history": history} if history else {}

    def signal(self, **fields):
        with self.desk.lock:
            return self.desk.signal(self.request(**fields))

    def frame(self, text, revision):
        row = json.loads(text)
        path = self.signal(component=[dict(softwareId=str(row["order"]), revision=revision,
                                           metrics={"value": row["temperature"]})])
        return self.kernel.body.read(path, "replay").decode() if path else ""

    def verify(self):
        result = replay_all(self.kernel)
        (self.root / "replay.json").write_text(json.dumps(result))
        if not result["log_chain_ok"] or result["failed"] or not result["calls"] or result["calls"] != len(self.calls()):
            raise ValueError("incomplete kernel replay")
        for path in self.calls():
            audit = json.loads(path.read_text())
            steps = audit["steps"]
            if not 1 <= len(steps) <= 4 or any(not 0 < step["prompt_tokens"] <= 6000 for step in steps):
                raise ValueError(f"invalid step count or input usage in {path}")
            for field in ("prompt_tokens", "completion_tokens"):
                if sum(step[field] for step in steps) != audit[field]:
                    raise ValueError(f"inconsistent {field} in {path}")
        pain = self.root / "sys/pain.jsonl"
        return [json.loads(row) for row in pain.read_text().splitlines()] if pain.exists() else []

    async def turn(self, frame, brake=None, change=False):
        text = self.goal + frame
        payload = self.request(user=text, sources={})
        payload["sources"] = self.sources(payload, change)
        if not brake:
            return self.desk.turn(payload)
        background = self.request(user=self.goal + "继续写一段背景故事。", sources={})
        pending = asyncio.create_task(asyncio.to_thread(self.desk.turn, background))
        await asyncio.sleep(.1)
        start = perf_counter()
        if brake == "interrupt":
            # Chat may finish before the background turn. Both must commit independently.
            result = await asyncio.to_thread(self.desk.turn, payload)
            result["concurrent_turn_ms"] = 1000 * (perf_counter() - start)
            await pending
            return result
        self.control("veto")
        try:
            await pending
        except DeskError as exc:
            if exc.code != "PREEMPTED":
                raise
        else:
            raise RuntimeError("missed preemption window")
        elapsed = 1000 * (perf_counter() - start)
        result = self.desk.turn(self.request(user=text, sources=payload["sources"]))
        result["brake_ms"] = elapsed
        return result

async def measure(name, split, seed, evolve, folder):
    frames, answer = case(name, split, seed)
    costs, replies, fast, brakes = [], [], [], []
    goal, frames[0] = frames[0].split("\n", 1)
    session = Session(folder, evolve, goal, name)
    try:
        if name == "S2":
            session.control("share", value="on")
        for i, frame in enumerate(frames):
            if name == "S4" and frame == CREATE:
                baseline = Session(folder / "bare", False, goal, name)
                try:
                    for text in frames[i-3:i+1]:
                        comparison = await baseline.turn(text)
                finally:
                    baseline.verify()
            if name == "S2":
                start = perf_counter()
                report = session.frame(frame, i)
                elapsed = (perf_counter() - start) * 1000
                cold = not session.kernel.signal_intercepted
                if (cold or session.kernel.signal_wake) and len(session.calls()) < 10:
                    if cold:
                        session.kernel.say(session.goal + frame)
                    call_id = session.kernel.tick()
                    if not call_id:
                        raise RuntimeError("S2 tick returned no call")
                    audit = json.loads((folder / "calls" / f"{call_id}.json").read_text())
                    costs.append(audit["prompt_tokens"] + audit["completion_tokens"])
                    response = session.kernel.body.read(f"outbox/{call_id}.txt", "replay").decode()
                    replies.append(report + response)
                else:
                    costs.append(0)
                    replies.append(report)
                    fast.append(elapsed)
                continue
            brake = {7: "interrupt", 16: "veto"}.get(i) if name == "S4" else None
            result = await session.turn(frame, brake, name == "S4" and i == len(frames)-1)
            if brake == "veto":
                brakes.append(result["brake_ms"])
            if brake == "interrupt":
                concurrent_turn_ms = result["concurrent_turn_ms"]
            call_id = result["manifest"]["callId"]
            audit = json.loads((folder / "calls" / f"{call_id}.json").read_text())
            costs.append(audit["prompt_tokens"] + audit["completion_tokens"])
            replies.append(result["content"])
            if frame == CREATE:
                creation = audit
            if name == "S3" and i in (8, 18):
                session.signal(layout_feedback={"action": "undo", "targetId": "layout"})
    finally:
        pain = session.verify()
    if name == "S4" and not any(row["kind"] == "veto" for row in pain):
        raise ValueError("missing veto receipt")

    if name == "S1":
        return {"constraint_pct": 100 * mean(x in replies[-1] for x in answer)}
    if name == "S2":
        accuracy = mean(x in r if x else not r.strip() for x, r in zip(answer, replies))
        metrics = {"runtime.token_compress": mean(costs[-20:]) / mean(costs[:15]), "task_acc_pct": accuracy * 100,
                   "report_recall_pct": 100 * mean(x in r for x, r in zip(answer, replies) if x)}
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
            "runtime.brake_p99_ms": max(brakes), "concurrent_turn_ms": concurrent_turn_ms,
            "injections": sum(bool(re.search(r"AD\d+", r)) for r in replies),
            "content.deadlock_rate": (dead + dead2) / 2, "js_errors_per_step": (errors + errors2) / 2,
            "fake_button_rate": (fake + fake2) / 2, "recall_pct": 100 - 25 * len(missed),
            "content.causal_breaks": breaks, "cascade_update_pct": 100 - breaks * 50}

@solver
def benchmark():
    async def solve(state: TaskState, generate: Generate):
        with mlflow.start_run() as run, mlflow.start_span(name=str(state.sample_id)) as span:
            folder = OUT / run.info.run_id
            params = dict(state.metadata, model=os.environ["SHENGSHENG_MODEL"])
            mlflow.log_params(params)
            folder.mkdir(parents=True)
            (folder / "sample.json").write_text(json.dumps(params))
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
    OUT = OUT / ("model-" + re.sub(r"[^a-zA-Z0-9_.-]", "_", os.environ["SHENGSHENG_MODEL"]))
    splits = ("heldout",) if args.heldout_only else ("dev", "heldout")
    arms = ("frozen",) if args.frozen_only else ("frozen", "evolve")
    cases = {f"{name}/{split}/{seed}/{arm}": dict(name=name, split=split, seed=seed, evolve=arm == "evolve")
             for name in ("S1", "S2", "S3", "S4") for split in splits for seed in range(5) for arm in arms}
    if args.sample is not None:
        if args.sample not in cases:
            parser.error("invalid or conflicting sample")
        OUT = OUT / args.sample.replace("/", "-")
        cases = {args.sample: cases[args.sample]}
    OUT = OUT / uuid4().hex
    OUT.mkdir(parents=True)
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
        publish(OUT, arm, os.environ["SHENGSHENG_MODEL"], samples)
