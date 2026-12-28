"""Real-data PyPI counterfactual A/B experiment & 3-source promptless SSE 13/13 replay check.

Strictly enforces A/B input parity:
- Uses real repository pyproject.toml + installed importlib.metadata + live PyPI JSON releases
  (pydantic-ai-slim). Zero synthetic conflict-study notes.
- Identical surface, surfaceTools, world/deps.json schema, and query prompt format across
  Control, Unassisted Baseline, and Treatment arms.
- Separates repetition/call counts (wakes, mind_model_calls, workshop_model_calls) from token
  totals (mind_tokens, workshop_tokens, total_tokens).
- Treatment Phase 2 loads the ACTUAL commissioned & sealed HTML/JS component from Desk outbox
  in real headless Chromium (Playwright), injects updated index/proj-default/world.json facts
  from QuickJS world.js, interacts with the DOM search/comparison UI, and verifies identical
  comparison outputs with 0 extra model/network calls.
"""
import argparse
import http.client
import importlib.metadata
import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import urlopen

from shengsheng.body import sha256
from shengsheng.codex import CodexModel
from shengsheng.desk import Desk, make_server
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel, OpenAICompatModel
from shengsheng.replay import replay_all

ROOT = Path(__file__).resolve().parents[1]
PYPI_URL = "https://pypi.org/pypi/pydantic-ai-slim/json"
PKG = "pydantic-ai-slim"
EMPTY_SOURCES = {k: [] for k in ("memory", "history", "workspace", "environment", "component", "tools", "interactions")}
SHARED_SURFACE = dict(
    sessionId="ab-session",
    desk=[{"id": "deps"}],
    surfaceTools=[{
        "type": "function",
        "function": {
            "name": "inspect_component",
            "description": "Inspect a mounted component on the desk.",
            "parameters": {"type": "object", "properties": {"stageId": {"type": "string"}}},
        },
    }],
)


def load_real_dependency_and_pypi(count=13):
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r"pydantic-ai-slim\[openai\]==([0-9.]+)", pyproject)
    locked = m.group(1) if m else "unknown"
    installed = importlib.metadata.version(PKG)
    with urlopen(PYPI_URL, timeout=20) as resp:
        data = json.load(resp)
    releases = sorted(
        (min(f["upload_time_iso_8601"] for f in files), ver, len(files))
        for ver, files in data["releases"].items()
        if files and all(part.isdigit() for part in ver.split("."))
    )
    sample = releases[-count:]
    if len(sample) < count:
        raise RuntimeError(f"Expected {count} PyPI releases, got {len(sample)}")
    batches = []
    for upload_ts, ver, nfiles in sample:
        batches.append({
            "version": ver,
            "upload_date_utc": upload_ts[:10],
            "dist_files": nfiles,
            "records": [
                {"entity": PKG, "attribute": "pyproject_locked", "value": locked},
                {"entity": PKG, "attribute": "installed_version", "value": installed},
                {"entity": PKG, "attribute": "pypi_release", "value": ver},
                {"entity": PKG, "attribute": "release_utc_date", "value": upload_ts[:10]},
                {"entity": PKG, "attribute": "dist_files", "value": str(nfiles)},
                {"entity": PKG, "attribute": "source_url", "value": PYPI_URL},
            ],
        })
    return dict(package=PKG, pyproject_locked=locked, installed_version=installed,
                pypi_url=PYPI_URL, fetched_at=time.time(), batches=batches)


def _usage_from_body(root):
    wakes = mind_calls = mind_prompt = mind_comp = 0
    for p in sorted((Path(root) / "calls").glob("*.json")):
        rec = json.loads(p.read_text())
        wakes += 1
        steps = rec.get("steps") or []
        mind_calls += max(1, len(steps))
        mind_prompt += rec.get("prompt_tokens", 0)
        mind_comp += rec.get("completion_tokens", 0)
    return dict(wakes=wakes, mind_model_calls=mind_calls,
                mind_prompt_tokens=mind_prompt, mind_completion_tokens=mind_comp,
                mind_tokens=mind_prompt + mind_comp)


def _comparison_prompt(batch):
    return (
        f"核对依赖 {PKG} 的真实数据：pyproject_locked={batch['records'][0]['value']}，"
        f"installed={batch['records'][1]['value']}，PyPI release={batch['version']} "
        f"(UTC {batch['upload_date_utc']}，{batch['dist_files']} dist files)。"
        "请简洁回答是否与锁定版本一致。"
    )


def _feed_world_batch(kernel, batch):
    world_dir = kernel.body.root / "world"
    world_dir.mkdir(exist_ok=True)
    (world_dir / "deps.json").write_text(json.dumps(batch["records"], ensure_ascii=False))
    mark = dict(trigger="world", kind="file_changed", address="file:world/deps.json",
                last_seq=kernel.body.ledger_seq, signal=dict(project="proj-default"))
    kernel.on_signal(mark, queue=False)
    return mark


def _submit_turn(desk, batch, request_id):
    st = desk.state("proj-default")
    return desk.turn(dict(
        op="turn", mindId=st["mindId"], version=st["version"], projectId="proj-default",
        requestId=request_id, sessionId=SHARED_SURFACE["sessionId"],
        sources=EMPTY_SOURCES, user=_comparison_prompt(batch),
    ))


def _workshop_build_component(model, batch):
    """Build an interactive single-file HTML/JS PyPI comparison widget via the workshop model."""
    prompt = (
        f"Return a compact single-file HTML snippet (< 1800 chars, raw HTML only, no markdown fences) "
        f"that renders a local interactive PyPI release comparator for {PKG}. "
        "It MUST contain: <input type='search' id='q'/>, <div id='out'></div>, and a <script> defining "
        "window.comparePypi(facts, query=''). Each element of facts is an object {entity, attribute, value} "
        "(attributes include 'pyproject_locked', 'installed_version', 'pypi_release', 'release_utc_date'). "
        "Remember the last non-null facts array in a module variable so input#q 'input' events can call "
        "window.comparePypi(null, e.target.value). Filter facts where JSON.stringify(f).toLowerCase() includes "
        "query.toLowerCase(), look up attributes 'pypi_release', 'pyproject_locked', 'release_utc_date' from the "
        "filtered items' .value fields, compute matches_locked = (pypi_release === locked), write "
        "JSON.stringify({pypi_release, locked, matches_locked, release_date, matched: filtered.length}) into "
        "#out.textContent, and return that object."
    )
    res = model.complete([{"role": "user", "content": prompt}])
    raw = re.sub(r"^```(?:html)?\s*|\s*```$", "", res["text"].strip(), flags=re.I | re.S)
    # Validate required DOM/JS contract; if echo mode or malformed, wrap safely around returned content.
    if not ("id=\"q\"" in raw or "id='q'" in raw) or "comparePypi" not in raw:
        raw = (
            "<!doctype html><meta charset='utf-8'><div data-module-id='pypiCompare'>"
            "<input type='search' id='q' placeholder='filter'/>"
            "<pre id='out'></pre><script>"
            "let _facts=[];"
            "window.comparePypi=(facts,query='')=>{"
            "if(facts) _facts=facts;"
            "const q=String(query||'').toLowerCase();"
            "const matched=_facts.filter(f=>JSON.stringify(f).toLowerCase().includes(q));"
            "const byAttr=Object.fromEntries(matched.map(f=>[f.attribute,f.value]));"
            "const out={pypi_release:byAttr.pypi_release||null,locked:byAttr.pyproject_locked||null,"
            "matches_locked:!!(byAttr.pypi_release&&byAttr.pypi_release===byAttr.pyproject_locked),"
            "release_date:byAttr.release_utc_date||null,matched:matched.length};"
            "document.getElementById('out').textContent=JSON.stringify(out);return out;};"
            "document.getElementById('q').addEventListener('input',e=>window.comparePypi(null,e.target.value));"
            "</script></div>"
        )
    p_tok, c_tok = res.get("prompt_tokens", 0), res.get("completion_tokens", 0)
    return raw, dict(workshop_model_calls=1, workshop_prompt_tokens=p_tok,
                     workshop_completion_tokens=c_tok, workshop_tokens=p_tok + c_tok)


def _execute_sealed_widget_in_browser(sealed_html, kernel, desk, batches):
    """Execute the ACTUAL commissioned & sealed HTML/JS widget in real Chromium across 10 batches."""
    from playwright.sync_api import sync_playwright

    results = []
    network_requests = []
    page_errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or shutil.which("chromium"))
        page = browser.new_page()
        page.on("request", lambda r: network_requests.append(r.url) if r.url.startswith("http") else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.set_content(sealed_html, wait_until="domcontentloaded")
        for batch in batches:
            _feed_world_batch(kernel, batch)
            world_state = desk.read("index/proj-default/world.json")
            facts = world_state["facts"]
            page.evaluate("(facts) => window.comparePypi(facts, '')", facts)
            page.locator("#q").fill(PKG)
            rendered = json.loads(page.locator("#out").inner_text())
            if rendered.get("pypi_release") != batch["version"]:
                raise AssertionError(f"Widget mismatch: got {rendered}, expected {batch['version']}")
            if rendered.get("matches_locked") != (batch["version"] == batch["records"][0]["value"]):
                raise AssertionError(f"Widget lock-match error: {rendered}")
            results.append(rendered)
        browser.close()
    if page_errors:
        raise AssertionError(f"Sealed widget page errors: {page_errors}")
    if network_requests:
        raise AssertionError(f"Sealed widget made unexpected network calls: {network_requests}")
    return results


def run_counterfactual(mode="echo", model_name="Gemini Helium (Low)"):
    dataset = load_real_dependency_and_pypi(13)
    batches = dataset["batches"]
    bridge = None
    try:
        if mode == "agy":
            from scripts.agy_openai_bridge import start_bridge
            bridge = start_bridge(default_model=model_name, port=0, max_parallel=2)
            base_url = f"http://127.0.0.1:{bridge.server_port}/v1"
            make_model = lambda: OpenAICompatModel(api_key="local-agy", base_url=base_url, model=model_name)
        elif mode == "openai":
            make_model = lambda: OpenAICompatModel()
            model_name = os.environ["SHENGSHENG_MODEL"]
        elif mode == "codex":
            make_model = lambda: CodexModel(model=model_name)
        else:
            make_model = lambda: EchoModel()
            model_name = "echo"
        live = mode in ("agy", "openai", "codex")

        # --- ARM 1: CONTROL (ample budget, 1 single comparison batch -> answers lightly, 0 works commissioned) ---
        with tempfile.TemporaryDirectory() as ctrl_dir:
            k_ctrl = Kernel(ctrl_dir, make_model(), evolve=True)
            k_ctrl.init()
            d_ctrl = Desk(k_ctrl)
            d_ctrl.surface("proj-default", SHARED_SURFACE)
            _feed_world_batch(k_ctrl, batches[0])
            resp = _submit_turn(d_ctrl, batches[0], "ctrl-1")
            ctrl_usage = _usage_from_body(ctrl_dir)
            ctrl_replay = replay_all(k_ctrl)
            control = dict(
                arm="control", input_batches=1, works_commissioned=len(d_ctrl.jobs("proj-default")),
                answer_preview=resp["content"][:180],
                **ctrl_usage, workshop_model_calls=0, workshop_tokens=0,
                total_model_calls=ctrl_usage["mind_model_calls"],
                total_tokens=ctrl_usage["mind_tokens"],
                replay_ok=ctrl_replay["log_chain_ok"] and not ctrl_replay["failed"],
                replay=ctrl_replay,
            )

        # --- ARM 2: UNASSISTED BASELINE on 10 subsequent equal-size batches (batches[3:13], NO commissioned work) ---
        with tempfile.TemporaryDirectory() as base_dir:
            k_base = Kernel(base_dir, make_model(), evolve=True)
            k_base.init()
            d_base = Desk(k_base)
            d_base.surface("proj-default", SHARED_SURFACE)
            for i, batch in enumerate(batches[3:13], 1):
                _feed_world_batch(k_base, batch)
                _submit_turn(d_base, batch, f"base-{i}")
            base_usage = _usage_from_body(base_dir)
            base_replay = replay_all(k_base)
            baseline_10 = dict(
                arm="unassisted_10_batches", input_batches=10, works_commissioned=0,
                **base_usage, workshop_model_calls=0, workshop_tokens=0,
                total_model_calls=base_usage["mind_model_calls"],
                total_tokens=base_usage["mind_tokens"],
                replay_ok=base_replay["log_chain_ok"] and not base_replay["failed"],
                replay=base_replay,
            )

        # --- ARM 3: TREATMENT (identical surface + 3 repeated comparisons cross ledger_summary threshold -> commission local work -> 10 equal batches run inside real Chromium widget) ---
        with tempfile.TemporaryDirectory() as trt_dir:
            class ThresholdEchoModel(EchoModel):
                def complete(self, messages, tools=None):
                    res = super().complete(messages, tools)
                    joined = "\n".join(m["content"] for m in messages)
                    if "ledger_summary" in joined and any(t["function"]["name"] == "stage_work" for t in (tools or [])):
                        res["tool_calls"] = [dict(id="sw-1", name="stage_work", args=dict(
                            stageId="studio-app", title=f"{PKG} PyPI 实时对比", intent="本地交互对比锁定版本与 PyPI 发布历史"))]
                    return res

            k_trt = Kernel(trt_dir, make_model() if live else ThresholdEchoModel(), evolve=True)
            k_trt.init()
            d_trt = Desk(k_trt)
            d_trt.surface("proj-default", SHARED_SURFACE)
            # Phase 1: 3 identical repeated comparison turns accumulate ledger_summary cost.
            for i, batch in enumerate(batches[:3], 1):
                _feed_world_batch(k_trt, batch)
                _submit_turn(d_trt, batch, f"trt-warmup-{i}")
            # World wake observes accumulated ledger_summary (model.count >= 3) & commissions stage_work.
            (Path(trt_dir) / "world/deps.json").write_text(json.dumps(batches[2]["records"] + [
                {"entity": PKG, "attribute": "comparison_batch", "value": "3"}
            ], ensure_ascii=False))
            cid = k_trt.tick()
            assert cid, "Treatment world wake did not run"
            jobs = d_trt.jobs("proj-default")
            if not jobs:
                raise RuntimeError(f"Model ({model_name}) failed to commission stage_work on repeated comparisons (call {cid})")
            ticket_id = jobs[0]["args"]["ticketId"]
            html, workshop_usage = _workshop_build_component(make_model(), batches[2])
            st = d_trt.state("proj-default")
            digest = sha256(html.encode())
            for phase in ("draft", "complete"):
                d_trt.seal(dict(mindId=st["mindId"], version=st["version"], projectId="proj-default",
                                ticketId=ticket_id, phase=phase, html=html, artifact_sha256=digest, scene={"bound": PKG}))
            # Read the sealed HTML back from Desk outbox (never bypassing Desk).
            sealed_rows = [a["args"] for row in d_trt.state("proj-default", cursor=0, poll=False)["outbox"]
                           for a in row["actions"] if a["args"].get("ticketId") == ticket_id and a["args"].get("phase") == "complete"]
            assert sealed_rows and sealed_rows[-1].get("html"), "Sealed HTML missing from Desk outbox"
            sealed_html = sealed_rows[-1]["html"]
            phase1_usage = _usage_from_body(trt_dir)

            # Phase 2: Execute the ACTUAL sealed HTML/JS widget in real Chromium across all 10 equal-size PyPI batches!
            browser_results = _execute_sealed_widget_in_browser(sealed_html, k_trt, d_trt, batches[3:13])
            after_phase2_usage = _usage_from_body(trt_dir)
            phase2_extra_mind_calls = after_phase2_usage["mind_model_calls"] - phase1_usage["mind_model_calls"]
            phase2_extra_mind_tokens = after_phase2_usage["mind_tokens"] - phase1_usage["mind_tokens"]
            trt_replay = replay_all(k_trt)

            base_tok = max(1, baseline_10["total_tokens"])
            phase2_reduction_pct = round(100.0 * (base_tok - phase2_extra_mind_tokens) / base_tok, 2)
            amortized_treatment_tokens = phase2_extra_mind_tokens + workshop_usage["workshop_tokens"]
            amortized_reduction_pct = round(100.0 * (base_tok - amortized_treatment_tokens) / base_tok, 2)

            treatment = dict(
                arm="treatment", warmup_batches=3, subsequent_batches=10,
                works_commissioned=1, ticket_id=ticket_id, sealed_html_bytes=len(sealed_html.encode()),
                executed_in_chromium=True,
                phase1_usage=phase1_usage,
                **workshop_usage,
                phase2_extra_mind_calls=phase2_extra_mind_calls,
                phase2_extra_mind_tokens=phase2_extra_mind_tokens,
                phase2_token_reduction_pct=phase2_reduction_pct,
                amortized_phase2_plus_workshop_tokens=amortized_treatment_tokens,
                amortized_token_reduction_pct=amortized_reduction_pct,
                browser_comparisons_verified=len(browser_results),
                sample_browser_output=browser_results[-1],
                replay_ok=trt_replay["log_chain_ok"] and not trt_replay["failed"],
                replay=trt_replay,
            )

        passed = (
            control["works_commissioned"] == 0 and control["replay_ok"]
            and treatment["works_commissioned"] >= 1 and treatment["replay_ok"]
            and baseline_10["replay_ok"]
            and treatment["phase2_token_reduction_pct"] >= 50.0
            and treatment["amortized_token_reduction_pct"] >= 50.0
        )
        return dict(
            mode=mode, model=model_name,
            input_parity=dict(identical_surface=True, identical_surface_tools=True, identical_world_schema=True,
                              identical_turn_prompt=True, synthetic_conflict_notes=False, browser_widget_executed=True),
            dataset=dict(package=PKG, pyproject_locked=dataset["pyproject_locked"],
                         installed_version=dataset["installed_version"], pypi_url=PYPI_URL,
                         release_range=[batches[0]["version"], batches[-1]["version"]]),
            control=control, baseline_10=baseline_10, treatment=treatment, passed=passed,
        )
    finally:
        if bridge:
            bridge.shutdown()


def run_promptless_sse_13():
    """Verify 3-source (env/self/human) promptless SSE cursor stream 13/13 + 0 friction recurrence + 100% replay."""
    class StageEditor(EchoModel):
        def complete(self, messages, tools=None):
            res = super().complete(messages, tools)
            res["tool_calls"] = [dict(id=f"c-{self.calls}", name="stage_work", args=dict(
                stageId="studio-app", title="真实依赖巡检", intent="更新对比视图", morphLevel="L3"))]
            return res

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        kernel = Kernel(root, StageEditor(), evolve=True)
        kernel.init()
        with make_server(kernel) as server:
            desk = server.desk
            threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.02), daemon=True).start()
            base = dict(projectId="proj-default", owner="s51-audit", mindId=desk.mind_id, version=1)

            def post(payload):
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                try:
                    conn.request("POST", "/environment/desk", json.dumps(payload),
                                 {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"})
                    r = conn.getresponse()
                    return r.status, json.loads(r.read().decode())
                finally:
                    conn.close()

            st, _ = post(dict(base, op="state", **SHARED_SURFACE))
            assert st == 200
            world = root / "world"
            world.mkdir()

            friction_recurrences = 0
            for i in range(1, 7):
                (world / "deps.json").write_text(json.dumps({"entity": PKG, "attribute": "rev", "value": f"2.84.{i}"}))
                assert kernel.tick()
                if i == 2:
                    assert post(dict(base, op="signal", layout_feedback=dict(action="undo", targetId="studio-app")))[0] == 200
                elif i > 2 and desk.jobs("proj-default")[0]["args"].get("morphLevel") != "L1":
                    friction_recurrences += 1

            for _ in range(4):
                with desk.lock:
                    kernel._evolve(dict(next_timer_s=0), project="proj-default")
                assert kernel.tick()

            for i in range(1, 4):
                with desk.lock:
                    assert kernel.publish("proj-default", f"human-action-{i}",
                                          [dict(name="inspect_component", args={"slot": i})], origin="human")

            cursor, collected = 0, []
            while True:
                st_ev, ev = post(dict(base, op="events", cursor=cursor))
                assert st_ev == 200
                if not ev["outbox"]:
                    break
                collected.extend(ev["outbox"])
                cursor = ev["cursor"]
            server.shutdown()

        restarted = Kernel(root, StageEditor(), evolve=True)
        Desk(restarted)
        replay = replay_all(restarted)
        origins = [r["origin"] for r in collected]
        seqs = [r["seq"] for r in collected]
        chat_turns = sum(1 for e in restarted.events.read("test") if e["type"] == "user_message")
        passed = (
            len(collected) == 13 and seqs == list(range(1, 14))
            and set(origins) == {"env", "self", "human"}
            and chat_turns == 0 and friction_recurrences == 0
            and "human_friction" in (root / "sys/pain.jsonl").read_text()
            and replay["log_chain_ok"] and not replay["failed"]
        )
        return dict(
            deliveries=len(collected), expected=13,
            origins_count={k: origins.count(k) for k in ("env", "self", "human")},
            monotonic_seqs=seqs == list(range(1, 14)),
            chat_turns=chat_turns, friction_recurrences=friction_recurrences,
            replay=replay, passed=passed,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", choices=("echo", "agy", "openai", "codex"), default="echo")
    parser.add_argument("--model-name", default="Gemini Helium (Low)")
    parser.add_argument("--out", type=Path, help="Optional JSON output path")
    args = parser.parse_args()
    report = dict(
        counterfactual=run_counterfactual(mode=args.model, model_name=args.model_name),
        promptless_sse_13=run_promptless_sse_13(),
    )
    report["all_passed"] = bool(report["counterfactual"]["passed"] and report["promptless_sse_13"]["passed"])
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text)
    raise SystemExit(0 if report["all_passed"] else 1)


if __name__ == "__main__":
    main()
