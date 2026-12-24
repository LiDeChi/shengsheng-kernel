"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import hashlib
import json
import os
from pathlib import Path
import time

LEDGER = "ledger/costs.jsonl"
DESIGNER = "designer"
READ_ONLY = ("meta/",)
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")


class BodyError(Exception):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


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
        self._ledger_seq = count_lines(self.root / LEDGER)

    def path(self, rel):
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise BodyError(f"path escapes body: {rel}")
        return p

    def meter(self, actor, op, rel, nbytes, **extra):
        """Append one cost row. The ledger itself is not metered, so metering cannot loop."""
        self._ledger_seq += 1
        row = {"seq": self._ledger_seq, "ts": self.clock(), "actor": actor, "op": op, "path": rel, "bytes": nbytes}
        row.update(extra)
        p = self.path(LEDGER)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab") as f:
            f.write(canonical(row) + b"\n")
        return row

    @property
    def ledger_seq(self):
        return self._ledger_seq

    def ledger_rows(self, upto=None):
        p = self.path(LEDGER)
        if not p.exists():
            return []
        rows = [json.loads(line) for line in p.read_bytes().splitlines() if line]
        return rows if upto is None else [r for r in rows if r["seq"] <= upto]

    def exists(self, rel):
        return self.path(rel).is_file()

    def read(self, rel, actor):
        data = self.path(rel).read_bytes()
        self.meter(actor, "read", rel, len(data))
        return data

    def _check_write(self, rel, actor, exists):
        norm = self.path(rel).relative_to(self.root).as_posix()
        if norm == LEDGER:
            raise BodyError("the ledger is written only by metering")
        if actor != DESIGNER and norm.startswith(READ_ONLY):
            raise BodyError(f"{norm} is read-only for {actor}")
        if exists and norm.startswith(IMMUTABLE):
            raise BodyError(f"{norm} is immutable")

    def write(self, rel, data, actor):
        p = self.path(rel)
        self._check_write(rel, actor, p.exists())
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        self.meter(actor, "write", rel, len(data))

    def append(self, rel, data, actor):
        p = self.path(rel)
        self._check_write(rel, actor, p.exists())
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("ab") as f:
            f.write(data)
        self.meter(actor, "append", rel, len(data))

    def read_json(self, rel, actor, default=None):
        if not self.exists(rel):
            return default
        return json.loads(self.read(rel, actor))

    def write_json(self, rel, obj, actor):
        self.write(rel, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"), actor)

    def glob(self, pattern):
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.glob(pattern) if p.is_file())

    def blob_put(self, data, actor):
        digest = sha256(data)
        rel = f"blobs/{digest}"
        if not self.exists(rel):
            self.write(rel, data, actor)
        return digest

    def blob_get(self, digest, actor):
        return self.read(f"blobs/{digest}", actor)
