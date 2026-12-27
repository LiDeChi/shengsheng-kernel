"""Proposition A: Asymmetric Dual-Layer Harness (Slow/Meta Mind + Fast Model).

Architecture & Invariants:
- Zero changes to ``shengsheng/*`` (preserves frozen seam contracts and 1800 LOC ceiling).
- **Fast Layer** (``fast_turn``): receives ONLY the open-channel gated projection
  ``O_t^fast = Pi_{Theta_{v(t)}}(B_t, u_t)`` over the 7 declarative channels
  (``capture == "on" and delivery != "off"``). Has zero privilege to mutate ``rules/``
  or ``meta_context.md``. Appends interaction telemetry to ``log/events.jsonl`` and
  ``data/harness/fast_buffer.jsonl``.
- **Slow / Meta Mind Layer** (``maybe_wake_slow`` / ``wake_slow``): wakes asynchronously
  on accumulated fast turns (``Delta_t >= K``), new ``sys/pain.jsonl`` friction/veto
  entries, or ``ExpectationReceipt`` prediction error ``> tau``. Reads full telemetry +
  content-addressed ``WebKnowledgeProbe`` evidence + ``FeedbackBatch v1`` digests, then:
    1. Reconfigures 7-channel gates/weights via ``Rules.set_param("channels", ...)``
       without writing ``data/assemble.js`` (preserving 7-channel declarative audit);
    2. Self-regulates subsequent context in ``data/harness/meta_context.md`` and
       schedules ``next_timer_s``;
    3. Emits a falsifiable ``ExpectationReceipt(target, expected_signal)``.
- Every Fast and Slow model wake executes through ``Kernel._wake``, keeping
  ``replay_all(kernel)`` at 100.0% fidelity.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import threading
import uuid
from typing import Any

from shengsheng.body import DESIGNER, KERNEL, canonical, count_lines, sha256
from shengsheng.desk import DESK, manifest as build_desk_manifest
from shengsheng.kernel import DEFAULT_PARAMS, MIND, OBSERVATION, Kernel
from shengsheng.replay import replay_all
from shengsheng.rules import CHANNEL_FIELDS, CHANNELS, RuleError, validate_channel

from .schemas import (
    FeedbackBatch,
    FeedbackEvent,
    detect_runtime_auth_tier,
    validate_channel_policy,
    validate_expectation_receipt,
)
from .web_probe import EVIDENCE_LATEST_MD, WebKnowledgeProbe

HARNESS_ACTOR = "harness"
HARNESS_ORIGIN = "env"

FAST_BUFFER_PATH = "data/harness/fast_buffer.jsonl"
META_CONTEXT_PATH = "data/harness/meta_context.md"
SLOW_ENVELOPE_PATH = "data/harness/slow_envelope.md"
EXPECTATION_PATH = "data/harness/expectation.json"
HARNESS_STATE_PATH = "data/harness/state.json"
PENDING_QUERIES_PATH = "data/harness/pending_queries.json"
FEEDBACK_DIGEST_PATH = "data/harness/feedback_digest.json"
PAIN_PATH = "sys/pain.jsonl"

MAX_META_CONTEXT_BYTES = 4096

# Declarative assembly shared by Fast (desk_turn -> view.desk=True) and Slow (view.desk=False).
# Because slow_envelope.md is populated only during Slow wakes and cleared to b"" otherwise
# (with omit_empty=True), Fast turns never receive meta_context, pain, or closed channels,
# while FrozenView replays both Fast and Slow calls 100% identically from blobs/.
HARNESS_ASSEMBLY: dict[str, Any] = {
    "steps": [
        {"id": "identity", "source": "file", "path": "data/identity.md", "role": "system"},
        {"id": "slow_envelope", "source": "file", "path": SLOW_ENVELOPE_PATH, "omit_empty": True},
        {"id": "dirty", "source": "file", "path": "wake/dirty.json", "label": "未处理的变动", "omit_empty": True},
        {"id": "history", "source": "log_tail", "n": "$recent_events_n", "label": "最近的经历", "omit_empty": True},
        {"id": "trigger", "source": "trigger", "label": "本次唤醒原因"},
        {"id": "format", "source": "json_field", "path": OBSERVATION, "field": "format", "omit_empty": True},
        {
            "id": "observations",
            "source": "channels",
            "path": OBSERVATION,
            "rules": "$channels",
            "label": "环境里观察到的",
        },
        {"id": "user", "source": "json_field", "path": OBSERVATION, "field": "user", "omit_empty": True},
    ]
}


def _tokenize_signal(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]", text.lower()))


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.S)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(stripped)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if 0 <= start < end:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_delivered_channels(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Extract per-channel delivered text blocks from assembled messages."""
    delivered: dict[str, str] = {}
    marker = "## 环境里观察到的\n"
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, str) or not content.startswith(marker):
            continue
        body = content[len(marker) :]
        if not body.strip():
            continue
        parts = re.split(r"(?m)^### (\w+)\n", body)
        for idx in range(1, len(parts) - 1, 2):
            ch_name = parts[idx].strip()
            ch_body = parts[idx + 1].strip()
            if ch_name in CHANNELS:
                delivered[ch_name] = ch_body
    return delivered


def compute_expectation_mismatch(
    receipt: dict[str, Any] | None,
    recent_fast_rows: list[dict[str, Any]],
    new_pains: list[dict[str, Any]],
    feedback_events: list[dict[str, Any]] | None = None,
) -> float:
    """Compute prediction error S_t in [0.0, 1.0] against an active ExpectationReceipt."""
    if not receipt or not receipt.get("target") or not receipt.get("expected_signal"):
        return 0.0
    target = str(receipt["target"]).strip()
    expected = str(receipt["expected_signal"]).strip()
    expected_lower = expected.lower()

    # Direct pain/veto contradiction check
    for pain in new_pains:
        if pain.get("kind") in ("veto", "human_friction"):
            if target in ("*", "layout", "desk", "user_intent", str(pain.get("target", ""))):
                return 1.0
            if "no_veto" in expected_lower or "keep" in expected_lower:
                return 1.0

    observed_chunks: list[str] = []
    if recent_fast_rows:
        latest_row = recent_fast_rows[-1]
        if target in CHANNELS:
            if target in latest_row.get("cited_channels", []):
                observed_chunks.append(target)
            observed_chunks.append(str(latest_row.get("user_text", "")))
        else:
            observed_chunks.append(str(latest_row.get("user_text", "")))
            observed_chunks.append(str(latest_row.get("response_text", "")))

    for fb in (feedback_events or [])[-2:]:
        if target in ("*", "feedback", fb.get("work_id"), fb.get("author_id")):
            observed_chunks.extend(fb.get("qualitative_clusters") or [])

    combined = " ".join(c for c in observed_chunks if c).strip()
    if not combined:
        return 0.0

    exp_tokens = _tokenize_signal(expected)
    if not exp_tokens:
        return 0.0
    obs_tokens = _tokenize_signal(combined)
    overlap = len(exp_tokens & obs_tokens) / len(exp_tokens)
    return round(max(0.0, min(1.0, 1.0 - overlap)), 4)


@dataclass(frozen=True)
class SlowWakeDecision:
    should_wake: bool
    reasons: tuple[dict[str, Any], ...]
    surprise_score: float
    unread_fast_turns: int
    new_pain_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_wake": self.should_wake,
            "reasons": list(self.reasons),
            "surprise_score": self.surprise_score,
            "unread_fast_turns": self.unread_fast_turns,
            "new_pain_count": self.new_pain_count,
        }


class DeterministicFastModel:
    """Offline deterministic Fast Model stand-in (zero API keys, zero mock framework)."""

    name = "fast-deterministic"

    def __init__(self) -> None:
        self.calls = 0
        self.last_messages: list[dict[str, Any]] = []
        self.last_tools: list[dict[str, Any]] | None = None

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.calls += 1
        self.last_messages = messages
        self.last_tools = tools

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
                if user_tokens & _tokenize_signal(line_clean):
                    if ch_name not in cited:
                        cited.append(ch_name)
                    matched_snippets.append(f"[{ch_name}] {line_clean[:72]}")
                    break

        digest = sha256(canonical(messages))[:10]
        if matched_snippets:
            summary = " | ".join(matched_snippets[:3])
            reply = f"fast:{digest} cited({','.join(cited)}): {summary}"
        else:
            open_list = ",".join(sorted(delivered.keys())) or "none"
            reply = f"fast:{digest} channels({open_list}) -> {user_msg[:64]}"

        tool_calls: list[dict[str, Any]] = []
        if tools and ("组件" in user_msg or "游戏" in user_msg or "stage" in user_msg.lower()):
            first_tool = tools[0]["function"]["name"]
            tool_calls.append({"id": f"fast-tc-{self.calls}", "name": first_tool, "args": {"prompt": user_msg[:60]}})

        prompt_bytes = sum(
            len(canonical(m["content"])) if isinstance(m["content"], list) else len(str(m["content"]).encode("utf-8"))
            for m in messages
        )
        completion_bytes = len(reply.encode("utf-8"))
        return {
            "text": reply,
            "prompt_tokens": max(1, prompt_bytes // 4),
            "completion_tokens": max(1, completion_bytes // 4),
            "tool_calls": tool_calls,
        }


class DeterministicSlowModel:
    """Offline deterministic Slow/Meta Mind stand-in that gates channels and updates beliefs."""

    name = "slow-meta-deterministic"

    def __init__(self, default_timer_s: int = 300) -> None:
        self.calls = 0
        self.default_timer_s = default_timer_s
        self.last_messages: list[dict[str, Any]] = []
        self.last_envelope: dict[str, Any] = {}

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.calls += 1
        self.last_messages = messages

        envelope: dict[str, Any] = {}
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str) and "<!-- SLOW_ENVELOPE_JSON:" in content:
                match = re.search(r"<!-- SLOW_ENVELOPE_JSON:\s*(\{.*?\})\s*-->", content, flags=re.S)
                if match:
                    try:
                        envelope = json.loads(match.group(1))
                    except ValueError:
                        envelope = {}
                break
        self.last_envelope = envelope

        stats = envelope.get("channel_stats") or {}
        pains = envelope.get("new_pains") or []
        fast_rows = envelope.get("recent_fast_rows") or []
        evidence_hashes = envelope.get("evidence_sha256s") or []
        dominant_topics = envelope.get("dominant_user_tokens") or []

        channel_updates: dict[str, dict[str, Any]] = {}
        for ch_name, ch_stat in stats.items():
            if ch_name == "history":
                # Keep history open but compact
                channel_updates[ch_name] = {"capture": "on", "delivery": "brief", "window": 6, "budget": 1200, "weight": 85}
                continue
            delivered_turns = int(ch_stat.get("delivered_turns", 0))
            cited_turns = int(ch_stat.get("cited_turns", 0))
            delivered_chars = int(ch_stat.get("delivered_chars", 0))
            if delivered_turns >= 1 and cited_turns == 0 and delivered_chars > 0:
                # High-noise unused channel: gate off delivery/capture to compress fast context
                channel_updates[ch_name] = {"capture": "off", "delivery": "off", "budget": 0, "weight": 10}
            elif cited_turns >= 1:
                # High-SNR cited channel: prioritize and keep open with focused budget
                channel_updates[ch_name] = {"capture": "on", "delivery": "full", "budget": 1600, "weight": 95}

        for pain in pains:
            if pain.get("kind") in ("human_friction", "veto"):
                # On layout/component friction, open component & interactions channels in brief mode to observe recovery
                channel_updates["component"] = {"capture": "on", "delivery": "brief", "budget": 800, "weight": 80}
                channel_updates["interactions"] = {"capture": "on", "delivery": "brief", "budget": 800, "weight": 80}

        topic_summary = " ".join(dominant_topics[:6]) if dominant_topics else "steady_dialogue"
        ev_refs = ", ".join(f"blob:{h[:12]}" for h in evidence_hashes[:3]) or "none"
        meta_lines = [
            f"# Meta-Mind Context (cycle {self.calls})",
            f"- Active focus: {topic_summary}",
            f"- Verified evidence: {ev_refs}",
            f"- Processed fast turns: {len(fast_rows)}, new pains: {len(pains)}",
            f"- Pruned noisy channels: {sorted(k for k, v in channel_updates.items() if v.get('capture') == 'off')}",
        ]
        expected_sig = topic_summary if dominant_topics else "keep no_veto"
        directive = {
            "channel_updates": channel_updates,
            "meta_context": "\n".join(meta_lines) + "\n",
            "next_timer_s": self.default_timer_s,
            "expectation": {
                "target": "user_intent",
                "expected_signal": expected_sig,
            },
            "probe_queries": [topic_summary] if dominant_topics and not evidence_hashes else [],
        }
        text = json.dumps(directive, ensure_ascii=False, sort_keys=True)
        prompt_bytes = sum(len(str(m.get("content", "")).encode("utf-8")) for m in messages)
        return {
            "text": text,
            "prompt_tokens": max(1, prompt_bytes // 4),
            "completion_tokens": max(1, len(text.encode("utf-8")) // 4),
            "tool_calls": [],
        }


class DualLayerHarness:
    """Asymmetric Slow/Meta Mind + Fast Model Harness built on top of shengsheng.Kernel."""

    def __init__(
        self,
        kernel: Kernel,
        fast_model: Any | None = None,
        slow_model: Any | None = None,
        web_probe: WebKnowledgeProbe | None = None,
        *,
        fast_turn_threshold: int = 4,
        surprise_threshold: float = 0.5,
        adaptive_gating: bool = True,
        token_budget: int = 6000,
    ) -> None:
        if fast_turn_threshold < 1:
            raise ValueError("fast_turn_threshold must be >= 1")
        if not (0.0 <= surprise_threshold <= 1.0):
            raise ValueError("surprise_threshold must be in [0.0, 1.0]")
        self.kernel = kernel
        self.body = kernel.body
        self.events = kernel.events
        self.rules = kernel.rules
        self.fast_model = fast_model if fast_model is not None else kernel.model
        self.slow_model = slow_model if slow_model is not None else DeterministicSlowModel()
        self.web_probe = web_probe if web_probe is not None else WebKnowledgeProbe(self.body, self.events)
        self.fast_turn_threshold = fast_turn_threshold
        self.surprise_threshold = surprise_threshold
        self.adaptive_gating = adaptive_gating
        self.token_budget = token_budget
        self._harness_lock = threading.RLock()

        self._ensure_harness_initialized()

    def _ensure_harness_initialized(self) -> None:
        if self.body.exists("data/assemble.js"):
            raise RuleError("DualLayerHarness forbids data/assemble.js bypass of 7-channel declarative audit")
        version = self.rules.head(HARNESS_ACTOR)
        assembly, params = self.rules.load(version, HARNESS_ACTOR)
        step_ids = [s.get("id") for s in assembly.get("steps", [])]
        merged_params = {**DEFAULT_PARAMS, **params}
        if "slow_envelope" not in step_ids or "channels" not in params:
            self.rules.commit(HARNESS_ASSEMBLY, merged_params, DESIGNER)
        if not self.body.exists(SLOW_ENVELOPE_PATH):
            self.body.write(SLOW_ENVELOPE_PATH, b"", HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        if not self.body.exists(META_CONTEXT_PATH):
            initial_meta = "# Meta-Mind Context\n- Initial cold-start observation phase.\n"
            self.body.write(META_CONTEXT_PATH, initial_meta.encode("utf-8"), MIND)
        if not self.body.exists(HARNESS_STATE_PATH):
            self.body.write_json(
                HARNESS_STATE_PATH,
                {
                    "slow_epoch": 0,
                    "last_fast_seq": 0,
                    "last_pain_seq": count_lines(self.body.path(PAIN_PATH)),
                    "cold_start_fast_tokens": None,
                    "slow_wakes_total": 0,
                    "slow_wakes_productive": 0,
                },
                HARNESS_ACTOR,
                origin=HARNESS_ORIGIN,
            )
        self.kernel.model = self.fast_model

    # ------------------------------------------------------------------
    # State & Policy Introspection
    # ------------------------------------------------------------------

    def current_channels(self) -> tuple[str, dict[str, dict[str, Any]]]:
        version = self.rules.head(HARNESS_ACTOR)
        _, params = self.rules.load(version, HARNESS_ACTOR)
        return version, params["channels"]

    def open_channels(self) -> list[str]:
        _, channels = self.current_channels()
        return [
            name
            for name in CHANNELS
            if channels[name]["capture"] == "on" and channels[name]["delivery"] != "off"
        ]

    def export_channel_policy(self, runtime_auth_tier: str | None = None) -> dict[str, Any]:
        _, channels = self.current_channels()
        tier = runtime_auth_tier or detect_runtime_auth_tier()
        return validate_channel_policy({
            "channels": channels,
            "token_budget": self.token_budget,
            "open_channels": [
                name
                for name in CHANNELS
                if channels[name]["capture"] == "on" and channels[name]["delivery"] != "off"
            ],
            "runtime_auth_tier": tier,
        })

    def current_expectation(self) -> dict[str, str]:
        saved = self.body.read_json(EXPECTATION_PATH, HARNESS_ACTOR, default=None, origin=HARNESS_ORIGIN)
        if isinstance(saved, dict) and saved.get("target") and saved.get("expected_signal"):
            return {"target": str(saved["target"]), "expected_signal": str(saved["expected_signal"])}
        return {"target": "user_intent", "expected_signal": "initial_observation"}

    def read_meta_context(self) -> str:
        if not self.body.exists(META_CONTEXT_PATH):
            return ""
        return self.body.read(META_CONTEXT_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN).decode("utf-8", errors="replace")

    def read_fast_buffer(self, after_seq: int = 0) -> list[dict[str, Any]]:
        if not self.body.exists(FAST_BUFFER_PATH):
            return []
        raw = self.body.read(FAST_BUFFER_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        return [r for r in rows if int(r.get("seq", 0)) > after_seq]

    def _read_pains(self, after_seq: int = 0) -> list[dict[str, Any]]:
        if not self.body.exists(PAIN_PATH):
            return []
        raw = self.body.read(PAIN_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        return [r for r in rows if int(r.get("seq", 0)) > after_seq]

    # ------------------------------------------------------------------
    # Fast Layer Execution (Gated Open-Channel Projection Only)
    # ------------------------------------------------------------------

    def fast_turn(
        self,
        user: str | list[dict[str, Any]],
        sources: dict[str, list[Any]] | None = None,
        *,
        project_id: str = "proj-default",
        request_id: str | None = None,
        session_id: str = "fast-session",
        surface_tools: list[dict[str, Any]] | None = None,
        format_spec: str | None = None,
        auto_wake_slow: bool = False,
    ) -> dict[str, Any]:
        """Run one Fast Model turn strictly through open channels; never mutates rules/."""
        if not user or not isinstance(user, (str, list)):
            raise ValueError("fast_turn requires non-empty user string or multimodal content list")
        with self._harness_lock:
            if self.body.exists("data/assemble.js"):
                raise RuleError("Fast turn refused: data/assemble.js bypasses declarative channel gating")
            req_id = request_id or f"fast-{uuid.uuid4().hex[:12]}"
            rules_before, channels = self.current_channels()

            raw_sources = dict(sources or {})
            if "history" not in raw_sources:
                prev_fast = self.read_fast_buffer()
                raw_sources["history"] = [
                    {"role": "user", "content": r["user_text"]}
                    for r in prev_fast[-16:]
                    if r.get("user_text")
                ]

            # Capture gate: closed capture channels are excluded before writing OBSERVATION
            gated_sources: dict[str, list[Any]] = {}
            for name in CHANNELS:
                items = raw_sources.get(name, [])
                if not isinstance(items, list):
                    raise ValueError(f"Channel source {name!r} must be a list")
                if channels[name]["capture"] == "on":
                    gated_sources[name] = items

            observation: dict[str, Any] = {
                "project": project_id,
                "sessionId": session_id,
                "requestId": req_id,
                "format": format_spec or "",
                "user": user,
                "sources": gated_sources,
                "desk": [],
                "free": False,
                "anchored": False,
                "surfaceTools": surface_tools or [],
            }
            obs_digest = sha256(canonical(observation))

            # Guarantee slow_envelope is empty so Fast Model never sees Slow Mind state
            if self.body.exists(SLOW_ENVELOPE_PATH) and self.body.path(SLOW_ENVELOPE_PATH).stat().st_size > 0:
                self.body.write(SLOW_ENVELOPE_PATH, b"", HARNESS_ACTOR, origin=HARNESS_ORIGIN)

            prev_evolve = self.kernel.evolve
            with self.kernel.lock:
                self.kernel.model = self.fast_model
                self.kernel.evolve = False
                self.body.write_json(OBSERVATION, observation, DESK)
                try:
                    call_id = self.kernel._wake([
                        {
                            "trigger": "fast_harness",
                            "kind": "desk_turn",
                            "project": project_id,
                            "request": req_id,
                            "digest": obs_digest,
                        }
                    ])
                finally:
                    self.kernel.evolve = prev_evolve
                    if not self.kernel.active:
                        self.body.write_json(OBSERVATION, {}, DESK)

            if not call_id:
                raise RuntimeError("Fast model call did not complete (fuse tripped or model error)")

            # Invariant check: Fast turn NEVER alters rules/HEAD
            rules_after = self.rules.head(HARNESS_ACTOR)
            if rules_after != rules_before:
                raise AssertionError(f"Fast layer privilege violation: rules changed {rules_before} -> {rules_after}")

            call_record = self.body.read_json(f"calls/{call_id}.json", HARNESS_ACTOR, origin=HARNESS_ORIGIN)
            response_text = self.body.blob_get(call_record["response"], HARNESS_ACTOR, origin=HARNESS_ORIGIN).decode(
                "utf-8", errors="replace"
            )
            desk_manifest = build_desk_manifest(call_record)
            audit_by_channel = {r["channel"]: r for r in desk_manifest["rows"]}
            delivered_channels = [
                ch for ch in CHANNELS if audit_by_channel.get(ch, {}).get("delivered", 0) > 0
            ]

            user_text = (
                user
                if isinstance(user, str)
                else " ".join(p.get("text", "") for p in user if isinstance(p, dict))
            )
            resp_tokens = _tokenize_signal(response_text)
            cited_channels: list[str] = []
            for ch in delivered_channels:
                ch_items_text = " ".join(str(x) for x in gated_sources.get(ch, []))
                if resp_tokens & _tokenize_signal(ch_items_text):
                    cited_channels.append(ch)

            buf_seq = count_lines(self.body.path(FAST_BUFFER_PATH)) + 1
            fast_row = {
                "seq": buf_seq,
                "ts": self.body.clock(),
                "call_id": call_id,
                "request_id": req_id,
                "project_id": project_id,
                "rules_version": rules_before,
                "open_channels": self.open_channels(),
                "delivered_channels": delivered_channels,
                "cited_channels": cited_channels,
                "channel_chars": {ch: audit_by_channel.get(ch, {}).get("chars", 0) for ch in CHANNELS},
                "optional_chars": desk_manifest["optionalChars"],
                "prompt_tokens": call_record["prompt_tokens"],
                "completion_tokens": call_record["completion_tokens"],
                "user_text": user_text[:512],
                "response_text": response_text[:512],
                "tool_calls": [c["name"] for c in call_record.get("tool_calls") or []],
            }
            self.body.append(FAST_BUFFER_PATH, canonical(fast_row) + b"\n", HARNESS_ACTOR, origin=HARNESS_ORIGIN)
            self.events.append(
                "fast_interaction",
                {
                    "seq": buf_seq,
                    "call_id": call_id,
                    "rules_version": rules_before,
                    "open_channels": fast_row["open_channels"],
                    "delivered_channels": delivered_channels,
                    "prompt_tokens": call_record["prompt_tokens"],
                },
                HARNESS_ACTOR,
                origin=HARNESS_ORIGIN,
            )

            state = self.body.read_json(HARNESS_STATE_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
            if state.get("cold_start_fast_tokens") is None:
                state["cold_start_fast_tokens"] = max(1, int(call_record["prompt_tokens"]))
                self.body.write_json(HARNESS_STATE_PATH, state, HARNESS_ACTOR, origin=HARNESS_ORIGIN)

            slow_outcome = None
            if auto_wake_slow:
                slow_outcome = self.maybe_wake_slow()

            return {
                "call_id": call_id,
                "model": call_record["model"],
                "rules_version": rules_before,
                "text": response_text,
                "tool_calls": call_record.get("tool_calls") or [],
                "manifest": desk_manifest,
                "open_channels": fast_row["open_channels"],
                "delivered_channels": delivered_channels,
                "cited_channels": cited_channels,
                "prompt_tokens": call_record["prompt_tokens"],
                "completion_tokens": call_record["completion_tokens"],
                "slow_wake": slow_outcome,
            }

    def record_friction(self, kind: str, target: str, detail: str, origin: str = "human") -> None:
        """Record human friction or veto into sys/pain.jsonl via Kernel.pain."""
        if kind not in ("human_friction", "veto", "dry_wake", "sandbox_fault", "assembly_fault"):
            raise ValueError(f"Unsupported pain kind: {kind!r}")
        self.kernel.pain(kind, target, detail, origin=origin)

    # ------------------------------------------------------------------
    # Feedback Ingestion & Surprise Gate Evaluation
    # ------------------------------------------------------------------

    def ingest_feedback_batch(self, batch: FeedbackBatch | list[FeedbackEvent | dict[str, Any]]) -> dict[str, Any]:
        """Validate and persist cross-repo FeedbackBatch v1 summary (respecting sample_n >= 5)."""
        resolved = batch if isinstance(batch, FeedbackBatch) else FeedbackBatch("ingested", batch)
        eligible = [e.to_dict() for e in resolved.eligible_events()]
        obs_only = [e.to_dict() for e in resolved.observation_only_events()]
        digest = self.body.read_json(
            FEEDBACK_DIGEST_PATH,
            HARNESS_ACTOR,
            default={"batches": [], "eligible_events": [], "observation_only_count": 0},
            origin=HARNESS_ORIGIN,
        )
        digest["batches"] = (digest.get("batches", []) + [resolved.batch_id])[-32:]
        digest["eligible_events"] = (digest.get("eligible_events", []) + eligible)[-32:]
        digest["observation_only_count"] = int(digest.get("observation_only_count", 0)) + len(obs_only)
        self.body.write_json(FEEDBACK_DIGEST_PATH, digest, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        self.events.append(
            "feedback_ingested",
            {
                "batch_id": resolved.batch_id,
                "eligible_count": len(eligible),
                "observation_only_count": len(obs_only),
            },
            HARNESS_ACTOR,
            origin=HARNESS_ORIGIN,
        )
        return {
            "batch_id": resolved.batch_id,
            "eligible_count": len(eligible),
            "observation_only_count": len(obs_only),
        }

    def evaluate_wake_gate(self) -> SlowWakeDecision:
        """Asynchronously check whether Slow/Meta Mind should wake."""
        state = self.body.read_json(HARNESS_STATE_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        unread_fast = self.read_fast_buffer(after_seq=int(state.get("last_fast_seq", 0)))
        new_pains = self._read_pains(after_seq=int(state.get("last_pain_seq", 0)))
        receipt = self.body.read_json(EXPECTATION_PATH, HARNESS_ACTOR, default=None, origin=HARNESS_ORIGIN)
        fb_digest = self.body.read_json(FEEDBACK_DIGEST_PATH, HARNESS_ACTOR, default={}, origin=HARNESS_ORIGIN)
        eligible_fb = fb_digest.get("eligible_events") or []

        mismatch = compute_expectation_mismatch(receipt, unread_fast, new_pains, eligible_fb)
        reasons: list[dict[str, Any]] = []

        if new_pains:
            reasons.append({
                "trigger": "slow_gate",
                "kind": "pain_signal",
                "count": len(new_pains),
                "latest_kind": new_pains[-1]["kind"],
                "latest_target": new_pains[-1]["target"],
            })
        if receipt and (unread_fast or new_pains or eligible_fb) and mismatch > self.surprise_threshold:
            reasons.append({
                "trigger": "slow_gate",
                "kind": "expectation_mismatch",
                "mismatch": mismatch,
                "target": receipt["target"],
                "expected_signal": receipt["expected_signal"],
            })
        if len(unread_fast) >= self.fast_turn_threshold:
            reasons.append({
                "trigger": "slow_gate",
                "kind": "turn_accumulation",
                "fast_turns": len(unread_fast),
                "threshold": self.fast_turn_threshold,
            })

        return SlowWakeDecision(
            should_wake=bool(reasons),
            reasons=tuple(reasons),
            surprise_score=mismatch,
            unread_fast_turns=len(unread_fast),
            new_pain_count=len(new_pains),
        )

    # ------------------------------------------------------------------
    # Slow / Meta Mind Execution & Control Actions
    # ------------------------------------------------------------------

    def maybe_wake_slow(self, probe_queries: list[str] | None = None) -> dict[str, Any] | None:
        decision = self.evaluate_wake_gate()
        if not decision.should_wake:
            return None
        return self.wake_slow(decision=decision, probe_queries=probe_queries)

    def _build_slow_envelope(
        self,
        decision: SlowWakeDecision,
        unread_fast: list[dict[str, Any]],
        new_pains: list[dict[str, Any]],
        probe_records: list[Any],
    ) -> str:
        rules_version, channels = self.current_channels()
        meta_context = self.read_meta_context()
        receipt = self.body.read_json(EXPECTATION_PATH, HARNESS_ACTOR, default=None, origin=HARNESS_ORIGIN)
        fb_digest = self.body.read_json(FEEDBACK_DIGEST_PATH, HARNESS_ACTOR, default={}, origin=HARNESS_ORIGIN)

        channel_stats: dict[str, dict[str, int]] = {
            ch: {"delivered_turns": 0, "cited_turns": 0, "delivered_chars": 0}
            for ch in CHANNELS
        }
        token_counts: dict[str, int] = {}
        for row in unread_fast:
            for ch in row.get("delivered_channels", []):
                if ch in channel_stats:
                    channel_stats[ch]["delivered_turns"] += 1
            for ch in row.get("cited_channels", []):
                if ch in channel_stats:
                    channel_stats[ch]["cited_turns"] += 1
            for ch, nchars in (row.get("channel_chars") or {}).items():
                if ch in channel_stats:
                    channel_stats[ch]["delivered_chars"] += int(nchars)
            for tok in sorted(_tokenize_signal(str(row.get("user_text", "")))):
                token_counts[tok] = token_counts.get(tok, 0) + 1

        dominant_tokens = [
            tok for tok, _ in sorted(token_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ]
        evidence_md = ""
        if self.body.exists(EVIDENCE_LATEST_MD):
            evidence_md = self.body.read(EVIDENCE_LATEST_MD, HARNESS_ACTOR, origin=HARNESS_ORIGIN).decode(
                "utf-8", errors="replace"
            )
        evidence_hashes = [
            doc.blob_sha256 for rec in probe_records for doc in rec.documents
        ]
        if not evidence_hashes:
            for entry in self.web_probe.list_evidence()[-3:]:
                evidence_hashes.extend(entry.get("doc_sha256s") or [])

        structured_summary = {
            "rules_version": rules_version,
            "decision": decision.to_dict(),
            "previous_expectation": receipt,
            "channel_stats": channel_stats,
            "new_pains": new_pains[-8:],
            "recent_fast_rows": [
                {
                    "seq": r["seq"],
                    "call_id": r["call_id"],
                    "delivered_channels": r["delivered_channels"],
                    "cited_channels": r["cited_channels"],
                    "prompt_tokens": r["prompt_tokens"],
                    "user_text": r["user_text"][:160],
                }
                for r in unread_fast[-8:]
            ],
            "dominant_user_tokens": dominant_tokens,
            "evidence_sha256s": evidence_hashes,
            "eligible_feedback_count": len(fb_digest.get("eligible_events") or []),
        }

        sections = [
            "## 总心智自反调控信封 (Slow/Meta-Mind Envelope)",
            f"<!-- SLOW_ENVELOPE_JSON: {json.dumps(structured_summary, ensure_ascii=False, sort_keys=True)} -->",
            "### 当前长期信念 (meta_context.md)",
            meta_context.strip() or "(empty)",
            "### 当前 7 通道门控参数",
            json.dumps({"rules_version": rules_version, "channels": channels}, ensure_ascii=False, sort_keys=True),
            "### 快层交互统计与惊讶度门控",
            json.dumps(
                {
                    "wake_reasons": list(decision.reasons),
                    "surprise_score": decision.surprise_score,
                    "channel_stats": channel_stats,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
        ]
        if evidence_md.strip():
            sections.extend(["### 外部可重放证据索引 (WebKnowledgeProbe)", evidence_md.strip()])
        if fb_digest.get("eligible_events"):
            sections.extend([
                "### 达标跨仓反馈 (ELIGIBLE, sample_n >= 5)",
                json.dumps(fb_digest["eligible_events"][-4:], ensure_ascii=False, sort_keys=True),
            ])
        sections.append(
            "### 输出控制契约\n"
            "请返回 JSON 对象：`{\"channel_updates\": {...}, \"meta_context\": \"...\", "
            "\"next_timer_s\": 300, \"expectation\": {\"target\": \"...\", \"expected_signal\": \"...\"}}`。"
        )
        return "\n\n".join(sections) + "\n"

    def _apply_channel_updates(self, updates: Any) -> str | None:
        if not self.adaptive_gating or not isinstance(updates, dict) or not updates:
            return None
        _, current_channels = self.current_channels()
        merged: dict[str, dict[str, Any]] = {name: dict(rule) for name, rule in current_channels.items()}
        changed = False
        for ch_name, patch in updates.items():
            if ch_name not in CHANNELS or not isinstance(patch, dict):
                continue
            candidate = {**merged[ch_name], **{k: v for k, v in patch.items() if k in CHANNEL_FIELDS}}
            validate_channel(candidate)
            if candidate != merged[ch_name]:
                merged[ch_name] = candidate
                changed = True
        if not changed:
            return None
        return self.rules.set_param("channels", merged, MIND)

    def wake_slow(
        self,
        *,
        decision: SlowWakeDecision | None = None,
        reason: str = "manual_slow_wake",
        probe_queries: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute one Slow/Meta Mind cycle and apply validated control actions."""
        with self._harness_lock:
            state = self.body.read_json(HARNESS_STATE_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
            unread_fast = self.read_fast_buffer(after_seq=int(state.get("last_fast_seq", 0)))
            new_pains = self._read_pains(after_seq=int(state.get("last_pain_seq", 0)))

            if decision is None:
                evaluated = self.evaluate_wake_gate()
                if evaluated.should_wake:
                    decision = evaluated
                else:
                    decision = SlowWakeDecision(
                        should_wake=True,
                        reasons=({"trigger": "slow_gate", "kind": reason},),
                        surprise_score=evaluated.surprise_score,
                        unread_fast_turns=len(unread_fast),
                        new_pain_count=len(new_pains),
                    )

            # Execute queued + explicit WebKnowledgeProbe queries BEFORE model wake so blobs exist
            queued = self.body.read_json(PENDING_QUERIES_PATH, HARNESS_ACTOR, default=[], origin=HARNESS_ORIGIN)
            queries_to_run: list[str] = []
            for q in [*(probe_queries or []), *(queued if isinstance(queued, list) else [])]:
                if isinstance(q, str) and q.strip() and q.strip() not in queries_to_run:
                    queries_to_run.append(q.strip())
            probe_records = [self.web_probe.probe(q) for q in queries_to_run[:4]]

            envelope_md = self._build_slow_envelope(decision, unread_fast, new_pains, probe_records)
            slow_reasons = [
                {**r, "kind": f"slow_{r['kind']}" if not str(r.get("kind", "")).startswith("slow_") else r["kind"]}
                for r in decision.reasons
            ]

            prev_evolve = self.kernel.evolve
            with self.kernel.lock:
                self.body.write(SLOW_ENVELOPE_PATH, envelope_md.encode("utf-8"), HARNESS_ACTOR, origin=HARNESS_ORIGIN)
                self.kernel.model = self.slow_model
                self.kernel.evolve = False
                try:
                    call_id = self.kernel._wake(slow_reasons)
                finally:
                    self.body.write(SLOW_ENVELOPE_PATH, b"", HARNESS_ACTOR, origin=HARNESS_ORIGIN)
                    self.kernel.model = self.fast_model
                    self.kernel.evolve = prev_evolve

            if not call_id:
                raise RuntimeError("Slow/Meta Mind call did not complete (fuse tripped or model error)")

            call_record = self.body.read_json(f"calls/{call_id}.json", HARNESS_ACTOR, origin=HARNESS_ORIGIN)
            response_text = self.body.blob_get(call_record["response"], HARNESS_ACTOR, origin=HARNESS_ORIGIN).decode(
                "utf-8", errors="replace"
            )

            directive = _extract_json_object(response_text) or {}
            rules_before = self.rules.head(HARNESS_ACTOR)
            adopted_rules_version: str | None = None
            meta_updated = False
            scheduled_timer_s: int | None = None
            issued_expectation: dict[str, str] | None = None

            # Control Action 1: Dynamic 7-channel reconfiguration via Rules.set_param("channels", ...)
            try:
                adopted_rules_version = self._apply_channel_updates(directive.get("channel_updates"))
            except (RuleError, ValueError) as exc:
                self.kernel.pain("assembly_fault", rules_before, f"slow_channel_update_rejected: {exc}")

            # Control Action 2: Self-regulation of meta_context.md & next_timer_s
            new_meta = directive.get("meta_context")
            if isinstance(new_meta, str) and new_meta.strip():
                encoded_meta = new_meta.encode("utf-8")[:MAX_META_CONTEXT_BYTES]
                safe_meta = encoded_meta.decode("utf-8", errors="ignore")
                self.body.write(META_CONTEXT_PATH, safe_meta.encode("utf-8"), MIND)
                meta_updated = True

            next_timer_s = directive.get("next_timer_s")
            if type(next_timer_s) is int and 0 <= next_timer_s <= 86400:
                self.kernel._schedule(next_timer_s)
                scheduled_timer_s = next_timer_s

            next_queries = directive.get("probe_queries")
            if isinstance(next_queries, list):
                clean_q = [q.strip() for q in next_queries if isinstance(q, str) and q.strip()][:8]
                self.body.write_json(PENDING_QUERIES_PATH, clean_q, MIND)
            elif queries_to_run:
                self.body.write_json(PENDING_QUERIES_PATH, [], MIND)

            # Control Action 3: Falsifiable ExpectationReceipt
            raw_exp = directive.get("expectation")
            if isinstance(raw_exp, dict):
                try:
                    issued_expectation = validate_expectation_receipt(raw_exp)
                except ValueError:
                    issued_expectation = None
            if issued_expectation is not None:
                active_ver = adopted_rules_version or rules_before
                self.body.write_json(
                    EXPECTATION_PATH,
                    {
                        **issued_expectation,
                        "slow_call_id": call_id,
                        "rules_version": active_ver,
                        "issued_ts": self.body.clock(),
                    },
                    MIND,
                )
                self.events.append("expectation", dict(issued_expectation), MIND)

            # Advance watermark state
            if unread_fast:
                state["last_fast_seq"] = int(unread_fast[-1]["seq"])
            if new_pains:
                state["last_pain_seq"] = int(new_pains[-1]["seq"])
            state["slow_epoch"] = int(state.get("slow_epoch", 0)) + 1
            state["slow_wakes_total"] = int(state.get("slow_wakes_total", 0)) + 1
            productive = bool(adopted_rules_version or meta_updated or issued_expectation or new_pains)
            if productive:
                state["slow_wakes_productive"] = int(state.get("slow_wakes_productive", 0)) + 1
            self.body.write_json(HARNESS_STATE_PATH, state, HARNESS_ACTOR, origin=HARNESS_ORIGIN)

            self.events.append(
                "slow_meta_control",
                {
                    "call_id": call_id,
                    "slow_epoch": state["slow_epoch"],
                    "prev_rules_version": rules_before,
                    "adopted_rules_version": adopted_rules_version or rules_before,
                    "meta_updated": meta_updated,
                    "next_timer_s": scheduled_timer_s,
                    "expectation": issued_expectation,
                    "probed_queries": [r.query for r in probe_records],
                },
                MIND,
            )

            return {
                "call_id": call_id,
                "model": call_record["model"],
                "slow_epoch": state["slow_epoch"],
                "decision": decision.to_dict(),
                "prev_rules_version": rules_before,
                "rules_version": adopted_rules_version or rules_before,
                "channel_changed": adopted_rules_version is not None,
                "open_channels": self.open_channels(),
                "meta_updated": meta_updated,
                "next_timer_s": scheduled_timer_s,
                "expectation": issued_expectation,
                "probe_records": [r.to_dict() for r in probe_records],
                "prompt_tokens": call_record["prompt_tokens"],
                "completion_tokens": call_record["completion_tokens"],
            }

    # ------------------------------------------------------------------
    # Proposition A Research Diagnostics
    # ------------------------------------------------------------------

    def diagnostics(self) -> dict[str, Any]:
        """Compute Proposition A metrics aligned with metrics/spec.json and board #11."""
        state = self.body.read_json(HARNESS_STATE_PATH, HARNESS_ACTOR, origin=HARNESS_ORIGIN)
        fast_rows = self.read_fast_buffer()
        cold_tokens = state.get("cold_start_fast_tokens") or (fast_rows[0]["prompt_tokens"] if fast_rows else 1)
        steady_tokens = fast_rows[-1]["prompt_tokens"] if fast_rows else cold_tokens
        token_compress = round(steady_tokens / max(1, cold_tokens), 4)

        def _row_snr(row: dict[str, Any]) -> float:
            delivered = row.get("delivered_channels") or []
            if not delivered:
                return 1.0
            cited = row.get("cited_channels") or []
            return len(cited) / len(delivered)

        initial_snr = _row_snr(fast_rows[0]) if fast_rows else 0.0
        steady_snr = _row_snr(fast_rows[-1]) if fast_rows else 0.0
        snr_gain = round(steady_snr - initial_snr, 4)

        wakes_total = int(state.get("slow_wakes_total", 0))
        wakes_prod = int(state.get("slow_wakes_productive", 0))
        trigger_precision = round(wakes_prod / wakes_total, 4) if wakes_total > 0 else 1.0

        replay_report = replay_all(self.kernel)
        total_calls = replay_report["calls"]
        replay_ok_pct = (
            100.0
            if replay_report["log_chain_ok"] and not replay_report["failed"]
            else round(100.0 * (total_calls - len(replay_report["failed"])) / max(1, total_calls), 2)
        )

        rules_version, _ = self.current_channels()
        return {
            "rules_version": rules_version,
            "slow_epoch": int(state.get("slow_epoch", 0)),
            "open_channels": self.open_channels(),
            "fast_calls": len(fast_rows),
            "slow_calls": wakes_total,
            "cold_start_fast_tokens": cold_tokens,
            "steady_fast_tokens": steady_tokens,
            "runtime.token_compress": token_compress,
            "runtime.replay_ok_pct": replay_ok_pct,
            "channel_snr_initial": round(initial_snr, 4),
            "channel_snr_steady": round(steady_snr, 4),
            "channel_snr_gain": snr_gain,
            "surprise_trigger_precision": trigger_precision,
            "replay_report": replay_report,
        }
