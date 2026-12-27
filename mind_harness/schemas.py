"""Cross-Repo Exchange Schema v1.0 validators and JSON/JSONL serializers.

Zero third-party dependencies (Python 3.10+ standard library only).
Implements strict validation, secret/privacy scanning, and file-bus I/O for:
1. AuthorWorldSync v1  (worlds/<mind_id>_e<epoch>.json)
2. WorkPackage v1      (works/<work_id>_v<edition>/manifest.json + assets/)
3. FeedbackBatch v1    (feedback/<batch_id>.jsonl)
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from typing import Any
import uuid

SCHEMA_VERSION = "1.0"

CHANNELS = (
    "history",
    "memory",
    "workspace",
    "environment",
    "interactions",
    "component",
    "tools",
)

CHANNEL_FIELDS: dict[str, tuple[str, ...] | int] = {
    "capture": ("on", "off"),
    "delivery": ("full", "brief", "count", "off"),
    "order": ("newest", "oldest"),
    "placement": ("first", "last"),
    "window": 64,
    "minimum": 100,
    "weight": 100,
    "budget": 20000,
}

VALID_MEDIA = ("game", "film", "music", "article")

AUTHOR_STATE_DIMENSIONS = (
    "mental_load",
    "ai_pressure",
    "household_caution",
    "promise_skepticism",
    "creative_drive",
)

VALID_ASSET_ROLES = (
    "playable_html",
    "stage_spec",
    "video_mp4",
    "audio_wav_mp3",
    "cover_900x383",
    "slide_3x4",
    "storyboard_png",
    "score_svg",
    "chart_png",
)

VALID_RIGHTS_BASIS = (
    "original_code",
    "public_domain",
    "cc0",
    "cc_by_verified",
    "gflow_generated_disclosed",
    "colab_composed_disclosed",
)

AI_DISCLOSURE_RIGHTS = frozenset({
    "gflow_generated_disclosed",
    "colab_composed_disclosed",
})

DOCUMENTARY_FORM_TAGS = frozenset({
    "documentary",
    "historical",
    "history",
    "nonfiction",
    "crisis_archive",
    "archival",
    "纪实",
    "历史",
    "史料",
})

FEEDBACK_SOURCE_KINDS = ("freestyle_stage", "social_analytics")
FEEDBACK_PROVENANCES = (
    "desk_30s_window",
    "layout_feedback",
    "app_pocket_stage",
    "api_public",
    "creator_csv_import",
    "postmill_stats_api",
)
FEEDBACK_WINDOWS = ("session", "T+24h", "T+7d")
FEEDBACK_ELIGIBILITIES = ("OBSERVATION_ONLY", "ELIGIBLE")
MIN_ELIGIBLE_SAMPLE_N = 5
RUNTIME_AUTH_TIERS = ("local_cli", "byok", "offline_ready")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(api_?key|access_?token|refresh_?token|auth_?token|client_?secret|"
    r"private_?key|session_?cookie|cookie|password|passwd|bearer_?token|"
    r"private_?message_?raw|dm_?raw)(?:$|_)",
    re.IGNORECASE,
)
_SECRET_VALUE_PATTERNS = (
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{24,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_header", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("cookie_header", re.compile(r"(?:^|;\s*)(?:sessionid|sid|__Secure-[A-Za-z0-9_.-]+)=[^\s;]{12,}")),
)
_PII_CLUSTER_PATTERNS = (
    ("email_in_cluster", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("phone_in_cluster", re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?\d{3}[-.\s]?\d{4}[-.\s]?\d{4}(?!\d)")),
)


class SchemaValidationError(ValueError):
    """Raised when an exchange payload violates Cross-Repo Schema v1.0."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaValidationError(f"{path}: expected object, got {type(value).__name__}")
    return value


def _require_non_empty_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SchemaValidationError(f"{path}: expected non-empty string")
    return value


def _require_str(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise SchemaValidationError(f"{path}: expected string, got {type(value).__name__}")
    return value


def _require_safe_id(value: Any, path: str) -> str:
    s = _require_non_empty_str(value, path)
    if not _SAFE_ID_RE.fullmatch(s) or ".." in s:
        raise SchemaValidationError(f"{path}: unsafe identifier {value!r}")
    return s


def is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def is_uuid4(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value.lower()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write_bytes(target: Path, data: bytes) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as tmp:
        tmp.write(data)
        tmp_name = tmp.name
    os.replace(tmp_name, target)
    return target


def scan_for_secrets(obj: Any, path: str = "$") -> list[str]:
    """Recursively scan a JSON-serializable object for leaked credentials, cookies, or raw DMs."""
    findings: list[str] = []
    if isinstance(obj, dict):
        for key, val in obj.items():
            key_str = str(key)
            child_path = f"{path}.{key_str}"
            if _SECRET_KEY_RE.search(key_str) and val not in (None, "", False, [], {}):
                findings.append(f"{child_path}: forbidden credential/private key field")
            findings.extend(scan_for_secrets(val, child_path))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            findings.extend(scan_for_secrets(item, f"{path}[{idx}]"))
    elif isinstance(obj, str):
        for label, pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(obj):
                findings.append(f"{path}: matched secret pattern '{label}'")
    return findings


def assert_no_secrets(obj: Any) -> None:
    findings = scan_for_secrets(obj)
    if findings:
        raise SchemaValidationError("secret/privacy scan failed: " + "; ".join(findings))


def validate_channel_rule(rule: Any, path: str = "channel") -> dict[str, Any]:
    """Validate a single 8-field shengsheng channel configuration."""
    d = _require_dict(rule, path)
    if d.keys() != CHANNEL_FIELDS.keys():
        raise SchemaValidationError(
            f"{path}: channel rule requires exact keys {sorted(CHANNEL_FIELDS)}, got {sorted(d)}"
        )
    for field, allowed in CHANNEL_FIELDS.items():
        val = d[field]
        if isinstance(allowed, tuple):
            ok = val in allowed
        else:
            ok = _is_int(val) and 0 <= val <= allowed
        if not ok:
            raise SchemaValidationError(f"{path}.{field}: invalid value {val!r}")
    return dict(d)


def validate_channel_policy(policy: Any, path: str = "channel_policy") -> dict[str, Any]:
    """Validate the 7-channel policy snapshot and token budget exported to downstream repos."""
    d = _require_dict(policy, path)
    raw_channels = d.get("channels")
    token_budget = d.get("token_budget", 6000)
    if raw_channels is None and set(d.keys()) == set(CHANNELS):
        raw_channels = d
    channels_dict = _require_dict(raw_channels, f"{path}.channels")
    if set(channels_dict.keys()) != set(CHANNELS):
        raise SchemaValidationError(
            f"{path}.channels: must contain all 7 channels {list(CHANNELS)}, got {sorted(channels_dict)}"
        )
    validated_channels = {
        name: validate_channel_rule(channels_dict[name], f"{path}.channels.{name}")
        for name in CHANNELS
    }
    if not _is_int(token_budget) or token_budget <= 0:
        raise SchemaValidationError(f"{path}.token_budget: must be a positive integer")
    derived_open = [
        name
        for name in CHANNELS
        if validated_channels[name]["capture"] == "on" and validated_channels[name]["delivery"] != "off"
    ]
    if "open_channels" in d and d["open_channels"] is not None:
        supplied = d["open_channels"]
        if not isinstance(supplied, list) or not all(isinstance(c, str) for c in supplied):
            raise SchemaValidationError(f"{path}.open_channels: expected list of channel names")
        if set(supplied) != set(derived_open) or len(supplied) != len(derived_open):
            raise SchemaValidationError(
                f"{path}.open_channels: {supplied!r} disagrees with active rules {derived_open!r}"
            )
        open_channels = list(supplied)
    else:
        open_channels = derived_open
    runtime_auth_tier = d.get("runtime_auth_tier", "offline_ready")
    if runtime_auth_tier not in RUNTIME_AUTH_TIERS:
        raise SchemaValidationError(
            f"{path}.runtime_auth_tier: expected one of {RUNTIME_AUTH_TIERS}, got {runtime_auth_tier!r}"
        )
    return {
        "channels": validated_channels,
        "token_budget": token_budget,
        "open_channels": open_channels,
        "runtime_auth_tier": runtime_auth_tier,
    }


def detect_runtime_auth_tier(env: dict[str, str] | None = None) -> str:
    """Zero-Login First tier detection: local_cli -> byok -> offline_ready (never reads/returns secret values)."""
    import shutil

    environ = os.environ if env is None else env
    for cli_bin in ("codex", "claude", "agy"):
        if shutil.which(cli_bin):
            return "local_cli"
    for key_var in ("SHENGSHENG_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "LLM_API_KEY"):
        if environ.get(key_var, "").strip():
            return "byok"
    return "offline_ready"


def validate_expectation_receipt(receipt: Any, path: str = "expectation_receipt") -> dict[str, str]:
    d = _require_dict(receipt, path)
    target = _require_non_empty_str(d.get("target"), f"{path}.target")
    expected_signal = _require_non_empty_str(d.get("expected_signal"), f"{path}.expected_signal")
    return {"target": target, "expected_signal": expected_signal}


# ---------------------------------------------------------------------------
# 1. AuthorWorldSync v1
# ---------------------------------------------------------------------------

def validate_author_world_sync(data: Any) -> dict[str, Any]:
    d = _require_dict(data, "AuthorWorldSync")
    assert_no_secrets(d)
    if d.get("schema_version") != SCHEMA_VERSION:
        raise SchemaValidationError(
            f"AuthorWorldSync.schema_version: expected {SCHEMA_VERSION!r}, got {d.get('schema_version')!r}"
        )
    mind_id = _require_safe_id(d.get("mind_id"), "AuthorWorldSync.mind_id")
    world_epoch = d.get("world_epoch")
    if not _is_int(world_epoch) or world_epoch < 0:
        raise SchemaValidationError("AuthorWorldSync.world_epoch: must be an integer >= 0")
    rules_version = _require_non_empty_str(d.get("rules_version"), "AuthorWorldSync.rules_version")
    channel_policy = validate_channel_policy(d.get("channel_policy"), "AuthorWorldSync.channel_policy")

    # Environment
    env = _require_dict(d.get("environment"), "AuthorWorldSync.environment")
    env_id = _require_safe_id(env.get("env_id"), "AuthorWorldSync.environment.env_id")
    raw_signals = env.get("macro_signals")
    if not isinstance(raw_signals, list):
        raise SchemaValidationError("AuthorWorldSync.environment.macro_signals: expected list")
    macro_signals: list[dict[str, Any]] = []
    for idx, sig in enumerate(raw_signals):
        sp = f"AuthorWorldSync.environment.macro_signals[{idx}]"
        sd = _require_dict(sig, sp)
        signal_id = _require_safe_id(sd.get("signal_id"), f"{sp}.signal_id")
        summary = _require_non_empty_str(sd.get("summary"), f"{sp}.summary")
        raw_sources = sd.get("verified_sources")
        if not isinstance(raw_sources, list):
            raise SchemaValidationError(f"{sp}.verified_sources: expected list")
        verified_sources: list[dict[str, str]] = []
        for s_idx, src in enumerate(raw_sources):
            vp = f"{sp}.verified_sources[{s_idx}]"
            vd = _require_dict(src, vp)
            title = _require_non_empty_str(vd.get("title"), f"{vp}.title")
            url = _require_non_empty_str(vd.get("url"), f"{vp}.url")
            digest = vd.get("sha256")
            if not is_sha256_hex(digest):
                raise SchemaValidationError(f"{vp}.sha256: expected 64-char lowercase hex sha256")
            verified_sources.append({"title": title, "url": url, "sha256": digest})
        macro_signals.append({
            "signal_id": signal_id,
            "summary": summary,
            "verified_sources": verified_sources,
        })
    space_state = _require_dict(env.get("space_state"), "AuthorWorldSync.environment.space_state")
    constraints = env.get("constraints")
    if not isinstance(constraints, (dict, list)):
        raise SchemaValidationError("AuthorWorldSync.environment.constraints: expected object or list")

    # Author
    author = _require_dict(d.get("author"), "AuthorWorldSync.author")
    author_id = _require_safe_id(author.get("author_id"), "AuthorWorldSync.author.author_id")
    pen_name = _require_non_empty_str(author.get("pen_name"), "AuthorWorldSync.author.pen_name")
    sv = _require_dict(author.get("state_vector"), "AuthorWorldSync.author.state_vector")
    if set(sv.keys()) != set(AUTHOR_STATE_DIMENSIONS):
        raise SchemaValidationError(
            f"AuthorWorldSync.author.state_vector: expected exact keys {list(AUTHOR_STATE_DIMENSIONS)}, got {sorted(sv)}"
        )
    validated_sv: dict[str, float] = {}
    for dim in AUTHOR_STATE_DIMENSIONS:
        val = sv[dim]
        if not _is_finite_number(val) or not (0.0 <= float(val) <= 1.0):
            raise SchemaValidationError(
                f"AuthorWorldSync.author.state_vector.{dim}: expected finite float in [0.0, 1.0], got {val!r}"
            )
        validated_sv[dim] = float(val)
    blind_spots = author.get("blind_spots")
    if not isinstance(blind_spots, list) or not all(isinstance(b, str) and b.strip() for b in blind_spots):
        raise SchemaValidationError("AuthorWorldSync.author.blind_spots: expected list of non-empty strings")
    carried_question = _require_str(author.get("carried_question"), "AuthorWorldSync.author.carried_question")
    voice_ref = _require_non_empty_str(author.get("voice_ref"), "AuthorWorldSync.author.voice_ref")
    allowance = author.get("remaining_allowance")
    if _is_finite_number(allowance):
        if float(allowance) < 0:
            raise SchemaValidationError("AuthorWorldSync.author.remaining_allowance: cannot be negative")
    elif isinstance(allowance, dict):
        for k, v in allowance.items():
            if not isinstance(k, str) or not _is_finite_number(v) or float(v) < 0:
                raise SchemaValidationError(
                    f"AuthorWorldSync.author.remaining_allowance.{k}: expected non-negative number"
                )
    else:
        raise SchemaValidationError(
            "AuthorWorldSync.author.remaining_allowance: expected non-negative number or budget object"
        )

    # Commission
    comm = _require_dict(d.get("commission"), "AuthorWorldSync.commission")
    commission_id = _require_safe_id(comm.get("commission_id"), "AuthorWorldSync.commission.commission_id")
    target_medium = comm.get("target_medium")
    if target_medium not in VALID_MEDIA:
        raise SchemaValidationError(
            f"AuthorWorldSync.commission.target_medium: expected one of {VALID_MEDIA}, got {target_medium!r}"
        )
    motive = _require_non_empty_str(comm.get("motive"), "AuthorWorldSync.commission.motive")
    hard_constraints = comm.get("hard_constraints")
    if not isinstance(hard_constraints, list) or not all(isinstance(c, str) and c.strip() for c in hard_constraints):
        raise SchemaValidationError("AuthorWorldSync.commission.hard_constraints: expected list of non-empty strings")
    expectation_receipt = validate_expectation_receipt(
        comm.get("expectation_receipt"),
        "AuthorWorldSync.commission.expectation_receipt",
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "mind_id": mind_id,
        "world_epoch": world_epoch,
        "rules_version": rules_version,
        "channel_policy": channel_policy,
        "environment": {
            "env_id": env_id,
            "macro_signals": macro_signals,
            "space_state": dict(space_state),
            "constraints": dict(constraints) if isinstance(constraints, dict) else list(constraints),
        },
        "author": {
            "author_id": author_id,
            "pen_name": pen_name,
            "state_vector": validated_sv,
            "blind_spots": list(blind_spots),
            "carried_question": carried_question,
            "voice_ref": voice_ref,
            "remaining_allowance": dict(allowance) if isinstance(allowance, dict) else allowance,
        },
        "commission": {
            "commission_id": commission_id,
            "target_medium": target_medium,
            "motive": motive,
            "hard_constraints": list(hard_constraints),
            "expectation_receipt": expectation_receipt,
        },
    }


@dataclass(frozen=True)
class AuthorWorldSync:
    mind_id: str
    world_epoch: int
    rules_version: str
    channel_policy: dict[str, Any]
    environment: dict[str, Any]
    author: dict[str, Any]
    commission: dict[str, Any]
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        validated = validate_author_world_sync({
            "schema_version": self.schema_version,
            "mind_id": self.mind_id,
            "world_epoch": self.world_epoch,
            "rules_version": self.rules_version,
            "channel_policy": self.channel_policy,
            "environment": self.environment,
            "author": self.author,
            "commission": self.commission,
        })
        object.__setattr__(self, "channel_policy", validated["channel_policy"])
        object.__setattr__(self, "environment", validated["environment"])
        object.__setattr__(self, "author", validated["author"])
        object.__setattr__(self, "commission", validated["commission"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mind_id": self.mind_id,
            "world_epoch": self.world_epoch,
            "rules_version": self.rules_version,
            "channel_policy": self.channel_policy,
            "environment": self.environment,
            "author": self.author,
            "commission": self.commission,
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthorWorldSync:
        v = validate_author_world_sync(data)
        return cls(**v)

    @classmethod
    def from_json(cls, raw: str | bytes) -> AuthorWorldSync:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise SchemaValidationError(f"AuthorWorldSync: invalid JSON ({exc})") from exc
        return cls.from_dict(parsed)


def author_world_sync_path(exchange_dir: Path | str, mind_id: str, world_epoch: int) -> Path:
    safe_mind = _require_safe_id(mind_id, "mind_id")
    if not _is_int(world_epoch) or world_epoch < 0:
        raise SchemaValidationError("world_epoch must be an integer >= 0")
    return Path(exchange_dir) / "worlds" / f"{safe_mind}_e{world_epoch}.json"


def write_author_world_sync(exchange_dir: Path | str, payload: AuthorWorldSync | dict[str, Any]) -> Path:
    sync = payload if isinstance(payload, AuthorWorldSync) else AuthorWorldSync.from_dict(payload)
    target = author_world_sync_path(exchange_dir, sync.mind_id, sync.world_epoch)
    return _atomic_write_bytes(target, (sync.to_json(indent=2) + "\n").encode("utf-8"))


def read_author_world_sync(path: Path | str) -> AuthorWorldSync:
    return AuthorWorldSync.from_json(Path(path).read_bytes())


# ---------------------------------------------------------------------------
# 2. WorkPackage v1
# ---------------------------------------------------------------------------

def _is_documentary_form(form_tag: str) -> bool:
    lowered = form_tag.strip().lower()
    if lowered in DOCUMENTARY_FORM_TAGS:
        return True
    tokens = [t for t in re.split(r"[\s_/:.-]+", lowered) if t]
    return any(t in DOCUMENTARY_FORM_TAGS for t in tokens)


def _validate_rel_asset_path(rel_path: Any, path: str) -> str:
    raw = _require_non_empty_str(rel_path, path)
    if "\\" in raw or "\0" in raw or raw.startswith("/"):
        raise SchemaValidationError(f"{path}: asset rel_path must be a clean relative POSIX path")
    posix = PurePosixPath(raw)
    if not posix.parts or any(part in ("", ".", "..") for part in posix.parts):
        raise SchemaValidationError(f"{path}: asset rel_path escapes package root ({raw!r})")
    return posix.as_posix()


def validate_work_package(
    data: Any,
    package_dir: Path | str | None = None,
    verify_files: bool = False,
) -> dict[str, Any]:
    d = _require_dict(data, "WorkPackage")
    assert_no_secrets(d)
    if d.get("schema_version") != SCHEMA_VERSION:
        raise SchemaValidationError(
            f"WorkPackage.schema_version: expected {SCHEMA_VERSION!r}, got {d.get('schema_version')!r}"
        )
    work_id = d.get("work_id")
    if not is_uuid4(work_id):
        raise SchemaValidationError(f"WorkPackage.work_id: expected lowercase UUIDv4, got {work_id!r}")
    edition = d.get("edition")
    if not _is_int(edition) or edition < 1:
        raise SchemaValidationError("WorkPackage.edition: expected integer >= 1")
    commission_id = _require_safe_id(d.get("commission_id"), "WorkPackage.commission_id")
    mind_id = _require_safe_id(d.get("mind_id"), "WorkPackage.mind_id")
    author_id = _require_safe_id(d.get("author_id"), "WorkPackage.author_id")
    env_id = _require_safe_id(d.get("env_id"), "WorkPackage.env_id")
    medium = d.get("medium")
    if medium not in VALID_MEDIA:
        raise SchemaValidationError(f"WorkPackage.medium: expected one of {VALID_MEDIA}, got {medium!r}")
    title = _require_non_empty_str(d.get("title"), "WorkPackage.title")
    subtitle = _require_str(d.get("subtitle"), "WorkPackage.subtitle")
    abstract = _require_non_empty_str(d.get("abstract"), "WorkPackage.abstract")
    form_tag = _require_non_empty_str(d.get("form_tag"), "WorkPackage.form_tag")

    # Lineage
    lineage = _require_dict(d.get("lineage"), "WorkPackage.lineage")
    parent_work_id = lineage.get("parent_work_id")
    if parent_work_id is not None:
        _require_safe_id(parent_work_id, "WorkPackage.lineage.parent_work_id")
    carried_from = _require_str(lineage.get("carried_from"), "WorkPackage.lineage.carried_from")
    growth_delta = lineage.get("growth_delta")
    if not isinstance(growth_delta, (str, dict)):
        raise SchemaValidationError("WorkPackage.lineage.growth_delta: expected string or object")
    remaining_question = _require_str(lineage.get("remaining_question"), "WorkPackage.lineage.remaining_question")

    # Primary sources
    raw_sources = d.get("primary_sources")
    if not isinstance(raw_sources, list):
        raise SchemaValidationError("WorkPackage.primary_sources: expected list")
    primary_sources: list[dict[str, Any]] = []
    distinct_locators: set[str] = set()
    distinct_titles: set[str] = set()
    for idx, src in enumerate(raw_sources):
        sp = f"WorkPackage.primary_sources[{idx}]"
        sd = _require_dict(src, sp)
        src_title = _require_non_empty_str(sd.get("title"), f"{sp}.title")
        if "sha256" in sd and sd["sha256"] is not None and not is_sha256_hex(sd["sha256"]):
            raise SchemaValidationError(f"{sp}.sha256: invalid sha256 digest")
        locator = str(
            sd.get("url") or sd.get("archive_ref") or sd.get("source_id") or src_title
        ).strip().lower()
        distinct_locators.add(locator)
        distinct_titles.add(src_title.strip().lower())
        primary_sources.append(dict(sd))
    if _is_documentary_form(form_tag):
        if len(primary_sources) < 2 or len(distinct_locators) < 2 or len(distinct_titles) < 2:
            raise SchemaValidationError(
                f"WorkPackage.primary_sources: documentary/historical form {form_tag!r} requires >= 2 independent primary sources"
            )
    elif len(primary_sources) < 1:
        raise SchemaValidationError(
            "WorkPackage.primary_sources: requires at least 1 world anchor or inspiration source"
        )

    # Assets
    raw_assets = d.get("assets")
    if not isinstance(raw_assets, list) or not raw_assets:
        raise SchemaValidationError("WorkPackage.assets: expected non-empty list")
    assets: list[dict[str, Any]] = []
    seen_asset_ids: set[str] = set()
    pkg_root = Path(package_dir).resolve() if package_dir is not None else None
    for idx, asset in enumerate(raw_assets):
        ap = f"WorkPackage.assets[{idx}]"
        ad = _require_dict(asset, ap)
        asset_id = _require_safe_id(ad.get("asset_id"), f"{ap}.asset_id")
        if asset_id in seen_asset_ids:
            raise SchemaValidationError(f"{ap}.asset_id: duplicate asset_id {asset_id!r}")
        seen_asset_ids.add(asset_id)
        role = ad.get("role")
        if role not in VALID_ASSET_ROLES:
            raise SchemaValidationError(f"{ap}.role: expected one of {VALID_ASSET_ROLES}, got {role!r}")
        rel_path = _validate_rel_asset_path(ad.get("rel_path"), f"{ap}.rel_path")
        mime = _require_non_empty_str(ad.get("mime"), f"{ap}.mime")
        digest = ad.get("sha256")
        if not is_sha256_hex(digest):
            raise SchemaValidationError(f"{ap}.sha256: expected 64-char lowercase hex sha256")
        nbytes = ad.get("bytes")
        if not _is_int(nbytes) or nbytes < 0:
            raise SchemaValidationError(f"{ap}.bytes: expected non-negative integer")
        rights_basis = ad.get("rights_basis")
        if rights_basis not in VALID_RIGHTS_BASIS:
            raise SchemaValidationError(
                f"{ap}.rights_basis: expected one of {VALID_RIGHTS_BASIS}, got {rights_basis!r}"
            )
        ai_disclosure = ad.get("ai_disclosure_required")
        if not isinstance(ai_disclosure, bool):
            raise SchemaValidationError(f"{ap}.ai_disclosure_required: expected boolean")
        if rights_basis in AI_DISCLOSURE_RIGHTS and not ai_disclosure:
            raise SchemaValidationError(
                f"{ap}.ai_disclosure_required: must be True when rights_basis is {rights_basis!r}"
            )
        prov = _require_dict(ad.get("provenance"), f"{ap}.provenance")
        provider = _require_non_empty_str(prov.get("provider"), f"{ap}.provenance.provider")
        model = _require_non_empty_str(prov.get("model"), f"{ap}.provenance.model")
        credits_used = prov.get("credits_used")
        if not _is_finite_number(credits_used) or float(credits_used) < 0:
            raise SchemaValidationError(f"{ap}.provenance.credits_used: expected non-negative number")

        if verify_files:
            if pkg_root is None:
                raise SchemaValidationError("verify_files=True requires package_dir")
            full_path = (pkg_root / rel_path).resolve()
            if pkg_root not in full_path.parents or not full_path.is_file():
                raise SchemaValidationError(f"{ap}.rel_path: missing file {rel_path!r}")
            file_bytes = full_path.read_bytes()
            if len(file_bytes) != nbytes:
                raise SchemaValidationError(
                    f"{ap}.bytes: manifest says {nbytes}, actual file has {len(file_bytes)} bytes"
                )
            actual_sha = sha256_bytes(file_bytes)
            if actual_sha != digest:
                raise SchemaValidationError(
                    f"{ap}.sha256: manifest says {digest}, actual file has {actual_sha}"
                )
            if mime.startswith("text/") or mime in ("application/json", "image/svg+xml"):
                assert_no_secrets(file_bytes.decode("utf-8", errors="replace"))

        assets.append({
            "asset_id": asset_id,
            "role": role,
            "rel_path": rel_path,
            "mime": mime,
            "sha256": digest,
            "bytes": nbytes,
            "rights_basis": rights_basis,
            "ai_disclosure_required": ai_disclosure,
            "provenance": {
                "provider": provider,
                "model": model,
                "credits_used": credits_used,
            },
        })

    # Quality probes
    probes = _require_dict(d.get("quality_probes"), "WorkPackage.quality_probes")
    deadlock_rate = probes.get("deadlock_rate")
    if not _is_finite_number(deadlock_rate) or not (0.0 <= float(deadlock_rate) <= 1.0):
        raise SchemaValidationError("WorkPackage.quality_probes.deadlock_rate: expected number in [0.0, 1.0]")
    tti_ms = probes.get("tti_ms")
    if not _is_finite_number(tti_ms) or float(tti_ms) < 0:
        raise SchemaValidationError("WorkPackage.quality_probes.tti_ms: expected non-negative number")
    style_escapes = probes.get("style_escapes")
    if not _is_int(style_escapes) or style_escapes < 0:
        raise SchemaValidationError("WorkPackage.quality_probes.style_escapes: expected non-negative integer")

    # Safety iron laws
    safety = _require_dict(d.get("safety"), "WorkPackage.safety")
    if safety.get("mode") != "draft":
        raise SchemaValidationError(f"WorkPackage.safety.mode: must be 'draft', got {safety.get('mode')!r}")
    if safety.get("approval_required") is not True:
        raise SchemaValidationError("WorkPackage.safety.approval_required: must be True")
    if safety.get("secret_scan_ok") is not True:
        raise SchemaValidationError("WorkPackage.safety.secret_scan_ok: must be True")

    return {
        "schema_version": SCHEMA_VERSION,
        "work_id": work_id,
        "edition": edition,
        "commission_id": commission_id,
        "mind_id": mind_id,
        "author_id": author_id,
        "env_id": env_id,
        "medium": medium,
        "title": title,
        "subtitle": subtitle,
        "abstract": abstract,
        "form_tag": form_tag,
        "lineage": {
            "parent_work_id": parent_work_id,
            "carried_from": carried_from,
            "growth_delta": dict(growth_delta) if isinstance(growth_delta, dict) else growth_delta,
            "remaining_question": remaining_question,
        },
        "primary_sources": primary_sources,
        "assets": assets,
        "quality_probes": {
            "deadlock_rate": float(deadlock_rate),
            "tti_ms": float(tti_ms),
            "style_escapes": style_escapes,
        },
        "safety": {
            "mode": "draft",
            "approval_required": True,
            "secret_scan_ok": True,
        },
    }


@dataclass(frozen=True)
class WorkPackage:
    work_id: str
    edition: int
    commission_id: str
    mind_id: str
    author_id: str
    env_id: str
    medium: str
    title: str
    subtitle: str
    abstract: str
    form_tag: str
    lineage: dict[str, Any]
    primary_sources: list[dict[str, Any]]
    assets: list[dict[str, Any]]
    quality_probes: dict[str, Any]
    safety: dict[str, Any]
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        validated = validate_work_package({
            "schema_version": self.schema_version,
            "work_id": self.work_id,
            "edition": self.edition,
            "commission_id": self.commission_id,
            "mind_id": self.mind_id,
            "author_id": self.author_id,
            "env_id": self.env_id,
            "medium": self.medium,
            "title": self.title,
            "subtitle": self.subtitle,
            "abstract": self.abstract,
            "form_tag": self.form_tag,
            "lineage": self.lineage,
            "primary_sources": self.primary_sources,
            "assets": self.assets,
            "quality_probes": self.quality_probes,
            "safety": self.safety,
        })
        object.__setattr__(self, "lineage", validated["lineage"])
        object.__setattr__(self, "primary_sources", validated["primary_sources"])
        object.__setattr__(self, "assets", validated["assets"])
        object.__setattr__(self, "quality_probes", validated["quality_probes"])
        object.__setattr__(self, "safety", validated["safety"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "work_id": self.work_id,
            "edition": self.edition,
            "commission_id": self.commission_id,
            "mind_id": self.mind_id,
            "author_id": self.author_id,
            "env_id": self.env_id,
            "medium": self.medium,
            "title": self.title,
            "subtitle": self.subtitle,
            "abstract": self.abstract,
            "form_tag": self.form_tag,
            "lineage": self.lineage,
            "primary_sources": self.primary_sources,
            "assets": self.assets,
            "quality_probes": self.quality_probes,
            "safety": self.safety,
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=True)

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        package_dir: Path | str | None = None,
        verify_files: bool = False,
    ) -> WorkPackage:
        v = validate_work_package(data, package_dir=package_dir, verify_files=verify_files)
        return cls(**v)

    @classmethod
    def from_json(
        cls,
        raw: str | bytes,
        package_dir: Path | str | None = None,
        verify_files: bool = False,
    ) -> WorkPackage:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise SchemaValidationError(f"WorkPackage: invalid JSON ({exc})") from exc
        return cls.from_dict(parsed, package_dir=package_dir, verify_files=verify_files)


def work_package_dir(exchange_dir: Path | str, work_id: str, edition: int) -> Path:
    if not is_uuid4(work_id):
        raise SchemaValidationError(f"work_id must be lowercase UUIDv4, got {work_id!r}")
    if not _is_int(edition) or edition < 1:
        raise SchemaValidationError("edition must be an integer >= 1")
    return Path(exchange_dir) / "works" / f"{work_id}_v{edition}"


def work_package_manifest_path(exchange_dir: Path | str, work_id: str, edition: int) -> Path:
    return work_package_dir(exchange_dir, work_id, edition) / "manifest.json"


def write_work_package(
    exchange_dir: Path | str,
    payload: WorkPackage | dict[str, Any],
    verify_files: bool = False,
) -> Path:
    pkg = payload if isinstance(payload, WorkPackage) else WorkPackage.from_dict(payload)
    target_dir = work_package_dir(exchange_dir, pkg.work_id, pkg.edition)
    if verify_files:
        validate_work_package(pkg.to_dict(), package_dir=target_dir, verify_files=True)
    manifest_path = target_dir / "manifest.json"
    return _atomic_write_bytes(manifest_path, (pkg.to_json(indent=2) + "\n").encode("utf-8"))


def read_work_package(path_or_dir: Path | str, verify_files: bool = False) -> WorkPackage:
    p = Path(path_or_dir)
    manifest_path = p / "manifest.json" if p.is_dir() else p
    return WorkPackage.from_json(
        manifest_path.read_bytes(),
        package_dir=manifest_path.parent,
        verify_files=verify_files,
    )


# ---------------------------------------------------------------------------
# 3. FeedbackBatch v1 & FeedbackEvent v1
# ---------------------------------------------------------------------------

def compute_eligibility(sample_n: int) -> str:
    if not _is_int(sample_n) or sample_n < 0:
        raise SchemaValidationError("sample_n must be a non-negative integer")
    return "OBSERVATION_ONLY" if sample_n < MIN_ELIGIBLE_SAMPLE_N else "ELIGIBLE"


def validate_feedback_event(data: Any) -> dict[str, Any]:
    d = _require_dict(data, "FeedbackEvent")
    assert_no_secrets(d)
    if d.get("schema_version") != SCHEMA_VERSION:
        raise SchemaValidationError(
            f"FeedbackEvent.schema_version: expected {SCHEMA_VERSION!r}, got {d.get('schema_version')!r}"
        )
    event_id = _require_safe_id(d.get("event_id"), "FeedbackEvent.event_id")
    ts = d.get("ts")
    if isinstance(ts, str):
        if not ts.strip():
            raise SchemaValidationError("FeedbackEvent.ts: timestamp string cannot be empty")
    elif not _is_finite_number(ts) or float(ts) < 0:
        raise SchemaValidationError("FeedbackEvent.ts: expected non-negative epoch number or ISO-8601 string")

    work_id = _require_safe_id(d.get("work_id"), "FeedbackEvent.work_id")
    author_id = _require_safe_id(d.get("author_id"), "FeedbackEvent.author_id")
    source_kind = d.get("source_kind")
    if source_kind not in FEEDBACK_SOURCE_KINDS:
        raise SchemaValidationError(
            f"FeedbackEvent.source_kind: expected one of {FEEDBACK_SOURCE_KINDS}, got {source_kind!r}"
        )
    provenance = d.get("provenance")
    if provenance not in FEEDBACK_PROVENANCES:
        raise SchemaValidationError(
            f"FeedbackEvent.provenance: expected one of {FEEDBACK_PROVENANCES}, got {provenance!r}"
        )
    window = d.get("window")
    if window not in FEEDBACK_WINDOWS:
        raise SchemaValidationError(
            f"FeedbackEvent.window: expected one of {FEEDBACK_WINDOWS}, got {window!r}"
        )
    sample_n = d.get("sample_n")
    if not _is_int(sample_n) or sample_n < 0:
        raise SchemaValidationError("FeedbackEvent.sample_n: expected non-negative integer")
    eligibility = d.get("eligibility")
    if eligibility not in FEEDBACK_ELIGIBILITIES:
        raise SchemaValidationError(
            f"FeedbackEvent.eligibility: expected one of {FEEDBACK_ELIGIBILITIES}, got {eligibility!r}"
        )
    expected_eligibility = compute_eligibility(sample_n)
    if sample_n < MIN_ELIGIBLE_SAMPLE_N and eligibility != "OBSERVATION_ONLY":
        raise SchemaValidationError(
            f"FeedbackEvent.eligibility: sample_n={sample_n} < {MIN_ELIGIBLE_SAMPLE_N} must be 'OBSERVATION_ONLY'"
        )
    if sample_n >= MIN_ELIGIBLE_SAMPLE_N and eligibility != expected_eligibility:
        raise SchemaValidationError(
            f"FeedbackEvent.eligibility: sample_n={sample_n} >= {MIN_ELIGIBLE_SAMPLE_N} must be 'ELIGIBLE'"
        )

    raw_metrics = _require_dict(d.get("metrics"), "FeedbackEvent.metrics")
    if not raw_metrics:
        raise SchemaValidationError("FeedbackEvent.metrics: expected non-empty metrics dictionary")
    metrics: dict[str, float | int | None] = {}
    for k, v in raw_metrics.items():
        key = _require_non_empty_str(k, "FeedbackEvent.metrics.<key>")
        if v is None:
            metrics[key] = None
        elif _is_finite_number(v):
            metrics[key] = v
        else:
            raise SchemaValidationError(
                f"FeedbackEvent.metrics.{key}: expected finite number or null (None), got {v!r}"
            )

    clusters = d.get("qualitative_clusters")
    if not isinstance(clusters, list):
        raise SchemaValidationError("FeedbackEvent.qualitative_clusters: expected list of desensitized tags")
    validated_clusters: list[str] = []
    for idx, tag in enumerate(clusters):
        tp = f"FeedbackEvent.qualitative_clusters[{idx}]"
        s = _require_non_empty_str(tag, tp)
        if len(s) > 120 or "\n" in s:
            raise SchemaValidationError(f"{tp}: qualitative cluster must be a short desensitized tag (<=120 chars)")
        for label, pattern in _PII_CLUSTER_PATTERNS:
            if pattern.search(s):
                raise SchemaValidationError(f"{tp}: detected PII ({label}) in qualitative cluster")
        validated_clusters.append(s)

    return {
        "schema_version": SCHEMA_VERSION,
        "event_id": event_id,
        "ts": ts,
        "work_id": work_id,
        "author_id": author_id,
        "source_kind": source_kind,
        "provenance": provenance,
        "window": window,
        "sample_n": sample_n,
        "eligibility": eligibility,
        "metrics": metrics,
        "qualitative_clusters": validated_clusters,
    }


def validate_feedback_batch(events: Any) -> list[dict[str, Any]]:
    if not isinstance(events, list) or not events:
        raise SchemaValidationError("FeedbackBatch: expected non-empty list of FeedbackEvent objects")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(events):
        ev = validate_feedback_event(item)
        if ev["event_id"] in seen_ids:
            raise SchemaValidationError(
                f"FeedbackBatch[{idx}].event_id: duplicate event_id {ev['event_id']!r}"
            )
        seen_ids.add(ev["event_id"])
        validated.append(ev)
    return validated


@dataclass(frozen=True)
class FeedbackEvent:
    event_id: str
    ts: float | int | str
    work_id: str
    author_id: str
    source_kind: str
    provenance: str
    window: str
    sample_n: int
    eligibility: str
    metrics: dict[str, float | int | None]
    qualitative_clusters: list[str]
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        validated = validate_feedback_event({
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "ts": self.ts,
            "work_id": self.work_id,
            "author_id": self.author_id,
            "source_kind": self.source_kind,
            "provenance": self.provenance,
            "window": self.window,
            "sample_n": self.sample_n,
            "eligibility": self.eligibility,
            "metrics": self.metrics,
            "qualitative_clusters": self.qualitative_clusters,
        })
        object.__setattr__(self, "metrics", validated["metrics"])
        object.__setattr__(self, "qualitative_clusters", validated["qualitative_clusters"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "ts": self.ts,
            "work_id": self.work_id,
            "author_id": self.author_id,
            "source_kind": self.source_kind,
            "provenance": self.provenance,
            "window": self.window,
            "sample_n": self.sample_n,
            "eligibility": self.eligibility,
            "metrics": self.metrics,
            "qualitative_clusters": self.qualitative_clusters,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FeedbackEvent:
        v = validate_feedback_event(data)
        return cls(**v)

    @classmethod
    def from_json(cls, raw: str | bytes) -> FeedbackEvent:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise SchemaValidationError(f"FeedbackEvent: invalid JSON ({exc})") from exc
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class FeedbackBatch:
    batch_id: str
    events: tuple[FeedbackEvent, ...]

    def __init__(self, batch_id: str, events: list[FeedbackEvent | dict[str, Any]] | tuple[FeedbackEvent, ...]) -> None:
        safe_batch = _require_safe_id(batch_id, "FeedbackBatch.batch_id")
        raw_dicts = [e.to_dict() if isinstance(e, FeedbackEvent) else e for e in events]
        validated = validate_feedback_batch(raw_dicts)
        object.__setattr__(self, "batch_id", safe_batch)
        object.__setattr__(self, "events", tuple(FeedbackEvent(**ev) for ev in validated))

    def to_dicts(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.events]

    def to_jsonl(self) -> str:
        return "\n".join(e.to_json() for e in self.events) + "\n"

    def eligible_events(self) -> list[FeedbackEvent]:
        return [e for e in self.events if e.eligibility == "ELIGIBLE"]

    def observation_only_events(self) -> list[FeedbackEvent]:
        return [e for e in self.events if e.eligibility == "OBSERVATION_ONLY"]

    @classmethod
    def from_dicts(cls, batch_id: str, rows: list[dict[str, Any]]) -> FeedbackBatch:
        return cls(batch_id=batch_id, events=rows)

    @classmethod
    def from_jsonl(cls, raw: str | bytes, batch_id: str = "batch") -> FeedbackBatch:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            raise SchemaValidationError("FeedbackBatch: empty JSONL input")
        rows: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise SchemaValidationError(f"FeedbackBatch line {idx + 1}: invalid JSON ({exc})") from exc
        return cls(batch_id=batch_id, events=rows)


def dumps_feedback_jsonl(events: list[FeedbackEvent | dict[str, Any]] | FeedbackBatch) -> str:
    batch = events if isinstance(events, FeedbackBatch) else FeedbackBatch("batch", events)
    return batch.to_jsonl()


def loads_feedback_jsonl(raw: str | bytes, batch_id: str = "batch") -> FeedbackBatch:
    return FeedbackBatch.from_jsonl(raw, batch_id=batch_id)


def feedback_batch_path(exchange_dir: Path | str, batch_id: str) -> Path:
    safe_batch = _require_safe_id(batch_id, "batch_id")
    return Path(exchange_dir) / "feedback" / f"{safe_batch}.jsonl"


def write_feedback_batch(
    exchange_dir: Path | str,
    batch: FeedbackBatch | list[FeedbackEvent | dict[str, Any]],
    batch_id: str | None = None,
) -> Path:
    if isinstance(batch, FeedbackBatch):
        resolved = batch
    else:
        if not batch_id:
            raise SchemaValidationError("batch_id is required when writing a raw event list")
        resolved = FeedbackBatch(batch_id=batch_id, events=batch)
    target = feedback_batch_path(exchange_dir, resolved.batch_id)
    return _atomic_write_bytes(target, resolved.to_jsonl().encode("utf-8"))


def read_feedback_batch(path: Path | str) -> FeedbackBatch:
    p = Path(path)
    stem = p.stem or "batch"
    return FeedbackBatch.from_jsonl(p.read_bytes(), batch_id=stem)
