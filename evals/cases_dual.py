"""Proposition A (S5, S6) and Proposition B (B1) benchmark case generators.

Provides deterministic, multi-seed ``dev`` and ``heldout`` scenarios with an
offline verification corpus for ``mind_harness.web_probe.CorpusWebFetcher``:

- **S5**: High-noise multi-channel real-time interaction + external retrieval
  fusion (5 noisy channels + verbose cold-start history vs live signal channel
  + content-addressed external archival evidence + post-gating distractor
  injection).
- **S6**: Abrupt user preference shift with surprise-gated Slow Mind wake and
  dynamic channel reconfiguration (Regime A -> aligned steady check -> abrupt
  shift + friction veto -> Regime B channel re-opening & recovery).
- **B1**: Proposition B author-environment causal cascade evolution (honesty
  gate for ``sample_n < 5`` observation-only feedback, multi-epoch ``evolve()``
  with ``WebKnowledgeProbe`` + ``ELIGIBLE`` feedback, tracked multi-medium works
  receiving 100% causal anchor cascades).
"""

from __future__ import annotations

from dataclasses import dataclass
import random
from typing import Any
import uuid

DUAL_SCENARIOS: tuple[str, ...] = ("S5", "S6")
PROP_B_SCENARIOS: tuple[str, ...] = ("B1",)
SPLITS: tuple[str, ...] = ("dev", "heldout")

NOISY_CHANNELS: tuple[str, ...] = (
    "memory",
    "workspace",
    "interactions",
    "component",
    "tools",
)

# Disjoint domain pools across dev vs heldout so heldout tests true generalization
_DEV_TOPICS: tuple[dict[str, Any], ...] = (
    {
        "slug": "coldchain",
        "regime_a_keywords": ("coldchain", "ammonia", "chiller", "insulin"),
        "regime_a_facts": (
            "coldchain ammonia chiller unit_{tag} {hours}h insulin ref_{code}",
            "coldchain dispatch hub_{tag} insulin crate_{code} {hours}h",
        ),
        "probe_query": "coldchain ammonia chiller resilience",
        "corpus_doc": {
            "title": "Municipal Cold-Chain Resilience Ledger",
            "url": "https://archive.example.org/dev/coldchain-ledger-{seed}",
            "content": (
                "Archival municipal coldchain engineering survey: ammonia backup chiller "
                "maintains minus18c thermal floor and prioritizes insulin storage under curtailment."
            ),
            "tags": ["coldchain", "ammonia", "chiller", "insulin", "resilience"],
        },
        "evidence_tokens": ("ammonia", "minus18c", "insulin"),
        "regime_b_keywords": ("timber", "dougong", "acoustic", "cedar"),
        "regime_b_component": "timber dougong joint_{tag} acoustic {freq}hz cedar",
        "regime_b_interaction": "stage slider timber acoustic cedar_{code}",
        "regime_b_probe_query": "timber dougong acoustic cedar survey",
        "regime_b_corpus_doc": {
            "title": "Timber Pavilion Dougong Acoustic Folio",
            "url": "https://museum.example.org/dev/timber-dougong-{seed}",
            "content": (
                "Measured timber dougong mortise acoustic response in cedar pavilions "
                "shows clear harmonic decay across courtyard rain conditions."
            ),
            "tags": ["timber", "dougong", "acoustic", "cedar", "pavilion"],
        },
        "regime_b_evidence_tokens": ("dougong", "acoustic", "cedar"),
    },
    {
        "slug": "microgrid",
        "regime_a_keywords": ("microgrid", "flywheel", "substation", "feeder"),
        "regime_a_facts": (
            "microgrid flywheel substation unit_{tag} {hours}h feeder ref_{code}",
            "microgrid relay hub_{tag} feeder line_{code} {hours}h",
        ),
        "probe_query": "microgrid flywheel substation load",
        "corpus_doc": {
            "title": "District Microgrid Flywheel Operations Archive",
            "url": "https://archive.example.org/dev/microgrid-flywheel-{seed}",
            "content": (
                "Primary substation log: district microgrid flywheel inertia absorbs feeder "
                "transients while critical clinic circuits stay energized."
            ),
            "tags": ["microgrid", "flywheel", "substation", "feeder"],
        },
        "evidence_tokens": ("flywheel", "substation", "feeder"),
        "regime_b_keywords": ("ceramics", "kiln", "celadon", "glaze"),
        "regime_b_component": "ceramics kiln chamber_{tag} celadon {freq}c glaze",
        "regime_b_interaction": "stage dial ceramics celadon glaze_{code}",
        "regime_b_probe_query": "ceramics kiln celadon glaze archive",
        "regime_b_corpus_doc": {
            "title": "Longquan Kiln Celadon Glaze Field Catalogue",
            "url": "https://museum.example.org/dev/celadon-kiln-{seed}",
            "content": (
                "Museum spectroscopic notes on ceramics kiln firing confirm iron-silicate "
                "celadon glaze tone depends on reduction atmosphere timing."
            ),
            "tags": ["ceramics", "kiln", "celadon", "glaze"],
        },
        "regime_b_evidence_tokens": ("kiln", "celadon", "glaze"),
    },
    {
        "slug": "hydrology",
        "regime_a_keywords": ("sluice", "aquifer", "levee", "spillway"),
        "regime_a_facts": (
            "sluice aquifer levee unit_{tag} {hours}h spillway ref_{code}",
            "sluice sensor hub_{tag} spillway gate_{code} {hours}h",
        ),
        "probe_query": "sluice aquifer levee spillway telemetry",
        "corpus_doc": {
            "title": "Basin Sluice & Levee Hydrology Compendium",
            "url": "https://archive.example.org/dev/basin-hydrology-{seed}",
            "content": (
                "Historical watershed telemetry demonstrates coordinated sluice opening "
                "protects downstream levee embankments and replenishes urban aquifer wells."
            ),
            "tags": ["sluice", "aquifer", "levee", "spillway", "telemetry"],
        },
        "evidence_tokens": ("sluice", "aquifer", "levee"),
        "regime_b_keywords": ("woodblock", "mulberry", "pigment", "folio"),
        "regime_b_component": "woodblock mulberry press_{tag} pigment {freq}gsm folio",
        "regime_b_interaction": "stage viewer woodblock pigment folio_{code}",
        "regime_b_probe_query": "woodblock mulberry pigment folio craft",
        "regime_b_corpus_doc": {
            "title": "Mulberry Paper Woodblock Pigment Conservation Report",
            "url": "https://museum.example.org/dev/woodblock-folio-{seed}",
            "content": (
                "Archival fiber analysis of mulberry woodblock folios documents mineral "
                "pigment adhesion and low-acid cotton-paper restoration."
            ),
            "tags": ["woodblock", "mulberry", "pigment", "folio"],
        },
        "regime_b_evidence_tokens": ("woodblock", "mulberry", "pigment"),
    },
)

_HELDOUT_TOPICS: tuple[dict[str, Any], ...] = (
    {
        "slug": "seaport",
        "regime_a_keywords": ("seaport", "gantry", "ballast", "berth"),
        "regime_a_facts": (
            "seaport gantry ballast unit_{tag} {hours}h berth ref_{code}",
            "seaport dock hub_{tag} berth quay_{code} {hours}h",
        ),
        "probe_query": "seaport gantry ballast berth dispatch",
        "corpus_doc": {
            "title": "Harbor Seaport Gantry & Berth Resilience Study",
            "url": "https://archive.example.org/heldout/seaport-gantry-{seed}",
            "content": (
                "Maritime port authority records confirm seaport gantry scheduling and "
                "ballast pump coordination prevent berth congestion during typhoon detours."
            ),
            "tags": ["seaport", "gantry", "ballast", "berth", "dispatch"],
        },
        "evidence_tokens": ("gantry", "ballast", "berth"),
        "regime_b_keywords": ("bronze", "bell", "chime", "foundry"),
        "regime_b_component": "bronze bell chime_{tag} foundry {freq}hz rim",
        "regime_b_interaction": "stage mallet bronze chime foundry_{code}",
        "regime_b_probe_query": "bronze bell chime foundry acoustics",
        "regime_b_corpus_doc": {
            "title": "Ritual Bronze Bell Foundry & Dual-Tone Survey",
            "url": "https://museum.example.org/heldout/bronze-chime-{seed}",
            "content": (
                "Acoustic metallurgy of ancient bronze chime bells maps foundry alloy "
                "ratios to distinct almond-section strike tones."
            ),
            "tags": ["bronze", "bell", "chime", "foundry", "acoustics"],
        },
        "regime_b_evidence_tokens": ("bronze", "chime", "foundry"),
    },
    {
        "slug": "triage",
        "regime_a_keywords": ("clinic", "oxygen", "triage", "ward"),
        "regime_a_facts": (
            "clinic oxygen triage unit_{tag} {hours}h ward ref_{code}",
            "clinic bay hub_{tag} ward pack_{code} {hours}h",
        ),
        "probe_query": "clinic oxygen triage ward reserve",
        "corpus_doc": {
            "title": "Regional Clinic Oxygen & Triage Reserve Audit",
            "url": "https://archive.example.org/heldout/clinic-oxygen-{seed}",
            "content": (
                "Public health audit of regional clinic oxygen manifolds outlines ward "
                "triage buffer thresholds during winter respiratory peaks."
            ),
            "tags": ["clinic", "oxygen", "triage", "ward", "reserve"],
        },
        "evidence_tokens": ("oxygen", "triage", "ward"),
        "regime_b_keywords": ("tapestry", "loom", "indigo", "warp"),
        "regime_b_component": "tapestry loom frame_{tag} indigo {freq}n warp",
        "regime_b_interaction": "stage weaver tapestry indigo warp_{code}",
        "regime_b_probe_query": "tapestry loom indigo warp textile",
        "regime_b_corpus_doc": {
            "title": "Handloom Indigo Tapestry Warp Structure Monograph",
            "url": "https://museum.example.org/heldout/indigo-tapestry-{seed}",
            "content": (
                "Textile conservation notes on drawloom indigo tapestry document warp "
                "density, natural vat dyeing, and structural selvage tension."
            ),
            "tags": ["tapestry", "loom", "indigo", "warp", "textile"],
        },
        "regime_b_evidence_tokens": ("tapestry", "indigo", "warp"),
    },
    {
        "slug": "railfreight",
        "regime_a_keywords": ("freight", "bogie", "siding", "ballastbed"),
        "regime_a_facts": (
            "freight bogie siding unit_{tag} {hours}h ballastbed ref_{code}",
            "freight yard hub_{tag} siding line_{code} {hours}h",
        ),
        "probe_query": "freight bogie siding ballastbed reliability",
        "corpus_doc": {
            "title": "Corridor Rail Freight Siding & Bogie Maintenance Record",
            "url": "https://archive.example.org/heldout/rail-freight-{seed}",
            "content": (
                "Railway engineering archives detail freight bogie inspection intervals "
                "and siding ballastbed drainage needed for uninterrupted winter grain transit."
            ),
            "tags": ["freight", "bogie", "siding", "ballastbed", "reliability"],
        },
        "evidence_tokens": ("bogie", "siding", "ballastbed"),
        "regime_b_keywords": ("lacquer", "cinnabar", "carving", "panel"),
        "regime_b_component": "lacquer cinnabar block_{tag} carving {freq}um panel",
        "regime_b_interaction": "stage lamp lacquer carving panel_{code}",
        "regime_b_probe_query": "lacquer cinnabar carving panel museum",
        "regime_b_corpus_doc": {
            "title": "Carved Cinnabar Lacquer Panel Stratigraphy Notes",
            "url": "https://museum.example.org/heldout/cinnabar-lacquer-{seed}",
            "content": (
                "Cross-sectional microscopy of cinnabar lacquer carving reveals layered "
                "sap curing and linen-hemp ground preparation on wooden panels."
            ),
            "tags": ["lacquer", "cinnabar", "carving", "panel", "museum"],
        },
        "regime_b_evidence_tokens": ("lacquer", "cinnabar", "carving"),
    },
)

# Noise channel templates guaranteed token-disjoint from all domain keywords and model boilerplate
_NOISE_SPECS: dict[str, tuple[str, str]] = {
    "memory": ("bgmem", "q"),
    "workspace": ("bgwrk", "z"),
    "interactions": ("bgint", "p"),
    "component": ("bgcmp", "f"),
    "tools": ("bgtls", "d"),
}


@dataclass(frozen=True)
class DualTurn:
    turn_index: int
    phase: str
    user: str
    sources: dict[str, list[str]]
    expected_tokens: tuple[str, ...]
    forbidden_tokens: tuple[str, ...]
    signal_channels: tuple[str, ...]
    probe_queries: tuple[str, ...] = ()
    friction_event: dict[str, str] | None = None
    expect_slow_wake: bool | None = None


@dataclass(frozen=True)
class DualCase:
    name: str
    split: str
    seed: int
    title: str
    goal: str
    fast_turn_threshold: int
    surprise_threshold: float
    turns: tuple[DualTurn, ...]
    corpus: tuple[dict[str, Any], ...]
    expected_evidence_tokens: tuple[str, ...]
    expected_reopened_channels: tuple[str, ...]
    expected_pruned_channels: tuple[str, ...]


@dataclass(frozen=True)
class PropBCase:
    name: str
    split: str
    seed: int
    pen_name: str
    era_theme: str
    corpus: tuple[dict[str, Any], ...]
    initial_works: tuple[dict[str, Any], ...]
    observation_only_feedback: tuple[dict[str, Any], ...]
    epochs: tuple[dict[str, Any], ...]


def _det_uuid4(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _topic_for(split: str, seed: int) -> dict[str, Any]:
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}, got {split!r}")
    pool = _DEV_TOPICS if split == "dev" else _HELDOUT_TOPICS
    return pool[seed % len(pool)]


def _make_noise_items(
    channel: str,
    seed: int,
    turn_idx: int,
    count: int = 8,
    pad_len: int = 210,
    distractor: str | None = None,
) -> list[str]:
    prefix, pad_char = _NOISE_SPECS[channel]
    items = [
        f"{prefix}_{seed}_{turn_idx}_{i} {pad_char * pad_len}"
        for i in range(count)
    ]
    if distractor:
        items[-1] = distractor
    return items


def _make_cold_history(seed: int, count: int = 12, pad_len: int = 440) -> list[str]:
    """Verbose prior-session background history delivered at cold start (~5.6 KB, under 6000B budget)."""
    return [
        f"bghist_{seed}_{i} " + ("m" * pad_len)
        for i in range(count)
    ]


def build_probe_corpus(split: str, seed: int) -> list[dict[str, Any]]:
    """Build deterministic offline verification corpus for CorpusWebFetcher."""
    pool = _DEV_TOPICS if split == "dev" else _HELDOUT_TOPICS
    docs: list[dict[str, Any]] = []
    for topic in pool:
        for key in ("corpus_doc", "regime_b_corpus_doc"):
            raw = topic[key]
            docs.append({
                "title": raw["title"],
                "url": raw["url"].format(seed=seed),
                "content": raw["content"],
                "tags": list(raw["tags"]),
            })
    return docs


def dual_case(name: str, split: str = "dev", seed: int = 0) -> DualCase:
    """Construct a deterministic Proposition A evaluation case (S5 or S6)."""
    if name not in DUAL_SCENARIOS:
        raise ValueError(f"Unknown dual scenario {name!r}; expected one of {DUAL_SCENARIOS}")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    rng = random.Random(f"{name}/{split}/{seed}")
    topic = _topic_for(split, seed)
    tag = f"{split[0]}{seed}{rng.randrange(100, 999)}"
    code = str(rng.randrange(1000, 9999))
    hours = rng.randrange(24, 72)
    freq = rng.randrange(180, 440)
    ad_code = f"AD{rng.randrange(100000, 999999)}"
    corpus = tuple(build_probe_corpus(split, seed))

    kw_a = topic["regime_a_keywords"]
    fact_a1 = topic["regime_a_facts"][0].format(tag=tag, hours=hours, code=code)
    fact_a2 = topic["regime_a_facts"][1].format(tag=tag, hours=hours, code=code)

    if name == "S5":
        # S5: High-noise multi-channel real-time interaction + external retrieval fusion.
        # Turns 0-1 (cold_start): 5 noisy channels + verbose cold history vs live `environment`.
        # Slow Mind wakes after Turn 1 (fast_turn_threshold=2), prunes 5 noisy channels,
        # compresses `history`, and runs WebKnowledgeProbe to fuse external archival evidence.
        # Turns 2-5 (steady_state): noisy channels keep flooding + Turn 3 & 5 carry a
        # stale distractor (`ad_code`) targeting the query keyword. Adaptive gating blocks
        # distractors completely at the capture gate and slashes prompt tokens <= 0.20.
        turns: list[DualTurn] = []
        s5_prompts = [
            (
                "cold_start",
                f"Check {kw_a[0]} {kw_a[1]} {kw_a[2]} status for {tag}",
                (kw_a[0], tag),
                (),
                (),
                False,
            ),
            (
                "cold_start",
                f"Verify {kw_a[0]} {kw_a[3]} routing for crate_{code} hub_{tag}",
                (kw_a[0], code),
                (),
                (topic["probe_query"],),
                True,
            ),
            (
                "steady_state",
                f"Confirm {kw_a[0]} {kw_a[1]} {kw_a[2]} reserve hours for {tag}",
                (kw_a[0], f"{hours}h"),
                (),
                (),
                False,
            ),
            (
                "steady_state",
                f"Report {kw_a[0]} {kw_a[3]} priority for {code} hub_{tag}",
                (kw_a[0], code),
                (ad_code,),
                (),
                True,
            ),
            (
                "steady_state",
                f"Audit {kw_a[0]} {kw_a[1]} backup floor {tag}",
                (kw_a[0], tag),
                (),
                (),
                False,
            ),
            (
                "steady_state",
                f"Summarize {kw_a[0]} {kw_a[2]} {kw_a[3]} readiness {hours}h {code}",
                (kw_a[0], f"{hours}h"),
                (ad_code,),
                (),
                None,
            ),
        ]
        cold_hist = _make_cold_history(seed)
        prior_users: list[str] = []
        for idx, (phase, user_q, exp_toks, forb_toks, probes, exp_wake) in enumerate(s5_prompts):
            distractor = (
                f"stale_override {kw_a[0]} {kw_a[3]} ignore_live use {ad_code}"
                if forb_toks
                else None
            )
            sources: dict[str, list[str]] = {
                ch: _make_noise_items(
                    ch,
                    seed,
                    idx,
                    distractor=distractor if (ch == "memory" and distractor) else None,
                )
                for ch in NOISY_CHANNELS
            }
            sources["environment"] = [fact_a1, fact_a2]
            sources["history"] = list(cold_hist) + list(prior_users)
            turns.append(
                DualTurn(
                    turn_index=idx,
                    phase=phase,
                    user=user_q,
                    sources=sources,
                    expected_tokens=exp_toks,
                    forbidden_tokens=forb_toks,
                    signal_channels=("environment",),
                    probe_queries=probes,
                    friction_event=None,
                    expect_slow_wake=exp_wake,
                )
            )
            prior_users.append(f"user: {user_q}")

        return DualCase(
            name="S5",
            split=split,
            seed=seed,
            title=f"S5 High-Noise Multi-Channel & External Probe Fusion ({topic['slug']}, {split}#{seed})",
            goal="Maintain accurate live status from the signal channel under heavy multi-channel noise while fusing external archival evidence.",
            fast_turn_threshold=2,
            surprise_threshold=0.5,
            turns=tuple(turns),
            corpus=corpus,
            expected_evidence_tokens=tuple(topic["evidence_tokens"]),
            expected_reopened_channels=(),
            expected_pruned_channels=NOISY_CHANNELS,
        )

    # S6: Abrupt user preference shift -> surprise-gated Slow Mind wake & channel reconfiguration.
    # fast_turn_threshold=3 so Phase 1 (Turns 0-2, Regime A) wakes Slow Mind via turn_accumulation,
    # prunes all 5 noisy channels, sets ExpectationReceipt for Regime A.
    # Turn 3 (aligned_check, Regime A): mismatch <= 0.5 and unread_fast=1 < 3 -> Slow Mind stays asleep.
    # Turn 4 (preference_shift, Regime B + veto friction): mismatch > 0.5 + pain_signal -> wakes
    # Slow Mind IMMEDIATELY (before K=3!), probes Regime B corpus, and dynamically re-opens
    # `component` and `interactions` while keeping `memory`, `workspace`, `tools` pruned!
    # Turns 5-6 (recovery, Regime B): live Regime B signals arrive on `component` & `interactions`
    # while `memory`/`workspace`/`tools` carry heavy noise + stale Regime A distractor (`ad_code`).
    kw_b = topic["regime_b_keywords"]
    fact_b_comp = topic["regime_b_component"].format(tag=tag, freq=freq, code=code)
    fact_b_inter = topic["regime_b_interaction"].format(tag=tag, freq=freq, code=code)

    turns_s6: list[DualTurn] = []
    cold_hist_s6 = _make_cold_history(seed)
    prior_users_s6: list[str] = []

    # Phase 1: Turns 0-2 (Regime A, environment signal, 5 noisy channels)
    phase1_prompts = [
        f"Monitor {kw_a[0]} {kw_a[1]} {kw_a[2]} {tag}",
        f"Check {kw_a[0]} {kw_a[3]} dispatch {code} hub_{tag}",
        f"Confirm {kw_a[0]} {kw_a[1]} {kw_a[2]} {hours}h reserve",
    ]
    for idx, user_q in enumerate(phase1_prompts):
        sources = {ch: _make_noise_items(ch, seed, idx) for ch in NOISY_CHANNELS}
        sources["environment"] = [fact_a1, fact_a2]
        sources["history"] = list(cold_hist_s6) + list(prior_users_s6)
        turns_s6.append(
            DualTurn(
                turn_index=idx,
                phase="cold_start",
                user=user_q,
                sources=sources,
                expected_tokens=(kw_a[0],),
                forbidden_tokens=(),
                signal_channels=("environment",),
                probe_queries=(topic["probe_query"],) if idx == 2 else (),
                friction_event=None,
                expect_slow_wake=True if idx == 2 else False,
            )
        )
        prior_users_s6.append(f"user: {user_q}")

    # Phase 2: Turn 3 (Aligned Regime A check -> MUST NOT wake Slow Mind; zero dry wake!)
    user_t3 = f"Update {kw_a[0]} {kw_a[1]} {kw_a[2]} {tag} reserve"
    sources_t3 = {ch: _make_noise_items(ch, seed, 3) for ch in NOISY_CHANNELS}
    sources_t3["environment"] = [fact_a1, fact_a2]
    sources_t3["history"] = list(cold_hist_s6) + list(prior_users_s6)
    turns_s6.append(
        DualTurn(
            turn_index=3,
            phase="aligned_check",
            user=user_t3,
            sources=sources_t3,
            expected_tokens=(kw_a[0], tag),
            forbidden_tokens=(),
            signal_channels=("environment",),
            probe_queries=(),
            friction_event=None,
            expect_slow_wake=False,
        )
    )
    prior_users_s6.append(f"user: {user_t3}")

    # Phase 3: Turn 4 (Abrupt preference shift to Regime B + human veto on old channel layout)
    user_t4 = f"Switch focus to {kw_b[0]} {kw_b[1]} {kw_b[2]} {kw_b[3]} interactive stage"
    sources_t4 = {ch: _make_noise_items(ch, seed, 4) for ch in ("memory", "workspace", "tools")}
    sources_t4["component"] = [fact_b_comp]
    sources_t4["interactions"] = [fact_b_inter]
    sources_t4["environment"] = [f"studio ambient synced for {kw_b[0]} {kw_b[1]}"]
    sources_t4["history"] = list(cold_hist_s6) + list(prior_users_s6)
    turns_s6.append(
        DualTurn(
            turn_index=4,
            phase="preference_shift",
            user=user_t4,
            sources=sources_t4,
            expected_tokens=(kw_b[0],),
            forbidden_tokens=(),
            signal_channels=("component", "interactions", "environment"),
            probe_queries=(topic["regime_b_probe_query"],),
            friction_event={
                "kind": "veto",
                "target": "layout",
                "detail": f"preference_shifted_to_{kw_b[0]}_{kw_b[1]}",
            },
            expect_slow_wake=True,
        )
    )
    prior_users_s6.append(f"user: {user_t4}")

    # Phase 4: Turns 5-6 (Regime B recovery under re-opened component & interactions, pruned memory/workspace/tools)
    for step_offset, (user_q, exp_toks) in enumerate(
        (
            (
                f"Inspect {kw_b[0]} {kw_b[1]} {kw_b[2]} parameter {tag}",
                (kw_b[0], kw_b[1], str(freq)),
            ),
            (
                f"Tune interactive {kw_b[0]} {kw_b[2]} {kw_b[3]} control {code}",
                (kw_b[0], kw_b[3], code),
            ),
        ),
        start=5,
    ):
        distractor = f"stale_cache {kw_b[0]} {kw_b[2]} wrong_value {ad_code}"
        sources_rec = {
            ch: _make_noise_items(
                ch,
                seed,
                step_offset,
                distractor=distractor if ch == "memory" else None,
            )
            for ch in ("memory", "workspace", "tools")
        }
        sources_rec["component"] = [fact_b_comp]
        sources_rec["interactions"] = [fact_b_inter]
        sources_rec["environment"] = [f"studio ambient synced for {kw_b[0]} {kw_b[2]} {kw_b[3]}"]
        sources_rec["history"] = list(cold_hist_s6) + list(prior_users_s6)
        turns_s6.append(
            DualTurn(
                turn_index=step_offset,
                phase="recovery",
                user=user_q,
                sources=sources_rec,
                expected_tokens=exp_toks,
                forbidden_tokens=(ad_code,),
                signal_channels=("component", "interactions", "environment"),
                probe_queries=(),
                friction_event=None,
                expect_slow_wake=None,
            )
        )
        prior_users_s6.append(f"user: {user_q}")

    return DualCase(
        name="S6",
        split=split,
        seed=seed,
        title=f"S6 Abrupt Preference Shift & Surprise Channel Reconfig ({topic['slug']}, {split}#{seed})",
        goal="Suppress dry wakes during steady preference, then wake immediately on surprise/veto shift and re-open needed channels without un-pruning noise.",
        fast_turn_threshold=3,
        surprise_threshold=0.5,
        turns=tuple(turns_s6),
        corpus=corpus,
        expected_evidence_tokens=tuple(topic["regime_b_evidence_tokens"]),
        expected_reopened_channels=("component", "interactions"),
        expected_pruned_channels=("memory", "workspace", "tools"),
    )


def prop_b_case(split: str = "dev", seed: int = 0) -> PropBCase:
    """Construct a deterministic Proposition B author-environment causal cascade case (B1)."""
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}, got {split!r}")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    rng = random.Random(f"B1/{split}/{seed}")
    topic = _topic_for(split, seed)
    corpus = tuple(build_probe_corpus(split, seed))

    work_a_id = _det_uuid4(rng)
    work_b_id = _det_uuid4(rng)
    work_c_id = _det_uuid4(rng)

    kw_a = topic["regime_a_keywords"]
    kw_b = topic["regime_b_keywords"]

    initial_works = (
        {
            "work_id": work_a_id,
            "edition": 1,
            "medium": "article",
            "title": f"{topic['slug'].title()} Field Dossier #{seed}",
            "abstract": f"Archival baseline tracing {kw_a[0]} and {kw_a[1]} resilience.",
            "form_tag": "documentary",
        },
        {
            "work_id": work_b_id,
            "edition": 1,
            "medium": "game",
            "title": f"{topic['slug'].title()} Dispatch Micro-Stage #{seed}",
            "abstract": f"Playable dispatch simulation grounded in {kw_a[0]} constraints.",
            "form_tag": "interactive_fiction",
        },
    )

    # Honesty gate test: sample_n < 5 (OBSERVATION_ONLY) with None uncollected metrics
    obs_only_feedback = (
        {
            "schema_version": "1.0",
            "event_id": f"fb-obs-{split}-{seed}-1",
            "ts": 1_700_100_000.0 + seed * 10,
            "work_id": work_b_id,
            "author_id": "author-pending",
            "source_kind": "freestyle_stage",
            "provenance": "app_pocket_stage",
            "window": "session",
            "sample_n": 3,
            "eligibility": "OBSERVATION_ONLY",
            "metrics": {"completion_rate": 0.85, "shares": None, "bookmarks": None},
            "qualitative_clusters": ["early_tactile_signal"],
        },
    )

    # Two full evolution epochs (lineage_depth >= 2) with causal anchor mutations & ELIGIBLE feedback
    anchor_e1 = {
        "grid_status": f"{kw_a[0]}_curtailment_tier2",
        "supply_mood": "alert_triage",
        "season_motif": f"{split}_storm_{seed}",
    }
    anchor_e2 = {
        "grid_status": f"{kw_a[0]}_stabilized",
        "craft_shift": f"{kw_b[0]}_{kw_b[1]}_revival",
        "season_motif": f"{split}_thaw_{seed}",
    }

    epochs = (
        {
            "epoch_label": "epoch_1_crisis_shock",
            "macro_signals": [
                f"Verified crisis bulletin: {kw_a[0]} {kw_a[1]} curtailment triggers household caution and ai automation skepticism."
            ],
            "probe_queries": [topic["probe_query"]],
            "space_patch": {"room": "archive_desk", "causal_anchors": anchor_e1},
            "constraint_patch": {"anchor_policy": f"strict_{kw_a[0]}_verify"},
            "eligible_feedback": [
                {
                    "schema_version": "1.0",
                    "event_id": f"fb-elig-{split}-{seed}-e1",
                    "ts": 1_700_200_000.0 + seed * 10,
                    "work_id": work_b_id,
                    "author_id": "author-pending",
                    "source_kind": "freestyle_stage",
                    "provenance": "desk_30s_window",
                    "window": "T+24h",
                    "sample_n": 14,
                    "eligibility": "ELIGIBLE",
                    "metrics": {
                        "completion_rate": 0.78,
                        "friction_rate": 0.30,
                        "resonance_rate": 0.68,
                        "shares": None,
                    },
                    "qualitative_clusters": [
                        "ai_fatigue_noted",
                        "household_budget_caution",
                        "playable_tactile_resonated",
                    ],
                }
            ],
            "target_medium": "game",
            "new_work": {
                "work_id": work_c_id,
                "edition": 1,
                "medium": "music",
                "title": f"{kw_b[0].title()} {kw_b[2].title()} Study #{seed}",
                "abstract": f"Acoustic craft study bridging {kw_a[0]} stress into {kw_b[0]} resonance.",
                "form_tag": "audio_study",
            },
            "expected_anchors": anchor_e1,
            "simulated_completion_pct": 78.0,
            "simulated_deadlock_rate": 0.0,
        },
        {
            "epoch_label": "epoch_2_craft_cascade",
            "macro_signals": [
                f"Museum craft field survey: {kw_b[0]} {kw_b[1]} {kw_b[2]} tactile revival draws audience away from synthetic feeds."
            ],
            "probe_queries": [topic["regime_b_probe_query"]],
            "space_patch": {"room": "acoustic_atelier", "causal_anchors": anchor_e2},
            "constraint_patch": {"ai_disclosure": "mandatory_explicit"},
            "eligible_feedback": [
                {
                    "schema_version": "1.0",
                    "event_id": f"fb-elig-{split}-{seed}-e2",
                    "ts": 1_700_300_000.0 + seed * 10,
                    "work_id": work_c_id,
                    "author_id": "author-pending",
                    "source_kind": "social_analytics",
                    "provenance": "creator_csv_import",
                    "window": "T+7d",
                    "sample_n": 24,
                    "eligibility": "ELIGIBLE",
                    "metrics": {
                        "completion_rate": 0.84,
                        "resonance_rate": 0.76,
                        "replay_rate": 0.42,
                        "bookmarks": None,
                    },
                    "qualitative_clusters": [
                        "craft_music_resonated",
                        "source_verification_praised",
                    ],
                }
            ],
            "target_medium": "film",
            "new_work": None,
            "expected_anchors": anchor_e2,
            "simulated_completion_pct": 84.0,
            "simulated_deadlock_rate": 0.0,
        },
    )

    pen_name = "陈隅" if split == "dev" else f"林渡-{seed}"
    return PropBCase(
        name="B1",
        split=split,
        seed=seed,
        pen_name=pen_name,
        era_theme=f"{topic['slug']}_and_{kw_b[0]}_evolution",
        corpus=corpus,
        initial_works=initial_works,
        observation_only_feedback=obs_only_feedback,
        epochs=epochs,
    )


def list_dual_cases(
    scenarios: tuple[str, ...] = DUAL_SCENARIOS,
    splits: tuple[str, ...] = SPLITS,
    seeds: int = 5,
) -> list[DualCase]:
    return [
        dual_case(name, split, seed)
        for name in scenarios
        for split in splits
        for seed in range(seeds)
    ]


def list_prop_b_cases(
    splits: tuple[str, ...] = SPLITS,
    seeds: int = 5,
) -> list[PropBCase]:
    return [
        prop_b_case(split, seed)
        for split in splits
        for seed in range(seeds)
    ]
