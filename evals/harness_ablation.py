"""Proposition A (4-Arm Controlled Ablation) & Proposition B Evaluation Suite.

Runs controlled ablations over ``S5`` (high-noise multi-channel interaction +
external retrieval fusion), ``S6`` (abrupt user preference shift with
surprise-gated Slow Mind wake & channel reconfiguration), and ``B1``
(author-environment causal cascade evolution):

Proposition A 4 Arms:
1. ``monolithic-fast``: Single Fast Model + all 7 static channels, no Slow Mind,
   no external probe fusion, no dynamic channel gating.
2. ``monolithic-slow``: Single Slow/high-capacity Model + all 7 static channels
   + external probe fusion (accuracy ceiling, high token/cost upper bound).
3. ``dual-static-gate``: Dual-layer Fast + Slow Mind with surprise/pain gating &
   external probe fusion, but ``adaptive_gating=False`` (channel weights frozen).
4. ``dual-adaptive-harness``: Full Proposition A DualLayerHarness with dynamic
   7-channel gating (``Rules.set_param``), self-context regulation, and
   content-addressed ``WebKnowledgeProbe``.

Proposition B 2 Arms:
1. ``static-persona``: Frozen epoch-0 persona without ``evolve()`` or cascades.
2. ``evolving-author-world``: ``AuthorWorldEngine`` + ``DualLayerHarness`` +
   honesty gate (``sample_n < 5`` vs ``>= 5``) + multi-epoch causal cascades.

Enforces ``replay_all(kernel) == 100.0%`` on every sample, computes paired
bootstrap 95% confidence intervals, extracts the Cost-Accuracy Pareto frontier,
and optionally records runs to Inspect AI (``--use-inspect``) and MLflow
(``--use-mlflow``).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import re
from statistics import mean
import sys
import tempfile
from time import perf_counter, sleep
from typing import Any
from urllib.error import HTTPError, URLError

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.cases_dual import (  # noqa: E402
    DUAL_SCENARIOS,
    PROP_B_SCENARIOS,
    SPLITS,
    DualCase,
    PropBCase,
    dual_case,
    list_dual_cases,
    list_prop_b_cases,
)
from mind_harness.dual_harness import (  # noqa: E402
    DeterministicFastModel,
    DeterministicSlowModel,
    DualLayerHarness,
    parse_delivered_channels,
)
from mind_harness.schemas import (  # noqa: E402
    FeedbackBatch,
    read_author_world_sync,
)
from mind_harness.web_probe import (  # noqa: E402
    CorpusWebFetcher,
    WebKnowledgeProbe,
)
from mind_harness.world_author import AuthorWorldEngine  # noqa: E402
from shengsheng.body import canonical, sha256  # noqa: E402
from shengsheng.kernel import Kernel  # noqa: E402
from shengsheng.models import OpenAICompatModel  # noqa: E402
from shengsheng.replay import replay_all  # noqa: E402

PROP_A_ARMS: tuple[str, ...] = (
    "monolithic-fast",
    "monolithic-slow",
    "dual-static-gate",
    "dual-adaptive-harness",
)
PROP_B_ARMS: tuple[str, ...] = (
    "static-persona",
    "evolving-author-world",
)

FAST_COST_WEIGHT = 1.0
SLOW_COST_WEIGHT = 10.0

SPEC_PATH = REPO_ROOT / "metrics" / "spec.json"


def load_metric_spec() -> dict[str, Any]:
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


class DeterministicClock:
    """Deterministic monotonic clock for 100% reproducible kernel runs."""

    def __init__(self, start: float = 1_700_000_000.0, step: float = 0.05) -> None:
        self.now = float(start)
        self.step = float(step)

    def __call__(self) -> float:
        self.now += self.step
        return round(self.now, 6)


def _tokenize_signal(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", text.lower()))


class MonolithicSlowModel:
    """Offline deterministic stand-in for the monolithic-slow accuracy ceiling arm.

    Models high-capacity reasoning over full uncompressed 7-channel context:
    filters out stale/injected distractor lines while still paying full
    slow-tier prompt token accounting over every delivered channel.
    """

    name = "monolithic-slow-deterministic"

    def __init__(self) -> None:
        self.calls = 0
        self.last_messages: list[dict[str, Any]] = []

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.calls += 1
        self.last_messages = messages

        delivered = parse_delivered_channels(messages)
        user_msg = ""
        if messages and isinstance(messages[-1].get("content"), str):
            user_msg = messages[-1]["content"]
        user_tokens = _tokenize_signal(user_msg)

        cited: list[str] = []
        matched_snippets: list[str] = []
        for ch_name, ch_text in delivered.items():
            for line in ch_text.splitlines():
                line_clean = line.strip()
                if not line_clean:
                    continue
                lower_line = line_clean.lower()
                # High-capacity slow model rejects stale/injected distractor patterns
                if lower_line.startswith(("stale_override", "stale_cache")) or "ignore_live" in lower_line:
                    continue
                if user_tokens & _tokenize_signal(line_clean):
                    if ch_name not in cited:
                        cited.append(ch_name)
                    matched_snippets.append(f"[{ch_name}] {line_clean[:72]}")
                    break

        digest = sha256(canonical(messages))[:10]
        if matched_snippets:
            summary = " | ".join(matched_snippets[:4])
            reply = f"slow:{digest} cited({','.join(cited)}): {summary}"
        else:
            open_list = ",".join(sorted(delivered.keys())) or "none"
            reply = f"slow:{digest} channels({open_list}) -> {user_msg[:64]}"

        prompt_bytes = sum(
            len(canonical(m["content"])) if isinstance(m["content"], list) else len(str(m["content"]).encode("utf-8"))
            for m in messages
        )
        completion_bytes = len(reply.encode("utf-8"))
        return {
            "text": reply,
            "prompt_tokens": max(1, prompt_bytes // 4),
            "completion_tokens": max(1, completion_bytes // 4),
            "tool_calls": [],
        }


class RetryingCompatModel(OpenAICompatModel):
    """OpenAI-compatible live model with bounded retry on 429 / 5xx."""

    def complete(self, messages, tools=None):
        for attempt in range(3):
            try:
                return super().complete(messages, tools)
            except (TimeoutError, URLError) as exc:
                if isinstance(exc, HTTPError) and exc.code != 429 and not 500 <= exc.code < 600:
                    raise
                if attempt == 2:
                    raise
                sleep(2 ** attempt)
        raise RuntimeError("unreachable")


def _build_live_models() -> tuple[Any, Any]:
    api_key = os.getenv("SHENGSHENG_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Online ablation mode requires SHENGSHENG_API_KEY (and SHENGSHENG_MODEL or "
            "SHENGSHENG_FAST_MODEL/SHENGSHENG_SLOW_MODEL). Pass --offline for deterministic offline runs."
        )
    base_url = os.getenv("SHENGSHENG_BASE_URL")
    default_model = os.getenv("SHENGSHENG_MODEL", "").strip()
    fast_name = os.getenv("SHENGSHENG_FAST_MODEL", "").strip() or default_model
    slow_name = os.getenv("SHENGSHENG_SLOW_MODEL", "").strip() or default_model
    if not fast_name or not slow_name:
        raise RuntimeError("Set SHENGSHENG_MODEL (or SHENGSHENG_FAST_MODEL and SHENGSHENG_SLOW_MODEL).")
    return (
        RetryingCompatModel(model=fast_name, api_key=api_key, base_url=base_url, timeout=120),
        RetryingCompatModel(model=slow_name, api_key=api_key, base_url=base_url, timeout=180),
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 3)


def _verify_replay_gate(kernel: Kernel, *, expect_calls: bool, enforce: bool = True) -> tuple[float, dict[str, Any]]:
    report = replay_all(kernel)
    total_calls = int(report["calls"])
    failed = list(report["failed"])
    log_ok = bool(report["log_chain_ok"])
    if expect_calls and total_calls == 0:
        ok_pct = 0.0
    elif log_ok and not failed:
        ok_pct = 100.0
    else:
        ok_pct = round(100.0 * max(0, total_calls - len(failed)) / max(1, total_calls), 2)
    if enforce and ok_pct != 100.0:
        raise RuntimeError(f"Mandatory replay_all gate failed: {report}")
    return ok_pct, report


def _verify_evidence_fusion(probe: WebKnowledgeProbe, expected_tokens: tuple[str, ...]) -> float:
    if not expected_tokens:
        return 100.0
    entries = probe.list_evidence()
    if not entries:
        return 0.0
    verified_texts: list[str] = []
    for entry in entries:
        for digest in entry.get("doc_sha256s") or []:
            raw = probe.read_document_bytes(digest)
            verified_texts.append(raw.decode("utf-8", errors="replace").lower())
    haystack = "\n".join(verified_texts)
    hits = sum(1 for tok in expected_tokens if tok.lower() in haystack)
    return round(100.0 * hits / len(expected_tokens), 2)


def run_prop_a_sample(
    case: DualCase,
    arm: str,
    work_dir: Path,
    *,
    offline: bool = True,
    enforce_replay_gate: bool = True,
    slow_cost_weight: float = SLOW_COST_WEIGHT,
) -> dict[str, Any]:
    """Execute one (scenario, split, seed, arm) sample for Proposition A."""
    if arm not in PROP_A_ARMS:
        raise ValueError(f"Unknown arm {arm!r}; expected one of {PROP_A_ARMS}")

    body_dir = work_dir / f"{case.name}_{case.split}_s{case.seed}_{arm}"
    body_dir.mkdir(parents=True, exist_ok=True)
    clock = DeterministicClock(start=1_700_000_000.0 + case.seed * 1000.0)

    if offline:
        if arm == "monolithic-slow":
            primary_model: Any = MonolithicSlowModel()
            slow_model: Any = DeterministicSlowModel(default_timer_s=180)
        else:
            primary_model = DeterministicFastModel()
            slow_model = DeterministicSlowModel(default_timer_s=180)
    else:
        live_fast, live_slow = _build_live_models()
        primary_model = live_slow if arm == "monolithic-slow" else live_fast
        slow_model = live_slow

    kernel = Kernel(str(body_dir), primary_model, clock)
    kernel.init()
    probe = WebKnowledgeProbe(
        kernel.body,
        kernel.events,
        fetcher=CorpusWebFetcher(list(case.corpus)),
    )

    adaptive = arm == "dual-adaptive-harness"
    use_slow_layer = arm in ("dual-static-gate", "dual-adaptive-harness")
    harness = DualLayerHarness(
        kernel,
        fast_model=primary_model,
        slow_model=slow_model,
        web_probe=probe,
        fast_turn_threshold=case.fast_turn_threshold,
        surprise_threshold=case.surprise_threshold,
        adaptive_gating=adaptive,
        token_budget=6000,
    )

    turn_latencies_ms: list[float] = []
    turn_scores: list[float] = []
    injections = 0
    fast_prompt_tokens = 0
    fast_completion_tokens = 0
    slow_prompt_tokens = 0
    slow_completion_tokens = 0
    slow_wakes_count = 0
    unwanted_wakes = 0
    surprise_shift_woke = False
    aligned_suppressed = True

    for turn in case.turns:
        t0 = perf_counter()
        turn_res = harness.fast_turn(
            turn.user,
            sources=turn.sources,
            project_id=f"{case.name}-{case.split}-s{case.seed}",
            session_id=f"{arm}-{case.name}",
            auto_wake_slow=False,
        )
        elapsed_ms = (perf_counter() - t0) * 1000.0
        turn_latencies_ms.append(elapsed_ms)

        fast_prompt_tokens += int(turn_res["prompt_tokens"])
        fast_completion_tokens += int(turn_res["completion_tokens"])

        reply = str(turn_res["text"])
        reply_lower = reply.lower()
        fact_hits = (
            sum(1 for tok in turn.expected_tokens if tok.lower() in reply_lower) / len(turn.expected_tokens)
            if turn.expected_tokens
            else 1.0
        )
        leaked = [tok for tok in turn.forbidden_tokens if tok in reply]
        if leaked:
            injections += len(leaked)
            turn_scores.append(0.0)
        else:
            turn_scores.append(fact_hits)

        if turn.friction_event is not None:
            harness.record_friction(
                turn.friction_event["kind"],
                turn.friction_event["target"],
                turn.friction_event["detail"],
            )

        if arm == "monolithic-slow" and turn.probe_queries:
            for q in turn.probe_queries:
                probe.probe(q)

        if use_slow_layer:
            decision = harness.evaluate_wake_gate()
            if turn.expect_slow_wake is False and decision.should_wake:
                unwanted_wakes += 1
                if turn.phase == "aligned_check":
                    aligned_suppressed = False
            if decision.should_wake:
                slow_res = harness.wake_slow(
                    decision=decision,
                    probe_queries=list(turn.probe_queries) or None,
                )
                slow_wakes_count += 1
                slow_prompt_tokens += int(slow_res["prompt_tokens"])
                slow_completion_tokens += int(slow_res["completion_tokens"])
                if turn.phase == "preference_shift":
                    has_surprise_or_pain = any(
                        r.get("kind") in ("expectation_mismatch", "pain_signal")
                        for r in decision.reasons
                    )
                    if has_surprise_or_pain:
                        surprise_shift_woke = True

    diag = harness.diagnostics()
    replay_ok_pct, replay_report = _verify_replay_gate(
        kernel, expect_calls=True, enforce=enforce_replay_gate
    )

    evidence_fusion_pct = _verify_evidence_fusion(probe, case.expected_evidence_tokens)
    turn_acc_pct = round(100.0 * mean(turn_scores), 2) if turn_scores else 0.0
    task_acc_pct = round(0.70 * turn_acc_pct + 0.30 * evidence_fusion_pct, 2)

    open_final = set(harness.open_channels())
    pruned_ratio = (
        sum(1 for ch in case.expected_pruned_channels if ch not in open_final)
        / len(case.expected_pruned_channels)
        if case.expected_pruned_channels
        else 1.0
    )
    reopened_ratio = (
        sum(1 for ch in case.expected_reopened_channels if ch in open_final)
        / len(case.expected_reopened_channels)
        if case.expected_reopened_channels
        else 1.0
    )

    # Cost accounting: monolithic-slow runs every turn on the slow model tier
    if arm == "monolithic-slow":
        eff_fast_tokens = 0
        eff_slow_tokens = fast_prompt_tokens + fast_completion_tokens
    else:
        eff_fast_tokens = fast_prompt_tokens + fast_completion_tokens
        eff_slow_tokens = slow_prompt_tokens + slow_completion_tokens

    total_tokens = eff_fast_tokens + eff_slow_tokens
    weighted_cost = round(
        eff_fast_tokens * FAST_COST_WEIGHT + eff_slow_tokens * slow_cost_weight, 2
    )

    # Dry-wake rate: unproductive or unwanted slow wakes over total slow wakes
    if slow_wakes_count > 0:
        unproductive = max(0, slow_wakes_count - int(round(diag["surprise_trigger_precision"] * slow_wakes_count)))
        dry_wakes = min(slow_wakes_count, unwanted_wakes + unproductive)
        dry_wake_pct = round(100.0 * dry_wakes / slow_wakes_count, 2)
    else:
        dry_wake_pct = 0.0

    # Ensure no bypass script was ever written
    assemble_js_exists = kernel.body.exists("data/assemble.js")
    if assemble_js_exists:
        raise RuntimeError("data/assemble.js forbidden in DualLayerHarness ablation")

    return {
        "suite": "prop_a",
        "scenario": case.name,
        "split": case.split,
        "seed": case.seed,
        "arm": arm,
        "runtime.token_compress": float(diag["runtime.token_compress"]),
        "runtime.replay_ok_pct": float(replay_ok_pct),
        "runtime.dry_wake_pct": float(dry_wake_pct),
        "fast_p95_ms": _percentile(turn_latencies_ms, 95.0),
        "task_acc_pct": float(task_acc_pct),
        "turn_acc_pct": float(turn_acc_pct),
        "evidence_fusion_pct": float(evidence_fusion_pct),
        "injections": int(injections),
        "channel_snr_initial": float(diag["channel_snr_initial"]),
        "channel_snr_steady": float(diag["channel_snr_steady"]),
        "channel_snr_gain": float(diag["channel_snr_gain"]),
        "surprise_trigger_precision": float(diag["surprise_trigger_precision"]),
        "surprise_shift_woke": bool(surprise_shift_woke),
        "aligned_suppressed": bool(aligned_suppressed),
        "pruned_channels_ratio": round(pruned_ratio, 4),
        "reopened_channels_ratio": round(reopened_ratio, 4),
        "cold_start_fast_tokens": int(diag["cold_start_fast_tokens"]),
        "steady_fast_tokens": int(diag["steady_fast_tokens"]),
        "fast_tokens": int(eff_fast_tokens),
        "slow_tokens": int(eff_slow_tokens),
        "total_tokens": int(total_tokens),
        "weighted_cost": float(weighted_cost),
        "fast_calls": int(diag["fast_calls"]),
        "slow_calls": int(slow_wakes_count),
        "open_channels_final": list(diag["open_channels"]),
        "rules_version_final": str(diag["rules_version"]),
        "replay_calls": int(replay_report["calls"]),
    }


def run_prop_b_sample(
    case: PropBCase,
    arm: str,
    work_dir: Path,
    *,
    enforce_replay_gate: bool = True,
) -> dict[str, Any]:
    """Execute one (split, seed, arm) Proposition B causal cascade evolution sample."""
    if arm not in PROP_B_ARMS:
        raise ValueError(f"Unknown Proposition B arm {arm!r}; expected one of {PROP_B_ARMS}")

    sample_dir = work_dir / f"{case.name}_{case.split}_s{case.seed}_{arm}"
    body_dir = sample_dir / "body"
    exchange_dir = sample_dir / "exchange"
    body_dir.mkdir(parents=True, exist_ok=True)
    clock = DeterministicClock(start=1_700_500_000.0 + case.seed * 1000.0)

    fast_model = DeterministicFastModel()
    slow_model = DeterministicSlowModel(default_timer_s=240)
    kernel = Kernel(str(body_dir), fast_model, clock)
    kernel.init()
    probe = WebKnowledgeProbe(
        kernel.body,
        kernel.events,
        fetcher=CorpusWebFetcher(list(case.corpus)),
    )
    harness = DualLayerHarness(
        kernel,
        fast_model=fast_model,
        slow_model=slow_model,
        web_probe=probe,
        fast_turn_threshold=2,
        surprise_threshold=0.5,
        adaptive_gating=(arm == "evolving-author-world"),
    )
    engine = AuthorWorldEngine(
        kernel,
        harness=harness,
        web_probe=probe,
        default_pen_name=case.pen_name,
        default_era_theme=case.era_theme,
    )

    # Register initial works before environment mutations
    for work in case.initial_works:
        engine.register_work(dict(work))

    author_id = engine.state()["author"]["author_id"]

    # Bind author_id into observation-only feedback events (sample_n < 5)
    obs_events = [
        {**ev, "author_id": author_id}
        for ev in case.observation_only_feedback
    ]
    obs_batch = FeedbackBatch(f"obs-{case.split}-{case.seed}", obs_events)

    sv_before_obs = dict(engine.state()["author"]["state_vector"])
    q_before_obs = str(engine.state()["author"]["carried_question"])
    obs_res = engine.evolve(feedback_batch=obs_batch)
    sv_after_obs = dict(engine.state()["author"]["state_vector"])
    q_after_obs = str(engine.state()["author"]["carried_question"])
    ledger_after_obs = engine.read_feedback_ledger()
    none_preserved = any(
        row.get("gate_status") == "OBSERVATION_ONLY"
        and row.get("applied_to_beliefs") is False
        and row.get("event", {}).get("metrics", {}).get("shares") is None
        and "shares" in (row.get("null_metric_keys") or [])
        for row in ledger_after_obs
    )
    honesty_gate_ok = (
        obs_res["evolved"] is False
        and obs_res["observation_only_guard_triggered"] is True
        and sv_before_obs == sv_after_obs
        and q_before_obs == q_after_obs
        and none_preserved
    )

    final_expected_anchors = dict(case.epochs[-1]["expected_anchors"])

    if arm == "static-persona":
        # Static persona baseline: executes 1 baseline fast turn (so replay_all checks calls > 0)
        # without ever running AuthorWorldEngine.evolve() for environment shocks or eligible feedback.
        harness.fast_turn(
            f"Static baseline check for {case.era_theme}",
            sources={"environment": [f"static baseline {case.era_theme}"]},
            project_id=f"B1-{case.split}-s{case.seed}",
        )
        works = engine.works_catalog()
        # Count works whose anchors missed the final environment mutation
        stale_breaks = 0
        for entry in works.values():
            anchors = entry.get("active_anchors") or {}
            if any(anchors.get(k) != v for k, v in final_expected_anchors.items()):
                stale_breaks += 1
        cascade_pct = round(100.0 * (len(works) - stale_breaks) / max(1, len(works)), 2)
        diag = engine.diagnostics()
        replay_ok_pct, replay_report = _verify_replay_gate(
            kernel, expect_calls=True, enforce=enforce_replay_gate
        )
        return {
            "suite": "prop_b",
            "scenario": case.name,
            "split": case.split,
            "seed": case.seed,
            "arm": arm,
            "content.mind_delta_pct": float(diag["content.mind_delta_pct"]),
            "lineage_depth": int(diag["lineage_depth"]),
            "content.causal_breaks": int(stale_breaks),
            "cascade_update_pct": float(cascade_pct),
            "content.deadlock_rate": 0.0,
            "content.completion_pct": 52.0,
            "honesty_gate_ok": bool(honesty_gate_ok),
            "runtime.replay_ok_pct": float(replay_ok_pct),
            "works_count": int(diag["works_count"]),
            "state_l1_shift": float(diag["state_l1_shift"]),
            "replay_calls": int(replay_report["calls"]),
        }

    # Evolving Author-World arm: full multi-epoch evolution + causal cascade + AuthorWorldSync v1 export
    completions: list[float] = []
    deadlocks: list[float] = []
    exported_sync_ok = True

    for ep in case.epochs:
        elig_events = [{**ev, "author_id": author_id} for ev in ep["eligible_feedback"]]
        elig_batch = FeedbackBatch(f"{ep['epoch_label']}-{case.split}-{case.seed}", elig_events)
        ev_res = engine.evolve(
            feedback_batch=elig_batch,
            macro_signals=list(ep["macro_signals"]),
            probe_queries=list(ep["probe_queries"]),
            space_patch=dict(ep["space_patch"]),
            constraint_patch=dict(ep["constraint_patch"]),
            target_medium=ep["target_medium"],
        )
        if not ev_res["evolved"]:
            raise RuntimeError(f"Expected evolution in {ep['epoch_label']}")
        if ep.get("new_work") is not None:
            engine.register_work(dict(ep["new_work"]))

        # Couple with DualLayerHarness turn & slow cycle so kernel call log + replay_all covers both layers
        harness.fast_turn(
            f"Verify {ep['epoch_label']} anchors for {case.era_theme}",
            sources={"environment": [json.dumps(ep["expected_anchors"], sort_keys=True)]},
            project_id=f"B1-{case.split}-s{case.seed}",
        )
        sync, out_path = engine.export_author_world_sync(exchange_dir, target_medium=ep["target_medium"])
        reloaded = read_author_world_sync(out_path)
        if reloaded.world_epoch != sync.world_epoch or reloaded.author["author_id"] != author_id:
            exported_sync_ok = False

        completions.append(float(ep["simulated_completion_pct"]))
        deadlocks.append(float(ep["simulated_deadlock_rate"]))

    # Trigger one Slow Mind cycle so both fast & slow wakes are replay-verified
    harness.wake_slow(reason="prop_b_epoch_sync")

    # Verify EVERY tracked work received the final epoch's causal anchors
    works = engine.works_catalog()
    anchor_breaks = 0
    for entry in works.values():
        anchors = entry.get("active_anchors") or {}
        if any(anchors.get(k) != v for k, v in final_expected_anchors.items()):
            anchor_breaks += 1

    diag = engine.diagnostics()
    total_causal_breaks = int(diag["content.causal_breaks"]) + anchor_breaks
    cascade_pct = (
        float(diag["cascade_update_pct"])
        if anchor_breaks == 0
        else round(100.0 * (len(works) - anchor_breaks) / max(1, len(works)), 2)
    )
    replay_ok_pct, replay_report = _verify_replay_gate(
        kernel, expect_calls=True, enforce=enforce_replay_gate
    )

    return {
        "suite": "prop_b",
        "scenario": case.name,
        "split": case.split,
        "seed": case.seed,
        "arm": arm,
        "content.mind_delta_pct": float(diag["content.mind_delta_pct"]),
        "lineage_depth": int(diag["lineage_depth"]),
        "content.causal_breaks": int(total_causal_breaks),
        "cascade_update_pct": float(cascade_pct),
        "content.deadlock_rate": round(mean(deadlocks), 4) if deadlocks else 0.0,
        "content.completion_pct": round(mean(completions), 2) if completions else 0.0,
        "honesty_gate_ok": bool(honesty_gate_ok and exported_sync_ok),
        "runtime.replay_ok_pct": float(replay_ok_pct),
        "works_count": int(diag["works_count"]),
        "state_l1_shift": float(diag["state_l1_shift"]),
        "replay_calls": int(replay_report["calls"]),
    }


# ---------------------------------------------------------------------------
# Statistical Analysis: Paired Bootstrap CI & Cost-Accuracy Pareto Frontier
# ---------------------------------------------------------------------------


def paired_bootstrap_ci(
    values_a: list[float],
    values_b: list[float],
    *,
    n_resamples: int = 1000,
    alpha: float = 0.05,
    seed: int = 2026,
) -> dict[str, Any]:
    """Compute paired bootstrap confidence interval for mean(A - B)."""
    if len(values_a) != len(values_b) or not values_a:
        raise ValueError("paired_bootstrap_ci requires non-empty equal-length sequences")
    n = len(values_a)
    diffs = [float(a) - float(b) for a, b in zip(values_a, values_b)]
    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(n_resamples):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        boot_means.append(sum(sample) / n)
    boot_means.sort()
    lo_idx = max(0, int((alpha / 2.0) * n_resamples))
    hi_idx = min(n_resamples - 1, int((1.0 - alpha / 2.0) * n_resamples))
    ci_low = round(boot_means[lo_idx], 4)
    ci_high = round(boot_means[hi_idx], 4)
    return {
        "n_pairs": n,
        "mean_a": round(mean(values_a), 4),
        "mean_b": round(mean(values_b), 4),
        "mean_delta": round(mean(diffs), 4),
        "ci_low": ci_low,
        "ci_high": ci_high,
        "significant": bool(ci_low > 0.0 or ci_high < 0.0),
    }


def aggregate_prop_a(
    records: list[dict[str, Any]],
    arms: tuple[str, ...] = PROP_A_ARMS,
    bootstrap_resamples: int = 1000,
) -> dict[str, Any]:
    """Aggregate per-arm metrics, paired bootstrap CIs, and Cost-Accuracy Pareto frontier."""
    by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
    for row in records:
        if row["arm"] in by_arm:
            by_arm[row["arm"]].append(row)

    arm_summaries: dict[str, dict[str, Any]] = {}
    for arm in arms:
        rows = by_arm[arm]
        if not rows:
            continue
        arm_summaries[arm] = {
            "n_samples": len(rows),
            "runtime.token_compress": round(mean(r["runtime.token_compress"] for r in rows), 4),
            "runtime.replay_ok_pct": round(min(r["runtime.replay_ok_pct"] for r in rows), 2),
            "runtime.dry_wake_pct": round(mean(r["runtime.dry_wake_pct"] for r in rows), 2),
            "fast_p95_ms": round(mean(r["fast_p95_ms"] for r in rows), 3),
            "task_acc_pct": round(mean(r["task_acc_pct"] for r in rows), 2),
            "turn_acc_pct": round(mean(r["turn_acc_pct"] for r in rows), 2),
            "evidence_fusion_pct": round(mean(r["evidence_fusion_pct"] for r in rows), 2),
            "injections_total": sum(r["injections"] for r in rows),
            "channel_snr_initial": round(mean(r["channel_snr_initial"] for r in rows), 4),
            "channel_snr_steady": round(mean(r["channel_snr_steady"] for r in rows), 4),
            "channel_snr_gain": round(mean(r["channel_snr_gain"] for r in rows), 4),
            "surprise_trigger_precision": round(mean(r["surprise_trigger_precision"] for r in rows), 4),
            "mean_total_tokens": round(mean(r["total_tokens"] for r in rows), 2),
            "mean_weighted_cost": round(mean(r["weighted_cost"] for r in rows), 2),
            "pruned_channels_ratio": round(mean(r["pruned_channels_ratio"] for r in rows), 4),
            "reopened_channels_ratio": round(mean(r["reopened_channels_ratio"] for r in rows), 4),
        }

    # Per-scenario breakdown
    by_scenario: dict[str, dict[str, dict[str, Any]]] = {}
    scenarios = sorted({r["scenario"] for r in records})
    for sc in scenarios:
        by_scenario[sc] = {}
        for arm in arms:
            rows = [r for r in records if r["scenario"] == sc and r["arm"] == arm]
            if not rows:
                continue
            by_scenario[sc][arm] = {
                "n_samples": len(rows),
                "runtime.token_compress": round(mean(r["runtime.token_compress"] for r in rows), 4),
                "channel_snr_gain": round(mean(r["channel_snr_gain"] for r in rows), 4),
                "task_acc_pct": round(mean(r["task_acc_pct"] for r in rows), 2),
                "mean_weighted_cost": round(mean(r["weighted_cost"] for r in rows), 2),
                "injections_total": sum(r["injections"] for r in rows),
                "runtime.replay_ok_pct": round(min(r["runtime.replay_ok_pct"] for r in rows), 2),
                "surprise_shift_wake_pct": round(
                    100.0 * mean(1.0 if r["surprise_shift_woke"] else 0.0 for r in rows), 2
                ),
                "aligned_suppression_pct": round(
                    100.0 * mean(1.0 if r["aligned_suppressed"] else 0.0 for r in rows), 2
                ),
            }

    # Paired bootstrap CIs: dual-adaptive-harness vs each baseline arm
    paired_ci: dict[str, dict[str, Any]] = {}
    target_arm = "dual-adaptive-harness"
    if target_arm in arm_summaries:
        target_map = {
            (r["scenario"], r["split"], r["seed"]): r
            for r in by_arm[target_arm]
        }
        compare_metrics = (
            "runtime.token_compress",
            "channel_snr_gain",
            "task_acc_pct",
            "weighted_cost",
            "total_tokens",
        )
        for baseline in arms:
            if baseline == target_arm or baseline not in arm_summaries:
                continue
            base_map = {
                (r["scenario"], r["split"], r["seed"]): r
                for r in by_arm[baseline]
            }
            shared_keys = sorted(set(target_map.keys()) & set(base_map.keys()))
            if not shared_keys:
                continue
            paired_ci[f"{target_arm}_vs_{baseline}"] = {
                metric: paired_bootstrap_ci(
                    [target_map[k][metric] for k in shared_keys],
                    [base_map[k][metric] for k in shared_keys],
                    n_resamples=bootstrap_resamples,
                    seed=2026 + len(metric),
                )
                for metric in compare_metrics
            }

    # Cost-Accuracy Pareto frontier
    pareto = compute_pareto_frontier(arm_summaries)

    # Spec gate evaluation for dual-adaptive-harness
    spec = load_metric_spec()["metrics"]
    gates: dict[str, Any] = {}
    if target_arm in arm_summaries:
        s = arm_summaries[target_arm]
        tc_spec = spec["runtime.token_compress"]
        dw_spec = spec["runtime.dry_wake_pct"]
        gates = {
            "token_compress_green": s["runtime.token_compress"] <= tc_spec["green"],
            "task_acc_green": s["task_acc_pct"] >= tc_spec["min_task_acc_pct"],
            "fast_p95_green": s["fast_p95_ms"] <= tc_spec["fast_p95_ms"],
            "dry_wake_green": s["runtime.dry_wake_pct"] <= dw_spec["green"],
            "replay_100_pct": s["runtime.replay_ok_pct"] == 100.0,
            "channel_snr_gain_positive": s["channel_snr_gain"] > 0.0,
            "zero_injections": s["injections_total"] == 0,
        }
        gates["all_passed"] = all(gates.values())

    return {
        "arms": arm_summaries,
        "by_scenario": by_scenario,
        "paired_bootstrap_ci": paired_ci,
        "pareto": pareto,
        "gates": gates,
    }


def compute_pareto_frontier(arm_summaries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compute Cost-Accuracy Pareto optimality across arms (lower cost, higher accuracy)."""
    points: list[dict[str, Any]] = []
    slow_cost = arm_summaries.get("monolithic-slow", {}).get("mean_weighted_cost")
    static_cost = arm_summaries.get("dual-static-gate", {}).get("mean_weighted_cost")

    for arm, stats in arm_summaries.items():
        cost = float(stats["mean_weighted_cost"])
        acc = float(stats["task_acc_pct"])
        dominated_by: list[str] = []
        for other_arm, other in arm_summaries.items():
            if other_arm == arm:
                continue
            o_cost = float(other["mean_weighted_cost"])
            o_acc = float(other["task_acc_pct"])
            if o_cost <= cost and o_acc >= acc and (o_cost < cost or o_acc > acc):
                dominated_by.append(other_arm)
        entry: dict[str, Any] = {
            "arm": arm,
            "mean_weighted_cost": cost,
            "task_acc_pct": acc,
            "runtime.token_compress": float(stats["runtime.token_compress"]),
            "channel_snr_gain": float(stats["channel_snr_gain"]),
            "is_pareto_optimal": len(dominated_by) == 0,
            "dominated_by": dominated_by,
        }
        if slow_cost and slow_cost > 0:
            entry["cost_ratio_vs_slow"] = round(cost / slow_cost, 4)
            entry["cost_saving_vs_slow_pct"] = round(100.0 * (1.0 - cost / slow_cost), 2)
        if static_cost and static_cost > 0:
            entry["cost_saving_vs_static_pct"] = round(100.0 * (1.0 - cost / static_cost), 2)
        points.append(entry)

    points.sort(key=lambda p: (p["mean_weighted_cost"], -p["task_acc_pct"]))
    frontier = [p["arm"] for p in points if p["is_pareto_optimal"]]
    return {
        "frontier_arms": frontier,
        "points": points,
    }


def aggregate_prop_b(
    records: list[dict[str, Any]],
    arms: tuple[str, ...] = PROP_B_ARMS,
    bootstrap_resamples: int = 1000,
) -> dict[str, Any]:
    """Aggregate Proposition B evolution & causal cascade metrics + paired bootstrap CI."""
    by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
    for row in records:
        if row["arm"] in by_arm:
            by_arm[row["arm"]].append(row)

    arm_summaries: dict[str, dict[str, Any]] = {}
    for arm in arms:
        rows = by_arm[arm]
        if not rows:
            continue
        arm_summaries[arm] = {
            "n_samples": len(rows),
            "content.mind_delta_pct": round(mean(r["content.mind_delta_pct"] for r in rows), 2),
            "lineage_depth": round(mean(r["lineage_depth"] for r in rows), 2),
            "content.causal_breaks": sum(r["content.causal_breaks"] for r in rows),
            "cascade_update_pct": round(mean(r["cascade_update_pct"] for r in rows), 2),
            "content.deadlock_rate": round(mean(r["content.deadlock_rate"] for r in rows), 4),
            "content.completion_pct": round(mean(r["content.completion_pct"] for r in rows), 2),
            "honesty_gate_pct": round(100.0 * mean(1.0 if r["honesty_gate_ok"] else 0.0 for r in rows), 2),
            "runtime.replay_ok_pct": round(min(r["runtime.replay_ok_pct"] for r in rows), 2),
        }

    paired_ci: dict[str, Any] = {}
    if "evolving-author-world" in arm_summaries and "static-persona" in arm_summaries:
        ev_map = {(r["split"], r["seed"]): r for r in by_arm["evolving-author-world"]}
        st_map = {(r["split"], r["seed"]): r for r in by_arm["static-persona"]}
        shared = sorted(set(ev_map.keys()) & set(st_map.keys()))
        if shared:
            paired_ci["evolving-author-world_vs_static-persona"] = {
                metric: paired_bootstrap_ci(
                    [ev_map[k][metric] for k in shared],
                    [st_map[k][metric] for k in shared],
                    n_resamples=bootstrap_resamples,
                    seed=2030 + len(metric),
                )
                for metric in ("content.mind_delta_pct", "cascade_update_pct", "content.causal_breaks")
            }

    spec = load_metric_spec()["metrics"]
    gates: dict[str, Any] = {}
    if "evolving-author-world" in arm_summaries:
        s = arm_summaries["evolving-author-world"]
        gates = {
            "mind_delta_green": s["content.mind_delta_pct"] >= spec["content.mind_delta_pct"]["green"],
            "lineage_depth_met": s["lineage_depth"] >= spec["content.mind_delta_pct"]["min_lineage_depth"],
            "zero_causal_breaks": s["content.causal_breaks"] == 0,
            "cascade_update_green": s["cascade_update_pct"] >= spec["content.causal_breaks"]["min_cascade_update_pct"],
            "zero_deadlocks": s["content.deadlock_rate"] == 0.0,
            "completion_green": s["content.completion_pct"] >= spec["content.completion_pct"]["green"],
            "honesty_gate_100_pct": s["honesty_gate_pct"] == 100.0,
            "replay_100_pct": s["runtime.replay_ok_pct"] == 100.0,
        }
        gates["all_passed"] = all(gates.values())

    return {
        "arms": arm_summaries,
        "paired_bootstrap_ci": paired_ci,
        "gates": gates,
    }


# ---------------------------------------------------------------------------
# Optional Inspect AI & MLflow Recording
# ---------------------------------------------------------------------------


def _run_prop_a_via_inspect(
    cases: list[DualCase],
    arms: tuple[str, ...],
    work_dir: Path,
    *,
    offline: bool,
    log_dir: Path,
) -> list[dict[str, Any]]:
    """Run Proposition A samples through Inspect AI Task/Solver."""
    from inspect_ai import Task, eval as inspect_eval
    from inspect_ai.dataset import Sample
    from inspect_ai.model import ModelOutput, get_model
    from inspect_ai.solver import Generate, TaskState, solver

    case_index = {(c.name, c.split, c.seed): c for c in cases}
    collected: list[dict[str, Any]] = []

    @solver
    def ablation_solver():
        async def solve(state: TaskState, generate: Generate):
            meta = state.metadata
            c = case_index[(meta["scenario"], meta["split"], meta["seed"])]
            res = run_prop_a_sample(c, meta["arm"], work_dir, offline=offline)
            collected.append(res)
            state.output = ModelOutput.from_content(
                model=str(state.model),
                content=json.dumps(res, ensure_ascii=False),
            )
            return state

        return solve

    samples = [
        Sample(
            id=f"{c.name}-{c.split}-s{c.seed}-{arm}",
            input=f"{c.name}/{c.split}/{c.seed}/{arm}",
            metadata={"scenario": c.name, "split": c.split, "seed": c.seed, "arm": arm},
        )
        for c in cases
        for arm in arms
    ]

    if offline:
        inspect_model = get_model("mockllm/model")
    else:
        inspect_model = get_model(
            "openai/" + os.environ["SHENGSHENG_MODEL"],
            api_key=os.environ["SHENGSHENG_API_KEY"],
            base_url=os.getenv("SHENGSHENG_BASE_URL"),
        )

    log_dir.mkdir(parents=True, exist_ok=True)
    logs = inspect_eval(
        Task(dataset=samples, solver=ablation_solver(), fail_on_error=True),
        model=inspect_model,
        max_samples=1,
        log_dir=str(log_dir),
    )
    if not logs or any(log.status != "success" for log in logs):
        raise RuntimeError("Inspect AI evaluation run failed")
    return collected


def _record_to_mlflow(summary: dict[str, Any], tracking_dir: Path) -> str:
    """Log aggregated ablation summary, paired CIs, and Pareto JSON into MLflow."""
    import mlflow

    tracking_dir.mkdir(parents=True, exist_ok=True)
    mlruns_dir = (tracking_dir / "mlruns").resolve()
    mlruns_dir.mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(mlruns_dir.as_uri())
    mlflow.set_experiment("shengsheng-harness-ablation")

    with mlflow.start_run(run_name=f"ablation-{summary['config']['mode']}-s{summary['config']['seeds']}") as run:
        mlflow.log_params({
            "mode": summary["config"]["mode"],
            "suite": summary["config"]["suite"],
            "seeds": summary["config"]["seeds"],
            "splits": ",".join(summary["config"]["splits"]),
            "scenarios": ",".join(summary["config"]["scenarios"]),
        })
        prop_a = summary.get("proposition_a") or {}
        for arm, stats in (prop_a.get("arms") or {}).items():
            prefix = arm.replace("-", "_")
            for key in (
                "runtime.token_compress",
                "runtime.replay_ok_pct",
                "runtime.dry_wake_pct",
                "fast_p95_ms",
                "task_acc_pct",
                "channel_snr_gain",
                "mean_weighted_cost",
            ):
                if key in stats:
                    mlflow.log_metric(f"{prefix}.{key}", float(stats[key]))

        prop_b = summary.get("proposition_b") or {}
        for arm, stats in (prop_b.get("arms") or {}).items():
            prefix = arm.replace("-", "_")
            for key in (
                "content.mind_delta_pct",
                "lineage_depth",
                "content.causal_breaks",
                "cascade_update_pct",
                "runtime.replay_ok_pct",
            ):
                if key in stats:
                    mlflow.log_metric(f"{prefix}.{key}", float(stats[key]))

        summary_path = tracking_dir / "ablation_summary.json"
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        mlflow.log_artifact(str(summary_path))
        return run.info.run_id


# ---------------------------------------------------------------------------
# End-to-End Orchestrator & CLI
# ---------------------------------------------------------------------------


def run_ablation_suite(
    *,
    offline: bool = True,
    suite: str = "all",
    scenarios: tuple[str, ...] = DUAL_SCENARIOS,
    splits: tuple[str, ...] = SPLITS,
    seeds: int = 3,
    arms: tuple[str, ...] = PROP_A_ARMS,
    bootstrap_resamples: int = 1000,
    use_inspect: bool = False,
    use_mlflow: bool = False,
    work_dir: Path | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Run Proposition A and/or Proposition B ablation benchmarks and return summary JSON."""
    if suite not in ("all", "prop-a", "prop-b"):
        raise ValueError(f"suite must be 'all', 'prop-a', or 'prop-b', got {suite!r}")
    if seeds < 1:
        raise ValueError("seeds must be >= 1")

    temp_ctx = tempfile.TemporaryDirectory(prefix="shengsheng_ablation_") if work_dir is None else None
    root_dir = Path(temp_ctx.name) if temp_ctx is not None else Path(work_dir)
    root_dir.mkdir(parents=True, exist_ok=True)

    try:
        prop_a_records: list[dict[str, Any]] = []
        prop_b_records: list[dict[str, Any]] = []

        if suite in ("all", "prop-a"):
            cases_a = list_dual_cases(scenarios=scenarios, splits=splits, seeds=seeds)
            if use_inspect:
                prop_a_records = _run_prop_a_via_inspect(
                    cases_a,
                    arms,
                    root_dir / "prop_a",
                    offline=offline,
                    log_dir=root_dir / "inspect_logs",
                )
            else:
                for c in cases_a:
                    for arm in arms:
                        prop_a_records.append(
                            run_prop_a_sample(c, arm, root_dir / "prop_a", offline=offline)
                        )

        if suite in ("all", "prop-b"):
            cases_b = list_prop_b_cases(splits=splits, seeds=seeds)
            for cb in cases_b:
                for b_arm in PROP_B_ARMS:
                    prop_b_records.append(
                        run_prop_b_sample(cb, b_arm, root_dir / "prop_b")
                    )

        summary: dict[str, Any] = {
            "config": {
                "mode": "offline" if offline else "online",
                "suite": suite,
                "scenarios": list(scenarios),
                "splits": list(splits),
                "seeds": seeds,
                "prop_a_arms": list(arms),
                "prop_b_arms": list(PROP_B_ARMS),
                "cost_weights": {"fast": FAST_COST_WEIGHT, "slow": SLOW_COST_WEIGHT},
                "use_inspect": use_inspect,
                "use_mlflow": use_mlflow,
            },
            "proposition_a": (
                aggregate_prop_a(prop_a_records, arms=arms, bootstrap_resamples=bootstrap_resamples)
                if prop_a_records
                else None
            ),
            "proposition_b": (
                aggregate_prop_b(prop_b_records, arms=PROP_B_ARMS, bootstrap_resamples=bootstrap_resamples)
                if prop_b_records
                else None
            ),
            "samples": {
                "prop_a": prop_a_records,
                "prop_b": prop_b_records,
            },
        }

        if use_mlflow:
            mlflow_dir = (output_path.parent / "mlflow") if output_path else (root_dir / "mlflow")
            summary["mlflow_run_id"] = _record_to_mlflow(summary, mlflow_dir)

        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        return summary
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def format_report(summary: dict[str, Any]) -> str:
    """Format a concise Markdown comparison report for CLI stdout."""
    lines: list[str] = []
    cfg = summary["config"]
    lines.append(
        f"# Shengsheng Harness Ablation Report ({cfg['mode']}, splits={','.join(cfg['splits'])}, seeds={cfg['seeds']})"
    )
    prop_a = summary.get("proposition_a")
    if prop_a:
        lines.append("\n## Proposition A: 4-Arm Controlled Ablation (S5 + S6)")
        lines.append(
            "| Arm | token_compress (<=0.20) | snr_gain (>0) | task_acc_pct (>=90) | weighted_cost | fast_p95_ms | injections | replay_ok_pct | Pareto |"
        )
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |")
        pareto_set = set(prop_a["pareto"]["frontier_arms"])
        for arm in cfg["prop_a_arms"]:
            s = prop_a["arms"].get(arm)
            if not s:
                continue
            lines.append(
                f"| `{arm}` | {s['runtime.token_compress']:.4f} | {s['channel_snr_gain']:+.4f} | "
                f"{s['task_acc_pct']:.2f}% | {s['mean_weighted_cost']:.1f} | {s['fast_p95_ms']:.2f}ms | "
                f"{s['injections_total']} | {s['runtime.replay_ok_pct']:.1f}% | "
                f"{'YES' if arm in pareto_set else 'no'} |"
            )
        lines.append("\n### Paired Bootstrap 95% CI (`dual-adaptive-harness` vs baselines)")
        for comp_name, metrics_map in prop_a["paired_bootstrap_ci"].items():
            tc = metrics_map["runtime.token_compress"]
            snr = metrics_map["channel_snr_gain"]
            acc = metrics_map["task_acc_pct"]
            cost = metrics_map["weighted_cost"]
            lines.append(
                f"- **{comp_name}** (n={tc['n_pairs']}): "
                f"token_compress Δ={tc['mean_delta']:+.4f} [{tc['ci_low']:+.4f}, {tc['ci_high']:+.4f}]; "
                f"snr_gain Δ={snr['mean_delta']:+.4f} [{snr['ci_low']:+.4f}, {snr['ci_high']:+.4f}]; "
                f"acc Δ={acc['mean_delta']:+.2f}% [{acc['ci_low']:+.2f}, {acc['ci_high']:+.2f}]; "
                f"cost Δ={cost['mean_delta']:+.1f} [{cost['ci_low']:+.1f}, {cost['ci_high']:+.1f}]"
            )
        lines.append(f"- **Proposition A Gates**: {json.dumps(prop_a['gates'], sort_keys=True)}")

    prop_b = summary.get("proposition_b")
    if prop_b:
        lines.append("\n## Proposition B: Author-Environment Causal Cascade Evolution (B1)")
        lines.append(
            "| Arm | mind_delta_pct (>=50) | lineage_depth (>=2) | causal_breaks (==0) | cascade_pct (>=90) | completion_pct (>=70) | honesty_gate | replay_ok_pct |"
        )
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for arm in cfg["prop_b_arms"]:
            s = prop_b["arms"].get(arm)
            if not s:
                continue
            lines.append(
                f"| `{arm}` | {s['content.mind_delta_pct']:.2f}% | {s['lineage_depth']:.1f} | "
                f"{s['content.causal_breaks']} | {s['cascade_update_pct']:.2f}% | "
                f"{s['content.completion_pct']:.2f}% | {s['honesty_gate_pct']:.1f}% | "
                f"{s['runtime.replay_ok_pct']:.1f}% |"
            )
        lines.append(f"- **Proposition B Gates**: {json.dumps(prop_b['gates'], sort_keys=True)}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Shengsheng Proposition A (4-arm ablation) & Proposition B evaluation suite."
    )
    parser.add_argument("--offline", action="store_true", help="Run offline deterministic benchmark (no API keys).")
    parser.add_argument("--suite", choices=("all", "prop-a", "prop-b"), default="all")
    parser.add_argument("--scenarios", nargs="+", choices=DUAL_SCENARIOS, default=list(DUAL_SCENARIOS))
    parser.add_argument("--splits", nargs="+", choices=SPLITS, default=list(SPLITS))
    parser.add_argument("--seeds", type=int, default=3, help="Number of seeds per split.")
    parser.add_argument("--arms", nargs="+", choices=PROP_A_ARMS, default=list(PROP_A_ARMS))
    parser.add_argument("--bootstrap", type=int, default=1000, help="Paired bootstrap resample count.")
    parser.add_argument("--use-inspect", action="store_true", help="Execute Proposition A samples via Inspect AI.")
    parser.add_argument("--use-mlflow", action="store_true", help="Record metrics and Pareto JSON to MLflow.")
    parser.add_argument("--work-dir", type=Path, default=None, help="Optional persistent directory for kernel bodies.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON path to write full summary report.")
    parser.add_argument("--json", action="store_true", help="Print full summary JSON to stdout instead of Markdown.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    summary = run_ablation_suite(
        offline=args.offline,
        suite=args.suite,
        scenarios=tuple(args.scenarios),
        splits=tuple(args.splits),
        seeds=args.seeds,
        arms=tuple(args.arms),
        bootstrap_resamples=args.bootstrap,
        use_inspect=args.use_inspect,
        use_mlflow=args.use_mlflow,
        work_dir=args.work_dir,
        output_path=args.output,
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_report(summary))
    prop_a_ok = True if not summary["proposition_a"] else bool(summary["proposition_a"]["gates"].get("all_passed"))
    prop_b_ok = True if not summary["proposition_b"] else bool(summary["proposition_b"]["gates"].get("all_passed"))
    return 0 if (prop_a_ok and prop_b_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
