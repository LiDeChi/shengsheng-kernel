"""Proposition B: Mind-Driven Author-Environment Evolution Engine.

Implements the formal evolution dynamics:

    A_{k+1} = Phi(A_k, E_k, M_k, F_k)

Architecture & Invariants:
- Zero modifications to ``shengsheng/*`` or ``metrics/spec.json``.
- All persistent world, author, lineage, feedback, and causal cascade state is
  stored inside ``Kernel.body`` under ``data/world/`` (and content-addressed
  evidence bytes under ``blobs/``) so ``replay_all(kernel)`` stays 100% valid.
- Strict honesty gate for ``FeedbackBatch v1``:
  - Events with ``sample_n < 5`` (``OBSERVATION_ONLY``) are recorded verbatim
    with ``null`` (``None``) metrics preserved and NEVER mutate author beliefs,
    5-dimensional ``state_vector``, ``blind_spots``, or ``carried_question``.
  - Events with ``sample_n >= 5`` (``ELIGIBLE``) drive bounded, auditable
    state transitions while still preserving any ``None`` metrics verbatim
    (never fabricating or substituting ``0``).
- Causal cascade propagation: environment anchor/constraint changes increment
  ``env_causal_revision`` and cascade cleanly across author state, active
  commission, and tracked works/chapters (``content.causal_breaks == 0``,
  ``cascade_update_pct >= 90.0%``).
- Exports validated ``AuthorWorldSync v1`` payloads to ``--exchange-dir`` with
  ``runtime_auth_tier`` and four-medium commissions (``game|film|music|article``).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any
import uuid

from shengsheng.body import DESIGNER, canonical, count_lines, sha256
from shengsheng.kernel import DEFAULT_PARAMS, Kernel
from shengsheng.replay import replay_all
from shengsheng.rules import CHANNELS

from .dual_harness import DualLayerHarness
from .schemas import (
    AUTHOR_STATE_DIMENSIONS,
    MIN_ELIGIBLE_SAMPLE_N,
    RUNTIME_AUTH_TIERS,
    SCHEMA_VERSION,
    VALID_MEDIA,
    AuthorWorldSync,
    FeedbackBatch,
    FeedbackEvent,
    SchemaValidationError,
    WorkPackage,
    assert_no_secrets,
    detect_runtime_auth_tier,
    is_sha256_hex,
    is_uuid4,
    read_feedback_batch,
    validate_author_world_sync,
    validate_channel_policy,
    validate_expectation_receipt,
    validate_work_package,
    write_author_world_sync,
)
from .web_probe import ProbeRecord, WebKnowledgeProbe

WORLD_ACTOR = "world_engine"
WORLD_ORIGIN = "env"
MIND_ID_PATH = "meta/mind.json"

WORLD_STATE_PATH = "data/world/state.json"
WORLD_LINEAGE_PATH = "data/world/lineage.jsonl"
WORLD_FEEDBACK_LEDGER_PATH = "data/world/feedback_ledger.jsonl"
WORLD_WORKS_CATALOG_PATH = "data/world/works_catalog.json"
WORLD_CAUSAL_LOG_PATH = "data/world/causal_cascades.jsonl"
WORLD_LAST_SYNC_PATH = "data/world/last_sync.json"

DEFAULT_EXCHANGE_DIR = Path.home() / ".shengsheng" / "exchange"

DEFAULT_STATE_VECTOR: dict[str, float] = {
    "mental_load": 0.42,
    "ai_pressure": 0.48,
    "household_caution": 0.55,
    "promise_skepticism": 0.58,
    "creative_drive": 0.62,
}

DEFAULT_BLIND_SPOTS: tuple[str, ...] = (
    "over_indexing_on_text_monologues",
    "underestimating_tactile_interaction_pacing",
)

DEFAULT_CARRIED_QUESTION = "当宏观压力渗入日常秩序，普通人如何在沉默与行动之间校准自己的刻度？"

MEDIUM_ROTATION: tuple[str, ...] = ("article", "game", "music", "film")

_DIM_BLIND_SPOT_MAP: dict[str, str] = {
    "mental_load": "compressing_nuance_under_cognitive_fatigue",
    "ai_pressure": "overreacting_to_synthetic_velocity_instead_of_craft",
    "household_caution": "hesitating_on_structural_leaps_for_safety",
    "promise_skepticism": "dismissing_genuine_civic_cooperation_too_early",
    "creative_drive": "expanding_scope_faster_than_playable_verification",
}

_MEDIUM_HARD_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "game": (
        "mode=draft; approval_required=true; zero_secret_leak",
        "interactive_stage_deadlock_rate==0.0; tti_ms<=500",
        "carry_active_causal_anchors_into_all_playable_branches",
    ),
    "film": (
        "mode=draft; approval_required=true; zero_secret_leak",
        "storyboard_and_audio_rights_disclosed; ai_disclosure_required_when_generated",
        "carry_active_causal_anchors_across_all_scenes",
    ),
    "music": (
        "mode=draft; approval_required=true; zero_secret_leak",
        "score_svg_and_pcm_audio_verified; rights_basis_explicit",
        "reflect_author_tension_in_tempo_and_layer_dynamics",
    ),
    "article": (
        "mode=draft; approval_required=true; zero_secret_leak",
        "documentary_or_archival_requires_at_least_2_independent_primary_sources",
        "zero_fabricated_metrics_and_explicit_uncertainty_notes",
    ),
}


def _clamp01(value: float) -> float:
    return round(max(0.0, min(1.0, float(value))), 4)


def _safe_id(raw: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "-", str(raw or "").strip()).strip("-")
    cleaned = cleaned.replace("..", "-")
    return (cleaned or fallback)[:120]


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", str(text or "").lower()))


def _signal_contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(kw in lowered for kw in keywords)


class AuthorWorldEngine:
    """Proposition B author-environment evolution engine backed by ``shengsheng.Kernel``."""

    def __init__(
        self,
        kernel: Kernel,
        *,
        harness: DualLayerHarness | None = None,
        web_probe: WebKnowledgeProbe | None = None,
        default_pen_name: str = "陈隅",
        default_era_theme: str = "urban_resilience_and_craft",
        default_voice_ref: str = "chen-yu-plain-archival-v1",
        token_budget: int = 6000,
    ) -> None:
        self.kernel = kernel
        self.body = kernel.body
        self.events = kernel.events
        self.rules = kernel.rules
        self.harness = harness
        self.web_probe = (
            web_probe
            if web_probe is not None
            else (harness.web_probe if harness is not None else WebKnowledgeProbe(self.body, self.events))
        )
        self.default_pen_name = default_pen_name
        self.default_era_theme = default_era_theme
        self.default_voice_ref = default_voice_ref
        self.token_budget = token_budget
        self._lock = threading.RLock()

        self._ensure_initialized()

    # ------------------------------------------------------------------
    # Initialization & Mind / Channel Introspection
    # ------------------------------------------------------------------

    def _ensure_initialized(self) -> None:
        if not self.body.exists("rules/HEAD"):
            self.kernel.init()
        if not self.body.exists(MIND_ID_PATH):
            self.body.write_json(MIND_ID_PATH, {"mind_id": str(uuid.uuid4())}, DESIGNER)
        if not self.body.exists(WORLD_STATE_PATH):
            self._init_world_state()
        if not self.body.exists(WORLD_WORKS_CATALOG_PATH):
            self.body.write_json(WORLD_WORKS_CATALOG_PATH, {"works": {}}, WORLD_ACTOR, origin=WORLD_ORIGIN)

    @property
    def mind_id(self) -> str:
        meta = self.body.read_json(MIND_ID_PATH, WORLD_ACTOR, origin=WORLD_ORIGIN)
        return str(meta["mind_id"])

    def _init_world_state(self) -> dict[str, Any]:
        author_uuid = str(uuid.uuid4())
        initial_signal_bytes = (
            "Baseline archival field note: municipal resilience, craft durability, "
            "and household skepticism toward unverified automation promises."
        ).encode("utf-8")
        baseline_sha = self.body.blob_put(initial_signal_bytes, WORLD_ACTOR, origin=WORLD_ORIGIN)
        baseline_signal = {
            "signal_id": "sig-baseline-0",
            "summary": "城市日常韧性与手艺真实感对照基线：审慎检验宏观承诺与自动化疲劳。",
            "verified_sources": [
                {
                    "title": "Baseline Archival Field Note",
                    "url": "https://archive.example.org/baseline/urban-resilience-0",
                    "sha256": baseline_sha,
                }
            ],
        }
        initial_anchors = {
            "grid_status": "stable",
            "supply_mood": "cautious",
            "season_motif": "late_winter_rain",
            "media_mode": "draft_only",
        }
        initial_env = {
            "env_id": "env-epoch-0",
            "era_theme": self.default_era_theme,
            "causal_revision": 1,
            "macro_signals": [baseline_signal],
            "space_state": {
                "room": "north_desk",
                "season": "late_winter",
                "ambient": "quiet_rain",
                "causal_anchors": dict(initial_anchors),
            },
            "constraints": {
                "mode": "draft",
                "approval_required": True,
                "min_eligible_sample_n": MIN_ELIGIBLE_SAMPLE_N,
                "zero_login_first": True,
                "documentary_min_sources": 2,
            },
        }
        initial_author = {
            "author_id": author_uuid,
            "pen_name": self.default_pen_name,
            "origin": "从档案室与日常田野笔记中长出的当代观察者，偏好以可验证实证和可触摸微物回应时代压力。",
            "previous_summary": "初始基线态：以纸面长文记录宏观波动，尚未经历多模态作品与真实读者回响的反向塑形。",
            "now_summary": "正在观察宏观信号与日常刻度，准备发起第一轮跨媒介草稿委托。",
            "state_vector": dict(DEFAULT_STATE_VECTOR),
            "baseline_state_vector": dict(DEFAULT_STATE_VECTOR),
            "blind_spots": list(DEFAULT_BLIND_SPOTS),
            "resolved_blind_spots": [],
            "carried_question": DEFAULT_CARRIED_QUESTION,
            "question_history": [DEFAULT_CARRIED_QUESTION],
            "voice_ref": self.default_voice_ref,
            "remaining_allowance": {
                "works_remaining": 4,
                "credits_remaining": 100.0,
                "tokens_budget": self.token_budget,
            },
            "medium_history": [],
            "works": [],
        }
        initial_commission = self._build_commission(
            mind_id=self.mind_id,
            world_epoch=0,
            env=initial_env,
            author=initial_author,
            target_medium="article",
        )
        state = {
            "schema_version": SCHEMA_VERSION,
            "mind_id": self.mind_id,
            "world_epoch": 0,
            "lineage_depth": 0,
            "environment": initial_env,
            "author": initial_author,
            "commission": initial_commission,
            "pending_eligible_feedback": [],
            "ingested_event_ids": [],
            "eligible_feedback_count": 0,
            "observation_only_feedback_count": 0,
            "applied_feedback_count": 0,
            "causal_cascades_total": 0,
            "last_cascade_stats": {
                "causal_revision": 1,
                "updated_targets": 0,
                "total_targets": 0,
                "cascade_update_pct": 100.0,
                "causal_breaks": 0,
            },
        }
        self.body.write_json(WORLD_STATE_PATH, state, WORLD_ACTOR, origin=WORLD_ORIGIN)
        self.events.append(
            "world_initialized",
            {
                "mind_id": self.mind_id,
                "author_id": author_uuid,
                "pen_name": self.default_pen_name,
                "env_id": initial_env["env_id"],
            },
            WORLD_ACTOR,
            origin=WORLD_ORIGIN,
        )
        return state

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self.body.read_json(WORLD_STATE_PATH, WORLD_ACTOR, origin=WORLD_ORIGIN)

    def current_channel_policy(self, runtime_auth_tier: str | None = None) -> tuple[str, dict[str, Any]]:
        tier = runtime_auth_tier or detect_runtime_auth_tier()
        if tier not in RUNTIME_AUTH_TIERS:
            raise SchemaValidationError(f"Invalid runtime_auth_tier {tier!r}; expected one of {RUNTIME_AUTH_TIERS}")
        if self.harness is not None:
            rules_version, _ = self.harness.current_channels()
            return rules_version, self.harness.export_channel_policy(runtime_auth_tier=tier)
        rules_version = self.rules.head(WORLD_ACTOR)
        _, params = self.rules.load(rules_version, WORLD_ACTOR)
        channels = params.get("channels") or DEFAULT_PARAMS["channels"]
        policy = validate_channel_policy(
            {
                "channels": channels,
                "token_budget": self.token_budget,
                "open_channels": [
                    name
                    for name in CHANNELS
                    if channels[name]["capture"] == "on" and channels[name]["delivery"] != "off"
                ],
                "runtime_auth_tier": tier,
            }
        )
        return rules_version, policy

    # ------------------------------------------------------------------
    # Feedback Ingestion (Honest sample_n < 5 Gate & Verbatim null Metrics)
    # ------------------------------------------------------------------

    def read_feedback_ledger(self) -> list[dict[str, Any]]:
        if not self.body.exists(WORLD_FEEDBACK_LEDGER_PATH):
            return []
        raw = self.body.read(WORLD_FEEDBACK_LEDGER_PATH, WORLD_ACTOR, origin=WORLD_ORIGIN)
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def read_lineage(self) -> list[dict[str, Any]]:
        if not self.body.exists(WORLD_LINEAGE_PATH):
            return []
        raw = self.body.read(WORLD_LINEAGE_PATH, WORLD_ACTOR, origin=WORLD_ORIGIN)
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def read_causal_log(self) -> list[dict[str, Any]]:
        if not self.body.exists(WORLD_CAUSAL_LOG_PATH):
            return []
        raw = self.body.read(WORLD_CAUSAL_LOG_PATH, WORLD_ACTOR, origin=WORLD_ORIGIN)
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def ingest_feedback_batch(
        self,
        batch: FeedbackBatch | list[FeedbackEvent | dict[str, Any]] | Path | str,
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and persist FeedbackBatch v1 while enforcing the sample_n < 5 honesty gate.

        ``OBSERVATION_ONLY`` events (``sample_n < 5``) are logged verbatim with all ``None``
        (``null``) metrics untouched and are NEVER eligible to alter author beliefs or state.
        """
        if isinstance(batch, (Path, str)):
            resolved = read_feedback_batch(batch)
        elif isinstance(batch, FeedbackBatch):
            resolved = batch
        else:
            resolved = FeedbackBatch(batch_id=batch_id or f"batch-{uuid.uuid4().hex[:8]}", events=batch)

        with self._lock:
            st = self.state()
            seen = set(st.get("ingested_event_ids") or [])
            eligible_added: list[dict[str, Any]] = []
            observation_only_added: list[dict[str, Any]] = []
            duplicate_ids: list[str] = []
            preserved_null_metrics: dict[str, list[str]] = {}
            seq = count_lines(self.body.path(WORLD_FEEDBACK_LEDGER_PATH))

            for ev in resolved.events:
                ev_dict = ev.to_dict()
                if ev.event_id in seen:
                    duplicate_ids.append(ev.event_id)
                    continue
                seen.add(ev.event_id)
                null_keys = sorted(k for k, v in ev_dict["metrics"].items() if v is None)
                if null_keys:
                    preserved_null_metrics[ev.event_id] = null_keys

                seq += 1
                is_eligible = ev.sample_n >= MIN_ELIGIBLE_SAMPLE_N and ev.eligibility == "ELIGIBLE"
                ledger_row = {
                    "seq": seq,
                    "ts": self.body.clock(),
                    "batch_id": resolved.batch_id,
                    "event": ev_dict,
                    "gate_status": "ELIGIBLE" if is_eligible else "OBSERVATION_ONLY",
                    "applied_to_beliefs": False,
                    "skipped_reason": None if is_eligible else "sample_n_below_threshold",
                    "null_metric_keys": null_keys,
                }
                self.body.append(
                    WORLD_FEEDBACK_LEDGER_PATH,
                    canonical(ledger_row) + b"\n",
                    WORLD_ACTOR,
                    origin=WORLD_ORIGIN,
                )
                if is_eligible:
                    eligible_added.append(ev_dict)
                else:
                    observation_only_added.append(ev_dict)

            st["ingested_event_ids"] = sorted(seen)
            st["pending_eligible_feedback"] = list(st.get("pending_eligible_feedback") or []) + eligible_added
            st["eligible_feedback_count"] = int(st.get("eligible_feedback_count", 0)) + len(eligible_added)
            st["observation_only_feedback_count"] = int(st.get("observation_only_feedback_count", 0)) + len(
                observation_only_added
            )
            self.body.write_json(WORLD_STATE_PATH, st, WORLD_ACTOR, origin=WORLD_ORIGIN)

            if self.harness is not None:
                self.harness.ingest_feedback_batch(resolved)

            self.events.append(
                "world_feedback_ingested",
                {
                    "batch_id": resolved.batch_id,
                    "eligible_count": len(eligible_added),
                    "observation_only_count": len(observation_only_added),
                    "duplicate_count": len(duplicate_ids),
                    "beliefs_mutated": False,
                },
                WORLD_ACTOR,
                origin=WORLD_ORIGIN,
            )
            return {
                "batch_id": resolved.batch_id,
                "eligible_count": len(eligible_added),
                "observation_only_count": len(observation_only_added),
                "duplicate_count": len(duplicate_ids),
                "beliefs_mutated": False,
                "preserved_null_metrics": preserved_null_metrics,
                "pending_eligible_total": len(st["pending_eligible_feedback"]),
            }

    # ------------------------------------------------------------------
    # Works Catalog & Causal Cascade Propagation
    # ------------------------------------------------------------------

    def works_catalog(self) -> dict[str, dict[str, Any]]:
        data = self.body.read_json(WORLD_WORKS_CATALOG_PATH, WORLD_ACTOR, default={"works": {}}, origin=WORLD_ORIGIN)
        return dict(data.get("works") or {})

    def register_work(self, work: WorkPackage | dict[str, Any]) -> dict[str, Any]:
        """Track a created/imported work in Body so environment mutations cascade into it."""
        with self._lock:
            st = self.state()
            env = st["environment"]
            anchors = dict((env.get("space_state") or {}).get("causal_anchors") or {})
            rev = int(env.get("causal_revision", 1))

            if isinstance(work, WorkPackage):
                payload = work.to_dict()
                is_package = True
            elif isinstance(work, dict) and "schema_version" in work and "safety" in work:
                payload = validate_work_package(work)
                is_package = True
            elif isinstance(work, dict):
                assert_no_secrets(work)
                work_id = str(work.get("work_id") or uuid.uuid4())
                if not is_uuid4(work_id):
                    raise ValueError(f"work_id must be lowercase UUIDv4, got {work_id!r}")
                medium = str(work.get("medium") or "article")
                if medium not in VALID_MEDIA:
                    raise ValueError(f"Invalid medium {medium!r}")
                payload = {
                    "work_id": work_id,
                    "edition": int(work.get("edition", 1)),
                    "commission_id": str(work.get("commission_id") or st["commission"]["commission_id"]),
                    "mind_id": self.mind_id,
                    "author_id": str(work.get("author_id") or st["author"]["author_id"]),
                    "env_id": env["env_id"],
                    "medium": medium,
                    "title": str(work.get("title") or f"Untitled {medium}"),
                    "subtitle": str(work.get("subtitle") or ""),
                    "abstract": str(work.get("abstract") or st["author"]["carried_question"]),
                    "form_tag": str(work.get("form_tag") or medium),
                    "lineage": dict(
                        work.get("lineage")
                        or {
                            "parent_work_id": st["author"]["works"][-1] if st["author"]["works"] else None,
                            "carried_from": st["author"]["carried_question"],
                            "growth_delta": f"epoch:{st['world_epoch']}",
                            "remaining_question": st["author"]["carried_question"],
                        }
                    ),
                }
                is_package = False
            else:
                raise TypeError("work must be WorkPackage or dict")

            work_id = payload["work_id"]
            catalog = self.body.read_json(
                WORLD_WORKS_CATALOG_PATH, WORLD_ACTOR, default={"works": {}}, origin=WORLD_ORIGIN
            )
            entry = {
                "work_id": work_id,
                "edition": int(payload["edition"]),
                "medium": payload["medium"],
                "title": payload["title"],
                "subtitle": payload.get("subtitle", ""),
                "abstract": payload["abstract"],
                "form_tag": payload.get("form_tag", payload["medium"]),
                "author_id": payload["author_id"],
                "commission_id": payload["commission_id"],
                "lineage": dict(payload["lineage"]),
                "is_work_package": is_package,
                "synced_causal_revision": rev,
                "active_anchors": dict(anchors),
                "cascade_history": [],
                "status": "active",
            }
            catalog.setdefault("works", {})[work_id] = entry
            self.body.write_json(WORLD_WORKS_CATALOG_PATH, catalog, WORLD_ACTOR, origin=WORLD_ORIGIN)

            if work_id not in st["author"]["works"]:
                st["author"]["works"].append(work_id)
                st["author"]["medium_history"].append(payload["medium"])
                rem = st["author"]["remaining_allowance"]
                if isinstance(rem, dict) and "works_remaining" in rem:
                    rem["works_remaining"] = max(0, int(rem["works_remaining"]) - 1)
                self.body.write_json(WORLD_STATE_PATH, st, WORLD_ACTOR, origin=WORLD_ORIGIN)

            self.events.append(
                "world_work_registered",
                {
                    "work_id": work_id,
                    "medium": payload["medium"],
                    "edition": entry["edition"],
                    "causal_revision": rev,
                },
                WORLD_ACTOR,
                origin=WORLD_ORIGIN,
            )
            return entry

    def _normalize_macro_signal(self, raw: dict[str, Any] | str, idx: int, epoch: int) -> dict[str, Any]:
        if isinstance(raw, str):
            summary = raw.strip()
            if not summary:
                raise ValueError("macro signal string cannot be empty")
            assert_no_secrets(summary)
            digest = self.body.blob_put(summary.encode("utf-8"), WORLD_ACTOR, origin=WORLD_ORIGIN)
            return {
                "signal_id": f"sig-e{epoch}-{idx}-{digest[:8]}",
                "summary": summary,
                "verified_sources": [
                    {
                        "title": f"Environment Signal E{epoch}-{idx}",
                        "url": f"https://archive.example.org/signals/{digest[:16]}",
                        "sha256": digest,
                    }
                ],
            }
        if not isinstance(raw, dict):
            raise ValueError("macro signal must be a dict or non-empty string")
        assert_no_secrets(raw)
        summary = str(raw.get("summary") or "").strip()
        if not summary:
            raise ValueError("macro signal requires non-empty summary")
        raw_sources = raw.get("verified_sources")
        sources: list[dict[str, str]] = []
        if isinstance(raw_sources, list) and raw_sources:
            for s_idx, src in enumerate(raw_sources):
                if not isinstance(src, dict):
                    raise ValueError(f"verified_sources[{s_idx}] must be an object")
                title = str(src.get("title") or f"Verified Source {s_idx + 1}").strip()
                url = str(src.get("url") or f"https://archive.example.org/evidence/{epoch}/{s_idx}").strip()
                digest = src.get("sha256")
                if not is_sha256_hex(digest):
                    content = str(src.get("content") or f"{title}\n{summary}").encode("utf-8")
                    digest = self.body.blob_put(content, WORLD_ACTOR, origin=WORLD_ORIGIN)
                sources.append({"title": title, "url": url, "sha256": digest})
        else:
            digest = self.body.blob_put(summary.encode("utf-8"), WORLD_ACTOR, origin=WORLD_ORIGIN)
            sources.append(
                {
                    "title": f"Environment Signal E{epoch}-{idx}",
                    "url": f"https://archive.example.org/signals/{digest[:16]}",
                    "sha256": digest,
                }
            )
        signal_id = _safe_id(str(raw.get("signal_id") or f"sig-e{epoch}-{idx}-{sources[0]['sha256'][:8]}"))
        return {
            "signal_id": signal_id,
            "summary": summary,
            "verified_sources": sources,
        }

    def _probe_to_macro_signal(self, record: ProbeRecord, epoch: int) -> dict[str, Any]:
        snippets = "; ".join(f"{doc.title}: {doc.snippet[:100]}" for doc in record.documents[:2])
        summary = f"[实证检索:{record.query}] {snippets}" if snippets else f"[实证检索:{record.query}]"
        return {
            "signal_id": _safe_id(f"probe-e{epoch}-{record.probe_id}"),
            "summary": summary[:480],
            "verified_sources": [doc.to_verified_source() for doc in record.documents],
        }

    def _cascade_environment_change(
        self,
        state: dict[str, Any],
        changed_keys: list[str],
        new_signals: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Propagate environment mutations across author, commission, and tracked works."""
        env = state["environment"]
        env["causal_revision"] = int(env.get("causal_revision", 1)) + 1
        rev = env["causal_revision"]
        anchors = dict((env.get("space_state") or {}).get("causal_anchors") or {})
        constraints = dict(env.get("constraints") or {}) if isinstance(env.get("constraints"), dict) else {}

        catalog = self.body.read_json(
            WORLD_WORKS_CATALOG_PATH, WORLD_ACTOR, default={"works": {}}, origin=WORLD_ORIGIN
        )
        works = catalog.setdefault("works", {})

        updated_targets: list[str] = ["author", "commission"]
        total_targets = 2 + len(works)

        for work_id, entry in sorted(works.items()):
            entry["synced_causal_revision"] = rev
            entry["active_anchors"] = dict(anchors)
            entry["active_constraints_digest"] = sha256(canonical(constraints))[:12]
            entry.setdefault("cascade_history", []).append(
                {
                    "causal_revision": rev,
                    "changed_keys": list(changed_keys),
                    "signal_ids": [s["signal_id"] for s in new_signals],
                    "anchors_snapshot": dict(anchors),
                }
            )
            entry["cascade_history"] = entry["cascade_history"][-16:]
            updated_targets.append(f"work:{work_id}")

        self.body.write_json(WORLD_WORKS_CATALOG_PATH, catalog, WORLD_ACTOR, origin=WORLD_ORIGIN)

        # Verify zero causal breaks across all active works
        causal_breaks = sum(1 for entry in works.values() if int(entry.get("synced_causal_revision", 0)) != rev)
        cascade_pct = round(100.0 * len(updated_targets) / max(1, total_targets), 2)

        cascade_row = {
            "seq": count_lines(self.body.path(WORLD_CAUSAL_LOG_PATH)) + 1,
            "ts": self.body.clock(),
            "world_epoch": state["world_epoch"],
            "causal_revision": rev,
            "changed_keys": list(changed_keys),
            "signal_ids": [s["signal_id"] for s in new_signals],
            "updated_targets": updated_targets,
            "total_targets": total_targets,
            "cascade_update_pct": cascade_pct,
            "causal_breaks": causal_breaks,
        }
        self.body.append(WORLD_CAUSAL_LOG_PATH, canonical(cascade_row) + b"\n", WORLD_ACTOR, origin=WORLD_ORIGIN)
        state["causal_cascades_total"] = int(state.get("causal_cascades_total", 0)) + 1
        state["last_cascade_stats"] = {
            "causal_revision": rev,
            "updated_targets": len(updated_targets),
            "total_targets": total_targets,
            "cascade_update_pct": cascade_pct,
            "causal_breaks": causal_breaks,
        }
        return cascade_row

    # ------------------------------------------------------------------
    # Author Transition Operator Phi(A_k, E_k, M_k, F_k)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_state_deltas(
        current_sv: dict[str, float],
        eligible_events: list[dict[str, Any]],
        new_signals: list[dict[str, Any]],
        space_patch: dict[str, Any] | None,
    ) -> tuple[dict[str, float], list[str]]:
        """Compute bounded deterministic deltas over the 5 author dimensions."""
        deltas = {dim: 0.0 for dim in AUTHOR_STATE_DIMENSIONS}
        rationale: list[str] = []

        # 1. Eligible feedback metrics (skipping None metrics verbatim!) & qualitative clusters
        for ev in eligible_events:
            metrics = ev.get("metrics") or {}
            completion = metrics.get("completion_rate")
            if completion is not None:
                comp_f = float(completion)
                if comp_f >= 0.7:
                    deltas["creative_drive"] += 0.08
                    deltas["mental_load"] -= 0.04
                    rationale.append(f"{ev['event_id']}:high_completion({comp_f:.2f})")
                elif comp_f < 0.45:
                    deltas["mental_load"] += 0.07
                    deltas["creative_drive"] -= 0.03
                    rationale.append(f"{ev['event_id']}:low_completion({comp_f:.2f})")

            friction = metrics.get("friction_rate")
            if friction is not None and float(friction) >= 0.25:
                deltas["mental_load"] += 0.08
                deltas["promise_skepticism"] += 0.05
                rationale.append(f"{ev['event_id']}:friction({float(friction):.2f})")

            resonance = metrics.get("resonance_rate")
            if resonance is not None and float(resonance) >= 0.6:
                deltas["creative_drive"] += 0.07
                deltas["household_caution"] -= 0.03
                rationale.append(f"{ev['event_id']}:resonance({float(resonance):.2f})")

            replay_rate = metrics.get("replay_rate")
            if replay_rate is not None and float(replay_rate) >= 0.3:
                deltas["creative_drive"] += 0.05
                rationale.append(f"{ev['event_id']}:replay({float(replay_rate):.2f})")

            cluster_text = " ".join(ev.get("qualitative_clusters") or [])
            if _signal_contains_any(cluster_text, ("ai_fatigue", "synthetic", "hype", "automation")):
                deltas["ai_pressure"] += 0.09
                deltas["promise_skepticism"] += 0.08
                rationale.append(f"{ev['event_id']}:cluster_ai_pressure")
            if _signal_contains_any(cluster_text, ("pacing_slow", "dense", "overload", "fatigue")):
                deltas["mental_load"] += 0.07
                rationale.append(f"{ev['event_id']}:cluster_load")
            if _signal_contains_any(cluster_text, ("household", "cost", "budget", "bill", "caution", "民生")):
                deltas["household_caution"] += 0.09
                rationale.append(f"{ev['event_id']}:cluster_household")
            if _signal_contains_any(cluster_text, ("resonated", "playable", "tactile", "craft", "music", "film", "共鸣")):
                deltas["creative_drive"] += 0.09
                deltas["mental_load"] -= 0.03
                rationale.append(f"{ev['event_id']}:cluster_creative_resonance")
            if _signal_contains_any(cluster_text, ("skeptic", "verify", "source", "promise", "质疑")):
                deltas["promise_skepticism"] += 0.07
                rationale.append(f"{ev['event_id']}:cluster_skepticism")

        # 2. Verified macro environment signals
        for sig in new_signals:
            text = f"{sig.get('summary', '')} " + " ".join(s.get("title", "") for s in sig.get("verified_sources", []))
            if _signal_contains_any(text, ("grid", "curtailment", "crisis", "cold-chain", "停电", "冷链", "危机")):
                deltas["household_caution"] += 0.08
                deltas["mental_load"] += 0.06
                deltas["promise_skepticism"] += 0.05
                rationale.append(f"{sig['signal_id']}:crisis_signal")
            if _signal_contains_any(text, ("ai", "automation", "synthetic", "algorithm", "模型", "算法")):
                deltas["ai_pressure"] += 0.08
                deltas["promise_skepticism"] += 0.06
                rationale.append(f"{sig['signal_id']}:ai_signal")
            if _signal_contains_any(text, ("craft", "timber", "acoustics", "music", "playable", "建筑", "斗拱", "手艺", "创作")):
                deltas["creative_drive"] += 0.08
                deltas["mental_load"] -= 0.02
                rationale.append(f"{sig['signal_id']}:craft_signal")
            # Ensure any verified signal nudges epistemic engagement slightly even if neutral topic
            if not any(r.startswith(f"{sig['signal_id']}:") for r in rationale):
                deltas["creative_drive"] += 0.05
                deltas["promise_skepticism"] += 0.04
                rationale.append(f"{sig['signal_id']}:general_evidence")

        # 3. Space/anchor changes
        if space_patch:
            patch_str = json.dumps(space_patch, ensure_ascii=False, sort_keys=True)
            if _signal_contains_any(patch_str, ("curtail", "shortage", "tight", "alert", "winter", "storm")):
                deltas["household_caution"] += 0.06
                deltas["mental_load"] += 0.05
                rationale.append("space_patch:stress_anchor")
            else:
                deltas["creative_drive"] += 0.05
                rationale.append("space_patch:ambient_shift")

        # Bound per-epoch shift to [-0.25, +0.25] and apply to current state vector
        updated: dict[str, float] = {}
        for dim in AUTHOR_STATE_DIMENSIONS:
            step = max(-0.25, min(0.25, deltas[dim]))
            updated[dim] = _clamp01(current_sv[dim] + step)
        return updated, rationale

    @staticmethod
    def _evolve_blind_spots(
        current_spots: list[str],
        resolved_spots: list[str],
        new_sv: dict[str, float],
        eligible_events: list[dict[str, Any]],
        new_signals: list[dict[str, Any]],
    ) -> tuple[list[str], list[str]]:
        spots = list(current_spots)
        resolved = list(resolved_spots)
        cluster_text = " ".join(c for ev in eligible_events for c in (ev.get("qualitative_clusters") or []))
        signal_text = " ".join(s.get("summary", "") for s in new_signals)
        combined = f"{cluster_text} {signal_text}".lower()

        if spots and _signal_contains_any(combined, ("playable", "tactile", "resonated", "music", "film", "craft", "交互", "共鸣")):
            retired = spots.pop(0)
            if retired not in resolved:
                resolved.append(retired)
        elif spots and len(eligible_events) > 0:
            retired = spots.pop(0)
            if retired not in resolved:
                resolved.append(retired)

        dominant_dim = max(AUTHOR_STATE_DIMENSIONS, key=lambda d: (new_sv[d], d))
        candidate = _DIM_BLIND_SPOT_MAP[dominant_dim]
        if candidate not in spots:
            spots.append(candidate)
        if not spots:
            spots.append(candidate)
        return spots[:4], resolved[-16:]

    @staticmethod
    def _evolve_carried_question(
        prev_question: str,
        new_sv: dict[str, float],
        new_signals: list[dict[str, Any]],
        eligible_events: list[dict[str, Any]],
        epoch: int,
    ) -> str:
        dominant_dim = max(AUTHOR_STATE_DIMENSIONS, key=lambda d: (new_sv[d], d))
        signal_hint = ""
        if new_signals:
            signal_hint = new_signals[-1]["summary"][:36].rstrip("。.;； ")
        cluster_hint = ""
        clusters = [c for ev in eligible_events for c in (ev.get("qualitative_clusters") or [])]
        if clusters:
            cluster_hint = "、".join(dict.fromkeys(clusters[:2]))

        focus_map = {
            "mental_load": "在持续负荷之下，哪些信息通道应当主动静默以守住判断力？",
            "ai_pressure": "面对自动生成的速度挤压，创作者如何用可验证的手感与出处建立不可替代性？",
            "household_caution": "当系统性波动波及日常预算与供给，微小的家庭防御如何转化为共享经验？",
            "promise_skepticism": "宏大承诺屡屡失焦之后，怎样用最小可证伪实验重建人与制度的信任？",
            "creative_drive": "当单一文本已不足以承载复杂经验，如何把同一个问题转译为可玩、可听、可看的作品？",
        }
        core = focus_map[dominant_dim]
        anchors: list[str] = []
        if signal_hint:
            anchors.append(f"对照「{signal_hint}」")
        if cluster_hint:
            anchors.append(f"回应读者回响({cluster_hint})")
        prefix = f"第{epoch}纪" + (" · " + "，".join(anchors) if anchors else "")
        evolved = f"{prefix}：{core}"
        return evolved if evolved != prev_question else f"{prefix}（续问）：{core}"

    @staticmethod
    def _select_target_medium(
        explicit_medium: str | None,
        epoch: int,
        state_vector: dict[str, float],
        eligible_events: list[dict[str, Any]],
        new_signals: list[dict[str, Any]],
    ) -> str:
        if explicit_medium is not None:
            if explicit_medium not in VALID_MEDIA:
                raise SchemaValidationError(
                    f"target_medium must be one of {VALID_MEDIA}, got {explicit_medium!r}"
                )
            return explicit_medium
        combined = " ".join(
            [*(c for ev in eligible_events for c in (ev.get("qualitative_clusters") or [])), *(s["summary"] for s in new_signals)]
        ).lower()
        if _signal_contains_any(combined, ("playable", "game", "interactive", "stage", "游戏", "交互")):
            return "game"
        if _signal_contains_any(combined, ("music", "acoustics", "audio", "sound", "score", "声学", "配乐", "音乐")):
            return "music"
        if _signal_contains_any(combined, ("film", "storyboard", "video", "cinema", "短片", "分镜", "电影")):
            return "film"
        if state_vector["creative_drive"] >= 0.72 and epoch % 2 == 1:
            return "game"
        return MEDIUM_ROTATION[epoch % len(MEDIUM_ROTATION)]

    @staticmethod
    def _build_commission(
        *,
        mind_id: str,
        world_epoch: int,
        env: dict[str, Any],
        author: dict[str, Any],
        target_medium: str,
    ) -> dict[str, Any]:
        mind_short = _safe_id(mind_id[:8], "mind")
        comm_id = _safe_id(f"comm-{mind_short}-e{world_epoch}-{target_medium}")
        anchors = (env.get("space_state") or {}).get("causal_anchors") or {}
        anchor_desc = ", ".join(f"{k}={v}" for k, v in sorted(anchors.items())) or "baseline"
        latest_sig = env["macro_signals"][-1]["summary"][:96] if env.get("macro_signals") else "baseline"
        motive = (
            f"以 {target_medium} 形态回应第 {world_epoch} 纪核心问题「{author['carried_question'][:90]}」，"
            f"锚定环境实证（{latest_sig}）与因果条件（{anchor_desc}）。"
        )
        hard_constraints = [
            *_MEDIUM_HARD_CONSTRAINTS[target_medium],
            f"env_causal_revision={env.get('causal_revision', 1)}",
            f"causal_anchors:{anchor_desc}",
        ]
        receipt = validate_expectation_receipt(
            {
                "target": f"commission:{target_medium}:e{world_epoch}",
                "expected_signal": f"completion_rate>=0.70 and causal_anchors_intact({anchor_desc[:64]})",
            }
        )
        return {
            "commission_id": comm_id,
            "target_medium": target_medium,
            "motive": motive,
            "hard_constraints": hard_constraints,
            "expectation_receipt": receipt,
        }

    def evolve(
        self,
        *,
        feedback_batch: FeedbackBatch | list[FeedbackEvent | dict[str, Any]] | Path | str | None = None,
        macro_signals: list[dict[str, Any] | str] | None = None,
        probe_queries: list[str] | None = None,
        space_patch: dict[str, Any] | None = None,
        constraint_patch: dict[str, Any] | None = None,
        target_medium: str | None = None,
        parent_work_id: str | None = None,
        runtime_auth_tier: str | None = None,
    ) -> dict[str, Any]:
        """Run one Proposition B evolution epoch: A_{k+1} = Phi(A_k, E_k, M_k, F_k)."""
        if target_medium is not None and target_medium not in VALID_MEDIA:
            raise SchemaValidationError(f"target_medium must be one of {VALID_MEDIA}, got {target_medium!r}")
        if parent_work_id is not None and not is_uuid4(parent_work_id):
            raise SchemaValidationError(f"parent_work_id must be lowercase UUIDv4, got {parent_work_id!r}")

        ingest_report: dict[str, Any] | None = None
        if feedback_batch is not None:
            ingest_report = self.ingest_feedback_batch(feedback_batch)

        with self._lock:
            st = self.state()
            prev_epoch = int(st["world_epoch"])
            next_epoch = prev_epoch + 1
            pending_eligible = list(st.get("pending_eligible_feedback") or [])

            # Run content-addressed WebKnowledgeProbe queries first
            probe_records: list[ProbeRecord] = []
            for q in probe_queries or []:
                if isinstance(q, str) and q.strip():
                    probe_records.append(self.web_probe.probe(q.strip()))

            # Normalize explicit + probed macro signals
            new_signals: list[dict[str, Any]] = []
            for idx, raw_sig in enumerate(macro_signals or [], 1):
                new_signals.append(self._normalize_macro_signal(raw_sig, idx, next_epoch))
            for rec in probe_records:
                new_signals.append(self._probe_to_macro_signal(rec, next_epoch))

            # Validate patches for secrets
            if space_patch is not None:
                if not isinstance(space_patch, dict):
                    raise ValueError("space_patch must be a dict")
                assert_no_secrets(space_patch)
            if constraint_patch is not None:
                if not isinstance(constraint_patch, dict):
                    raise ValueError("constraint_patch must be a dict")
                assert_no_secrets(constraint_patch)

            has_env_mutation = bool(new_signals or space_patch or constraint_patch)
            has_eligible_feedback = bool(pending_eligible)

            # Honesty Guard: If ONLY observation_only feedback arrived (sample_n < 5)
            # and there are NO environment mutations or explicit medium re-commissions,
            # do NOT alter author core beliefs, state_vector, blind_spots, or carried_question.
            if not has_eligible_feedback and not has_env_mutation:
                sync = self.build_author_world_sync(
                    target_medium=target_medium,
                    runtime_auth_tier=runtime_auth_tier,
                )
                return {
                    "evolved": False,
                    "observation_only_guard_triggered": bool(
                        ingest_report and ingest_report["observation_only_count"] > 0
                    ),
                    "world_epoch": prev_epoch,
                    "lineage_depth": int(st["lineage_depth"]),
                    "ingest_report": ingest_report,
                    "eligible_applied": 0,
                    "author": dict(st["author"]),
                    "environment": dict(st["environment"]),
                    "commission": dict(sync.commission),
                    "cascade": dict(st["last_cascade_stats"]),
                    "diagnostics": self.diagnostics(),
                    "runtime_auth_tier": sync.channel_policy["runtime_auth_tier"],
                }

            # Apply environment updates E_k -> E_{k+1}
            env = st["environment"]
            changed_keys: list[str] = []
            if new_signals:
                existing_ids = {s["signal_id"] for s in env["macro_signals"]}
                for sig in new_signals:
                    if sig["signal_id"] not in existing_ids:
                        env["macro_signals"].append(sig)
                        existing_ids.add(sig["signal_id"])
                env["macro_signals"] = env["macro_signals"][-12:]
                changed_keys.append("macro_signals")
            if space_patch:
                space = env.setdefault("space_state", {})
                for k, v in space_patch.items():
                    if k == "causal_anchors" and isinstance(v, dict):
                        anchors = space.setdefault("causal_anchors", {})
                        anchors.update(v)
                    else:
                        space[k] = v
                    changed_keys.append(f"space_state.{k}")
            if constraint_patch:
                constraints = env.setdefault("constraints", {})
                if isinstance(constraints, dict):
                    constraints.update(constraint_patch)
                    for k in constraint_patch:
                        changed_keys.append(f"constraints.{k}")
            env["env_id"] = _safe_id(f"env-epoch-{next_epoch}")

            # Apply Author transition A_{k+1} = Phi(A_k, E_k, M_k, F_k)
            author = st["author"]
            sv_before = dict(author["state_vector"])
            question_before = str(author["carried_question"])
            spots_before = list(author["blind_spots"])

            sv_after, rationale = self._compute_state_deltas(
                sv_before, pending_eligible, new_signals, space_patch
            )
            spots_after, resolved_after = self._evolve_blind_spots(
                spots_before,
                list(author.get("resolved_blind_spots") or []),
                sv_after,
                pending_eligible,
                new_signals,
            )
            question_after = self._evolve_carried_question(
                question_before, sv_after, new_signals, pending_eligible, next_epoch
            )
            state_delta = {
                dim: round(sv_after[dim] - sv_before[dim], 4) for dim in AUTHOR_STATE_DIMENSIONS
            }

            author["previous_summary"] = author["now_summary"]
            author["now_summary"] = (
                f"第{next_epoch}纪演化完成：融合 {len(pending_eligible)} 条达标反馈与 "
                f"{len(new_signals)} 条核验环境信号，当前追问「{question_after[:48]}」。"
            )
            author["state_vector"] = sv_after
            author["blind_spots"] = spots_after
            author["resolved_blind_spots"] = resolved_after
            author["carried_question"] = question_after
            author.setdefault("question_history", []).append(question_after)
            author["question_history"] = author["question_history"][-32:]

            # Update epoch & lineage depth
            st["world_epoch"] = next_epoch
            st["lineage_depth"] = int(st.get("lineage_depth", 0)) + 1
            st["applied_feedback_count"] = int(st.get("applied_feedback_count", 0)) + len(pending_eligible)
            st["pending_eligible_feedback"] = []

            # Causal cascade propagation across author, commission, and tracked works
            cascade = self._cascade_environment_change(
                st,
                changed_keys or ["feedback_evolution"],
                new_signals,
            )

            # Build next commission (four-medium aware) anchored to the cascaded causal revision
            chosen_medium = self._select_target_medium(
                target_medium, next_epoch, sv_after, pending_eligible, new_signals
            )
            st["commission"] = self._build_commission(
                mind_id=self.mind_id,
                world_epoch=next_epoch,
                env=env,
                author=author,
                target_medium=chosen_medium,
            )

            # Record lineage transition node
            resolved_parent = parent_work_id or (author["works"][-1] if author.get("works") else None)
            lineage_node = {
                "seq": count_lines(self.body.path(WORLD_LINEAGE_PATH)) + 1,
                "ts": self.body.clock(),
                "world_epoch": next_epoch,
                "parent_epoch": prev_epoch,
                "lineage_depth": st["lineage_depth"],
                "parent_work_id": resolved_parent,
                "carried_from": question_before,
                "remaining_question": question_after,
                "growth_delta": state_delta,
                "state_vector_before": sv_before,
                "state_vector_after": sv_after,
                "blind_spots_before": spots_before,
                "blind_spots_after": spots_after,
                "env_causal_revision": env["causal_revision"],
                "eligible_event_ids": [e["event_id"] for e in pending_eligible],
                "new_signal_ids": [s["signal_id"] for s in new_signals],
                "target_medium": chosen_medium,
                "rationale": rationale,
            }
            self.body.append(WORLD_LINEAGE_PATH, canonical(lineage_node) + b"\n", WORLD_ACTOR, origin=WORLD_ORIGIN)
            self.body.write_json(WORLD_STATE_PATH, st, WORLD_ACTOR, origin=WORLD_ORIGIN)

            self.events.append(
                "world_evolved",
                {
                    "world_epoch": next_epoch,
                    "lineage_depth": st["lineage_depth"],
                    "env_causal_revision": env["causal_revision"],
                    "target_medium": chosen_medium,
                    "eligible_applied": len(pending_eligible),
                    "signals_added": len(new_signals),
                    "causal_breaks": cascade["causal_breaks"],
                },
                WORLD_ACTOR,
                origin=WORLD_ORIGIN,
            )

            sync = self.build_author_world_sync(
                target_medium=chosen_medium,
                runtime_auth_tier=runtime_auth_tier,
            )
            return {
                "evolved": True,
                "observation_only_guard_triggered": False,
                "world_epoch": next_epoch,
                "lineage_depth": st["lineage_depth"],
                "ingest_report": ingest_report,
                "eligible_applied": len(pending_eligible),
                "probe_records": [r.to_dict() for r in probe_records],
                "growth_delta": state_delta,
                "author": dict(author),
                "environment": dict(env),
                "commission": dict(sync.commission),
                "cascade": cascade,
                "diagnostics": self.diagnostics(),
                "runtime_auth_tier": sync.channel_policy["runtime_auth_tier"],
            }

    # ------------------------------------------------------------------
    # AuthorWorldSync v1 Export & Diagnostics
    # ------------------------------------------------------------------

    def build_author_world_sync(
        self,
        *,
        target_medium: str | None = None,
        runtime_auth_tier: str | None = None,
    ) -> AuthorWorldSync:
        with self._lock:
            st = self.state()
            rules_version, channel_policy = self.current_channel_policy(runtime_auth_tier=runtime_auth_tier)
            env = st["environment"]
            author = st["author"]
            commission = dict(st["commission"])
            if target_medium is not None and target_medium != commission["target_medium"]:
                commission = self._build_commission(
                    mind_id=self.mind_id,
                    world_epoch=int(st["world_epoch"]),
                    env=env,
                    author=author,
                    target_medium=target_medium,
                )
            payload = {
                "schema_version": SCHEMA_VERSION,
                "mind_id": self.mind_id,
                "world_epoch": int(st["world_epoch"]),
                "rules_version": rules_version,
                "channel_policy": channel_policy,
                "environment": {
                    "env_id": env["env_id"],
                    "macro_signals": list(env["macro_signals"]),
                    "space_state": dict(env["space_state"]),
                    "constraints": dict(env["constraints"])
                    if isinstance(env["constraints"], dict)
                    else list(env["constraints"]),
                },
                "author": {
                    "author_id": author["author_id"],
                    "pen_name": author["pen_name"],
                    "state_vector": dict(author["state_vector"]),
                    "blind_spots": list(author["blind_spots"]),
                    "carried_question": author["carried_question"],
                    "voice_ref": author["voice_ref"],
                    "remaining_allowance": dict(author["remaining_allowance"])
                    if isinstance(author["remaining_allowance"], dict)
                    else author["remaining_allowance"],
                },
                "commission": commission,
            }
            validated = validate_author_world_sync(payload)
            return AuthorWorldSync.from_dict(validated)

    def export_author_world_sync(
        self,
        exchange_dir: Path | str = DEFAULT_EXCHANGE_DIR,
        *,
        target_medium: str | None = None,
        runtime_auth_tier: str | None = None,
    ) -> tuple[AuthorWorldSync, Path]:
        sync = self.build_author_world_sync(
            target_medium=target_medium,
            runtime_auth_tier=runtime_auth_tier,
        )
        out_path = write_author_world_sync(exchange_dir, sync)
        self.body.write_json(
            WORLD_LAST_SYNC_PATH,
            {
                "path": str(out_path),
                "mind_id": sync.mind_id,
                "world_epoch": sync.world_epoch,
                "rules_version": sync.rules_version,
                "runtime_auth_tier": sync.channel_policy["runtime_auth_tier"],
                "target_medium": sync.commission["target_medium"],
                "ts": self.body.clock(),
            },
            WORLD_ACTOR,
            origin=WORLD_ORIGIN,
        )
        self.events.append(
            "world_exported",
            {
                "mind_id": sync.mind_id,
                "world_epoch": sync.world_epoch,
                "target_medium": sync.commission["target_medium"],
                "runtime_auth_tier": sync.channel_policy["runtime_auth_tier"],
            },
            WORLD_ACTOR,
            origin=WORLD_ORIGIN,
        )
        return sync, out_path

    def diagnostics(self) -> dict[str, Any]:
        """Compute Proposition B metrics aligned with ``metrics/spec.json``."""
        with self._lock:
            st = self.state()
            author = st["author"]
            env = st["environment"]
            baseline = author.get("baseline_state_vector") or DEFAULT_STATE_VECTOR
            current = author["state_vector"]
            l1_shift = sum(abs(float(current[d]) - float(baseline[d])) for d in AUTHOR_STATE_DIMENSIONS)
            # Composite Mind Delta (% vs static epoch-0 persona):
            # - State vector shift (up to 40 pts; 0.40 total L1 shift saturates)
            # - Lineage depth >= 2 (up to 25 pts)
            # - Blind-spot resolution (up to 15 pts)
            # - Carried-question progression (up to 10 pts)
            # - Grounded macro signals beyond baseline (up to 10 pts)
            sv_score = min(40.0, (l1_shift / 0.40) * 40.0)
            depth = int(st.get("lineage_depth", 0))
            depth_score = min(25.0, (depth / 2.0) * 25.0)
            resolved_cnt = len(author.get("resolved_blind_spots") or [])
            spot_score = min(15.0, resolved_cnt * 7.5)
            q_cnt = max(0, len(set(author.get("question_history") or [])) - 1)
            q_score = min(10.0, q_cnt * 5.0)
            sig_cnt = max(0, len(env.get("macro_signals") or []) - 1)
            sig_score = min(10.0, sig_cnt * 5.0)
            mind_delta_pct = round(min(100.0, sv_score + depth_score + spot_score + q_score + sig_score), 2)

            works = self.works_catalog()
            current_rev = int(env.get("causal_revision", 1))
            causal_breaks = sum(1 for w in works.values() if int(w.get("synced_causal_revision", 0)) != current_rev)
            last_cascade = st.get("last_cascade_stats") or {}
            cascade_pct = float(last_cascade.get("cascade_update_pct", 100.0))

            replay_report = replay_all(self.kernel)
            replay_ok_pct = (
                100.0
                if replay_report["log_chain_ok"] and not replay_report["failed"]
                else round(
                    100.0 * (replay_report["calls"] - len(replay_report["failed"])) / max(1, replay_report["calls"]),
                    2,
                )
            )
            return {
                "mind_id": self.mind_id,
                "world_epoch": int(st["world_epoch"]),
                "lineage_depth": depth,
                "min_lineage_depth_met": depth >= 2,
                "env_causal_revision": current_rev,
                "state_l1_shift": round(l1_shift, 4),
                "content.mind_delta_pct": mind_delta_pct,
                "content.causal_breaks": causal_breaks,
                "cascade_update_pct": cascade_pct,
                "runtime.replay_ok_pct": replay_ok_pct,
                "eligible_feedback_count": int(st.get("eligible_feedback_count", 0)),
                "observation_only_feedback_count": int(st.get("observation_only_feedback_count", 0)),
                "applied_feedback_count": int(st.get("applied_feedback_count", 0)),
                "works_count": len(works),
                "replay_report": replay_report,
            }
