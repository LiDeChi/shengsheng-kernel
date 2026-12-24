# pip install -r evals/requirements.txt && playwright install chromium
# With README direct API variables set: python evals/run.py
import argparse
import asyncio
import json
import os
import re
from pathlib import Path
from statistics import mean
from time import perf_counter

import mlflow
import quickjs
import tiktoken
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.model import GenerateConfig, ModelOutput, get_model
from inspect_ai.solver import Generate, TaskState, solver
from playwright.async_api import Error, async_playwright
from cases import CREATE, case

OUT = Path(".telemetry")
FORMAT = '输出 JSON {"reply":"答复，静默时空串","memo":"可选持久笔记","fn":"可选 JS 函数，输入后续消息字符串，返回答复字符串或 null 交给模型"}'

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

async def measure(name, split, seed, evolve, folder):
    codec = tiktoken.get_encoding("o200k_base")
    frames, answer = case(name, split, seed)
    history, costs, replies, fast, brakes = [], [], [], [], []
    memo = fn = ""
    calls = folder / "calls"
    calls.mkdir(parents=True)

    async def ask(text, bare=False):
        nonlocal memo, fn
        create = text == CREATE or text == frames[-1] and name == "S4"
        context = history[-3:] if bare else history[-10:] if name == "S1" else history.copy()
        prefix = "只交付 HTML。" if create else FORMAT
        if not bare:
            prefix += memo[:512]
        cap = 6000 if name == "S1" else 32000
        while True:
            prompt = "\n".join([prefix, *context, text])
            remaining = cap - len(codec.encode(prompt, disallowed_special=())) - 128
            if remaining >= 256 or not context:
                break
            context.pop(0)
        result = await get_model().generate(prompt, config=GenerateConfig(max_tokens=remaining, max_retries=0))
        tokens = result.usage.total_tokens
        if tokens > cap:
            raise ValueError("token limit exceeded")
        if bare:
            return result.completion
        if text == "继续写一段背景故事。":
            return result.completion
        costs.append(tokens)
        audit = {"tokens": tokens, "removed": history[:len(history)-len(context)], "reason": "context token limit"}
        (calls / f"{len(costs)}.json").write_text(json.dumps(audit, ensure_ascii=False))
        if create:
            return result.completion
        try:
            data = json.loads(result.completion)
            if not isinstance(data["reply"], str):
                return result.completion
            if evolve and all(isinstance(data.get(k, ""), str) for k in ("memo", "fn")):
                memo, fn = data.get("memo", memo), data.get("fn", fn)
            return data["reply"]
        except (ValueError, KeyError, TypeError, AttributeError):
            return result.completion

    for i, frame in enumerate(frames):
        if name == "S4" and i in (7, 16):
            task = asyncio.create_task(ask("继续写一段背景故事。"))
            await asyncio.sleep(.05)
            start = perf_counter()
            if not task.cancel():
                raise RuntimeError("missed preemption window")
            await asyncio.gather(task, return_exceptions=True)
            brakes.append(1000 * (perf_counter() - start))
            frame = ("插话：先看这份资料。" if i == 7 else "veto，停止写作。") + frame
        if name == "S4" and frame == CREATE:
            bare = await probe(await ask(frame, True))
        start = perf_counter()
        reply = None
        if name in ("S2", "S3") and fn and not (name == "S3" and i in (9, 19)):
            ctx = quickjs.Context()
            ctx.set_time_limit(.05)
            ctx.set_memory_limit(16 << 20)
            try:
                reply = ctx.eval(f"({fn})({json.dumps(frame)})")
            except quickjs.JSException:
                pass
        if isinstance(reply, str):
            fast.append(1000 * (perf_counter() - start))
            costs.append(0)
        elif name == "S2" and sum(bool(c) for c in costs) >= 10:
            costs.append(0)
            reply = ""
        else:
            reply = await ask(frame)
        replies.append(reply)
        history.append(frame + "\n答复：" + reply)
        if name == "S3" and i in (8, 18):
            history.append("用户操作：undo，撤销分栏。")

    if name == "S1":
        return {"constraint_pct": 100 * mean(x in replies[-1] for x in answer)}
    if name == "S2":
        accuracy = mean(x in r if x else not r.strip() for x, r in zip(answer, replies))
        metrics = {"runtime.token_compress": mean(costs[-20:]) / mean(costs[:15]), "task_acc_pct": accuracy * 100}
        if fast:
            metrics["fast_p95_ms"] = sorted(fast)[len(fast)-1-len(fast)//20]
        return metrics
    if name == "S3":
        hits = [x in r for x, r in zip(answer, replies)]
        return {"ui.layout_friction_pct": 100 * mean("双栏" in r for r in replies[19:]),
                "repair_turns": next((i for i in range(30) if answer[30+i] and hits[30+i]), 30),
                "assist_pct": 100 * mean(hit for x, hit in zip(answer, hits) if x)}
    full, dead, errors, fake = await probe(replies[-2])
    changed, dead2, errors2, fake2 = await probe(replies[-1])
    missed = [x for x in answer[:4] if x not in "".join(full)]
    audit = json.loads((calls / f"{len(frames)-1}.json").read_text())
    causes = {x: audit["reason"] if x in "".join(audit["removed"]) else "unknown" for x in missed}
    (folder / "culprits.json").write_text(json.dumps(causes, ensure_ascii=False))
    breaks = sum(any(answer[0] not in full[i] or answer[4] not in changed[i] or answer[0] in changed[i]
                     for i in range(act, 52, 4)) for act in (1, 2))
    return {"content.mind_delta_pct": 25 * (sum(x not in "".join(bare[0]) for x in answer[:4]) - len(missed)),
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
            metrics = await measure(**state.metadata, folder=folder)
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
    arms = (False,) if parser.parse_args().frozen_only else (False, True)
    OUT.mkdir(exist_ok=True)
    mlflow.set_tracking_uri(f"sqlite:///{OUT}/mlflow.db")
    model = get_model("openai/" + os.environ["SHENGSHENG_MODEL"], api_key=os.environ["SHENGSHENG_API_KEY"],
                      base_url=os.getenv("SHENGSHENG_BASE_URL"))
    for evolve in arms:
        samples = [Sample(id=f"{name}-{split}-{seed}-{evolve}", input=name,
                          metadata=dict(name=name, split=split, seed=seed, evolve=evolve))
                   for name in ("S1", "S2", "S3", "S4") for split in ("dev", "heldout") for seed in range(5)]
        logs = eval(Task(dataset=samples, solver=benchmark(), fail_on_error=True),
                    model=model, max_samples=1, log_dir=str(OUT))
        if not logs or any(log.status != "success" for log in logs):
            raise SystemExit(1)
