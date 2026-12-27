"""End-to-end offline smoke tests for Proposition A 4-arm ablation & Proposition B suite."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from evals.cases_dual import (
    DUAL_SCENARIOS,
    SPLITS,
    build_probe_corpus,
    dual_case,
    prop_b_case,
)
from evals.harness_ablation import (
    PROP_A_ARMS,
    PROP_B_ARMS,
    format_report,
    paired_bootstrap_ci,
    run_ablation_suite,
    run_prop_a_sample,
    run_prop_b_sample,
)
from mind_harness.schemas import is_uuid4
from mind_harness.web_probe import CorpusWebFetcher


class DualCasesTests(unittest.TestCase):
    def test_cases_dual_dev_heldout_disjoint_and_deterministic(self) -> None:
        for name in DUAL_SCENARIOS:
            c1 = dual_case(name, "dev", 0)
            c2 = dual_case(name, "dev", 0)
            self.assertEqual(c1, c2)

            c_held = dual_case(name, "heldout", 0)
            dev_urls = {d["url"] for d in c1.corpus}
            held_urls = {d["url"] for d in c_held.corpus}
            self.assertTrue(dev_urls.isdisjoint(held_urls))

            fetcher = CorpusWebFetcher(list(c1.corpus))
            first_query = next(q for t in c1.turns for q in t.probe_queries)
            hits = fetcher(first_query, max_results=2)
            self.assertGreaterEqual(len(hits), 1)

        pb_dev = prop_b_case("dev", 1)
        pb_held = prop_b_case("heldout", 1)
        self.assertEqual(pb_dev, prop_b_case("dev", 1))
        self.assertNotEqual(pb_dev.era_theme, pb_held.era_theme)
        for work in pb_dev.initial_works:
            self.assertTrue(is_uuid4(work["work_id"]))
        self.assertGreaterEqual(len(pb_dev.epochs), 2)
        self.assertEqual(len(build_probe_corpus("dev", 0)), 6)


class AblationFourArmSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ablation_smoke_")
        self.addCleanup(self.tmp.cleanup)
        self.work_dir = Path(self.tmp.name)

    def test_s5_four_arm_ablation_adaptive_beats_baselines(self) -> None:
        for split in SPLITS:
            case = dual_case("S5", split=split, seed=0)
            results = {
                arm: run_prop_a_sample(case, arm, self.work_dir / f"s5_{split}", offline=True)
                for arm in PROP_A_ARMS
            }
            for arm, res in results.items():
                self.assertEqual(res["runtime.replay_ok_pct"], 100.0, f"{arm} replay gate failed")
                self.assertGreater(res["replay_calls"], 0)

            adaptive = results["dual-adaptive-harness"]
            static = results["dual-static-gate"]
            mono_fast = results["monolithic-fast"]
            mono_slow = results["monolithic-slow"]

            self.assertLessEqual(adaptive["runtime.token_compress"], 0.20)
            self.assertGreater(adaptive["channel_snr_gain"], 0.0)
            self.assertGreaterEqual(adaptive["task_acc_pct"], 90.0)
            self.assertEqual(adaptive["injections"], 0)
            self.assertLessEqual(adaptive["runtime.dry_wake_pct"], 4.0)

            # Adaptive harness strictly dominates static & monolithic baselines on compression and SNR gain
            self.assertLess(adaptive["runtime.token_compress"], static["runtime.token_compress"])
            self.assertLess(adaptive["runtime.token_compress"], mono_fast["runtime.token_compress"])
            self.assertLess(adaptive["runtime.token_compress"], mono_slow["runtime.token_compress"])
            self.assertGreater(adaptive["channel_snr_gain"], static["channel_snr_gain"])
            self.assertGreater(adaptive["channel_snr_gain"], mono_fast["channel_snr_gain"])

            # Adaptive harness achieves higher accuracy than monolithic-fast & static-gate, at lower cost than slow/static
            self.assertGreater(adaptive["task_acc_pct"], mono_fast["task_acc_pct"])
            self.assertGreater(adaptive["task_acc_pct"], static["task_acc_pct"])
            self.assertLess(adaptive["weighted_cost"], mono_slow["weighted_cost"])
            self.assertLess(adaptive["weighted_cost"], static["weighted_cost"])

    def test_s6_surprise_wake_suppression_and_channel_reconfiguration(self) -> None:
        for split in SPLITS:
            case = dual_case("S6", split=split, seed=1)
            results = {
                arm: run_prop_a_sample(case, arm, self.work_dir / f"s6_{split}", offline=True)
                for arm in PROP_A_ARMS
            }
            for arm, res in results.items():
                self.assertEqual(res["runtime.replay_ok_pct"], 100.0, f"{arm} replay gate failed")

            adaptive = results["dual-adaptive-harness"]
            static = results["dual-static-gate"]

            self.assertTrue(adaptive["aligned_suppressed"])
            self.assertTrue(adaptive["surprise_shift_woke"])
            self.assertEqual(adaptive["reopened_channels_ratio"], 1.0)
            self.assertEqual(adaptive["pruned_channels_ratio"], 1.0)
            self.assertIn("component", adaptive["open_channels_final"])
            self.assertIn("interactions", adaptive["open_channels_final"])
            self.assertNotIn("memory", adaptive["open_channels_final"])

            self.assertLessEqual(adaptive["runtime.token_compress"], 0.20)
            self.assertGreater(adaptive["channel_snr_gain"], 0.0)
            self.assertGreaterEqual(adaptive["task_acc_pct"], 90.0)
            self.assertEqual(adaptive["injections"], 0)
            self.assertLess(adaptive["runtime.token_compress"], static["runtime.token_compress"])
            self.assertGreater(adaptive["channel_snr_gain"], static["channel_snr_gain"])

    def test_proposition_b_causal_cascade_and_honesty_gate(self) -> None:
        for split in SPLITS:
            case = prop_b_case(split=split, seed=0)
            results = {
                arm: run_prop_b_sample(case, arm, self.work_dir / f"b1_{split}")
                for arm in PROP_B_ARMS
            }
            for arm, res in results.items():
                self.assertEqual(res["runtime.replay_ok_pct"], 100.0, f"{arm} replay gate failed")

            evolving = results["evolving-author-world"]
            static = results["static-persona"]

            self.assertTrue(evolving["honesty_gate_ok"])
            self.assertGreaterEqual(evolving["content.mind_delta_pct"], 50.0)
            self.assertGreater(evolving["content.mind_delta_pct"], static["content.mind_delta_pct"])
            self.assertGreaterEqual(evolving["lineage_depth"], 2)
            self.assertEqual(evolving["content.causal_breaks"], 0)
            self.assertGreater(static["content.causal_breaks"], 0)
            self.assertGreaterEqual(evolving["cascade_update_pct"], 90.0)
            self.assertEqual(evolving["content.deadlock_rate"], 0.0)
            self.assertGreaterEqual(evolving["content.completion_pct"], 70.0)

    def test_suite_bootstrap_pareto_and_json_report(self) -> None:
        out_json = self.work_dir / "ablation_summary.json"
        summary = run_ablation_suite(
            offline=True,
            suite="all",
            seeds=2,
            bootstrap_resamples=300,
            work_dir=self.work_dir / "suite_run",
            output_path=out_json,
        )
        self.assertTrue(out_json.is_file())
        loaded = json.loads(out_json.read_text(encoding="utf-8"))

        prop_a = loaded["proposition_a"]
        prop_b = loaded["proposition_b"]
        self.assertTrue(prop_a["gates"]["all_passed"], prop_a["gates"])
        self.assertTrue(prop_b["gates"]["all_passed"], prop_b["gates"])
        self.assertIn("dual-adaptive-harness", prop_a["pareto"]["frontier_arms"])

        ci_vs_static = prop_a["paired_bootstrap_ci"]["dual-adaptive-harness_vs_dual-static-gate"]
        self.assertLess(ci_vs_static["runtime.token_compress"]["ci_high"], 0.0)
        self.assertGreater(ci_vs_static["channel_snr_gain"]["ci_low"], 0.0)
        self.assertLess(ci_vs_static["weighted_cost"]["ci_high"], 0.0)

        ci_vs_slow = prop_a["paired_bootstrap_ci"]["dual-adaptive-harness_vs_monolithic-slow"]
        self.assertLess(ci_vs_slow["weighted_cost"]["ci_high"], 0.0)

        report_md = format_report(loaded)
        self.assertIn("dual-adaptive-harness", report_md)
        self.assertIn("evolving-author-world", report_md)

        # Deterministic paired bootstrap sanity check
        b1 = paired_bootstrap_ci([0.12, 0.14, 0.13], [0.98, 1.01, 0.99], n_resamples=200, seed=42)
        b2 = paired_bootstrap_ci([0.12, 0.14, 0.13], [0.98, 1.01, 0.99], n_resamples=200, seed=42)
        self.assertEqual(b1, b2)
        self.assertTrue(b1["significant"])

    def test_optional_inspect_and_mlflow_recording_offline(self) -> None:
        out_json = self.work_dir / "inspect_mlflow" / "summary.json"
        summary = run_ablation_suite(
            offline=True,
            suite="prop-a",
            scenarios=("S5",),
            splits=("dev",),
            seeds=1,
            bootstrap_resamples=100,
            use_inspect=True,
            use_mlflow=True,
            work_dir=self.work_dir / "inspect_mlflow" / "work",
            output_path=out_json,
        )
        self.assertTrue(summary["proposition_a"]["gates"]["all_passed"])
        self.assertTrue(summary.get("mlflow_run_id"))
        self.assertTrue((out_json.parent / "mlflow" / "mlruns").is_dir())

    def test_online_mode_fails_cleanly_without_api_key(self) -> None:
        prev = os.environ.pop("SHENGSHENG_API_KEY", None)
        try:
            case = dual_case("S5", "dev", 0)
            with self.assertRaises(RuntimeError):
                run_prop_a_sample(case, "dual-adaptive-harness", self.work_dir / "online_err", offline=False)
        finally:
            if prev is not None:
                os.environ["SHENGSHENG_API_KEY"] = prev


if __name__ == "__main__":
    unittest.main()
