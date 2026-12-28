"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import hashlib, json, os, struct, time
from pathlib import Path
from tempfile import NamedTemporaryFile

from .contracts import ACTOR_DEFAULT_ORIGIN, ORIGINS, PROTECTED_DIRS

LEDGER, DESIGNER, KERNEL = "ledger/costs.jsonl", "designer", "kernel"
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")
HOT_MAX_BYTES, HOT_MAX_ITEMS = 16384, 16
RING_MAPS = frozenset({"decisions", "cooldowns", "away", "unknown", "pins", "assets", "granularityByStage"})


class BodyError(Exception): pass


def resolve_origin(actor, origin):
    origin = ACTOR_DEFAULT_ORIGIN.get(actor, "self") if origin is None else origin
    if origin not in ORIGINS or (origin == "human" and actor not in ("user", DESIGNER, KERNEL)): raise BodyError(f"invalid origin for {actor}: {origin}")
    return origin


def sha256(data): return hashlib.sha256(data).hexdigest()


def canonical(obj): return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def cap_hot_json(obj, limit=HOT_MAX_BYTES, window=HOT_MAX_ITEMS):
    """Enforce bounded ring windows (<=16 pointers) and UTF-8 byte ceiling (<=16KB) without breaking JSON."""
    is_ring = lambda d, k: k in RING_MAPS or all(x.startswith(("p:", ":")) for x in d)
    def trim(v, k=None):
        if isinstance(v, list): return [trim(x) for x in (v[:window] if k == "saved" else v[-window:])]
        if isinstance(v, dict): return {x: trim(y, x) for x, y in (list(v.items())[-window:] if len(v) > window and is_ring(v, k) else v.items())}
        return v
    data = trim(obj)
    while len(canonical(data)) > limit:
        cand = []
        def walk(x, k=None):
            if isinstance(x, list) and len(x) > 1: cand.append((0, len(x), x, k == "saved"))
            elif isinstance(x, dict) and len(x) > 1 and is_ring(x, k): cand.append((0, len(x), x, None))
            for key, v in (enumerate(x) if isinstance(x, list) else x.items() if isinstance(x, dict) else ()):
                if isinstance(v, str) and len(v) > 8: cand.append((1, len(v), x, key))
                else: walk(v, key if isinstance(x, dict) else None)
        walk(data)
        if not cand: break
        kind, _, box, key = min(cand, key=lambda c: (c[0], -c[1]))
        if kind: box[key] = box[key][:max(1, len(box[key]) // 2)]
        else: box.pop() if key else box.pop(0) if isinstance(box, list) else box.pop(next(iter(box)))
    return data


def json_rows(data, upto=None): return [json.loads(line) for line in data.split(b"\n", -1 if upto is None else upto)[:upto] if line]


def count_lines(path):
    if not path.exists(): return 0
    with path.open("rb") as stream: return sum(1 for _ in stream)


class Body:
    def __init__(self, root, clock=None):
        self.root, self.clock = Path(root).resolve(), clock or time.time
        self.root.mkdir(parents=True, exist_ok=True)
        for tmp in self.root.rglob("*.tmp"):
            if tmp.is_file() or tmp.is_symlink(): tmp.unlink(missing_ok=True)
        self.ledger_seq, self._window_cache = count_lines(self.root / LEDGER), (None, 0, None, [])

    def path(self, rel):
        p = (self.root / rel).resolve()
        if not p.is_relative_to(self.root): raise BodyError(f"path escapes body: {rel}")
        return p

    @staticmethod
    def timer(): return time.perf_counter_ns(), time.process_time_ns()

    def meter(self, actor, op, rel, nbytes, origin=None, started=None, **extra):
        row = {"seq": self.ledger_seq + 1, "ts": self.clock(), "actor": actor, "origin": resolve_origin(actor, origin),
               "op": op, "path": rel, "bytes": nbytes, "prompt_tokens": 0, "completion_tokens": 0, **extra}
        if started is not None:
            wall, cpu = self.timer()
            row.update(wall_ms=(wall - started[0]) / 1_000_000, cpu_ms=(cpu - started[1]) / 1_000_000)
        self._append(self.path(LEDGER), canonical(row) + b"\n")
        self.ledger_seq += 1
        return row

    def window(self, window_s, op=None):
        now, data = self.clock(), p.read_bytes() if (p := self.path(LEDGER)).exists() else b""
        previous, offset, digest, rows = self._window_cache
        if op != previous or sha256(memoryview(data)[:offset]) != digest: offset, rows = 0, []
        rows = rows + [r for r in json_rows(data[offset:]) if op is None or r["op"] == op]
        if op and data.endswith(b"\n"): self._window_cache = op, len(data), sha256(data), rows
        return [r.copy() for r in rows if now - window_s < r["ts"] <= now]

    def since(self, path, offset):
        with self.path(path).open("rb") as f:
            f.seek(offset)
            data = f.read()
        if path != LEDGER: self.meter(KERNEL, "read", path, len(data))
        return json_rows(data), offset + len(data)

    def ledger_rows(self, upto=None): return json_rows(p.read_bytes(), upto) if (p := self.path(LEDGER)).exists() else []

    def private(self, path, write=False):
        if (not isinstance(path, str) or not path.startswith(("data/", "index/")) or "\\" in path
                or self.path(path).relative_to(self.root).as_posix() != path or write and (path + "/").startswith(("data/world/", "data/collection/"))):
            raise ValueError(f"invalid private path: {path}")

    def exists(self, rel): return self.path(rel).is_file()

    def read(self, rel, actor, origin=None):
        origin, started = resolve_origin(actor, origin), self.timer()
        data = self.path(rel).read_bytes()
        self.meter(actor, "read", rel, len(data), origin, started)
        return data

    @staticmethod
    def _append(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as stream: stream.write(data)

    def _check_write(self, path, actor, origin, op):
        norm = path.relative_to(self.root).as_posix()
        if origin == "self" and (norm.partition("/")[0] in PROTECTED_DIRS or (norm + "/").startswith(("data/world/", "data/collection/"))): raise BodyError(f"{norm} is protected from self writes")
        if norm == "sys/pain.jsonl" and (actor != KERNEL or op != "append"): raise BodyError("only the kernel can append pain records")
        if norm == LEDGER: raise BodyError("the ledger is written only by metering")
        if actor != DESIGNER and norm.startswith("meta/"): raise BodyError(f"{norm} is read-only for {actor}")
        if path.exists() and norm.startswith(IMMUTABLE): raise BodyError(f"{norm} is immutable")

    def append(self, rel, data, actor, origin=None): self.write(rel, data, actor, origin, append=True)

    def write(self, rel, data, actor, origin=None, *, append=False):
        op, origin, started, p = ("append" if append else "write"), resolve_origin(actor, origin), self.timer(), self.path(rel)
        self._check_write(p, actor, origin, op)
        if append: self._append(p, data)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=p.parent, suffix=".tmp", delete=False) as tmp: tmp.write(data)
            os.replace(tmp.name, p)
        self.meter(actor, op, rel, len(data), origin, started)

    def read_json(self, rel, actor, default=None, origin=None): return json.loads(self.read(rel, actor, resolve_origin(actor, origin))) if self.exists(rel) else default
    def write_json(self, rel, obj, actor, origin=None): self.write(rel, canonical(obj), actor, origin)
    def glob(self, pattern): return sorted(p.relative_to(self.root).as_posix() for p in self.root.glob(pattern) if p.is_file())
    def blob_get(self, digest, actor, origin=None): return self.read(f"blobs/{digest}", actor, origin)

    def blob_put(self, data, actor, origin=None):
        origin, digest = resolve_origin(actor, origin), sha256(data)
        if not self.exists(rel := f"blobs/{digest}"): self.write(rel, data, actor, origin)
        return digest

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
