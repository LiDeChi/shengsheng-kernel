"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

from .contracts import ACTOR_DEFAULT_ORIGIN, ORIGINS, PROTECTED_DIRS

LEDGER = "ledger/costs.jsonl"
DESIGNER = "designer"
KERNEL = "kernel"
READ_ONLY = ("meta/",)
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")


class BodyError(Exception):
    pass


def resolve_origin(actor, origin):
    origin = ACTOR_DEFAULT_ORIGIN.get(actor, "self") if origin is None else origin
    if origin not in ORIGINS or (actor in ("mind", "sandbox") and origin == "human"):
        raise BodyError(f"invalid origin for {actor}: {origin}")
    return origin


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def json_rows(data, upto):
    # Both append-only journals use contiguous, one-based sequence numbers.
    rows = [json.loads(line) for line in data.split(b"\n", -1 if upto is None else upto)[:upto] if line]
    return rows if upto is None else [row for row in rows if row["seq"] <= upto]


def count_lines(path):
    if not path.exists():
        return 0
    with path.open("rb") as f:
        return sum(1 for _ in f)


class Body:
    def __init__(self, root, clock=time.time):
        self.root = Path(root).resolve()
        self.clock = clock
        self.root.mkdir(parents=True, exist_ok=True)
        for tmp in self.root.rglob("*.tmp"):
            if tmp.is_file() or tmp.is_symlink():
                tmp.unlink(missing_ok=True)
        self._ledger_seq = count_lines(self.root / LEDGER)

    def path(self, rel):
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise BodyError(f"path escapes body: {rel}")
        return p

    @staticmethod
    def timer():
        return time.perf_counter_ns(), time.process_time_ns()

    def meter(self, actor, op, rel, nbytes, origin=None, started=None, **extra):
        """Append one cost row. The ledger itself is not metered, so metering cannot loop."""
        origin = resolve_origin(actor, origin)
        row = {"seq": self._ledger_seq + 1, "ts": self.clock(), "actor": actor, "origin": origin,
               "op": op, "path": rel, "bytes": nbytes, "prompt_tokens": 0, "completion_tokens": 0}
        row.update(extra)
        if started is not None:
            wall, cpu = self.timer()
            row["wall_ms"] = (wall - started[0]) / 1_000_000
            row["cpu_ms"] = (cpu - started[1]) / 1_000_000
        p = self.path(LEDGER)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab") as f:
            f.write(canonical(row) + b"\n")
        self._ledger_seq += 1
        return row

    def window(self, window_s, op=None):
        """Return ledger rows in (now - window_s, now], optionally for one operation."""
        now = self.clock()
        return [r for r in self.ledger_rows() if now - window_s < r["ts"] <= now
                and (op is None or r["op"] == op)]

    @property
    def ledger_seq(self):
        return self._ledger_seq

    def ledger_rows(self, upto=None):
        p = self.path(LEDGER)
        return json_rows(p.read_bytes(), upto) if p.exists() else []

    def exists(self, rel):
        return self.path(rel).is_file()

    def read(self, rel, actor, origin=None):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        data = self.path(rel).read_bytes()
        self.meter(actor, "read", rel, len(data), origin, started)
        return data

    def _check_write(self, path, actor, origin, op):
        norm = path.relative_to(self.root).as_posix()
        if origin == "self" and norm.partition("/")[0] in PROTECTED_DIRS:
            raise BodyError(f"{norm} is protected from self writes")
        if norm == "sys/pain.jsonl" and (actor != KERNEL or op != "append"):
            raise BodyError("only the kernel can append pain records")
        if norm == LEDGER:
            raise BodyError("the ledger is written only by metering")
        if actor != DESIGNER and norm.startswith(READ_ONLY):
            raise BodyError(f"{norm} is read-only for {actor}")
        if path.exists() and norm.startswith(IMMUTABLE):
            raise BodyError(f"{norm} is immutable")

    def write(self, rel, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        p = self.path(rel)
        self._check_write(p, actor, origin, "write")
        p.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=p.parent, suffix=".tmp", delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, p)
        self.meter(actor, "write", rel, len(data), origin, started)

    def append(self, rel, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        p = self.path(rel)
        self._check_write(p, actor, origin, "append")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab") as f:
            f.write(data)
        self.meter(actor, "append", rel, len(data), origin, started)

    def read_json(self, rel, actor, default=None, origin=None):
        origin = resolve_origin(actor, origin)
        return json.loads(self.read(rel, actor, origin)) if self.exists(rel) else default

    def write_json(self, rel, obj, actor, origin=None):
        self.write(rel, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"), actor, origin)

    def glob(self, pattern):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.glob(pattern) if p.is_file())

    def blob_put(self, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        digest = sha256(data)
        rel = f"blobs/{digest}"
        if not self.exists(rel):
            self.write(rel, data, actor, origin)
        return digest

    def blob_get(self, digest, actor, origin=None):
        return self.read(f"blobs/{digest}", actor, origin)
