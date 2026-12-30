"""A warm isolated process runs each script in a fresh QuickJS context."""
import atexit
import json
from multiprocessing import Pipe
from multiprocessing.connection import Connection
from pathlib import Path
import subprocess
import sys
from threading import Lock
from time import monotonic, process_time

from .body import canonical, require
from .contracts import SANDBOX_MAX_MEM_BYTES, SANDBOX_MAX_WALL_MS, SANDBOX_WRITABLE_PREFIXES, SignalOutcome

_worker = None
_lock = Lock()


class SandboxFault(Exception):
    def __init__(self, kind, detail):
        self.kind, self.detail = kind, detail
        super().__init__(f"{kind}: {detail}")


def _serve(pipe):
    import quickjs

    while True:
        # Prepare a new, empty realm while the parent is handling the previous
        # result. No input or program crosses the pipe until its deadline is set.
        ctx = quickjs.Context()
        ctx.set_memory_limit(SANDBOX_MAX_MEM_BYTES)
        ctx.eval("delete globalThis.Date; delete Math.random")
        # The Python binding truncates primitive JS strings at NUL. Pass JSON
        # across the boundary, so neither source bytes nor paths are shortened.
        wrap = ctx.eval("((parse, stringify) => f => (...args) => parse(f(stringify(args))))(JSON.parse,JSON.stringify)")
        assign = ctx.eval("(name, value) => { globalThis[name] = JSON.parse(value); }")
        pipe.send_bytes(b"ready")
        start = process_time()
        header, _, data = pipe.recv_bytes().decode().partition("\n")
        names, keys = json.loads(header)
        *values, code = data.split("\n", len(keys))
        try:
            def read(name, args):
                pipe.send_bytes(canonical([name, json.loads(args), None]))
                return pipe.recv_bytes().decode()

            for name in names:
                ctx.add_callable(name, lambda args, key=name: read(key, args))
                ctx.set(name, wrap(ctx.get(name)))
            for name, value in zip(keys, values, strict=True):
                assign(name, value)
            reply = ["result", ctx.eval(f"JSON.stringify((function(){{\n{code}\n}})())")]
        except Exception as exc:
            reply = ["memory" if "out of memory" in str(exc) else "runtime", str(exc)]
        pipe.send_bytes(canonical([*reply, (process_time() - start) * 1000]))


@atexit.register
def _stop():
    global _worker
    if _worker:
        proc, pipe = _worker
        _worker = None
        proc.kill()
        pipe.close()
        proc.wait()


def _start():
    global _worker
    if _worker and _worker[0].poll() is not None: _stop()
    if not _worker:
        pipe, child = Pipe()
        with child:
            fd = child.fileno()
            proc = subprocess.Popen([sys.executable, "-m", "shengsheng.sandbox", str(fd)],
                                    cwd=Path(__file__).resolve().parents[1], env={}, pass_fds=(fd,))
        _worker = proc, pipe
    if not _worker[1].poll(5):
        _stop()
        raise SandboxFault("runtime", "sandbox worker failed to start")
    return _worker[1]


def prewarm():
    with _lock: _start()


def _execute(code, inputs, readers, usage):
    with _lock:
        pipe = _start()
        try:
            # No input, source or callback has reached this fresh context yet.
            if pipe.recv_bytes(5) != b"ready":
                raise SandboxFault("runtime", "sandbox worker failed to start")
            deadline = monotonic() + SANDBOX_MAX_WALL_MS / 1000
            # Opt-in source sections. The complete program is pinned and metered, and selection
            # is inside the same wall deadline. Source text, never input data, supplies the code.
            if code.startswith("// @phase *\n") and isinstance(signal := inputs.get("signal"), dict):
                sections = (s.partition("\n") for s in ("\n"+code).split("\n// @phase ")[1:])
                code = "\n".join(src for tags,_,src in sections if tags == "*" or signal.get("phase") in tags.split())
            # Reuse the host's JSON bytes in QuickJS. JSON escapes literal newlines;
            # only the final field is code. Keep serialization inside the deadline.
            keys = sorted(inputs)
            pipe.send_bytes(b"\n".join([canonical([list(readers), keys]), *(canonical(inputs[k]) for k in keys), code.encode()]))
            while monotonic() < deadline and pipe.poll(max(0, deadline - monotonic())):
                name, value, cpu = json.loads(pipe.recv_bytes(SANDBOX_MAX_MEM_BYTES * 2))
                if monotonic() >= deadline: break
                if cpu is not None:
                    usage["cpu_ms"] = cpu
                    return name, value
                data = readers[name](*value)
                if monotonic() < deadline:
                    pipe.send_bytes(canonical(data.decode() if isinstance(data, bytes) else data))
        finally:
            if "cpu_ms" not in usage: _stop()
        raise SandboxFault("timeout", f"{SANDBOX_MAX_WALL_MS}ms")


def _run(code, inputs, readers, body):
    start, usage, failed = monotonic(), {}, True
    try:
        kind, value = _execute(code, inputs, readers, usage)
        if kind != "result": raise SandboxFault(kind, value)
        result = json.loads(value)
        canonical(result)
        if isinstance(result, dict) and ("candidates" in inputs or "channels" in inputs):
            require(set(result) in ({"notes"}, {"observations"}), "invalid selection", ValueError)
        elif "trigger" in inputs:
            require(isinstance(result, list) and (result or "step_path" in inputs), "expected messages", ValueError)
            for message in result:
                if isinstance(message, str) and "step_ids" in inputs: continue
                require(isinstance(message, dict) and set(message) == {"role", "content"} and isinstance(message["content"], str)
                        and message["role"] in ("system", "user", "assistant"), "invalid message", ValueError)
        else:
            for path, text in result.get("writes", {}).items():
                if (not path.startswith(SANDBOX_WRITABLE_PREFIXES) or not isinstance(text, str)
                    or {"", ".", ".."}.intersection(path.split("/")) or "\\" in path or "\0" in path
                    or body and body.path(path) != body.root / path):
                    raise SandboxFault("writes", path)
        failed = False
        return result
    except SandboxFault:
        raise
    except Exception as exc:
        raise SandboxFault("runtime", str(exc)) from exc
    finally:
        if body is not None:
            body.meter("sandbox", "sandbox", inputs.get("step_path", next(iter(inputs))), len(code.encode()),
                       failed=failed, wall_ms=(monotonic() - start) * 1000, **usage)


def run_author_script(code, signal, body):
    # Only the current commission is visible. No readers or shared history.
    return _run(code, {"signal": signal}, {}, body)


def run_signal_script(code, signal, state, read_fn, *, body=None) -> SignalOutcome:
    owner = getattr(read_fn, "__self__", None)
    body = body or getattr(owner, "body", owner if hasattr(owner, "meter") else None)
    return _run(code, {"signal": signal, "state": state}, {"read": read_fn}, body)


def run_assemble_script(code, trigger, view, source=None, **inputs) -> list[dict | str]:
    readers = dict(view_file=view.file, view_events=lambda n: view.events()[-n:] if n > 0 else [], view_ledger=view.ledger)
    if source: readers["view_source"] = source
    return _run(code, {"trigger": trigger, **inputs}, readers, getattr(view, "body", None))


if __name__ == "__main__":
    _serve(Connection(int(sys.argv[1])))
