"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import hashlib, json, os, time
from pathlib import Path
from tempfile import NamedTemporaryFile

from .contracts import ACTOR_DEFAULT_ORIGIN, ORIGINS, PROTECTED_DIRS

LEDGER, DESIGNER, KERNEL = "ledger/costs.jsonl", "designer", "kernel"
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")


class BodyError(Exception): pass


def resolve_origin(actor, origin):
    origin = ACTOR_DEFAULT_ORIGIN.get(actor, "self") if origin is None else origin
    if origin not in ORIGINS or (origin == "human" and actor not in ("user", DESIGNER, KERNEL)):
        raise BodyError(f"invalid origin for {actor}: {origin}")
    return origin


def sha256(data): return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def json_rows(data, upto=None):
    # Both append-only journals use contiguous, one-based sequence numbers.
    return [json.loads(line) for line in data.split(b"\n", -1 if upto is None else upto)[:upto] if line]


def count_lines(path):
    if not path.exists(): return 0
    with path.open("rb") as stream: return sum(1 for _ in stream)


class Body:
    def __init__(self, root, clock=None):
        self.root = Path(root).resolve()
        self.clock = clock or time.time
        self.root.mkdir(parents=True, exist_ok=True)
        for tmp in self.root.rglob("*.tmp"):
            if tmp.is_file() or tmp.is_symlink(): tmp.unlink(missing_ok=True)
        self.ledger_seq = count_lines(self.root / LEDGER)
        self._window_cache = (None, 0, None, [])

    def path(self, rel):
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root): raise BodyError(f"path escapes body: {rel}")
        return p

    @staticmethod
    def timer(): return time.perf_counter_ns(), time.process_time_ns()

    def meter(self, actor, op, rel, nbytes, origin=None, started=None, **extra):
        # Append directly so metering cannot recurse.
        row = {"seq": self.ledger_seq + 1, "ts": self.clock(), "actor": actor, "origin": resolve_origin(actor, origin),
               "op": op, "path": rel, "bytes": nbytes, "prompt_tokens": 0, "completion_tokens": 0}
        row.update(extra)
        if started is not None:
            wall, cpu = self.timer()
            row["wall_ms"] = (wall - started[0]) / 1_000_000
            row["cpu_ms"] = (cpu - started[1]) / 1_000_000
        self._append(self.path(LEDGER), canonical(row) + b"\n")
        self.ledger_seq += 1
        return row

    def window(self, window_s, op=None):
        now = self.clock()
        # Validate the complete prefix before reusing parsed entries under the Desk lock.
        # Retain all timestamps so a changed window or clock cannot hide an older charge.
        path = self.path(LEDGER)
        data = path.read_bytes() if path.exists() else b""
        previous, offset, digest, rows = self._window_cache
        if op != previous or sha256(memoryview(data)[:offset]) != digest: offset, rows = 0, []
        rows = rows + [r for r in json_rows(data[offset:]) if op is None or r["op"] == op]
        if op and data.endswith(b"\n"): self._window_cache = op, len(data), sha256(data), rows
        return [r.copy() for r in rows if now - window_s < r["ts"] <= now]

    def since(self, path, offset):
        with self.path(path).open("rb") as f:
            f.seek(offset)
            data = f.read()
        if path != LEDGER: self.meter(KERNEL,"read",path,len(data))
        return json_rows(data), offset + len(data)

    def ledger_rows(self, upto=None):
        p = self.path(LEDGER)
        return json_rows(p.read_bytes(), upto) if p.exists() else []

    def private(self, path, write=False):
        if (not isinstance(path, str) or not path.startswith(("data/", "index/")) or "\\" in path
                or self.path(path).relative_to(self.root).as_posix() != path
                or write and (path + "/").startswith(("data/world/", "data/collection/"))):
            raise ValueError(f"invalid private path: {path}")

    def exists(self, rel): return self.path(rel).is_file()

    def read(self, rel, actor, origin=None):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        data = self.path(rel).read_bytes()
        self.meter(actor, "read", rel, len(data), origin, started)
        return data

    @staticmethod
    def _append(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as stream: stream.write(data)

    def _check_write(self, path, actor, origin, op):
        norm = path.relative_to(self.root).as_posix()
        if origin == "self" and (norm.partition("/")[0] in PROTECTED_DIRS or (norm + "/").startswith(("data/world/", "data/collection/"))):
            raise BodyError(f"{norm} is protected from self writes")
        if norm == "sys/pain.jsonl" and (actor != KERNEL or op != "append"):
            raise BodyError("only the kernel can append pain records")
        if norm == LEDGER: raise BodyError("the ledger is written only by metering")
        if actor != DESIGNER and norm.startswith("meta/"): raise BodyError(f"{norm} is read-only for {actor}")
        if path.exists() and norm.startswith(IMMUTABLE): raise BodyError(f"{norm} is immutable")

    def append(self, rel, data, actor, origin=None): self.write(rel, data, actor, origin, append=True)

    def write(self, rel, data, actor, origin=None, *, append=False):
        op = "append" if append else "write"
        origin = resolve_origin(actor, origin)
        started = self.timer()
        p = self.path(rel)
        self._check_write(p, actor, origin, op)
        if append: self._append(p, data)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=p.parent, suffix=".tmp", delete=False) as tmp: tmp.write(data)
            os.replace(tmp.name, p)
        self.meter(actor, op, rel, len(data), origin, started)

    def read_json(self, rel, actor, default=None, origin=None):
        origin = resolve_origin(actor, origin)
        return json.loads(self.read(rel, actor, origin)) if self.exists(rel) else default

    def write_json(self, rel, obj, actor, origin=None): self.write(rel, canonical(obj), actor, origin)

    def glob(self, pattern): return sorted(p.relative_to(self.root).as_posix() for p in self.root.glob(pattern) if p.is_file())

    def blob_put(self, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        digest = sha256(data)
        rel = f"blobs/{digest}"
        if not self.exists(rel): self.write(rel, data, actor, origin)
        return digest

    def blob_get(self, digest, actor, origin=None): return self.read(f"blobs/{digest}", actor, origin)
