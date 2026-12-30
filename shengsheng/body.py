"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import fcntl
import struct
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

from .contracts import ACTOR_DEFAULT_ORIGIN, ORIGINS, PROTECTED_DIRS, SANDBOX_WRITABLE_PREFIXES

LEDGER = "ledger/costs.jsonl"
DESIGNER = "designer"
KERNEL = "kernel"
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")
DEFAULT_PROJECT = "proj-default"
TEMPLATES = {"data/assemble.js", "data/identity.md", "data/dialogue.md",
             *("data/assembly/" + p.name for p in Path(__file__).with_name("assembly").glob("*.js"))}


class BodyError(Exception):
    pass


def dirty_path(project):
    return "wake/dirty.json" if project == DEFAULT_PROJECT else f"wake/dirty/{project}.json"


def resolve_origin(actor, origin):
    origin = ACTOR_DEFAULT_ORIGIN.get(actor, "self") if origin is None else origin
    if origin not in ORIGINS or (origin == "human" and actor not in ("user", DESIGNER, KERNEL)):
        raise BodyError(f"invalid origin for {actor}: {origin}")
    return origin


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


HOT_MAX_BYTES, HOT_MAX_ITEMS = 16384, 16
RING_MAPS = frozenset({"decisions", "cooldowns", "away", "unknown", "pins", "assets", "granularityByStage"})


def cap_hot_json(obj, limit=HOT_MAX_BYTES, window=HOT_MAX_ITEMS):
    """Enforce bounded ring windows (<=16 pointers) and UTF-8 byte ceiling (<=16KB) without breaking JSON."""
    def trim(v, k=None):
        if isinstance(v, list): return [trim(x) for x in (v[:window] if k == "saved" else v[-window:])]
        if isinstance(v, dict): return {x: trim(v[x], x) for x in (list(v)[-window:] if k in RING_MAPS or all(i.startswith(("p:", ":")) for i in v) else v)}
        return v[:chars] if isinstance(v, str) else v
    chars = limit
    while len(canonical(data := trim(obj))) > limit:
        if window > 1: window -= 1
        elif chars > 1: chars //= 2
        else: raise BodyError("hot index keys exceed budget")
    return data


def json_rows(data, upto=None):
    # Both append-only journals use contiguous, one-based sequence numbers.
    rows = [json.loads(line) for line in data.split(b"\n", -1 if upto is None else upto)[:upto] if line]
    return rows if upto is None else [row for row in rows if row["seq"] <= upto]


def count_lines(path):
    if not path.exists():
        return 0
    with path.open("rb") as stream:
        return sum(1 for _ in stream)


class Body:
    def __init__(self, root, clock=None, exclusive=False):
        self.root = Path(root).resolve()
        self.clock = clock or time.time
        self.root.mkdir(parents=True, exist_ok=True)
        if exclusive or (self.root / ".writer.lock").exists():
            self.writer = self.path(".writer.lock").open("ab")
            try:
                fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.writer.close()
                raise
        for tmp in self.root.rglob("*.tmp"):
            if tmp.is_file() or tmp.is_symlink():
                tmp.unlink(missing_ok=True)
        ledger = self.path(LEDGER)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        self._ledger = str(self.root / LEDGER)
        self.ledger_seq = count_lines(ledger)

    def path(self, rel):
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root):
            raise BodyError(f"path escapes body: {rel}")
        return p

    @staticmethod
    def timer():
        return time.perf_counter_ns(), time.process_time_ns()

    def meter(self, actor, op, rel, nbytes, origin=None, started=None, **extra):
        """Append one cost row. The ledger itself is not metered, so metering cannot loop."""
        origin = resolve_origin(actor, origin)
        row = {"seq": self.ledger_seq + 1, "ts": self.clock(), "actor": actor, "origin": origin,
               "op": op, "path": rel, "bytes": nbytes, "prompt_tokens": 0, "completion_tokens": 0}
        row.update(extra)
        if started is not None:
            wall, cpu = self.timer()
            row["wall_ms"] = (wall - started[0]) / 1_000_000
            row["cpu_ms"] = (cpu - started[1]) / 1_000_000
        if os.path.realpath(self._ledger) != self._ledger:
            raise BodyError("unexpected ledger link")
        with open(self._ledger, "ab") as stream:
            stream.write(canonical(row) + b"\n")
        self.ledger_seq += 1
        return row

    def window(self, window_s, op=None):
        """Return ledger rows in (now - window_s, now], optionally for one operation."""
        now = self.clock()
        return [r for r in self.ledger_rows() if now - window_s < r["ts"] <= now
                and (op is None or r["op"] == op)]

    def ledger_rows(self, upto=None):
        p = self.path(LEDGER)
        return json_rows(p.read_bytes(), upto) if p.exists() else []

    def exists(self, rel):
        return self.path(rel).is_file()

    def script_path(self, rel):
        """Audit blobs, driver requests and the user's relationship are host-only."""
        full = f"{self.root}/{rel}"
        if not isinstance(rel, str) or "\\" in rel or os.path.realpath(full) != full or rel.casefold().startswith(("desk/relationship/", "calls/", "blobs/")):
            raise BodyError("private record")
        return rel

    def material(self, rel, project, *, writing=False):
        """Resolve an untrusted logical name without exposing the physical project tree."""
        if not self.script_path(rel).startswith(SANDBOX_WRITABLE_PREFIXES):
            raise BodyError("private record")
        if project is None:
            return rel  # Trusted host still binds world projections and author writes itself.
        if not re.fullmatch(r"[\w.-]{1,120}", project) or project in (".", "..", "all") or rel.endswith(".tmp"):
            raise BodyError("invalid project")
        if rel.startswith("index/"):
            if rel.count("/") == 1 and project != DEFAULT_PROJECT:
                return self.script_path(f"index/{project}/{rel[6:]}")
            if rel.count("/") == 1 or rel.startswith(f"index/{project}/"):
                return rel
        if not rel.startswith("data/") or rel.split("/")[1].casefold() in {"authors", "habitat", "archive", "projects"}:
            raise BodyError("private record")
        shared = self.script_path("wake/templates/" + rel) if rel in TEMPLATES else None
        if project == DEFAULT_PROJECT:
            # Before the first local edit, preserve the host's original shared seed.
            if writing and shared and not self.exists(shared):
                self.write(shared, self.read(rel, KERNEL) if self.exists(rel) else b"", KERNEL)
            return rel
        target = self.script_path(f"data/projects/{project}/{rel[5:]}")
        if not writing and shared and not self.exists(target):
            return shared if self.exists(shared) else rel
        return target

    def read(self, rel, actor, origin=None, *, scoped=False):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        path = self.root / self.script_path(rel) if scoped else self.path(rel)
        if scoped and not path.is_file():
            return None
        data = path.read_bytes()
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
        if actor != DESIGNER and norm.startswith("meta/"):
            raise BodyError(f"{norm} is read-only for {actor}")
        if path.exists() and norm.startswith(IMMUTABLE):
            raise BodyError(f"{norm} is immutable")

    def append(self, rel, data, actor, origin=None):
        self.write(rel, data, actor, origin, append=True)

    def write(self, rel, data, actor, origin=None, *, append=False):
        op = "append" if append else "write"
        origin = resolve_origin(actor, origin)
        started = self.timer()
        p = self.path(rel)
        self._check_write(p, actor, origin, op)
        p.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with p.open("ab") as stream:
                stream.write(data)
        else:
            with NamedTemporaryFile(dir=p.parent, suffix=".tmp", delete=False) as tmp:
                tmp.write(data)
            os.replace(tmp.name, p)
        self.meter(actor, op, rel, len(data), origin, started)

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
        if not self.exists(rel := f"blobs/{digest}"):
            self.write(rel, data, actor, origin)
        return digest

    def blob_get(self, digest, actor, origin=None):
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise BodyError("invalid blob reference")
        return self.read(f"blobs/{digest}", actor, origin)

    def since(self, path, offset):
        with self.path(path).open("rb") as f:
            f.seek(offset)
            data = f.read()
        if path != LEDGER: self.meter(KERNEL, "read", path, len(data))
        return json_rows(data), offset + len(data)

    def archive_append(self, rel, line, version, actor):
        p_log, p_idx = self.path(rel), self.path(idx := rel[:-6] + ".idx")
        if p_idx.exists() and p_idx.stat().st_size >= version * 16: return
        offset, raw = (p_log.stat().st_size if p_log.exists() else 0), (line.encode() if isinstance(line, str) else line).rstrip(b"\n") + b"\n"
        self.append(rel, raw, actor)
        self.append(idx, struct.pack("<QII", offset, len(raw), version), actor)

    def archive_count(self, rel): return p.stat().st_size // 16 if (p := self.path(rel[:-6] + ".idx")).exists() else 0

    def archive_get(self, rel, version):
        p_idx, p_log = self.path(rel[:-6] + ".idx"), self.path(rel)
        if version < 1 or not p_idx.exists() or p_idx.stat().st_size < version * 16: return None
        with p_idx.open("rb") as fi, p_log.open("rb") as fl:
            fi.seek((version - 1) * 16)
            offset, length, _ = struct.unpack("<QII", fi.read(16))
            fl.seek(offset)
            return json.loads(fl.read(length))
