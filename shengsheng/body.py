"""The body: a directory that holds all of the agent's state. Every read and write is metered."""

import fcntl
from contextlib import ExitStack, suppress
import struct
import hashlib
import json
import os
from stat import S_ISDIR, S_ISREG
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from bridges.runtime_profile import display_window, json_rows

from .contracts import ACTOR_DEFAULT_ORIGIN, ORIGINS, PROTECTED_DIRS, SANDBOX_WRITABLE_PREFIXES

LEDGER, LINKS = "ledger/costs.jsonl", "wake/decision-sources.json"
WORKSPACE, SHARE = "wake/workspace", "wake/originals"
DESIGNER, KERNEL = "designer", "kernel"
IMMUTABLE = ("rules/versions/", "blobs/", "calls/")
DEFAULT_PROJECT = "proj-default"
TEMPLATES = {"data/assemble.js", "data/identity.md", "data/dialogue.md",
             *("data/assembly/" + p.name for p in Path(__file__).with_name("assembly").glob("*.js"))}


class BodyError(Exception): pass


def require(ok, message, error=BodyError):
    if not ok: raise error(message)


def dirty_path(project):
    return "wake/dirty.json" if project == DEFAULT_PROJECT else f"wake/dirty/{project}.json"


def resolve_origin(actor, origin):
    origin = ACTOR_DEFAULT_ORIGIN.get(actor, "self") if origin is None else origin
    require(origin in ORIGINS and (origin != "human" or actor in ("user", DESIGNER, KERNEL)), f"invalid origin for {actor}: {origin}")
    return origin


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


HOT_MAX_BYTES, HOT_MAX_ITEMS = 16384, 16
RING_MAPS = frozenset({"decisions", "cooldowns", "away", "unknown", "pins", "assets", "granularityByStage"})


def cap_hot_json(obj, limit=HOT_MAX_BYTES, window=HOT_MAX_ITEMS):
    """Enforce bounded ring windows (<=16 pointers) and UTF-8 byte ceiling (<=16KB) without breaking JSON."""
    chars = limit
    while len(canonical(data := display_window(obj, window, chars, RING_MAPS))) > limit:
        if window > 1: window -= 1
        elif chars > 1: chars //= 2
        else: raise BodyError("hot index keys exceed budget")
    return data


def count_lines(path):
    with suppress(FileNotFoundError), path.open("rb") as stream:
        return sum(1 for _ in stream)
    return 0


class Body:
    def __init__(self, root, clock=None, exclusive=False):
        self.root = Path(root).resolve()
        self.clock = clock or time.time
        self.root.mkdir(parents=True, exist_ok=True)
        self._directory = self.root.stat()
        if exclusive or (self.root / ".writer.lock").exists():
            with ExitStack() as pending:
                self.writer = pending.enter_context(self.path(".writer.lock").open("ab"))
                fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                pending.pop_all()
        for tmp in self.root.rglob("*.tmp"):
            if tmp.is_file() or tmp.is_symlink(): tmp.unlink(missing_ok=True)
        self.ledger_seq = count_lines(ledger := self.path(LEDGER))
        ledger.parent.mkdir(parents=True, exist_ok=True)
        self.links = self.read_json(LINKS, KERNEL, {})

    def path(self, rel, *, regular=False):
        root = str(self.root)
        require(os.path.samestat(self._directory, os.lstat(root)), "body replaced")
        require(isinstance(rel, str) and "\\" not in rel and "\0" not in rel and not {"", ".", ".."}.intersection(parts := rel.split("/")), "private record")
        # Check every live component, beginning at the bound directory. Never follow an alias.
        with suppress(FileNotFoundError):
            for depth, part in enumerate(parts, 1):
                node = os.lstat(root := root + "/" + part)
                require(S_ISDIR(node.st_mode) or depth == len(parts) and S_ISREG(node.st_mode) and node.st_nlink == 1, "unexpected link")
            # Reuse the final lstat for a regular file lookup, even for an empty file.
            if regular and S_ISREG(node.st_mode): return self.root / rel
        return None if regular else self.root / rel

    @staticmethod
    def timer():
        return time.perf_counter_ns(), time.process_time_ns()

    def meter(self, actor, op, rel, nbytes, origin=None, started=None, **extra):
        """Append one cost row. The ledger itself is not metered, so metering cannot loop."""
        origin = resolve_origin(actor, origin)
        row = {"seq": self.ledger_seq + 1, "ts": self.clock(), "actor": actor, "origin": origin,
               "op": op, "path": rel, "bytes": nbytes, "prompt_tokens": 0, "completion_tokens": 0} | extra
        if started is not None:
            wall, cpu = self.timer()
            row["wall_ms"] = (wall - started[0]) / 1_000_000
            row["cpu_ms"] = (cpu - started[1]) / 1_000_000
        with self.path(LEDGER).open("ab") as stream: stream.write(canonical(row) + b"\n")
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
        return self.path(rel, regular=True) is not None

    def script_path(self, rel, *, reading=False):
        """Audit blobs, driver requests and the user's relationship are host-only."""
        require(isinstance(rel, str) and not rel.casefold().startswith(("desk/relationship/", "calls/", "blobs/")), "private record")
        path = self.path(rel, regular=reading)
        return path if reading else rel

    def bind(self, key, source):
        # Project IDs have no slash. File keys are fully resolved, project-specific addresses.
        # None records a neutral replacement of an existing output. False bars every reader.
        updated = self.links | {key: source}
        if key == DEFAULT_PROJECT and (grant := updated.get(SHARE)):
            updated[SHARE] = dict(originals=[o for o in grant["originals"] if o["independent"]])
        self.write_json(LINKS, updated, KERNEL)
        self.links = updated

    def namespace(self, project):
        # Only the host can select this overlay. A public project ID cannot contain !.
        return "!" + epoch if project == DEFAULT_PROJECT and (epoch := self.links.get(SHARE, {}).get("id")) else project

    def available(self, key, source=None, project=None):
        if self.links.get(key) is None: return True
        owner = project if "/" in key else key
        return bool(source and self.notes_allowed and self.links[key] == source == self.links.get(owner))

    def material(self, rel, project, *, source=None):
        key = self.address(rel, project)
        require(self.available(key, source, project), "retired or private material")
        return key

    def address(self, rel, project, *, writing=False):
        """Resolve an untrusted logical name without exposing the physical project tree."""
        require(self.script_path(rel).startswith(SANDBOX_WRITABLE_PREFIXES), "private record")
        if project is None:
            return rel  # The trusted host still binds world projections and author writes itself.
        require(re.fullmatch(r"[\w.-]{1,120}", project) and project not in (".", "..", "all"), "invalid project")
        require(not rel.endswith(".tmp"), "temporary path")
        project = self.namespace(project)
        if rel.startswith("index/"):
            require(getattr(self, "notes_allowed", False), "memory disabled")
            require(rel.count("/") == 1 or rel.startswith(f"index/{project}/"), "private record")
            return self.script_path(f"index/{project}/{rel[6:]}") if rel.count("/") == 1 and project != DEFAULT_PROJECT else rel
        require(rel.startswith("data/") and rel.split("/")[1].casefold() not in
                {"authors", "habitat", "archive", "projects"}, "private record")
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

    def publish(self, rel, text, actor, project, source):
        if WORKSPACE in self.links:
            mode = self.links[WORKSPACE]
            require(project == DEFAULT_PROJECT and self.links.get(SHARE, {}).get("id") and
                    (mode == "programs" or mode == "notes" and rel.startswith("index/")), "outside write grant")
        require(not source or rel not in TEMPLATES and rel != "data/on_signal.js" and
                not rel.startswith("data/assembly/"), "shared program")
        key = self.address(rel, project, writing=True)
        linked = source or self.links.get(key) is not None
        if linked:
            require(key in self.links or not self.exists(key), "independent file")
            # Quarantine across replacement. A crash at either boundary cannot expose the previous bytes.
            self.bind(key, False)
        self.write(key, text.encode(), actor)
        if linked: self.bind(key, source)

    def read(self, rel, actor, origin=None, *, scoped=False, offset=None, size=-1):
        origin = resolve_origin(actor, origin)
        started = self.timer()
        path = self.script_path(rel, reading=True) if scoped else self.path(rel)
        if path is None: return None
        with path.open("rb") as stream:
            if offset is not None: stream.seek(offset)
            data = stream.read(size)
        if rel != LEDGER or actor != KERNEL or offset is None: self.meter(actor, "read", rel, len(data), origin, started)
        return data

    def append(self, rel, data, actor, origin=None):
        self.write(rel, data, actor, origin, append=True)

    def write(self, rel, data, actor, origin=None, *, append=False):
        op = "append" if append else "write"
        origin = resolve_origin(actor, origin)
        started = self.timer()
        p = self.path(rel)
        require(origin != "self" or rel.partition("/")[0] not in PROTECTED_DIRS, f"{rel} is protected from self writes")
        require(rel != "sys/pain.jsonl" or actor == KERNEL and op == "append", "only the kernel can append pain records")
        require(rel != LEDGER, "the ledger is written only by metering")
        require(actor == DESIGNER or not rel.startswith("meta/"), f"{rel} is read-only for {actor}")
        require(not rel.startswith(IMMUTABLE) or not p.exists(), f"{rel} is immutable")
        p.parent.mkdir(parents=True, exist_ok=True)
        if append:
            with p.open("ab") as stream: stream.write(data)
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

    def visible(self, names, project, source=None):
        for name in names:
            with suppress(BodyError):
                key = self.material(name, project, source=source)
                # Only enumerate real note paths. A root alias may resolve to the same project note.
                if (key == name or not name.startswith("index/")) and (self.root / key).is_file():
                    yield name, key

    def snapshot(self, pattern, project):
        # A watcher and a direct read must resolve the same logical address.
        return {name: [stat.st_mtime_ns, stat.st_size] for name, key in self.visible(self.glob(pattern), project)
                if name == key and (stat := self.path(key).stat())}

    def blob_put(self, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        digest = sha256(data)
        if not self.exists(rel := f"blobs/{digest}"): self.write(rel, data, actor, origin)
        return digest

    def blob_get(self, digest, actor, origin=None):
        require(re.fullmatch("[a-f0-9]{64}", digest), "invalid blob reference")
        return self.read(f"blobs/{digest}", actor, origin)

    def since(self, path, offset):
        data = self.read(path, KERNEL, offset=offset)
        return json_rows(data), offset + len(data)

    def archive_append(self, rel, line, version, actor):
        p_log, p_idx = self.path(rel), self.path(idx := rel[:-6] + ".idx")
        if p_idx.exists() and p_idx.stat().st_size >= version * 16: return
        offset, raw = (p_log.stat().st_size if p_log.exists() else 0), (line.encode() if isinstance(line, str) else line).rstrip(b"\n") + b"\n"
        self.append(rel, raw, actor)
        self.append(idx, struct.pack("<QII", offset, len(raw), version), actor)

    def archive_count(self, rel): return p.stat().st_size // 16 if (p := self.path(rel[:-6] + ".idx")).exists() else 0

    def archive_get(self, rel, version):
        if not 1 <= version <= self.archive_count(rel): return None
        index = self.read(rel[:-6] + ".idx", KERNEL, offset=(version - 1) * 16, size=16)
        offset, length, _ = struct.unpack("<QII", index)
        return json.loads(self.read(rel, KERNEL, offset=offset, size=length))
