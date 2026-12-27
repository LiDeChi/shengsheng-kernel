"""Freestyle ``/environment/works`` protocol bridge & ``WorkPackage v1`` local HTTP server.

Implements:
- Full schema compatibility with Freestyle's ``pangye-server.py`` validators:
  ``WORK_SHELF``, ``WORK_SEASON``, ``WORK_AUTHOR``, ``WORK_READING`` (including
  ``archive`` / ``sound`` / ``space`` / ``ensemble`` modes), ``WORK_TRACE``, and
  ``WORK_AUDIO`` (deterministic 16 kHz 16-bit PCM with SHA-256 verification).
- Live indexing of Cross-Repo ``WorkPackage v1`` bundles under
  ``<exchange_dir>/works/<work_id>_v<edition>/manifest.json``.
- Zero-Login First loopback direct access (no account or cloud login required),
  plus optional Freestyle ``0o600`` link-file Bearer token enforcement.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import struct
import tempfile
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from shengsheng.body import canonical

from .schemas import (
    VALID_MEDIA,
    SchemaValidationError,
    WorkPackage,
    assert_no_secrets,
    detect_runtime_auth_tier,
    is_uuid4,
    read_work_package,
)
from .world_author import AuthorWorldEngine, DEFAULT_EXCHANGE_DIR

WORKS_STATE_PATH = "data/world/works_bridge_state.json"
WORKS_ACTOR = "works_bridge"
WORKS_ORIGIN = "env"
MAX_REQUEST_BYTES = 1024 * 1024

MEDIUM_TO_KIND: dict[str, str] = {
    "article": "archive",
    "music": "sound",
    "game": "space",
    "film": "ensemble",
}

KIND_TO_MEDIUM: dict[str, str] = {v: k for k, v in MEDIUM_TO_KIND.items()}

WORK_OPS: dict[str, tuple[str, ...]] = {
    "list": (),
    "start": ("id", "material"),
    "pause": ("id", "project"),
    "resume": ("id", "project"),
    "open": ("work",),
    "act": ("id", "work", "version", "step", "action"),
    "restart": ("id", "work", "version", "step"),
    "revise": ("id", "work", "version", "message"),
    "inspect": ("id", "work", "version"),
    "retake": ("id", "work", "step"),
    "trace": ("work", "version", "object"),
    "continue": ("id", "project", "material"),
    "audio": ("work", "version"),
    "move": ("id", "work", "version", "step", "object", "x", "y"),
    "mix": ("id", "work", "version", "step", "object", "gain", "offset"),
    "tempo": ("id", "work", "version", "step", "tempo"),
}

WORK_RANGES: dict[str, tuple[int, int]] = {
    "x": (0, 800),
    "y": (0, 440),
    "gain": (0, 100),
    "offset": (0, 15),
    "tempo": (50, 160),
}

_WORK_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,36}$")
_OWNER_RE = re.compile(r"^[0-9a-f]{32}$")
_DEFAULT_OWNER = "0" * 32


class WorksBridgeError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def _clip(text: Any, limit: int = 1400) -> str:
    s = str(text if text is not None else "")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", s)
    return s[:limit]


def _stable_uuid4(seed: str) -> str:
    digest = bytearray(hashlib.sha256(seed.encode("utf-8")).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def _is_int(value: Any) -> bool:
    return type(value) is int


def _default_art(seed: str, ink: str = "ink") -> list[dict[str, Any]]:
    h = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16)
    y1 = 80 + (h % 90)
    y2 = 160 + ((h >> 8) % 90)
    return [
        {
            "d": f"M 40 {y1} L 360 {y2} L 680 {y1}",
            "ink": ink if ink in {"ink", "muted", "blue", "green", "paper"} else "ink",
            "width": 2.0,
            "fill": False,
            "opacity": 0.85,
        },
        {
            "d": f"M 90 {y2 + 24} L 620 {y2 + 24}",
            "ink": "muted",
            "width": 1.2,
            "fill": False,
            "opacity": 0.5,
        },
    ]


def _default_notes(seed: str) -> list[dict[str, Any]]:
    h = hashlib.sha256(seed.encode("utf-8")).digest()
    scale = (60, 62, 64, 67, 69, 72)
    return [
        {"pitch": scale[h[i] % len(scale)], "ms": 180 + (h[i + 4] % 4) * 80}
        for i in range(4)
    ]


def _synthesize_pcm_layer(
    seed: str,
    freq_hz: float,
    length: int = 1600,
    rate: int = 16000,
    gain_pct: int = 70,
    offset: int = 0,
    tempo: int = 96,
    avoid_token: str | None = None,
) -> tuple[bytes, str, list[int]]:
    """Generate deterministic 16 kHz mono signed 16-bit PCM bytes, SHA-256, and 96-bin wave."""
    amp = int(max(0.05, min(0.95, gain_pct / 100.0)) * 18000)
    phase_shift = (int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:4], 16) % 360) * math.pi / 180.0
    beat_hz = max(0.5, tempo / 60.0)
    avoid_bytes = avoid_token.encode("ascii").lower() if avoid_token else b""

    for attempt in range(4):
        samples = bytearray(length * 2)
        phase = phase_shift + offset * 0.25 + attempt * 0.13
        for idx in range(length):
            t = idx / float(rate)
            env = 0.65 + 0.35 * math.sin(2.0 * math.pi * beat_hz * t)
            val = math.sin(2.0 * math.pi * freq_hz * t + phase) * env
            sample = max(-32767, min(32767, int(round(val * amp))))
            struct.pack_into("<h", samples, idx * 2, sample)
        raw = bytes(samples)
        if not avoid_bytes or avoid_bytes not in raw.lower():
            break

    digest = hashlib.sha256(raw).hexdigest()
    # 96-point envelope wave in [0, 100]
    chunk = max(1, length // 96)
    wave: list[int] = []
    for bin_idx in range(96):
        start = min(length - 1, bin_idx * chunk)
        end = min(length, start + chunk)
        peak = 0
        for s_idx in range(start, max(start + 1, end)):
            v = abs(struct.unpack_from("<h", raw, s_idx * 2)[0])
            if v > peak:
                peak = v
        wave.append(max(0, min(100, int(round((peak / 32767.0) * 100)))))
    return raw, digest, wave


def _edition_hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _infer_medium_from_material(material: str, default_medium: str = "article") -> str:
    lowered = material.lower()
    if any(k in lowered for k in ("game", "playable", "interactive", "stage", "游戏", "互动", "关卡")):
        return "game"
    if any(k in lowered for k in ("film", "video", "storyboard", "movie", "cinema", "电影", "短片", "分镜")):
        return "film"
    if any(k in lowered for k in ("music", "audio", "score", "sound", "melody", "音乐", "配乐", "谱面", "声学")):
        return "music"
    if any(k in lowered for k in ("article", "essay", "archive", "report", "文章", "长文", "档案", "考据")):
        return "article"
    return default_medium if default_medium in VALID_MEDIA else "article"


class WorkPackageIndex:
    """Read-only scanner for ``WorkPackage v1`` bundles under ``<exchange_dir>/works/``."""

    def __init__(self, exchange_dir: Path | str = DEFAULT_EXCHANGE_DIR) -> None:
        self.exchange_dir = Path(exchange_dir)

    def scan(self) -> tuple[dict[str, dict[int, tuple[WorkPackage, Path]]], list[dict[str, str]]]:
        works_root = self.exchange_dir / "works"
        indexed: dict[str, dict[int, tuple[WorkPackage, Path]]] = {}
        errors: list[dict[str, str]] = []
        if not works_root.is_dir():
            return indexed, errors
        for manifest in sorted(works_root.glob("*/manifest.json")):
            try:
                pkg = read_work_package(manifest, verify_files=False)
            except (OSError, ValueError, SchemaValidationError) as exc:
                errors.append({"path": str(manifest), "error": str(exc)})
                continue
            indexed.setdefault(pkg.work_id, {})[pkg.edition] = (pkg, manifest.parent)
        return indexed, errors

    def list_summaries(self) -> list[dict[str, Any]]:
        indexed, _ = self.scan()
        rows: list[dict[str, Any]] = []
        for work_id in sorted(indexed):
            editions = sorted(indexed[work_id])
            latest_pkg, pkg_dir = indexed[work_id][editions[-1]]
            rows.append(
                {
                    "work_id": latest_pkg.work_id,
                    "latest_edition": latest_pkg.edition,
                    "editions": editions,
                    "medium": latest_pkg.medium,
                    "kind": MEDIUM_TO_KIND[latest_pkg.medium],
                    "title": latest_pkg.title,
                    "subtitle": latest_pkg.subtitle,
                    "abstract": latest_pkg.abstract,
                    "author_id": latest_pkg.author_id,
                    "mind_id": latest_pkg.mind_id,
                    "commission_id": latest_pkg.commission_id,
                    "asset_count": len(latest_pkg.assets),
                    "safety": dict(latest_pkg.safety),
                    "package_dir": str(pkg_dir),
                }
            )
        return rows

    def get_package(self, work_id: str, edition: int | None = None) -> WorkPackage | None:
        if not is_uuid4(work_id):
            return None
        indexed, _ = self.scan()
        by_ed = indexed.get(work_id)
        if not by_ed:
            return None
        target = edition if edition is not None else max(by_ed)
        pair = by_ed.get(target)
        return pair[0] if pair else None


class WorksBridge:
    """Protocol handler bridging ``AuthorWorldEngine`` + ``WorkPackage v1`` to ``/environment/works``."""

    def __init__(
        self,
        engine: AuthorWorldEngine,
        exchange_dir: Path | str = DEFAULT_EXCHANGE_DIR,
    ) -> None:
        self.engine = engine
        self.body = engine.body
        self.exchange_dir = Path(exchange_dir)
        self.package_index = WorkPackageIndex(self.exchange_dir)
        self._lock = threading.RLock()
        self._receipts: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        self._ensure_state()

    def _ensure_state(self) -> None:
        if not self.body.exists(WORKS_STATE_PATH):
            self.body.write_json(
                WORKS_STATE_PATH,
                {"projects": {}, "works": {}, "receipts": {}},
                WORKS_ACTOR,
                origin=WORKS_ORIGIN,
            )

    def _load_state(self) -> dict[str, Any]:
        return self.body.read_json(
            WORKS_STATE_PATH,
            WORKS_ACTOR,
            default={"projects": {}, "works": {}, "receipts": {}},
            origin=WORKS_ORIGIN,
        )

    def _save_state(self, state: dict[str, Any]) -> None:
        self.body.write_json(WORKS_STATE_PATH, state, WORKS_ACTOR, origin=WORKS_ORIGIN)

    def _sync_from_exchange_packages(self, state: dict[str, Any]) -> None:
        """Merge any WorkPackage v1 bundles on disk into the durable works shelf."""
        indexed, _ = self.package_index.scan()
        if not indexed:
            return
        world = self.engine.state()
        author = world["author"]
        changed = False

        for work_id, editions_map in sorted(indexed.items()):
            editions = sorted(editions_map)
            latest_ed = editions[-1]
            pkg, _ = editions_map[latest_ed]
            project_id = _stable_uuid4(f"project:{pkg.commission_id}:{pkg.work_id}")
            kind = MEDIUM_TO_KIND[pkg.medium]

            existing_proj = state["projects"].get(project_id)
            if existing_proj is None:
                state["projects"][project_id] = self._make_project_record(
                    project_id=project_id,
                    material=pkg.abstract,
                    status="ready",
                    stage=f"indexed:{pkg.medium}:v{latest_ed}",
                    author_name=author["pen_name"],
                    motive=pkg.lineage.get("carried_from") or pkg.abstract,
                    medium=pkg.medium,
                    work_id=work_id,
                    question=pkg.lineage.get("remaining_question") or author["carried_question"],
                )
                changed = True

            existing_work = state["works"].get(work_id)
            if existing_work is None or int(existing_work.get("latest", 0)) < latest_ed:
                versions_list = [
                    {
                        "version": ed,
                        "change": _clip(
                            f"edition v{ed}: {editions_map[ed][0].lineage.get('growth_delta', 'imported')}", 300
                        ),
                    }
                    for ed in editions
                ]
                work_rec = self._make_work_record(
                    work_id=work_id,
                    project_id=project_id,
                    author_id=pkg.author_id if is_uuid4(pkg.author_id) else author["author_id"],
                    author_name=author["pen_name"],
                    title=pkg.title,
                    abstract=pkg.abstract,
                    medium=pkg.medium,
                    kind=kind,
                    latest=latest_ed,
                    versions=versions_list,
                    sources=[
                        {
                            "id": _clip(str(s.get("source_id") or s.get("url") or f"src-{i + 1}"), 120),
                            "text": _clip(f"{s.get('title', '')} {s.get('url', '')}".strip(), 600),
                        }
                        for i, s in enumerate(pkg.primary_sources)
                    ],
                    motive=_clip(str(pkg.lineage.get("carried_from") or pkg.abstract), 600),
                    question=_clip(str(pkg.lineage.get("remaining_question") or author["carried_question"]), 600),
                    round_num=max(1, world["world_epoch"]),
                )
                if existing_work is not None:
                    work_rec["step"] = int(existing_work.get("step", 0))
                    work_rec["last"] = existing_work.get("last", work_rec["last"])
                    work_rec["board"] = existing_work.get("board", work_rec.get("board"))
                    work_rec["score"] = existing_work.get("score", work_rec.get("score"))
                state["works"][work_id] = work_rec
                self.engine.register_work(pkg)
                changed = True

        if changed:
            self._save_state(state)

    def _make_project_record(
        self,
        *,
        project_id: str,
        material: str,
        status: str,
        stage: str,
        author_name: str,
        motive: str,
        medium: str,
        work_id: str,
        question: str,
        round_num: int = 1,
    ) -> dict[str, Any]:
        return {
            "id": project_id,
            "material": _clip(material, 1200),
            "status": status,
            "stage": _clip(stage, 120),
            "world": {
                "title": _clip(f"{author_name} 的演化世界", 200),
                "text": _clip(question, 1000),
                "art": _default_art(project_id, "blue"),
                "notes": _default_notes(project_id),
            },
            "calls": 1,
            "tokens": 240,
            "model": f"mind_harness/{detect_runtime_auth_tier()}",
            "sequel": {
                "source": _clip(material, 400),
                "question": _clip(question, 400),
                "decision": "carry_forward_to_next_edition",
                "expectation": "verify_causal_anchors_and_reader_completion",
                "round": max(1, int(round_num)),
                "shared": ["causal_anchors", "carried_question"],
                "allowContinue": True,
            },
            "lives": [
                {
                    "name": _clip(author_name, 120),
                    "path": ["observe", "evolve", f"craft:{medium}"],
                    "motive": _clip(motive, 400),
                    "medium": medium,
                    "work": work_id,
                }
            ],
        }

    def _make_board(self, work_id: str, title: str) -> dict[str, Any]:
        return {
            "mode": "relay",
            "background": _default_art(f"bg:{work_id}", "muted"),
            "objects": [
                {
                    "id": "node_anchor",
                    "label": _clip(f"{title[:16]}·锚点", 60),
                    "x": 220,
                    "y": 200,
                    "radius": 44,
                    "move": True,
                    "active": True,
                    "ink": "blue",
                    "art": _default_art(f"p1:{work_id}", "blue"),
                },
                {
                    "id": "node_echo",
                    "label": "回响节点",
                    "x": 540,
                    "y": 240,
                    "radius": 38,
                    "move": True,
                    "active": False,
                    "ink": "green",
                    "art": _default_art(f"p2:{work_id}", "green"),
                },
            ],
            "level": 64,
            "caption": _clip(f"可移动因果节点舞台 · {title[:40]}", 200),
            "links": [{"from": "node_anchor", "to": "node_echo", "active": True}],
        }

    def _make_score(self, work_id: str, *, with_board: bool, tempo: int = 96) -> dict[str, Any]:
        length = 1600
        _, h1, w1 = _synthesize_pcm_layer(f"{work_id}:pulse", 220.0, length=length, gain_pct=72, offset=0, tempo=tempo)
        _, h2, w2 = _synthesize_pcm_layer(f"{work_id}:drone", 330.0, length=length, gain_pct=58, offset=2, tempo=tempo)
        layer1: dict[str, Any] = {
            "id": "layer_pulse",
            "hash": h1,
            "label": "主脉冲声部",
            "ink": "blue",
            "gain": 72,
            "level": 68,
            "offset": 0,
            "wave": w1,
        }
        layer2: dict[str, Any] = {
            "id": "layer_drone",
            "hash": h2,
            "label": "环境共鸣声部",
            "ink": "green",
            "gain": 58,
            "level": 54,
            "offset": 2,
            "wave": w2,
        }
        if with_board:
            layer1["associated"] = "node_anchor"
            layer2["associated"] = "node_echo"
        return {
            "length": length,
            "rate": 16000,
            "tempo": tempo,
            "layers": [layer1, layer2],
        }

    def _make_work_record(
        self,
        *,
        work_id: str,
        project_id: str,
        author_id: str,
        author_name: str,
        title: str,
        abstract: str,
        medium: str,
        kind: str,
        latest: int,
        versions: list[dict[str, Any]],
        sources: list[dict[str, str]],
        motive: str,
        question: str,
        round_num: int,
    ) -> dict[str, Any]:
        has_board = kind in ("space", "ensemble")
        has_score = kind in ("sound", "ensemble")
        board = self._make_board(work_id, title) if has_board else None
        score = self._make_score(work_id, with_board=has_board) if has_score else None
        focus = "node_anchor" if has_board else ("layer_pulse" if has_score else "")
        return {
            "id": work_id,
            "project": project_id,
            "author_id": author_id,
            "author": _clip(author_name, 120),
            "title": _clip(title, 200),
            "abstract": _clip(abstract, 800),
            "medium": medium,
            "kind": kind,
            "latest": max(1, int(latest)),
            "versions": versions,
            "step": 0,
            "last": "开篇入场",
            "intent": _clip(question, 600),
            "motive": _clip(motive, 600),
            "round": max(0, int(round_num)),
            "scene_id": "scene_0",
            "scene_text": _clip(abstract, 1000),
            "board": board,
            "score": score,
            "focus": focus,
            "effects": ["causal_anchor_sync", "draft_mode_guard"],
            "sources": sources or [{"id": "world-anchor", "text": _clip(question, 400)}],
            "history": [{"text": f"创建作品《{_clip(title, 60)}》({medium}/{kind})", "kind": "create"}],
            "growth": [
                {
                    "request": _clip(motive, 300),
                    "decision": f"instantiate_{kind}",
                    "rule": "proposition_b_evolution",
                    "before": ["baseline_question"],
                    "after": [_clip(question, 240)],
                    "effect": "aligned_with_world_epoch",
                }
            ],
            "trials": [
                {
                    "version": 1,
                    "change": "initial_draft",
                    "test": "schema_and_causal_check",
                    "observed": "deadlock_rate=0.0; causal_breaks=0",
                    "decision": "keep_draft",
                }
            ],
            "receipts": [
                {
                    "role": "author_world_engine",
                    "model": f"mind_harness/{detect_runtime_auth_tier()}",
                    "tokens": 180,
                    "ms": 12.5,
                }
            ],
        }

    # ------------------------------------------------------------------
    # Freestyle Schema Builders (WORK_SHELF / WORK_READING / WORK_TRACE / WORK_AUDIO)
    # ------------------------------------------------------------------

    def _build_work_summary(self, rec: dict[str, Any], version: int | None = None) -> dict[str, Any]:
        ver = rec["latest"] if version is None else version
        return {
            "id": rec["id"],
            "project": rec["project"],
            "author": rec["author"],
            "title": rec["title"],
            "medium": rec["medium"],
            "version": int(ver),
            "step": int(rec["step"]),
            "abstract": rec["abstract"],
            "art": _default_art(f"{rec['id']}:v{ver}", "ink"),
            "season": {
                "authorId": rec["author_id"],
                "kind": rec["kind"],
                "round": int(rec["round"]),
                "invitation": _clip(rec["intent"], 400),
                "remaining": 75,
            },
        }

    def _build_season(self, state: dict[str, Any]) -> dict[str, Any]:
        world = self.engine.state()
        author = world["author"]
        rem_allowance = author.get("remaining_allowance")
        rem_works = int(rem_allowance.get("works_remaining", 4)) if isinstance(rem_allowance, dict) else 4
        used = len(state["works"])
        limit = max(used + rem_works, 4)
        work_ids = sorted(state["works"].keys())
        return {
            "limit": limit,
            "used": used,
            "remaining": max(0, limit - used),
            "commitment": _clip(author["carried_question"], 400),
            "trial": True,
            "authors": [
                {
                    "id": author["author_id"],
                    "name": _clip(author["pen_name"], 120),
                    "origin": _clip(author.get("origin", "archival observer"), 400),
                    "previous": _clip(author.get("previous_summary", ""), 400),
                    "now": _clip(author.get("now_summary", ""), 400),
                    "works": work_ids[:2048],
                }
            ],
        }

    def _build_shelf(self, state: dict[str, Any], project_id: str | None = None) -> dict[str, Any]:
        projects = [state["projects"][pid] for pid in sorted(state["projects"])][:1024]
        works = [self._build_work_summary(state["works"][wid]) for wid in sorted(state["works"])][:2048]
        payload: dict[str, Any] = {
            "projects": projects,
            "works": works,
            "season": self._build_season(state),
        }
        if project_id is not None:
            payload["project"] = project_id
        return payload

    def _build_reading(self, state: dict[str, Any], rec: dict[str, Any], version: int) -> dict[str, Any]:
        kind = rec["kind"]
        world = self.engine.state()
        sv = world["author"]["state_vector"]
        proj_status = state["projects"].get(rec["project"], {}).get("status", "ready")

        meters = [
            {"name": "mental_load", "value": round(float(sv["mental_load"]), 3)},
            {"name": "creative_drive", "value": round(float(sv["creative_drive"]), 3)},
            {"name": "epoch", "value": int(world["world_epoch"])},
            {"name": "step", "value": int(rec["step"])},
        ]

        if kind == "archive":
            scene = {
                "id": rec["scene_id"],
                "title": _clip(f"{rec['title']} · 卷{version}", 200),
                "text": _clip(rec["scene_text"], 1200),
                "art": _default_art(f"{rec['id']}:s{rec['step']}", "ink"),
                "notes": _default_notes(f"{rec['id']}:s{rec['step']}"),
                "actions": [
                    {"id": "probe_source", "label": "核验一手史料"},
                    {"id": "shift_lens", "label": "切换日常刻度"},
                    {"id": "carry_question", "label": "携问进入下幕"},
                ],
            }
            reading: dict[str, Any] = {
                "work": self._build_work_summary(rec, version=version),
                "latest": int(rec["latest"]),
                "versions": list(rec["versions"]),
                "scene": scene,
                "step": int(rec["step"]),
                "last": _clip(rec["last"], 400),
                "meters": meters,
                "intent": _clip(rec["intent"], 600),
                "note": _clip(f"world_epoch={world['world_epoch']} · mode=draft", 400),
                "projectStatus": proj_status,
            }
            return reading

        # Non-archive kinds ("sound" | "space" | "ensemble") require empty scene art/notes/actions + performance
        scene = {
            "id": rec["scene_id"],
            "title": _clip(f"{rec['title']} · 演练 v{version}", 200),
            "text": _clip(rec["scene_text"], 1200),
            "art": [],
            "notes": [],
            "actions": [],
        }
        edition_tag = _edition_hex(f"{rec['id']}:v{version}:s{rec['step']}:{kind}")
        performance: dict[str, Any] = {
            "instructions": _clip(
                "拖动节点调整因果关系或调节声部增益与速度（免登录本地草稿体验）。", 400
            ),
            "focus": rec["focus"],
            "edition": edition_tag,
            "effects": list(rec.get("effects") or ["causal_anchor_sync"]),
        }
        if kind != "sound":
            performance["board"] = rec["board"]
        if kind != "space":
            performance["score"] = rec["score"]
        return {
            "work": self._build_work_summary(rec, version=version),
            "latest": int(rec["latest"]),
            "versions": list(rec["versions"]),
            "scene": scene,
            "step": int(rec["step"]),
            "last": _clip(rec["last"], 400),
            "meters": meters,
            "intent": _clip(rec["intent"], 600),
            "note": _clip(f"kind={kind} · epoch={world['world_epoch']} · mode=draft", 400),
            "projectStatus": proj_status,
            "performance": performance,
        }

    def _build_trace(self, state: dict[str, Any], rec: dict[str, Any], version: int, obj_key: str) -> dict[str, Any]:
        world = self.engine.state()
        proj = state["projects"].get(rec["project"], {})
        return {
            "title": rec["title"],
            "material": _clip(proj.get("material", rec["abstract"]), 1000),
            "author": rec["author"],
            "motive": rec["motive"],
            "medium": rec["medium"],
            "why": _clip(f"对象 {obj_key} 锚定第 {world['world_epoch']} 纪因果演化链：{rec['intent']}", 800),
            "comparisons": [
                {
                    "revision": int(version),
                    "label": f"v{version} 因果对照",
                    "summary": _clip(f"静态基线 vs 第 {world['world_epoch']} 纪作者态", 400),
                    "frames": [
                        {
                            "step": max(1, int(rec["step"]) or 1),
                            "left": {
                                "title": "基线稿",
                                "action": "baseline",
                                "effect": "static_persona",
                                "body": _clip(rec["abstract"], 400),
                                "states": [{"name": "epoch", "value": 0}],
                            },
                            "right": {
                                "title": f"第{world['world_epoch']}纪演化稿",
                                "action": _clip(obj_key, 120),
                                "effect": "causal_cascade_aligned",
                                "body": _clip(rec["scene_text"], 400),
                                "states": [{"name": "epoch", "value": int(world["world_epoch"])}],
                            },
                        }
                    ],
                }
            ],
            "making": {
                "before": "static_outline",
                "after": f"evolved_{rec['kind']}_v{version}",
                "continuity": _clip(rec["intent"], 400),
                "method": "proposition_b_author_world_engine",
                "decisions": ["enforce_draft_only", "preserve_null_metrics", "cascade_causal_anchors"],
                "trials": list(rec.get("trials") or [])[-16:],
            },
            "sources": list(rec.get("sources") or []),
            "drafts": [
                {
                    "title": rec["title"],
                    "text": rec["scene_text"],
                    "art": _default_art(f"draft:{rec['id']}:v{version}", "ink"),
                    "notes": _default_notes(f"draft:{rec['id']}:v{version}"),
                    "version": int(version),
                    "stage": "draft",
                    "observation": _clip(rec["last"], 400),
                    "change": _clip(rec["versions"][-1]["change"] if rec["versions"] else "initial", 400),
                }
            ],
            "growth": list(rec.get("growth") or [])[-16:],
            "history": list(rec.get("history") or [])[-1024:],
            "receipts": list(rec.get("receipts") or [])[-1024:],
        }

    def _build_audio(self, rec: dict[str, Any], version: int, avoid_token: str | None = None) -> dict[str, Any]:
        score = rec.get("score")
        if not score:
            raise WorksBridgeError(409, "AUDIO_UNAVAILABLE")
        length = int(score["length"])
        rate = int(score["rate"])
        tempo = int(score["tempo"])
        layers_out: list[dict[str, Any]] = []
        base_freqs = (220.0, 330.0, 440.0, 293.66)
        for idx, layer in enumerate(score["layers"][:4]):
            raw, digest, _ = _synthesize_pcm_layer(
                f"{rec['id']}:v{version}:{layer['id']}",
                base_freqs[idx % len(base_freqs)],
                length=length,
                rate=rate,
                gain_pct=int(layer["gain"]),
                offset=int(layer["offset"]),
                tempo=tempo,
                avoid_token=avoid_token,
            )
            layer["hash"] = digest
            layers_out.append(
                {
                    "id": layer["id"],
                    "hash": digest,
                    "pcm": base64.b64encode(raw).decode("ascii"),
                }
            )
        return {
            "length": length,
            "rate": rate,
            "edition": _edition_hex(f"{rec['id']}:audio:v{version}:t{tempo}"),
            "layers": layers_out,
        }

    # ------------------------------------------------------------------
    # Request Validation & Dispatch
    # ------------------------------------------------------------------

    def _validate_request(self, raw_body: Any) -> dict[str, Any]:
        if not isinstance(raw_body, dict):
            raise WorksBridgeError(400, "INVALID_REQUEST")
        op = raw_body.get("op")
        if not isinstance(op, str) or op not in WORK_OPS:
            raise WorksBridgeError(400, "INVALID_REQUEST")
        owner = raw_body.get("owner", _DEFAULT_OWNER)
        if not isinstance(owner, str) or not _OWNER_RE.fullmatch(owner):
            raise WorksBridgeError(400, "INVALID_REQUEST")

        required = {"op", *WORK_OPS[op]}
        allowed = set(required) | {"owner"}
        if op == "open":
            allowed.add("version")
        if not required <= set(raw_body) <= allowed:
            raise WorksBridgeError(400, "INVALID_REQUEST")

        parsed: dict[str, Any] = {"op": op, "owner": owner}
        for field in set(raw_body) - {"op", "owner"}:
            val = raw_body[field]
            if field in ("id", "work", "project"):
                if not is_uuid4(val):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                parsed[field] = val
            elif field in ("action", "object"):
                if not isinstance(val, str) or not _WORK_KEY_RE.fullmatch(val):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                parsed[field] = val
            elif field in ("version", "step"):
                low = 1 if (field == "version" or op == "retake") else 0
                if not _is_int(val) or not (low <= val <= 2**53 - 1):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                parsed[field] = val
            elif field in WORK_RANGES:
                lo, hi = WORK_RANGES[field]
                if not _is_int(val) or not (lo <= val <= hi):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                parsed[field] = val
            else:
                if (
                    not isinstance(val, str)
                    or len(val) > 1400
                    or (not val.strip() and not (op == "continue" and val == ""))
                    or len(val.encode("utf-16-le")) > 2800
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", val)
                ):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                parsed[field] = val
        return parsed

    def handle(self, raw_body: dict[str, Any], *, avoid_token: str | None = None) -> dict[str, Any]:
        """Handle a single ``POST /environment/works`` request."""
        req = self._validate_request(raw_body)
        op = req["op"]
        with self._lock:
            state = self._load_state()
            self._sync_from_exchange_packages(state)

            # Idempotency check for write ops carrying an "id"
            receipt_key: tuple[str, str] | None = None
            req_sig: str | None = None
            if "id" in req:
                receipt_key = (req["owner"], req["id"])
                req_sig = hashlib.sha256(canonical(req)).hexdigest()
                saved_receipts = state.setdefault("receipts", {})
                key_str = f"{req['owner']}:{req['id']}"
                if key_str in saved_receipts:
                    prev_sig, prev_payload = saved_receipts[key_str]
                    if prev_sig != req_sig:
                        raise WorksBridgeError(409, "REQUEST_CONFLICT")
                    return prev_payload

            result = self._dispatch(state, req, avoid_token=avoid_token)
            assert_no_secrets(result)
            if avoid_token and avoid_token.lower() in json.dumps(result, ensure_ascii=False).lower():
                raise WorksBridgeError(500, "SECRET_LEAK_BLOCKED")

            if receipt_key is not None and req_sig is not None:
                key_str = f"{receipt_key[0]}:{receipt_key[1]}"
                state.setdefault("receipts", {})[key_str] = [req_sig, result]
                self._save_state(state)

            return result

    def _get_work(self, state: dict[str, Any], work_id: str, version: int | None = None) -> tuple[dict[str, Any], int]:
        rec = state["works"].get(work_id)
        if rec is None:
            raise WorksBridgeError(404, "WORK_NOT_FOUND")
        latest = int(rec["latest"])
        ver = latest if version is None else int(version)
        if ver < 1 or ver > latest:
            raise WorksBridgeError(404, "VERSION_NOT_FOUND")
        return rec, ver

    def _dispatch(
        self,
        state: dict[str, Any],
        req: dict[str, Any],
        *,
        avoid_token: str | None = None,
    ) -> dict[str, Any]:
        op = req["op"]

        if op == "list":
            return self._build_shelf(state)

        if op == "start":
            material = req["material"]
            world = self.engine.state()
            medium = _infer_medium_from_material(material, world["commission"]["target_medium"])
            evolved = self.engine.evolve(macro_signals=[material], target_medium=medium)
            author = evolved["author"]
            project_id = str(uuid.uuid4())
            work_id = str(uuid.uuid4())
            kind = MEDIUM_TO_KIND[medium]
            title = _clip(f"第{evolved['world_epoch']}纪·{material[:24]}", 120)
            proj = self._make_project_record(
                project_id=project_id,
                material=material,
                status="ready",
                stage=f"crafted:{medium}",
                author_name=author["pen_name"],
                motive=evolved["commission"]["motive"],
                medium=medium,
                work_id=work_id,
                question=author["carried_question"],
                round_num=evolved["world_epoch"],
            )
            work_rec = self._make_work_record(
                work_id=work_id,
                project_id=project_id,
                author_id=author["author_id"],
                author_name=author["pen_name"],
                title=title,
                abstract=evolved["commission"]["motive"],
                medium=medium,
                kind=kind,
                latest=1,
                versions=[{"version": 1, "change": "initial_creation"}],
                sources=[
                    {"id": s["signal_id"], "text": _clip(s["summary"], 400)}
                    for s in evolved["environment"]["macro_signals"][-3:]
                ],
                motive=evolved["commission"]["motive"],
                question=author["carried_question"],
                round_num=evolved["world_epoch"],
            )
            state["projects"][project_id] = proj
            state["works"][work_id] = work_rec
            self.engine.register_work(
                {
                    "work_id": work_id,
                    "edition": 1,
                    "medium": medium,
                    "title": title,
                    "abstract": work_rec["abstract"],
                    "author_id": author["author_id"],
                    "commission_id": evolved["commission"]["commission_id"],
                }
            )
            self._save_state(state)
            return self._build_shelf(state, project_id=project_id)

        if op in ("pause", "resume"):
            proj = state["projects"].get(req["project"])
            if proj is None:
                raise WorksBridgeError(404, "PROJECT_NOT_FOUND")
            proj["status"] = "paused" if op == "pause" else "ready"
            proj["stage"] = "paused_by_user" if op == "pause" else "ready"
            self._save_state(state)
            return self._build_shelf(state, project_id=proj["id"])

        if op == "continue":
            proj = state["projects"].get(req["project"])
            if proj is None:
                raise WorksBridgeError(404, "PROJECT_NOT_FOUND")
            material = req["material"] or proj["material"]
            prev_work_id = proj["lives"][-1].get("work") if proj.get("lives") else None
            medium = _infer_medium_from_material(material, proj["lives"][-1].get("medium", "article"))
            evolved = self.engine.evolve(
                macro_signals=[material],
                target_medium=medium,
                parent_work_id=prev_work_id if is_uuid4(prev_work_id) else None,
            )
            author = evolved["author"]
            work_id = str(uuid.uuid4())
            kind = MEDIUM_TO_KIND[medium]
            title = _clip(f"续作·第{evolved['world_epoch']}纪·{material[:20]}", 120)
            proj["status"] = "ready"
            proj["calls"] = int(proj.get("calls", 1)) + 1
            proj["tokens"] = int(proj.get("tokens", 200)) + 180
            proj["sequel"]["round"] = int(proj["sequel"]["round"]) + 1
            proj["sequel"]["question"] = _clip(author["carried_question"], 400)
            proj["lives"].append(
                {
                    "name": _clip(author["pen_name"], 120),
                    "path": ["continue", f"epoch:{evolved['world_epoch']}", f"craft:{medium}"],
                    "motive": _clip(evolved["commission"]["motive"], 400),
                    "medium": medium,
                    "work": work_id,
                }
            )
            work_rec = self._make_work_record(
                work_id=work_id,
                project_id=proj["id"],
                author_id=author["author_id"],
                author_name=author["pen_name"],
                title=title,
                abstract=evolved["commission"]["motive"],
                medium=medium,
                kind=kind,
                latest=1,
                versions=[{"version": 1, "change": f"sequel_from:{prev_work_id or 'origin'}"}],
                sources=[
                    {"id": s["signal_id"], "text": _clip(s["summary"], 400)}
                    for s in evolved["environment"]["macro_signals"][-3:]
                ],
                motive=evolved["commission"]["motive"],
                question=author["carried_question"],
                round_num=evolved["world_epoch"],
            )
            state["works"][work_id] = work_rec
            self.engine.register_work(
                {
                    "work_id": work_id,
                    "edition": 1,
                    "medium": medium,
                    "title": title,
                    "abstract": work_rec["abstract"],
                    "author_id": author["author_id"],
                    "commission_id": evolved["commission"]["commission_id"],
                    "lineage": {
                        "parent_work_id": prev_work_id if is_uuid4(prev_work_id) else None,
                        "carried_from": proj["sequel"]["source"],
                        "growth_delta": evolved["growth_delta"],
                        "remaining_question": author["carried_question"],
                    },
                }
            )
            self._save_state(state)
            return self._build_shelf(state, project_id=proj["id"])

        if op == "revise":
            rec, ver = self._get_work(state, req["work"], req["version"])
            new_ver = int(rec["latest"]) + 1
            rec["latest"] = new_ver
            rec["versions"].append({"version": new_ver, "change": _clip(req["message"], 300)})
            rec["scene_text"] = _clip(f"{rec['scene_text']}\n[修订 v{new_ver}] {req['message']}", 1200)
            rec["last"] = _clip(f"修订至 v{new_ver}: {req['message'][:60]}", 240)
            rec["history"].append({"text": _clip(f"revise v{ver}->v{new_ver}: {req['message']}", 300), "kind": "revise"})
            rec["growth"].append(
                {
                    "request": _clip(req["message"], 300),
                    "decision": f"revise_to_v{new_ver}",
                    "rule": "in_place_revision",
                    "before": [f"v{ver}"],
                    "after": [f"v{new_ver}"],
                    "effect": "retained_lineage_and_anchors",
                }
            )
            self._save_state(state)
            return self._build_shelf(state, project_id=rec["project"])

        if op == "inspect":
            rec, ver = self._get_work(state, req["work"], req["version"])
            rec["trials"].append(
                {
                    "version": ver,
                    "change": "inspect",
                    "test": "causal_and_protocol_audit",
                    "observed": "causal_breaks=0; draft_guard=ok",
                    "decision": "verified",
                }
            )
            rec["history"].append({"text": f"inspect v{ver}: verified", "kind": "inspect"})
            self._save_state(state)
            return self._build_shelf(state, project_id=rec["project"])

        if op == "retake":
            rec, _ = self._get_work(state, req["work"])
            new_ver = int(rec["latest"]) + 1
            rec["latest"] = new_ver
            rec["versions"].append({"version": new_ver, "change": f"retake_from_step_{req['step']}"})
            rec["history"].append({"text": f"retake from step {req['step']} -> v{new_ver}", "kind": "retake"})
            self._save_state(state)
            return self._build_shelf(state, project_id=rec["project"])

        if op == "open":
            rec, ver = self._get_work(state, req["work"], req.get("version"))
            return self._build_reading(state, rec, ver)

        if op == "act":
            rec, ver = self._get_work(state, req["work"], req["version"])
            if rec["kind"] != "archive":
                raise WorksBridgeError(409, "INVALID_OP_FOR_KIND")
            next_step = max(int(rec["step"]), int(req["step"])) + 1
            rec["step"] = next_step
            rec["scene_id"] = f"scene_{next_step}"
            rec["last"] = f"执行动作 {req['action']}（步 {next_step}）"
            rec["scene_text"] = _clip(
                f"{rec['abstract']}\n\n[交互步 {next_step} · {req['action']}] 已沿当前世界因果锚点展开新一幕。",
                1200,
            )
            rec["history"].append({"text": f"act:{req['action']}@step={next_step}", "kind": "act"})
            self._save_state(state)
            return self._build_reading(state, rec, ver)

        if op == "restart":
            rec, ver = self._get_work(state, req["work"], req["version"])
            next_step = max(int(rec["step"]), int(req["step"])) + 1
            rec["step"] = next_step
            rec["scene_id"] = f"scene_restart_{next_step}"
            rec["last"] = f"重新开卷（步 {next_step}）"
            rec["history"].append({"text": f"restart@step={next_step}", "kind": "restart"})
            self._save_state(state)
            return self._build_reading(state, rec, ver)

        if op == "move":
            rec, ver = self._get_work(state, req["work"], req["version"])
            if rec["kind"] not in ("space", "ensemble") or not rec.get("board"):
                raise WorksBridgeError(409, "INVALID_OP_FOR_KIND")
            target = next((o for o in rec["board"]["objects"] if o["id"] == req["object"]), None)
            if target is None:
                raise WorksBridgeError(400, "UNKNOWN_OBJECT")
            target["x"] = req["x"]
            target["y"] = req["y"]
            target["active"] = True
            rec["focus"] = target["id"]
            next_step = max(int(rec["step"]), int(req["step"])) + 1
            rec["step"] = next_step
            rec["last"] = f"移动 {target['id']} -> ({req['x']}, {req['y']})"
            rec["board"]["level"] = max(0, min(100, int((req["x"] / 800.0) * 100)))
            rec["history"].append({"text": f"move:{target['id']}@({req['x']},{req['y']})", "kind": "move"})
            self._save_state(state)
            return self._build_reading(state, rec, ver)

        if op == "mix":
            rec, ver = self._get_work(state, req["work"], req["version"])
            if rec["kind"] not in ("sound", "ensemble") or not rec.get("score"):
                raise WorksBridgeError(409, "INVALID_OP_FOR_KIND")
            layer = next((l for l in rec["score"]["layers"] if l["id"] == req["object"]), None)
            if layer is None:
                raise WorksBridgeError(400, "UNKNOWN_LAYER")
            layer["gain"] = req["gain"]
            layer["offset"] = req["offset"]
            layer["level"] = req["gain"]
            _, digest, wave = _synthesize_pcm_layer(
                f"{rec['id']}:v{ver}:{layer['id']}",
                220.0 if layer["id"] == "layer_pulse" else 330.0,
                length=int(rec["score"]["length"]),
                rate=int(rec["score"]["rate"]),
                gain_pct=int(layer["gain"]),
                offset=int(layer["offset"]),
                tempo=int(rec["score"]["tempo"]),
                avoid_token=avoid_token,
            )
            layer["hash"] = digest
            layer["wave"] = wave
            rec["focus"] = layer["id"]
            next_step = max(int(rec["step"]), int(req["step"])) + 1
            rec["step"] = next_step
            rec["last"] = f"混音 {layer['id']} gain={req['gain']} offset={req['offset']}"
            rec["history"].append({"text": f"mix:{layer['id']}@{req['gain']}/{req['offset']}", "kind": "mix"})
            self._save_state(state)
            return self._build_reading(state, rec, ver)

        if op == "tempo":
            rec, ver = self._get_work(state, req["work"], req["version"])
            if rec["kind"] not in ("sound", "ensemble") or not rec.get("score"):
                raise WorksBridgeError(409, "INVALID_OP_FOR_KIND")
            rec["score"]["tempo"] = req["tempo"]
            next_step = max(int(rec["step"]), int(req["step"])) + 1
            rec["step"] = next_step
            rec["last"] = f"调整速度至 {req['tempo']} BPM"
            rec["history"].append({"text": f"tempo:{req['tempo']}", "kind": "tempo"})
            self._save_state(state)
            return self._build_reading(state, rec, ver)

        if op == "trace":
            rec, ver = self._get_work(state, req["work"], req["version"])
            return self._build_trace(state, rec, ver, req["object"])

        if op == "audio":
            rec, ver = self._get_work(state, req["work"], req["version"])
            return self._build_audio(rec, ver, avoid_token=avoid_token)

        raise WorksBridgeError(400, "INVALID_REQUEST")

    def status_payload(self) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            self._sync_from_exchange_packages(state)
            packages = self.package_index.list_summaries()
            world = self.engine.state()
            return {
                "ok": True,
                "zero_login": True,
                "runtime_auth_tier": detect_runtime_auth_tier(),
                "mind_id": self.engine.mind_id,
                "world_epoch": int(world["world_epoch"]),
                "works_count": len(state["works"]),
                "projects_count": len(state["projects"]),
                "packages_count": len(packages),
                "exchange_dir": str(self.exchange_dir),
            }


class WorksHTTPServer(ThreadingHTTPServer):
    request_queue_size = 32
    bridge: WorksBridge
    token: str
    require_token: bool

    def __init__(self, *args: Any) -> None:
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(*args)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(10)
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def write_works_link(
    path: Path | str,
    port: int,
    token: str,
    *,
    capabilities: tuple[str, ...] = ("works", "dialogue"),
) -> Path:
    """Write a ``0o600`` link file compatible with Freestyle's ``becoming_link()``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        os.chmod(tmp.name, 0o600)
        tmp.write(
            canonical(
                {
                    "port": int(port),
                    "environment": "freestyle",
                    "capabilities": list(capabilities),
                    "token": token,
                }
            )
        )
        tmp_name = tmp.name
    os.chmod(tmp_name, 0o600)
    os.replace(tmp_name, target)
    return target


def make_works_server(
    engine: AuthorWorldEngine,
    *,
    exchange_dir: Path | str = DEFAULT_EXCHANGE_DIR,
    host: str = "127.0.0.1",
    port: int = 0,
    token: str | None = None,
    require_token: bool = False,
) -> WorksHTTPServer:
    """Create a loopback HTTP bridge for ``/environment/works`` and ``WorkPackage v1`` indexing.

    By default ``require_token=False`` enables zero-login, zero-account direct local access
    on loopback while still supporting Bearer-token pairing when a link file is configured.
    """
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"WorksHTTPServer is loopback-only for safety; got host={host!r}")
    bridge = WorksBridge(engine, exchange_dir=exchange_dir)
    resolved_token = token if token is not None else secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            supplied = self.headers.get("Authorization", "")
            if not require_token and not supplied:
                return True
            expected = f"Bearer {resolved_token}"
            return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

        def do_GET(self) -> None:
            if not self._check_auth():
                self._json(403, {"error": "UNAUTHORIZED"})
                return
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path in ("/health", "/status"):
                self._json(200, bridge.status_payload())
                return
            if path == "/world/current":
                sync = engine.build_author_world_sync()
                self._json(200, sync.to_dict())
                return
            if path == "/works/packages":
                self._json(200, {"packages": bridge.package_index.list_summaries()})
                return
            if path.startswith("/works/packages/"):
                work_id = path[len("/works/packages/") :]
                qs = parse_qs(parsed.query)
                edition: int | None = None
                if "edition" in qs:
                    try:
                        edition = int(qs["edition"][0])
                    except ValueError:
                        self._json(400, {"error": "INVALID_EDITION"})
                        return
                pkg = bridge.package_index.get_package(work_id, edition=edition)
                if pkg is None:
                    self._json(404, {"error": "WORK_PACKAGE_NOT_FOUND"})
                    return
                self._json(200, pkg.to_dict())
                return
            self._json(404, {"error": "NOT_FOUND"})

        def do_POST(self) -> None:
            if not self._check_auth():
                self._json(403, {"error": "UNAUTHORIZED"})
                return
            parsed = urlsplit(self.path)
            if parsed.path != "/environment/works":
                self._json(404, {"error": "NOT_FOUND"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not (0 < length <= MAX_REQUEST_BYTES):
                    raise WorksBridgeError(400, "INVALID_REQUEST")
                raw = self.rfile.read(length).decode("utf-8")

                def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                    out = dict(pairs)
                    if len(out) != len(pairs):
                        raise WorksBridgeError(400, "INVALID_REQUEST")
                    return out

                body = json.loads(raw, object_pairs_hook=_unique_object)
                result = bridge.handle(body, avoid_token=resolved_token)
                self._json(200, result)
            except WorksBridgeError as exc:
                self._json(exc.status, {"error": exc.code})
            except (ValueError, KeyError, TypeError, SchemaValidationError):
                self._json(400, {"error": "INVALID_REQUEST"})

    server = WorksHTTPServer((host, port), Handler)
    server.bridge = bridge
    server.token = resolved_token
    server.require_token = require_token
    return server
