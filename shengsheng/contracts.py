"""Frozen seam contracts (chmod 0444). No sub-agent may modify this file."""
from typing import Literal, TypedDict

Origin = Literal["human", "env", "self"]
ORIGINS = ("human", "env", "self")

# Map legacy internal actor labels safely while blocking privilege escalation.
ACTOR_DEFAULT_ORIGIN: dict[str, Origin] = {
    "user": "human",
    "designer": "human",
    "kernel": "env",
    "desk": "env",
    "assembler": "env",
    "replay": "env",
    "mind": "self",
    "sandbox": "self",
}

PROTECTED_DIRS = frozenset({"log", "ledger", "calls", "blobs", "wake", "outbox", "rules", "meta", "desk", "sys"})
SANDBOX_WRITABLE_PREFIXES = ("data/", "index/")
SANDBOX_MAX_MEM_BYTES = 16 * 1024 * 1024
SANDBOX_MAX_WALL_MS = 50
PULSE_OP = "pulse"

class LedgerRow(TypedDict, total=False):
    seq: int
    ts: float
    origin: Origin
    actor: str
    op: Literal["read", "write", "append", "model", "sandbox"]
    path: str
    bytes: int
    wall_ms: float
    cpu_ms: float
    prompt_tokens: int
    completion_tokens: int
    failed: bool

class SignalOutcome(TypedDict, total=False):
    state: object
    writes: dict[str, str]
    wake: bool
    next_timer_s: int | None

class PainRecord(TypedDict):
    seq: int
    ts: float
    origin: Origin
    kind: Literal["sandbox_fault", "assembly_fault", "dry_wake", "human_friction", "veto"]
    target: str
    detail: str

class ExpectationReceipt(TypedDict, total=False):
    target: str
    expected_signal: str

class PulsePayload(TypedDict):
    spec: dict
    latest: dict
    history: list[dict]
