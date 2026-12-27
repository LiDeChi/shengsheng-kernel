"""Comprehensive offline tests for Proposition B World-Author Engine,
Freestyle /environment/works bridge, WorkPackage v1 index, and Zero-Login CLI.

All tests use real temporary directories, real Kernel/Body/DualLayerHarness/WebKnowledgeProbe
instances, real loopback HTTP sockets, and real subprocess invocations.
"""

from __future__ import annotations

import base64
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all

from mind_harness import cli
from mind_harness.dual_harness import DeterministicFastModel, DeterministicSlowModel, DualLayerHarness
from mind_harness.schemas import (
    AUTHOR_STATE_DIMENSIONS,
    RUNTIME_AUTH_TIERS,
    SCHEMA_VERSION,
    VALID_MEDIA,
    FeedbackBatch,
    assert_no_secrets,
    read_author_world_sync,
    sha256_bytes,
    validate_author_world_sync,
    write_feedback_batch,
    write_work_package,
)
from mind_harness.web_probe import CorpusWebFetcher, WebKnowledgeProbe
from mind_harness.works_server import WorksBridge, make_works_server, write_works_link
from mind_harness.world_author import AuthorWorldEngine


# ---------------------------------------------------------------------------
# Exact mirror of Freestyle pangye-server.py:3286-3680 /environment/works validators
# ---------------------------------------------------------------------------

_FREESTYLE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_FREESTYLE_PATH = re.compile(r"[Mm][MmLlHhVvCcSsQqTtAaZz0-9.,+\- \t\r\n]{1,999}")
_FREESTYLE_STATUS = {"running", "paused", "interrupted", "failed", "ready", "waiting"}
_FREESTYLE_RANGES = {"x": (0, 800), "y": (0, 440), "gain": (0, 100), "offset": (0, 15), "tempo": (50, 160)}


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _w_text(value, limit=1400):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"bad text: {value!r}")
    value.encode("utf-8")
    return value


def _w_uuid(value):
    if not _FREESTYLE_UUID.fullmatch(_w_text(value, 36)):
        raise ValueError(f"bad uuid: {value!r}")
    return value


def _w_key(value):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", _w_text(value, 36)):
        raise ValueError(f"bad key: {value!r}")
    return value


def _w_number(value, low=0, high=2**53 - 1, *, decimal=False):
    if type(value) not in ((int, float) if decimal else (int,)) or not low <= value <= high:
        raise ValueError(f"bad number: {value!r}")
    return value


def _w_version(value):
    return _w_number(value, 1)


def _w_record(*, _nonnull=(), **fields):
    allowed = {name.rstrip("_") for name in fields}

    def project(value):
        if not isinstance(value, dict) or not allowed.issuperset(value):
            raise ValueError(f"unexpected keys: {set(value) - allowed if isinstance(value, dict) else type(value)}")
        result = {}
        for name, validate in fields.items():
            if name.endswith("_"):
                name = name[:-1]
                if name not in value or (value[name] is None and name not in _nonnull):
                    continue
            if name not in value:
                raise ValueError(f"missing key {name!r}")
            result[name] = validate(value[name])
        return result

    return project


def _w_list(validate, cap=256):
    def project(values):
        if not isinstance(values, list) or len(values) > cap:
            raise ValueError("bad list")
        return [validate(item) for item in values]

    return project


def _w_enum(choices):
    def check(value):
        if not isinstance(value, str) or value not in choices:
            raise ValueError(f"bad enum: {value!r}")
        return value

    return check


def _w_path(value):
    if not isinstance(value, str) or not _FREESTYLE_PATH.fullmatch(value):
        raise ValueError(f"bad path: {value!r}")
    if any(abs(float(v)) > 4096 for v in re.findall(r"[+-]?(?:\d+\.?\d*|\.\d+)", value)):
        raise ValueError("path coordinate > 4096")
    return value


def _w_fill(value):
    if type(value) is not bool:
        raise ValueError(f"bad bool: {value!r}")
    return value


def _w_wait_reason(value):
    if not _w_text(value).strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise ValueError("bad wait reason")
    return value


def _w_percent(value):
    return _w_number(value, 0, 100)


def _w_pitch(value):
    return _w_number(value, 0 if value == 0 else 36, 96)


def _w_meter(value):
    return _w_text(value) if isinstance(value, str) else _w_number(value, -1e9, 1e9, decimal=True)


def _w_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value):
        raise ValueError(f"bad code: {value!r}")
    return value


def _w_hex(size):
    def validate(value):
        if len(_w_text(value, size)) != size or not re.fullmatch(r"[a-f0-9]+", value):
            raise ValueError(f"bad hex({size}): {value!r}")
        return value

    return validate


def _w_wave(value):
    wave = _w_list(_w_percent, 96)(value)
    if len(wave) != 96:
        raise ValueError("wave length != 96")
    return wave


_WORK_INK = _w_enum({"ink", "muted", "blue", "green", "paper"})
_WORK_ART = _w_list(
    _w_record(
        d=_w_path,
        ink=_WORK_INK,
        width=lambda v: _w_number(v, 0, 12, decimal=True),
        fill=_w_fill,
        opacity=lambda v: _w_number(v, 0, 1, decimal=True),
    ),
    32,
)
_WORK_NOTES = _w_list(_w_record(pitch=_w_pitch, ms=lambda v: _w_number(v, 60, 1400)), 64)
_WORK_PAGE = dict(title=_w_text, text=_w_text, art=_WORK_ART, notes=_WORK_NOTES)
_WORK_STATUS = _w_enum(_FREESTYLE_STATUS)
_WORK_AUTHOR = _w_record(
    id=_w_uuid, name=_w_text, origin=_w_text, previous=_w_text, now=_w_text, works=_w_list(_w_uuid, 2048)
)
_WORK_SEASON = _w_record(
    limit=_w_number,
    used=_w_number,
    remaining=_w_number,
    commitment=_w_text,
    authors=_w_list(_WORK_AUTHOR, 2048),
    trial_=_w_fill,
    _nonnull=("trial",),
)
_WORK_SEQUEL = _w_record(
    source=_w_text,
    question=_w_text,
    decision=_w_text,
    expectation=_w_text,
    round=_w_version,
    shared=_w_list(_w_text),
    allowContinue=_w_fill,
)
_WORK_METHOD = dict(before=_w_text, after=_w_text, continuity=_w_text, method=_w_text)
_WORK_DRAFT = _w_record(work=_w_uuid, step=_w_version, reason=_w_wait_reason)
_WORK_LATER = _w_record(
    **_WORK_METHOD,
    id=_w_uuid,
    tool=_w_text,
    waiting=_w_fill,
    works=_w_list(_w_uuid, 2048),
    draft_=_WORK_DRAFT,
    _nonnull=("draft",),
)
_WORK_PROJECT = _w_record(
    id=_w_uuid,
    material=_w_text,
    status=_WORK_STATUS,
    stage=_w_text,
    error_=_w_code,
    world_=_w_record(**_WORK_PAGE),
    calls=_w_number,
    tokens=_w_number,
    model=_w_text,
    sequel_=_WORK_SEQUEL,
    lives=_w_list(
        _w_record(
            name=_w_text,
            path=_w_list(_w_text),
            motive_=_w_text,
            medium_=_w_text,
            work_=_w_uuid,
            later_=_WORK_LATER,
        )
    ),
)
_WORK_KIND = _w_record(
    authorId=_w_uuid,
    kind=_w_enum({"archive", "sound", "space", "ensemble"}),
    round=_w_number,
    invitation=_w_text,
    remaining_=_w_percent,
    _nonnull=("remaining",),
)
_WORK_SUMMARY = _w_record(
    id=_w_uuid,
    project=_w_uuid,
    author=_w_text,
    title=_w_text,
    medium=_w_text,
    version=_w_version,
    step=_w_number,
    abstract=_w_text,
    art=_WORK_ART,
    season_=_WORK_KIND,
)
_WORK_SHELF = dict(projects=_w_list(_WORK_PROJECT, 1024), works=_w_list(_WORK_SUMMARY, 2048), season_=_WORK_SEASON)
_WORK_PIECE = _w_record(
    id=_w_key,
    label=_w_text,
    x=lambda v: _w_number(v, *_FREESTYLE_RANGES["x"]),
    y=lambda v: _w_number(v, *_FREESTYLE_RANGES["y"]),
    radius=lambda v: _w_number(v, 12, 150),
    move=_w_fill,
    active=_w_fill,
    ink=_WORK_INK,
    art=_WORK_ART,
)
_WORK_BOARD = _w_record(
    mode=_w_enum({"relay", "veil", "balance"}),
    background=_WORK_ART,
    objects=_w_list(_WORK_PIECE),
    level=_w_percent,
    caption=_w_text,
    links=_w_list(_w_record(**{"from": _w_key}, to=_w_key, active=_w_fill)),
)
_WORK_SAMPLE = dict(id=_w_key, hash=_w_hex(64))
_WORK_CLOCK = dict(length=lambda v: _w_number(v, 1, 224000), rate=lambda v: _w_number(v, 16000, 16000))
_WORK_LAYER = _w_record(
    **_WORK_SAMPLE,
    label=_w_text,
    ink=_WORK_INK,
    gain=_w_percent,
    level=_w_percent,
    offset=lambda v: _w_number(v, *_FREESTYLE_RANGES["offset"]),
    wave=_w_wave,
    associated_=_w_key,
)
_WORK_SCORE = _w_record(
    **_WORK_CLOCK, tempo=lambda v: _w_number(v, *_FREESTYLE_RANGES["tempo"]), layers=_w_list(_WORK_LAYER, 4)
)
_WORK_PERFORMANCE = _w_record(
    instructions=_w_text,
    focus=_w_key,
    edition=_w_hex(16),
    board_=_WORK_BOARD,
    score_=_WORK_SCORE,
    effects=_w_list(_w_text),
)
_WORK_AUDIO = _w_record(
    **_WORK_CLOCK,
    edition=_w_hex(16),
    layers=_w_list(
        _w_record(**_WORK_SAMPLE, pcm=lambda v: _w_text(v, 4 * ((224000 * 2 + 2) // 3))),
        4,
    ),
)
_WORK_STATES = _w_list(_w_record(name=_w_text, value=_w_meter))
_WORK_READING = _w_record(
    work=_WORK_SUMMARY,
    latest=_w_version,
    versions=_w_list(_w_record(version=_w_version, change=_w_text)),
    scene=_w_record(**_WORK_PAGE, id=_w_key, actions=_w_list(_w_record(id=_w_key, label=_w_text), 6)),
    step=_w_number,
    last=_w_text,
    meters=_WORK_STATES,
    intent=_w_text,
    note_=_w_text,
    projectStatus=_WORK_STATUS,
    performance_=_WORK_PERFORMANCE,
)
_WORK_FRAME = _w_record(title=_w_text, action=_w_text, effect=_w_text, body=_w_text, states=_WORK_STATES)
_WORK_COMPARISON = _w_record(
    revision=_w_version,
    label=_w_text,
    summary=_w_text,
    frames=_w_list(_w_record(step=_w_version, left_=_WORK_FRAME, right_=_WORK_FRAME), 12),
)
_WORK_TRACE = _w_record(
    title=_w_text,
    material=_w_text,
    author=_w_text,
    motive=_w_text,
    medium=_w_text,
    why=_w_text,
    comparisons_=_w_list(_WORK_COMPARISON, 12),
    making_=_w_record(
        **_WORK_METHOD,
        decisions=_w_list(_w_text),
        trials=_w_list(
            _w_record(version=_w_version, change=_w_text, test=_w_text, observed=_w_text, decision=_w_text)
        ),
    ),
    sources=_w_list(_w_record(id=_w_text, text=_w_text)),
    drafts=_w_list(_w_record(**_WORK_PAGE, version=_w_version, stage=_w_text, observation=_w_text, change=_w_text)),
    growth=_w_list(
        _w_record(
            request=_w_text,
            decision=_w_text,
            rule=_w_text,
            before=_w_list(_w_text),
            after=_w_list(_w_text),
            effect=_w_text,
        )
    ),
    history=_w_list(_w_record(text=_w_text, kind=_w_text), 1024),
    receipts=_w_list(
        _w_record(
            role=_w_text,
            model=_w_text,
            tokens=_w_number,
            ms=lambda v: _w_number(v, decimal=True),
            error_=_w_code,
        ),
        1024,
    ),
)


def _validate_work_ids(items, minimum=1):
    ids = {item["id"] for item in items}
    if len(ids) < minimum or len(ids) != len(items):
        raise ValueError("invalid work ids")
    return ids


def _validate_freestyle_reading(data, body):
    result = _WORK_READING(data)
    work = result["work"]
    if (
        work["id"] != body["work"]
        or work["version"] != body.get("version", result["latest"])
        or work["version"] > result["latest"]
        or result["step"] <= body.get("step", -1)
    ):
        raise ValueError("reading step/version mismatch")
    kind = work.get("season", {}).get("kind")
    performance = result.get("performance")
    if kind in (None, "archive"):
        if performance or body["op"] in ("mix", "move", "tempo"):
            raise ValueError("archive cannot include performance")
        return result
    if not performance or body["op"] == "act" or any(result["scene"][k] for k in ("art", "notes", "actions")):
        raise ValueError("non-archive reading violated scene/performance contract")
    board, score = performance.get("board"), performance.get("score")
    if bool(board) != (kind != "sound") or bool(score) != (kind != "space"):
        raise ValueError("board/score presence disagrees with kind")
    pieces = _validate_work_ids(board["objects"]) if board else set()
    layers = _validate_work_ids(score["layers"], 2) if score else set()
    if (
        pieces & layers
        or performance["focus"] not in (pieces | layers)
        or (
            score
            and any(
                "associated" in layer and layer["associated"] not in pieces
                for layer in data["performance"]["score"]["layers"]
            )
        )
        or (board and any(link["from"] not in pieces or link["to"] not in pieces for link in board["links"]))
        or (body["op"] == "move" and body["object"] not in pieces)
        or (body["op"] == "mix" and body["object"] not in layers)
        or (body["op"] == "tempo" and not score)
    ):
        raise ValueError("board/score association or focus check failed")
    return result


def _validate_freestyle_audio(data, token):
    result = _WORK_AUDIO(data)
    _validate_work_ids(result["layers"], 2)
    for layer in result["layers"]:
        raw = base64.b64decode(layer["pcm"], validate=True)
        if (
            len(raw) != result["length"] * 2
            or base64.b64encode(raw).decode("ascii") != layer["pcm"]
            or hashlib.sha256(raw).hexdigest() != layer["hash"]
            or (token and token.encode("ascii") in raw.lower())
        ):
            raise ValueError("audio PCM verification failed")
    return result


def _make_sample_work_package(
    exchange_dir: Path,
    *,
    mind_id: str,
    author_id: str,
    medium: str,
    title: str,
    parent_work_id: str | None = None,
) -> tuple[str, dict]:
    work_id = str(uuid.uuid4())
    pkg_dir = exchange_dir / "works" / f"{work_id}_v1"
    assets_dir = pkg_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    role_map = {
        "article": ("cover_900x383", "assets/cover.svg", "image/svg+xml", b"<svg viewBox='0 0 900 383'></svg>"),
        "game": ("playable_html", "assets/stage.html", "text/html", b"<!doctype html><main>stage</main>"),
        "music": ("score_svg", "assets/score.svg", "image/svg+xml", b"<svg viewBox='0 0 600 200'></svg>"),
        "film": ("storyboard_png", "assets/board.svg", "image/svg+xml", b"<svg viewBox='0 0 640 360'></svg>"),
    }
    role, rel_path, mime, raw_bytes = role_map[medium]
    (pkg_dir / rel_path).write_bytes(raw_bytes)
    form_tag = "documentary" if medium == "article" else f"{medium}_draft"
    primary_sources = [
        {"title": "Primary Municipal Archive 2026", "url": "https://archive.example.org/p1"},
        {"title": "Independent Field Survey 2026", "url": "https://fieldnotes.example.org/p2"},
    ]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "work_id": work_id,
        "edition": 1,
        "commission_id": f"comm-{medium}-1",
        "mind_id": mind_id,
        "author_id": author_id,
        "env_id": "env-epoch-1",
        "medium": medium,
        "title": title,
        "subtitle": f"{medium} edition",
        "abstract": f"Abstract for {title} ({medium})",
        "form_tag": form_tag,
        "lineage": {
            "parent_work_id": parent_work_id,
            "carried_from": "baseline question",
            "growth_delta": {"creative_drive": 0.08},
            "remaining_question": f"How does {medium} hold lived tension?",
        },
        "primary_sources": primary_sources,
        "assets": [
            {
                "asset_id": f"asset-{medium}-1",
                "role": role,
                "rel_path": rel_path,
                "mime": mime,
                "sha256": sha256_bytes(raw_bytes),
                "bytes": len(raw_bytes),
                "rights_basis": "original_code",
                "ai_disclosure_required": False,
                "provenance": {
                    "provider": "local_deterministic_synth",
                    "model": "deterministic-v1",
                    "credits_used": 0,
                },
            }
        ],
        "quality_probes": {"deadlock_rate": 0.0, "tti_ms": 120.0, "style_escapes": 0},
        "safety": {"mode": "draft", "approval_required": True, "secret_scan_ok": True},
    }
    write_work_package(exchange_dir, payload, verify_files=True)
    return work_id, payload


class TestAuthorWorldEvolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.body_dir = self.root / "body"
        self.exchange_dir = self.root / "exchange"
        self.kernel = Kernel(self.body_dir, EchoModel())
        self.kernel.init()
        self.harness = DualLayerHarness(
            self.kernel,
            fast_model=DeterministicFastModel(),
            slow_model=DeterministicSlowModel(),
        )
        self.probe = WebKnowledgeProbe(self.kernel.body, self.kernel.events, fetcher=CorpusWebFetcher())
        self.engine = AuthorWorldEngine(self.kernel, harness=self.harness, web_probe=self.probe)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_generation_lineage_evolution_and_replay(self) -> None:
        initial = self.engine.state()
        sv0 = dict(initial["author"]["state_vector"])
        q0 = initial["author"]["carried_question"]
        author_id = initial["author"]["author_id"]
        work_a = str(uuid.uuid4())

        # Generation 1: probe evidence + macro signal + eligible feedback
        fb1 = FeedbackBatch(
            "gen1",
            [
                {
                    "schema_version": "1.0",
                    "event_id": "fb-gen1-1",
                    "ts": 1700000100,
                    "work_id": work_a,
                    "author_id": author_id,
                    "source_kind": "social_analytics",
                    "provenance": "creator_csv_import",
                    "window": "T+24h",
                    "sample_n": 18,
                    "eligibility": "ELIGIBLE",
                    "metrics": {"completion_rate": 0.81, "resonance_rate": 0.72, "share_rate": None},
                    "qualitative_clusters": ["ai_fatigue", "household_cost", "resonated"],
                }
            ],
        )
        res1 = self.engine.evolve(
            feedback_batch=fb1,
            probe_queries=["cold-chain crisis logistics"],
            macro_signals=["冬季停电演练与社区冷链保供压力上升"],
            target_medium="game",
        )
        self.assertTrue(res1["evolved"])
        self.assertEqual(res1["world_epoch"], 1)
        self.assertEqual(res1["lineage_depth"], 1)
        self.assertEqual(res1["commission"]["target_medium"], "game")
        self.assertGreater(len(res1["probe_records"]), 0)

        # Verify probed blobs exist and match sha256 inside Body
        for sig in res1["environment"]["macro_signals"]:
            for src in sig["verified_sources"]:
                raw = self.kernel.body.blob_get(src["sha256"], "test", origin="env")
                self.assertEqual(hashlib.sha256(raw).hexdigest(), src["sha256"])

        # Generation 2: craft acoustics probe + second eligible batch
        work_b = str(uuid.uuid4())
        fb2 = FeedbackBatch(
            "gen2",
            [
                {
                    "schema_version": "1.0",
                    "event_id": "fb-gen2-1",
                    "ts": 1700000200,
                    "work_id": work_b,
                    "author_id": author_id,
                    "source_kind": "freestyle_stage",
                    "provenance": "app_pocket_stage",
                    "window": "session",
                    "sample_n": 11,
                    "eligibility": "ELIGIBLE",
                    "metrics": {"completion_rate": 0.88, "replay_rate": 0.45, "friction_rate": None},
                    "qualitative_clusters": ["playable", "craft", "skeptic_verify"],
                }
            ],
        )
        res2 = self.engine.evolve(
            feedback_batch=fb2,
            probe_queries=["timber dougong acoustics"],
            space_patch={"causal_anchors": {"grid_status": "curtailed", "season_motif": "rain_echo"}},
            target_medium="music",
            parent_work_id=work_a,
        )
        self.assertTrue(res2["evolved"])
        self.assertEqual(res2["world_epoch"], 2)
        self.assertGreaterEqual(res2["lineage_depth"], 2)

        # Generation 3: film commission
        res3 = self.engine.evolve(
            macro_signals=["自动化疲劳下的手工微物回潮田野记录"],
            probe_queries=["automation fatigue craft revival"],
            target_medium="film",
            parent_work_id=work_b,
        )
        self.assertEqual(res3["world_epoch"], 3)
        self.assertGreaterEqual(res3["lineage_depth"], 3)

        sv3 = res3["author"]["state_vector"]
        for dim in AUTHOR_STATE_DIMENSIONS:
            self.assertGreaterEqual(sv3[dim], 0.0)
            self.assertLessEqual(sv3[dim], 1.0)
        self.assertNotEqual(sv3, sv0)
        self.assertNotEqual(res3["author"]["carried_question"], q0)

        diag = self.engine.diagnostics()
        self.assertTrue(diag["min_lineage_depth_met"])
        self.assertGreaterEqual(diag["lineage_depth"], 2)
        self.assertGreaterEqual(diag["content.mind_delta_pct"], 50.0)
        self.assertEqual(diag["content.causal_breaks"], 0)
        self.assertEqual(diag["runtime.replay_ok_pct"], 100.0)

        # Also run a Fast + Slow harness wake and confirm replay_all stays 100% green
        self.harness.fast_turn("请对照当前冷链与手工声学证据给出书案笔记")
        self.harness.wake_slow(reason="post_world_evolution_check")
        replay_report = replay_all(self.kernel)
        self.assertTrue(replay_report["log_chain_ok"])
        self.assertEqual(replay_report["failed"], [])
        self.assertGreaterEqual(replay_report["calls"], 2)

        lineage = self.engine.read_lineage()
        self.assertEqual(len(lineage), 3)
        self.assertEqual(lineage[1]["parent_work_id"], work_a)
        self.assertEqual(lineage[2]["parent_work_id"], work_b)

    def test_sample_n_below_5_honesty_gate_and_null_metrics(self) -> None:
        before = self.engine.state()
        sv_before = dict(before["author"]["state_vector"])
        spots_before = list(before["author"]["blind_spots"])
        q_before = before["author"]["carried_question"]
        author_id = before["author"]["author_id"]

        small_batch = FeedbackBatch(
            "tiny-sample",
            [
                {
                    "schema_version": "1.0",
                    "event_id": "fb-small-1",
                    "ts": 1700000300,
                    "work_id": str(uuid.uuid4()),
                    "author_id": author_id,
                    "source_kind": "social_analytics",
                    "provenance": "api_public",
                    "window": "T+24h",
                    "sample_n": 3,
                    "eligibility": "OBSERVATION_ONLY",
                    "metrics": {"completion_rate": None, "avg_dwell_s": None, "clicks": 3},
                    "qualitative_clusters": ["ai_fatigue", "pacing_slow", "household_anxiety"],
                }
            ],
        )

        # Ingest + attempt evolve with ONLY sample_n < 5 feedback
        outcome = self.engine.evolve(feedback_batch=small_batch)
        self.assertFalse(outcome["evolved"])
        self.assertTrue(outcome["observation_only_guard_triggered"])
        self.assertEqual(outcome["eligible_applied"], 0)
        self.assertEqual(outcome["ingest_report"]["observation_only_count"], 1)
        self.assertEqual(outcome["ingest_report"]["eligible_count"], 0)
        self.assertEqual(outcome["ingest_report"]["preserved_null_metrics"]["fb-small-1"], ["avg_dwell_s", "completion_rate"])

        after = self.engine.state()
        self.assertEqual(after["author"]["state_vector"], sv_before)
        self.assertEqual(after["author"]["blind_spots"], spots_before)
        self.assertEqual(after["author"]["carried_question"], q_before)
        self.assertEqual(after["world_epoch"], 0)

        # Verify persisted ledger preserves None (null) verbatim and marks OBSERVATION_ONLY
        ledger = self.engine.read_feedback_ledger()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["gate_status"], "OBSERVATION_ONLY")
        self.assertFalse(ledger[0]["applied_to_beliefs"])
        self.assertEqual(ledger[0]["skipped_reason"], "sample_n_below_threshold")
        self.assertIsNone(ledger[0]["event"]["metrics"]["completion_rate"])
        self.assertIsNone(ledger[0]["event"]["metrics"]["avg_dwell_s"])
        self.assertEqual(ledger[0]["event"]["metrics"]["clicks"], 3)

        # Duplicate ingestion is idempotent
        dup = self.engine.ingest_feedback_batch(small_batch)
        self.assertEqual(dup["duplicate_count"], 1)
        self.assertEqual(dup["observation_only_count"], 0)

        # Now ingest ELIGIBLE batch (sample_n >= 5) that ALSO contains a null metric
        eligible_batch = FeedbackBatch(
            "eligible-sample",
            [
                {
                    "schema_version": "1.0",
                    "event_id": "fb-elig-1",
                    "ts": 1700000400,
                    "work_id": str(uuid.uuid4()),
                    "author_id": author_id,
                    "source_kind": "freestyle_stage",
                    "provenance": "desk_30s_window",
                    "window": "session",
                    "sample_n": 9,
                    "eligibility": "ELIGIBLE",
                    "metrics": {"completion_rate": 0.85, "share_rate": None},
                    "qualitative_clusters": ["resonated", "playable"],
                }
            ],
        )
        evolved = self.engine.evolve(feedback_batch=eligible_batch)
        self.assertTrue(evolved["evolved"])
        self.assertEqual(evolved["eligible_applied"], 1)
        self.assertNotEqual(evolved["author"]["state_vector"], sv_before)
        ledger2 = self.engine.read_feedback_ledger()
        self.assertEqual(len(ledger2), 2)
        self.assertEqual(ledger2[1]["gate_status"], "ELIGIBLE")
        self.assertIsNone(ledger2[1]["event"]["metrics"]["share_rate"])

    def test_causal_cascade_updates_across_tracked_works(self) -> None:
        author_id = self.engine.state()["author"]["author_id"]
        w1 = self.engine.register_work(
            {"work_id": str(uuid.uuid4()), "medium": "article", "title": "停电前夜的账本", "author_id": author_id}
        )
        w2 = self.engine.register_work(
            {"work_id": str(uuid.uuid4()), "medium": "game", "title": "配电室调度台", "author_id": author_id}
        )
        w3 = self.engine.register_work(
            {"work_id": str(uuid.uuid4()), "medium": "music", "title": "雨声与木构共振", "author_id": author_id}
        )
        self.assertEqual(len(self.engine.works_catalog()), 3)

        res = self.engine.evolve(
            macro_signals=["全市进入阶段性限电与社区互助排班"],
            space_patch={
                "ambient": "backup_generator_hum",
                "causal_anchors": {"grid_status": "curtailed", "supply_mood": "mutual_aid"},
            },
            constraint_patch={"max_credits_per_work": 10},
        )
        cascade = res["cascade"]
        self.assertEqual(cascade["causal_breaks"], 0)
        self.assertEqual(cascade["cascade_update_pct"], 100.0)
        self.assertEqual(cascade["total_targets"], 5)  # author + commission + 3 works

        new_rev = res["environment"]["causal_revision"]
        catalog = self.engine.works_catalog()
        for wid in (w1["work_id"], w2["work_id"], w3["work_id"]):
            self.assertEqual(catalog[wid]["synced_causal_revision"], new_rev)
            self.assertEqual(catalog[wid]["active_anchors"]["grid_status"], "curtailed")
            self.assertEqual(catalog[wid]["active_anchors"]["supply_mood"], "mutual_aid")
            self.assertGreaterEqual(len(catalog[wid]["cascade_history"]), 1)

        # Commission hard_constraints also reflect the cascaded revision and anchors
        constraints_blob = " ".join(res["commission"]["hard_constraints"])
        self.assertIn(f"env_causal_revision={new_rev}", constraints_blob)
        self.assertIn("grid_status=curtailed", constraints_blob)

    def test_export_author_world_sync_all_four_media(self) -> None:
        self.engine.evolve(probe_queries=["cold-chain logistics"])
        for medium in VALID_MEDIA:
            sync, out_path = self.engine.export_author_world_sync(
                self.exchange_dir,
                target_medium=medium,
                runtime_auth_tier="offline_ready",
            )
            self.assertTrue(out_path.is_file())
            loaded = read_author_world_sync(out_path)
            validated = validate_author_world_sync(loaded.to_dict())
            self.assertEqual(validated["commission"]["target_medium"], medium)
            self.assertEqual(validated["channel_policy"]["runtime_auth_tier"], "offline_ready")
            self.assertEqual(loaded.mind_id, sync.mind_id)
            assert_no_secrets(validated)


class TestFreestyleWorksServerBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.body_dir = self.root / "body"
        self.exchange_dir = self.root / "exchange"
        self.kernel = Kernel(self.body_dir, EchoModel())
        self.kernel.init()
        self.engine = AuthorWorldEngine(self.kernel)
        self.engine.evolve(probe_queries=["cold-chain logistics"])

        mind_id = self.engine.mind_id
        author_id = self.engine.state()["author"]["author_id"]
        self.work_ids: dict[str, str] = {}
        parent = None
        for medium, title in (
            ("article", "冷链夜班手记"),
            ("game", "配电台交互演练"),
            ("music", "木构雨声四声部"),
            ("film", "雨夜巷口短片分镜"),
        ):
            wid, _ = _make_sample_work_package(
                self.exchange_dir,
                mind_id=mind_id,
                author_id=author_id,
                medium=medium,
                title=title,
                parent_work_id=parent,
            )
            self.work_ids[medium] = wid
            parent = wid

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _http_json(
        self,
        port: int,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = dict(headers or {})
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request(method, path, raw_body, req_headers)
            with conn.getresponse() as resp:
                code = resp.status
                raw = resp.read()
        return code, json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)

    def test_zero_login_works_bridge_and_all_freestyle_contracts(self) -> None:
        server = make_works_server(self.engine, exchange_dir=self.exchange_dir, port=0, require_token=False)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        owner = "a" * 32
        try:
            # 1. Zero-login GET endpoints (no Authorization header, no account)
            code, status = self._http_json(port, "GET", "/status")
            self.assertEqual(code, 200)
            self.assertTrue(status["ok"])
            self.assertTrue(status["zero_login"])
            self.assertEqual(status["packages_count"], 4)

            code, world = self._http_json(port, "GET", "/world/current")
            self.assertEqual(code, 200)
            validate_author_world_sync(world)

            code, pkgs = self._http_json(port, "GET", "/works/packages")
            self.assertEqual(code, 200)
            self.assertEqual(len(pkgs["packages"]), 4)

            code, one_pkg = self._http_json(port, "GET", f"/works/packages/{self.work_ids['game']}?edition=1")
            self.assertEqual(code, 200)
            self.assertEqual(one_pkg["work_id"], self.work_ids["game"])

            # 2. POST /environment/works list -> exact WORK_SHELF + WORK_SEASON + WORK_AUTHOR
            code, shelf = self._http_json(port, "POST", "/environment/works", {"op": "list"})
            self.assertEqual(code, 200)
            validated_shelf = _w_record(**_WORK_SHELF)(shelf)
            self.assertEqual(len(validated_shelf["works"]), 4)
            self.assertEqual(len(validated_shelf["season"]["authors"]), 1)

            # 3. archive (article): open -> act -> restart
            art_id = self.work_ids["article"]
            req_open = {"op": "open", "work": art_id, "owner": owner}
            code, reading = self._http_json(port, "POST", "/environment/works", req_open)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(reading, req_open)
            self.assertNotIn("performance", reading)

            act_req_id = str(uuid.uuid4())
            req_act = {
                "op": "act",
                "id": act_req_id,
                "work": art_id,
                "version": 1,
                "step": reading["step"],
                "action": "probe_source",
                "owner": owner,
            }
            code, r_act = self._http_json(port, "POST", "/environment/works", req_act)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_act, req_act)
            self.assertEqual(r_act["step"], reading["step"] + 1)

            # Idempotent retry returns same result; conflicting payload with same id returns 409
            code_retry, r_retry = self._http_json(port, "POST", "/environment/works", req_act)
            self.assertEqual(code_retry, 200)
            self.assertEqual(r_retry, r_act)
            code_conflict, err_conflict = self._http_json(
                port,
                "POST",
                "/environment/works",
                {**req_act, "action": "shift_lens"},
            )
            self.assertEqual(code_conflict, 409)
            self.assertEqual(err_conflict["error"], "REQUEST_CONFLICT")

            req_restart = {
                "op": "restart",
                "id": str(uuid.uuid4()),
                "work": art_id,
                "version": 1,
                "step": r_act["step"],
                "owner": owner,
            }
            code, r_restart = self._http_json(port, "POST", "/environment/works", req_restart)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_restart, req_restart)

            # 4. space (game): open -> move
            game_id = self.work_ids["game"]
            req_g_open = {"op": "open", "work": game_id, "owner": owner}
            code, r_g_open = self._http_json(port, "POST", "/environment/works", req_g_open)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_g_open, req_g_open)
            self.assertIn("board", r_g_open["performance"])
            self.assertNotIn("score", r_g_open["performance"])

            req_move = {
                "op": "move",
                "id": str(uuid.uuid4()),
                "work": game_id,
                "version": 1,
                "step": r_g_open["step"],
                "object": "node_anchor",
                "x": 360,
                "y": 180,
                "owner": owner,
            }
            code, r_move = self._http_json(port, "POST", "/environment/works", req_move)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_move, req_move)

            # 5. sound (music): open -> mix -> tempo -> audio
            music_id = self.work_ids["music"]
            req_m_open = {"op": "open", "work": music_id, "owner": owner}
            code, r_m_open = self._http_json(port, "POST", "/environment/works", req_m_open)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_m_open, req_m_open)
            self.assertIn("score", r_m_open["performance"])
            self.assertNotIn("board", r_m_open["performance"])

            req_mix = {
                "op": "mix",
                "id": str(uuid.uuid4()),
                "work": music_id,
                "version": 1,
                "step": r_m_open["step"],
                "object": "layer_pulse",
                "gain": 84,
                "offset": 3,
                "owner": owner,
            }
            code, r_mix = self._http_json(port, "POST", "/environment/works", req_mix)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_mix, req_mix)

            req_tempo = {
                "op": "tempo",
                "id": str(uuid.uuid4()),
                "work": music_id,
                "version": 1,
                "step": r_mix["step"],
                "tempo": 112,
                "owner": owner,
            }
            code, r_tempo = self._http_json(port, "POST", "/environment/works", req_tempo)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_tempo, req_tempo)

            code, r_audio = self._http_json(
                port, "POST", "/environment/works", {"op": "audio", "work": music_id, "version": 1, "owner": owner}
            )
            self.assertEqual(code, 200)
            _validate_freestyle_audio(r_audio, server.token)

            # 6. ensemble (film): open -> move -> mix -> audio -> trace
            film_id = self.work_ids["film"]
            req_f_open = {"op": "open", "work": film_id, "owner": owner}
            code, r_f_open = self._http_json(port, "POST", "/environment/works", req_f_open)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_f_open, req_f_open)
            self.assertIn("board", r_f_open["performance"])
            self.assertIn("score", r_f_open["performance"])

            req_f_mix = {
                "op": "mix",
                "id": str(uuid.uuid4()),
                "work": film_id,
                "version": 1,
                "step": r_f_open["step"],
                "object": "layer_drone",
                "gain": 66,
                "offset": 1,
                "owner": owner,
            }
            code, r_f_mix = self._http_json(port, "POST", "/environment/works", req_f_mix)
            self.assertEqual(code, 200)
            _validate_freestyle_reading(r_f_mix, req_f_mix)

            code, r_trace = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "trace", "work": film_id, "version": 1, "object": "node_anchor", "owner": owner},
            )
            self.assertEqual(code, 200)
            _WORK_TRACE(r_trace)

            # 7. Lifecycle ops: start -> pause -> resume -> continue -> revise -> inspect -> retake
            code, r_start = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "start", "id": str(uuid.uuid4()), "material": "制作一部可玩冷链调度游戏", "owner": owner},
            )
            self.assertEqual(code, 200)
            _w_record(**_WORK_SHELF, project=_w_uuid)(r_start)
            proj_id = r_start["project"]

            for op_name in ("pause", "resume"):
                code, r_pr = self._http_json(
                    port,
                    "POST",
                    "/environment/works",
                    {"op": op_name, "id": str(uuid.uuid4()), "project": proj_id, "owner": owner},
                )
                self.assertEqual(code, 200)
                _w_record(**_WORK_SHELF, project=_w_uuid)(r_pr)

            code, r_cont = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "continue", "id": str(uuid.uuid4()), "project": proj_id, "material": "续作配乐声景", "owner": owner},
            )
            self.assertEqual(code, 200)
            _w_record(**_WORK_SHELF, project=_w_uuid)(r_cont)

            code, r_rev = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "revise", "id": str(uuid.uuid4()), "work": art_id, "version": 1, "message": "补充一线访谈细节", "owner": owner},
            )
            self.assertEqual(code, 200)
            _w_record(**_WORK_SHELF, project=_w_uuid)(r_rev)

            code, r_ins = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "inspect", "id": str(uuid.uuid4()), "work": art_id, "version": 2, "owner": owner},
            )
            self.assertEqual(code, 200)
            _w_record(**_WORK_SHELF, project=_w_uuid)(r_ins)

            code, r_ret = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "retake", "id": str(uuid.uuid4()), "work": art_id, "step": 1, "owner": owner},
            )
            self.assertEqual(code, 200)
            _w_record(**_WORK_SHELF, project=_w_uuid)(r_ret)
        finally:
            server.shutdown()
            server.server_close()

    def test_token_mode_and_0600_link_file_without_leak(self) -> None:
        server = make_works_server(self.engine, exchange_dir=self.exchange_dir, port=0, require_token=True)
        port = server.server_address[1]
        link_file = self.root / "works.link.json"
        write_works_link(link_file, port, server.token)

        info = os.stat(link_file)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        link_data = json.loads(link_file.read_text(encoding="utf-8"))
        self.assertEqual(link_data["environment"], "freestyle")
        self.assertEqual(link_data["port"], port)
        self.assertIn("works", link_data["capabilities"])

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code_unauth, err_unauth = self._http_json(port, "POST", "/environment/works", {"op": "list"})
            self.assertEqual(code_unauth, 403)
            self.assertEqual(err_unauth["error"], "UNAUTHORIZED")

            code_ok, shelf = self._http_json(
                port,
                "POST",
                "/environment/works",
                {"op": "list"},
                headers={"Authorization": f"Bearer {server.token}"},
            )
            self.assertEqual(code_ok, 200)
            _w_record(**_WORK_SHELF)(shelf)
            self.assertNotIn(server.token.lower(), json.dumps(shelf, ensure_ascii=False).lower())
        finally:
            server.shutdown()
            server.server_close()


class TestMindHarnessCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.body_dir = self.root / "body"
        self.exchange_dir = self.root / "exchange"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_login_three_tier_fallback_and_secret_safety(self) -> None:
        # Tier 1: local_cli (real executable shim in temp PATH)
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        codex_bin = fake_bin / "codex"
        codex_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(codex_bin, 0o755)

        buf1 = io.StringIO()
        rc1 = cli.main(
            ["status", "--body", str(self.body_dir), "--exchange-dir", str(self.exchange_dir)],
            env={"PATH": str(fake_bin)},
            stdout=buf1,
        )
        self.assertEqual(rc1, 0)
        out1 = json.loads(buf1.getvalue())
        self.assertEqual(out1["runtime_auth_tier"], "local_cli")
        self.assertIn("codex", out1["auth_probe"]["local_cli_bins"])

        # Tier 2: byok (no local CLI in PATH, API key present; secret value must NEVER leak)
        fake_secret = "sk-proj-TestByokSecretValueNeverLeak9876543210"
        buf2 = io.StringIO()
        rc2 = cli.main(
            ["status", "--body", str(self.body_dir), "--exchange-dir", str(self.exchange_dir)],
            env={"PATH": "", "OPENAI_API_KEY": fake_secret},
            stdout=buf2,
        )
        self.assertEqual(rc2, 0)
        raw2 = buf2.getvalue()
        self.assertNotIn(fake_secret, raw2)
        out2 = json.loads(raw2)
        self.assertEqual(out2["runtime_auth_tier"], "byok")
        self.assertEqual(out2["auth_probe"]["byok_vars_present"], ["OPENAI_API_KEY"])

        # Tier 3: offline_ready (no local CLI, no API key — still zero-login ready, exit 0)
        buf3 = io.StringIO()
        rc3 = cli.main(
            ["status", "--body", str(self.body_dir), "--exchange-dir", str(self.exchange_dir)],
            env={"PATH": ""},
            stdout=buf3,
        )
        self.assertEqual(rc3, 0)
        out3 = json.loads(buf3.getvalue())
        self.assertEqual(out3["runtime_auth_tier"], "offline_ready")
        self.assertTrue(out3["zero_login_ready"])
        self.assertTrue(out3["ok"])

    def test_cli_subprocess_closed_loop(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        clean_env = {
            **os.environ,
            "PATH": os.environ.get("PATH", ""),
            "SHENGSHENG_API_KEY": "",
            "OPENAI_API_KEY": "",
            "GEMINI_API_KEY": "",
            "LLM_API_KEY": "",
        }

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-m", "mind_harness", *args],
                cwd=str(repo_root),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"CLI failed: {proc.stderr}\n{proc.stdout}")
            return json.loads(proc.stdout)

        # 1. Non-blocking initial status
        st0 = run_cli("status", "--body", str(self.body_dir), "--exchange-dir", str(self.exchange_dir))
        self.assertTrue(st0["ok"])
        self.assertIn(st0["runtime_auth_tier"], RUNTIME_AUTH_TIERS)
        self.assertFalse(st0["body_initialized"])

        # 2. Epoch 1: evolve-world with probe + signal + space-patch + export
        ev1 = run_cli(
            "evolve-world",
            "--body",
            str(self.body_dir),
            "--exchange-dir",
            str(self.exchange_dir),
            "--probe-query",
            "cold-chain logistics",
            "--signal",
            "冬季冷链与电力保供演练压力上升",
            "--space-patch",
            json.dumps({"causal_anchors": {"grid_status": "curtailed"}}, ensure_ascii=False),
            "--medium",
            "game",
            "--export",
        )
        self.assertTrue(ev1["ok"])
        self.assertEqual(ev1["world_epoch"], 1)
        self.assertEqual(ev1["commission"]["target_medium"], "game")
        self.assertTrue(Path(ev1["exported_path"]).is_file())
        author_id = ev1["author"]["author_id"]

        # 3. Write mixed FeedbackBatch v1 (1 OBSERVATION_ONLY sample_n=2 + 1 ELIGIBLE sample_n=10)
        fb_path = write_feedback_batch(
            self.exchange_dir,
            FeedbackBatch(
                "cli-batch-1",
                [
                    {
                        "schema_version": "1.0",
                        "event_id": "cli-obs-1",
                        "ts": 1700001000,
                        "work_id": str(uuid.uuid4()),
                        "author_id": author_id,
                        "source_kind": "social_analytics",
                        "provenance": "api_public",
                        "window": "T+24h",
                        "sample_n": 2,
                        "eligibility": "OBSERVATION_ONLY",
                        "metrics": {"completion_rate": None, "clicks": 2},
                        "qualitative_clusters": ["pacing_slow"],
                    },
                    {
                        "schema_version": "1.0",
                        "event_id": "cli-elig-1",
                        "ts": 1700001100,
                        "work_id": str(uuid.uuid4()),
                        "author_id": author_id,
                        "source_kind": "freestyle_stage",
                        "provenance": "app_pocket_stage",
                        "window": "session",
                        "sample_n": 10,
                        "eligibility": "ELIGIBLE",
                        "metrics": {"completion_rate": 0.84, "resonance_rate": 0.78, "share_rate": None},
                        "qualitative_clusters": ["playable", "resonated"],
                    },
                ],
            ),
        )

        # 4. Epoch 2: ingest-feedback + --evolve + --export
        ing = run_cli(
            "ingest-feedback",
            "--body",
            str(self.body_dir),
            "--exchange-dir",
            str(self.exchange_dir),
            "--file",
            str(fb_path),
            "--evolve",
            "--export",
            "--medium",
            "film",
        )
        self.assertTrue(ing["ok"])
        self.assertEqual(ing["eligible_count"], 1)
        self.assertEqual(ing["observation_only_count"], 1)
        self.assertEqual(ing["evolved"]["world_epoch"], 2)
        self.assertGreaterEqual(ing["evolved"]["lineage_depth"], 2)
        self.assertTrue(Path(ing["exported_path"]).is_file())

        # 5. export-world explicitly for music
        exp = run_cli(
            "export-world",
            "--body",
            str(self.body_dir),
            "--exchange-dir",
            str(self.exchange_dir),
            "--medium",
            "music",
        )
        self.assertTrue(exp["ok"])
        self.assertEqual(exp["target_medium"], "music")
        sync = read_author_world_sync(exp["path"])
        self.assertEqual(sync.world_epoch, 2)
        self.assertEqual(sync.commission["target_medium"], "music")

        # 6. Final status confirms min_lineage_depth >= 2 & replay_all 100%
        st_final = run_cli("status", "--body", str(self.body_dir), "--exchange-dir", str(self.exchange_dir))
        self.assertTrue(st_final["body_initialized"])
        self.assertEqual(st_final["world_epoch"], 2)
        self.assertTrue(st_final["proposition_b_metrics"]["min_lineage_depth_met"])
        self.assertEqual(st_final["proposition_b_metrics"]["content.causal_breaks"], 0)
        self.assertTrue(st_final["replay_report"]["log_chain_ok"])
        self.assertEqual(st_final["replay_report"]["failed"], [])


if __name__ == "__main__":
    unittest.main()
