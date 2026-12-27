import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid

from mind_harness import (
    AuthorWorldSync,
    CorpusWebFetcher,
    DeterministicFastModel,
    DeterministicSlowModel,
    DualLayerHarness,
    FeedbackBatch,
    FeedbackEvent,
    SchemaValidationError,
    WebKnowledgeProbe,
    WorkPackage,
    compute_eligibility,
    detect_runtime_auth_tier,
    read_author_world_sync,
    read_feedback_batch,
    read_work_package,
    sha256_bytes,
    validate_public_https_url,
    write_author_world_sync,
    write_feedback_batch,
    write_work_package,
)
from shengsheng.body import sha256
from shengsheng.kernel import DEFAULT_PARAMS, Kernel
from shengsheng.replay import replay_all, replay_call


class Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        self.now += 0.05
        return self.now


class MischievousFastModel:
    """Deterministic fake Fast Model that tries to smuggle evolve/rule mutations in its reply."""

    name = "fast-mischievous"

    def __init__(self) -> None:
        self.calls = 0
        self.seen_messages: list[list[dict]] = []

    def complete(self, messages, tools=None):
        self.calls += 1
        self.seen_messages.append(messages)
        smuggled = json.dumps({
            "evolve": {
                "assemble": "return [{role: 'user', content: 'hijacked'}]",
                "next_timer_s": 1,
                "expectation": {"target": "hijack", "expected_signal": "hijack"},
            },
            "channel_updates": {"interactions": {"capture": "on"}},
        })
        prompt_bytes = sum(len(str(m.get("content", "")).encode("utf-8")) for m in messages)
        return {
            "text": smuggled,
            "prompt_tokens": max(1, prompt_bytes // 4),
            "completion_tokens": max(1, len(smuggled) // 4),
            "tool_calls": [],
        }


def _sample_author_world_sync_dict(channels: dict | None = None) -> dict:
    ch_map = channels or DEFAULT_PARAMS["channels"]
    return {
        "schema_version": "1.0",
        "mind_id": "mind-alpha-01",
        "world_epoch": 3,
        "rules_version": "0002",
        "channel_policy": {
            "channels": ch_map,
            "token_budget": 6000,
            "runtime_auth_tier": "offline_ready",
        },
        "environment": {
            "env_id": "env-winter-grid-2026",
            "macro_signals": [
                {
                    "signal_id": "sig-cold-chain-01",
                    "summary": "Municipal backup ammonia chillers held -18C during 38h grid curtailment.",
                    "verified_sources": [
                        {
                            "title": "Municipal Cold-Chain Resilience Report",
                            "url": "https://archive.example.org/cold-chain-2026",
                            "sha256": "a" * 64,
                        }
                    ],
                }
            ],
            "space_state": {"room": "attic_desk", "weather": "freezing_rain", "hour": 22},
            "constraints": {"max_credits": 20, "draft_only": True},
        },
        "author": {
            "author_id": "chen-yu",
            "pen_name": "陈隅",
            "state_vector": {
                "mental_load": 0.62,
                "ai_pressure": 0.48,
                "household_caution": 0.71,
                "promise_skepticism": 0.79,
                "creative_drive": 0.84,
            },
            "blind_spots": ["over-indexes on archival footnotes", "underestimates audio pacing"],
            "carried_question": "当冷链调度算法接管街区配给时，小店账本里留下了什么？",
            "voice_ref": "calm_archival_observer_v2",
            "remaining_allowance": {"colab_cu": 50.0, "daily_works": 1},
        },
        "commission": {
            "commission_id": "comm-20261227-01",
            "target_medium": "game",
            "motive": "Build a playable cold-chain dispatch micro-simulation grounded in municipal logs.",
            "hard_constraints": ["zero external CDN", "deadlock_rate == 0", "draft_only"],
            "expectation_receipt": {
                "target": "comm-20261227-01",
                "expected_signal": "completion_rate >= 0.70 cold_chain",
            },
        },
    }


class CrossRepoSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.exchange_dir = Path(self.tmp.name) / "exchange"

    def test_author_world_sync_roundtrip_and_validation_gates(self) -> None:
        payload = _sample_author_world_sync_dict()
        out_path = write_author_world_sync(self.exchange_dir, payload)
        self.assertEqual(out_path, self.exchange_dir / "worlds" / "mind-alpha-01_e3.json")
        loaded = read_author_world_sync(out_path)
        self.assertIsInstance(loaded, AuthorWorldSync)
        self.assertEqual(loaded.author["pen_name"], "陈隅")
        self.assertEqual(loaded.channel_policy["runtime_auth_tier"], "offline_ready")
        self.assertEqual(len(loaded.channel_policy["open_channels"]), 7)

        bad_vector = _sample_author_world_sync_dict()
        bad_vector["author"] = {
            **bad_vector["author"],
            "state_vector": {**bad_vector["author"]["state_vector"], "mental_load": 1.5},
        }
        with self.assertRaises(SchemaValidationError):
            AuthorWorldSync.from_dict(bad_vector)

        leaked = _sample_author_world_sync_dict()
        leaked["environment"] = {
            **leaked["environment"],
            "space_state": {"note": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secretpayload"},
        }
        with self.assertRaises(SchemaValidationError):
            AuthorWorldSync.from_dict(leaked)

    def test_work_package_four_media_rights_sources_and_file_verification(self) -> None:
        for idx, medium in enumerate(("game", "film", "music", "article"), start=1):
            work_id = str(uuid.uuid4())
            pkg_dir = self.exchange_dir / "works" / f"{work_id}_v{idx}"
            asset_rel = "assets/main.html" if medium == "game" else f"assets/item_{medium}.txt"
            asset_file = pkg_dir / asset_rel
            asset_file.parent.mkdir(parents=True, exist_ok=True)
            content = f"<!doctype html><title>{medium}</title><p>playable artifact</p>".encode("utf-8")
            asset_file.write_bytes(content)

            role_map = {
                "game": "playable_html",
                "film": "storyboard_png",
                "music": "score_svg",
                "article": "cover_900x383",
            }
            is_doc = medium == "article"
            sources = [
                {"title": "Municipal Dispatch Ledger 1978", "archive_ref": "ARC-1978-01", "sha256": "b" * 64},
                {"title": "Cold Storage Engineering Gazette", "url": "https://archive.example.org/gazette-78"},
            ] if is_doc else [
                {"title": "Courtyard Rain Acoustic Field Recording", "archive_ref": "FIELD-2026-09"},
            ]
            manifest_dict = {
                "schema_version": "1.0",
                "work_id": work_id,
                "edition": idx,
                "commission_id": f"comm-{idx}",
                "mind_id": "mind-alpha-01",
                "author_id": "chen-yu",
                "env_id": "env-winter-grid-2026",
                "medium": medium,
                "title": f"作品测试 {medium}",
                "subtitle": "副标题",
                "abstract": "基于真实环境状态演化产出的作品包。",
                "form_tag": "historical" if is_doc else "interactive_fiction",
                "lineage": {
                    "parent_work_id": None,
                    "carried_from": "epoch-2",
                    "growth_delta": "shifted from passive observation to resource triage mechanics",
                    "remaining_question": "极端断电下社区互助的边界在哪里？",
                },
                "primary_sources": sources,
                "assets": [
                    {
                        "asset_id": f"asset-{medium}-1",
                        "role": role_map[medium],
                        "rel_path": asset_rel,
                        "mime": "text/html" if medium == "game" else "text/plain",
                        "sha256": sha256_bytes(content),
                        "bytes": len(content),
                        "rights_basis": "colab_composed_disclosed" if medium == "film" else "original_code",
                        "ai_disclosure_required": medium == "film",
                        "provenance": {
                            "provider": "local_deterministic_synth",
                            "model": "synth-v1",
                            "credits_used": 0,
                        },
                    }
                ],
                "quality_probes": {"deadlock_rate": 0.0, "tti_ms": 120.0, "style_escapes": 0},
                "safety": {"mode": "draft", "approval_required": True, "secret_scan_ok": True},
            }
            manifest_path = write_work_package(self.exchange_dir, manifest_dict, verify_files=True)
            loaded = read_work_package(manifest_path, verify_files=True)
            self.assertIsInstance(loaded, WorkPackage)
            self.assertEqual(loaded.medium, medium)

        # Documentary work with only 1 primary source must fail
        bad_doc = loaded.to_dict()
        bad_doc["form_tag"] = "documentary"
        bad_doc["primary_sources"] = [{"title": "Single Source Only", "url": "https://archive.example.org/one"}]
        with self.assertRaises(SchemaValidationError):
            WorkPackage.from_dict(bad_doc)

        # gflow_generated_disclosed without ai_disclosure_required=True must fail
        bad_ai = loaded.to_dict()
        bad_ai["assets"] = [
            {
                **bad_ai["assets"][0],
                "rights_basis": "gflow_generated_disclosed",
                "ai_disclosure_required": False,
            }
        ]
        with self.assertRaises(SchemaValidationError):
            WorkPackage.from_dict(bad_ai)

        # Non-draft mode must fail
        bad_mode = loaded.to_dict()
        bad_mode["safety"] = {"mode": "publish", "approval_required": True, "secret_scan_ok": True}
        with self.assertRaises(SchemaValidationError):
            WorkPackage.from_dict(bad_mode)

        # Path traversal asset rel_path must fail
        bad_path = loaded.to_dict()
        bad_path["assets"] = [{**bad_path["assets"][0], "rel_path": "../outside.html"}]
        with self.assertRaises(SchemaValidationError):
            WorkPackage.from_dict(bad_path)

    def test_feedback_batch_honesty_gates_and_jsonl_io(self) -> None:
        self.assertEqual(compute_eligibility(0), "OBSERVATION_ONLY")
        self.assertEqual(compute_eligibility(4), "OBSERVATION_ONLY")
        self.assertEqual(compute_eligibility(5), "ELIGIBLE")

        ev_low = FeedbackEvent.from_dict({
            "schema_version": "1.0",
            "event_id": "ev-001",
            "ts": 1700000100.0,
            "work_id": str(uuid.uuid4()),
            "author_id": "chen-yu",
            "source_kind": "freestyle_stage",
            "provenance": "app_pocket_stage",
            "window": "session",
            "sample_n": 3,
            "eligibility": "OBSERVATION_ONLY",
            "metrics": {"completion_rate": 0.67, "shares": None},
            "qualitative_clusters": ["pacing_tight", "tactile_ui"],
        })
        ev_high = FeedbackEvent.from_dict({
            "schema_version": "1.0",
            "event_id": "ev-002",
            "ts": "2026-12-27T16:00:00Z",
            "work_id": "chen-yu-essay-012",
            "author_id": "chen-yu",
            "source_kind": "social_analytics",
            "provenance": "creator_csv_import",
            "window": "T+24h",
            "sample_n": 18,
            "eligibility": "ELIGIBLE",
            "metrics": {"impressions": 420, "read_complete_pct": 74.5, "bookmarks": None},
            "qualitative_clusters": ["cold_chain_detail_resonated", "wants_diagram"],
        })
        batch = FeedbackBatch("batch-20261227", [ev_low, ev_high])
        path = write_feedback_batch(self.exchange_dir, batch)
        reloaded = read_feedback_batch(path)
        self.assertEqual(len(reloaded.eligible_events()), 1)
        self.assertEqual(len(reloaded.observation_only_events()), 1)
        self.assertIsNone(reloaded.events[0].metrics["shares"])

        # sample_n < 5 marked ELIGIBLE must fail
        bad_elig = ev_low.to_dict()
        bad_elig["eligibility"] = "ELIGIBLE"
        with self.assertRaises(SchemaValidationError):
            FeedbackEvent.from_dict(bad_elig)

        # PII email in qualitative_clusters must fail
        bad_pii = ev_high.to_dict()
        bad_pii["qualitative_clusters"] = ["reader alice@example.com wrote a DM"]
        with self.assertRaises(SchemaValidationError):
            FeedbackEvent.from_dict(bad_pii)

    def test_detect_runtime_auth_tier(self) -> None:
        self.assertIn(detect_runtime_auth_tier({}), ("local_cli", "offline_ready"))
        if detect_runtime_auth_tier({}) == "offline_ready":
            self.assertEqual(detect_runtime_auth_tier({"SHENGSHENG_API_KEY": "present"}), "byok")


class WebKnowledgeProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.kernel = Kernel(os.path.join(self.tmp.name, "body"), DeterministicFastModel(), self.clock)
        self.kernel.init()

    def test_content_addressed_blobs_cache_and_replay_only(self) -> None:
        calls = 0
        base_fetcher = CorpusWebFetcher()

        def counting_fetcher(query: str, max_results: int = 3):
            nonlocal calls
            calls += 1
            return base_fetcher(query, max_results)

        probe = WebKnowledgeProbe(self.kernel.body, self.kernel.events, fetcher=counting_fetcher)
        rec1 = probe.probe("cold-chain logistics craft interactive", max_results=2)
        self.assertFalse(rec1.cached)
        self.assertEqual(calls, 1)
        self.assertEqual(len(rec1.documents), 2)

        for doc in rec1.documents:
            raw = probe.read_document_bytes(doc.blob_sha256)
            self.assertEqual(sha256(raw), doc.blob_sha256)
            self.assertEqual(doc.to_verified_source()["sha256"], doc.blob_sha256)

        # Normalized query cache hit does not invoke fetcher again
        rec2 = probe.probe("  COLD-CHAIN   logistics   craft interactive ", max_results=2)
        self.assertTrue(rec2.cached)
        self.assertEqual(calls, 1)
        self.assertEqual(rec1.probe_id, rec2.probe_id)

        # Replay-only probe works offline without calling fetcher
        def forbidden_fetcher(query: str, max_results: int = 3):
            raise AssertionError("network fetcher must not run in replay_only mode")

        offline_probe = WebKnowledgeProbe(self.kernel.body, fetcher=forbidden_fetcher, replay_only=True)
        rec3 = offline_probe.probe("cold-chain logistics craft interactive", max_results=2)
        self.assertTrue(rec3.cached)
        self.assertEqual([d.blob_sha256 for d in rec3.documents], [d.blob_sha256 for d in rec1.documents])

        with self.assertRaises(LookupError):
            offline_probe.probe("never queried before", max_results=2)

    def test_ssrf_url_guard(self) -> None:
        for unsafe in (
            "http://example.com/plain",
            "https://localhost/admin",
            "https://127.0.0.1:8080/internal",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.8/private",
            "https://user:pass@example.com/secret",
        ):
            with self.assertRaises(ValueError):
                validate_public_https_url(unsafe, resolve_dns=False)
        self.assertEqual(
            validate_public_https_url("https://archive.example.org/doc", resolve_dns=False),
            "https://archive.example.org/doc",
        )


class DualLayerHarnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.fast_model = DeterministicFastModel()
        self.slow_model = DeterministicSlowModel(default_timer_s=180)
        self.kernel = Kernel(os.path.join(self.tmp.name, "body"), self.fast_model, self.clock)
        self.kernel.init()

    def test_fast_layer_asymmetric_projection_and_no_rule_privilege(self) -> None:
        mischievous = MischievousFastModel()
        harness = DualLayerHarness(self.kernel, fast_model=mischievous, slow_model=self.slow_model)

        # Configure asymmetric gates: interactions capture=off, workspace delivery=off, environment open
        _, base_channels = harness.current_channels()
        custom_channels = {name: dict(rule) for name, rule in base_channels.items()}
        custom_channels["interactions"] = {**custom_channels["interactions"], "capture": "off"}
        custom_channels["workspace"] = {**custom_channels["workspace"], "delivery": "off"}
        ver = self.kernel.rules.set_param("channels", custom_channels, "mind")

        outcome = harness.fast_turn(
            "查询冷链备用机组状态",
            sources={
                "interactions": ["SECRET_CLOSED_INTERACTION_PAYLOAD"],
                "workspace": ["HIDDEN_UNDELIVERED_WORKSPACE_NOTE"],
                "environment": ["冷链氨制冷备用机组维持零下18度38小时"],
            },
        )
        self.assertEqual(outcome["rules_version"], ver)
        self.assertEqual(self.kernel.rules.head("test"), ver)
        self.assertFalse(self.kernel.body.exists("data/assemble.js"))

        delivered_blob = json.dumps(mischievous.seen_messages[-1], ensure_ascii=False)
        self.assertNotIn("SECRET_CLOSED_INTERACTION_PAYLOAD", delivered_blob)
        self.assertNotIn("HIDDEN_UNDELIVERED_WORKSPACE_NOTE", delivered_blob)
        self.assertNotIn("Meta-Mind Context", delivered_blob)
        self.assertIn("冷链氨制冷备用机组", delivered_blob)

        audit_rows = {r["channel"]: r for r in outcome["manifest"]["rows"]}
        self.assertEqual(audit_rows["interactions"]["reason"], "停采")
        self.assertEqual(audit_rows["workspace"]["reason"], "不投递")
        self.assertEqual(audit_rows["environment"]["delivered"], 1)
        self.assertEqual(len(harness.read_fast_buffer()), 1)
        self.assertEqual(replay_all(self.kernel), {"calls": 1, "failed": [], "log_chain_ok": True})

    def test_slow_mind_prunes_noise_compresses_tokens_and_preserves_100_pct_replay(self) -> None:
        harness = DualLayerHarness(
            self.kernel,
            fast_model=self.fast_model,
            slow_model=self.slow_model,
            fast_turn_threshold=2,
            surprise_threshold=0.5,
        )

        # Heavy background noise across 5 irrelevant channels (~14 KB total)
        noisy_sources = {
            "memory": [f"stale unrelated memory dump #{i} " + ("x" * 220) for i in range(8)],
            "workspace": [f"unrelated scratchpad file #{i} " + ("y" * 220) for i in range(8)],
            "interactions": [f"noisy hover telemetry #{i} " + ("z" * 220) for i in range(8)],
            "component": [f"idle widget tick #{i} " + ("w" * 220) for i in range(8)],
            "tools": [f"unused plugin descriptor #{i} " + ("v" * 220) for i in range(8)],
            "environment": ["cold_chain ammonia chillers maintained -18C for insulin dispatch"],
        }

        t1 = harness.fast_turn("Check cold_chain insulin chillers dispatch", sources=noisy_sources)
        self.assertIsNone(harness.maybe_wake_slow())
        t2 = harness.fast_turn("Verify cold_chain chillers backup hours", sources=noisy_sources)
        self.assertGreater(t1["prompt_tokens"], 2000)

        gate = harness.evaluate_wake_gate()
        self.assertTrue(gate.should_wake)
        self.assertTrue(any(r["kind"] == "turn_accumulation" for r in gate.reasons))

        slow_res = harness.maybe_wake_slow(probe_queries=["cold-chain logistics"])
        self.assertIsNotNone(slow_res)
        assert slow_res is not None
        self.assertTrue(slow_res["channel_changed"])
        self.assertNotEqual(slow_res["rules_version"], slow_res["prev_rules_version"])
        self.assertFalse(self.kernel.body.exists("data/assemble.js"))
        self.assertEqual(slow_res["next_timer_s"], 180)
        self.assertIsNotNone(slow_res["expectation"])
        self.assertIn("blob:", harness.read_meta_context())

        # Verify self_timer was installed with origin='self'
        triggers = self.kernel.body.read_json("wake/triggers.json", "test")
        self.assertTrue(any(t["id"] == "self_timer" and t["origin"] == "self" for t in triggers))

        # Next Fast turn runs under pruned 7-channel policy -> sharp token compression & SNR gain
        t3 = harness.fast_turn("Confirm cold_chain insulin dispatch priority", sources=noisy_sources)
        diag = harness.diagnostics()
        self.assertLessEqual(diag["runtime.token_compress"], 0.20)
        self.assertLess(t3["prompt_tokens"], t2["prompt_tokens"] * 0.20)
        self.assertGreater(diag["channel_snr_gain"], 0.0)
        self.assertEqual(diag["runtime.replay_ok_pct"], 100.0)
        self.assertEqual(diag["replay_report"], {"calls": 4, "failed": [], "log_chain_ok": True})

        # Confirm individual replay of the Slow Mind call also reconstructs slow_envelope from blobs/
        slow_replay = replay_call(self.kernel, slow_res["call_id"])
        self.assertTrue(slow_replay["stored_ok"])
        self.assertTrue(slow_replay["derived_ok"])

    def test_surprise_mismatch_and_pain_gate_wake_slow_mind_asynchronously(self) -> None:
        harness = DualLayerHarness(
            self.kernel,
            fast_model=self.fast_model,
            slow_model=self.slow_model,
            fast_turn_threshold=10,  # high K so turn count alone won't wake Slow Mind
            surprise_threshold=0.5,
        )

        # Initial manual Slow wake sets expectation around cold_chain insulin
        harness.fast_turn(
            "cold_chain insulin storage",
            sources={"environment": ["cold_chain insulin storage -18C"]},
        )
        first_slow = harness.wake_slow(probe_queries=["cold-chain"])
        self.assertIn("cold_chain", first_slow["expectation"]["expected_signal"])

        # Aligned turn: low surprise (< 0.5), unread_fast_turns=1 < 10 -> stays asleep!
        harness.fast_turn(
            "cold_chain insulin storage update",
            sources={"environment": ["cold_chain insulin storage -18C"]},
        )
        aligned_gate = harness.evaluate_wake_gate()
        self.assertFalse(aligned_gate.should_wake)
        self.assertLessEqual(aligned_gate.surprise_score, 0.5)

        # Abrupt preference shift (Scenario S6): high surprise (> 0.5) -> wakes immediately!
        harness.fast_turn(
            "timber pavilion dougong mortise acoustics resonance",
            sources={"environment": ["dougong bracket resonance 196Hz"]},
        )
        shift_gate = harness.evaluate_wake_gate()
        self.assertTrue(shift_gate.should_wake)
        self.assertTrue(any(r["kind"] == "expectation_mismatch" for r in shift_gate.reasons))
        second_slow = harness.maybe_wake_slow(probe_queries=["timber acoustics"])
        self.assertIsNotNone(second_slow)

        # Human veto / friction in sys/pain.jsonl wakes Slow Mind immediately and re-opens component channel
        harness.record_friction("veto", "stage-card-1", "user vetoed noisy stage layout")
        pain_gate = harness.evaluate_wake_gate()
        self.assertTrue(pain_gate.should_wake)
        self.assertTrue(any(r["kind"] == "pain_signal" for r in pain_gate.reasons))
        third_slow = harness.maybe_wake_slow()
        self.assertIsNotNone(third_slow)
        self.assertIn("component", harness.open_channels())
        self.assertEqual(replay_all(self.kernel)["failed"], [])

    def test_static_gate_ablation_and_feedback_eligibility_integration(self) -> None:
        harness = DualLayerHarness(
            self.kernel,
            fast_model=self.fast_model,
            slow_model=self.slow_model,
            fast_turn_threshold=1,
            adaptive_gating=False,
        )
        initial_ver, _ = harness.current_channels()

        summary = harness.ingest_feedback_batch([
            {
                "schema_version": "1.0",
                "event_id": "fb-obs",
                "ts": 1700000200.0,
                "work_id": "work-1",
                "author_id": "chen-yu",
                "source_kind": "freestyle_stage",
                "provenance": "desk_30s_window",
                "window": "session",
                "sample_n": 2,
                "eligibility": "OBSERVATION_ONLY",
                "metrics": {"dwell_s": 14.0},
                "qualitative_clusters": ["early_sample"],
            },
            {
                "schema_version": "1.0",
                "event_id": "fb-elig",
                "ts": 1700000300.0,
                "work_id": "work-1",
                "author_id": "chen-yu",
                "source_kind": "social_analytics",
                "provenance": "postmill_stats_api",
                "window": "T+24h",
                "sample_n": 9,
                "eligibility": "ELIGIBLE",
                "metrics": {"upvotes": 21, "comments": 6, "saves": None},
                "qualitative_clusters": ["archival_depth_praised"],
            },
        ])
        self.assertEqual((summary["eligible_count"], summary["observation_only_count"]), (1, 1))

        harness.fast_turn("test static gate arm", sources={"memory": ["unused noise"]})
        slow_res = harness.maybe_wake_slow()
        assert slow_res is not None
        self.assertFalse(slow_res["channel_changed"])
        self.assertEqual(slow_res["rules_version"], initial_ver)
        self.assertTrue(slow_res["meta_updated"])

        # Exported channel_policy plugs cleanly into AuthorWorldSync v1
        policy = harness.export_channel_policy()
        sync_dict = _sample_author_world_sync_dict()
        sync_dict["channel_policy"] = policy
        sync_dict["commission"]["expectation_receipt"] = harness.current_expectation()
        sync = AuthorWorldSync.from_dict(sync_dict)
        self.assertEqual(sync.channel_policy["open_channels"], harness.open_channels())
        self.assertEqual(replay_all(self.kernel), {"calls": 2, "failed": [], "log_chain_ok": True})


if __name__ == "__main__":
    unittest.main()
