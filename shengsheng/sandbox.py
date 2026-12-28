"""A warm isolated process runs each script in a fresh QuickJS context."""
import atexit, json, subprocess, sys
from multiprocessing import Pipe
from multiprocessing.connection import Connection
from pathlib import Path
from threading import Lock
from time import monotonic, process_time

from .body import canonical
from .contracts import SANDBOX_MAX_MEM_BYTES, SANDBOX_MAX_WALL_MS, SANDBOX_WRITABLE_PREFIXES, SignalOutcome

_worker, _lock = None, Lock()
_wire = lambda obj: json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class SandboxFault(Exception):
    def __init__(self, kind, detail):
        self.kind, self.detail = kind, detail
        super().__init__(f"{kind}: {detail}")


def _serve(pipe):
    import quickjs

    pipe.send_bytes(b"ready")
    while True:
        try: code, raw_inputs, names = json.loads(pipe.recv_bytes())
        except EOFError: return
        start = process_time()
        try:
            ctx = quickjs.Context()
            ctx.set_memory_limit(SANDBOX_MAX_MEM_BYTES)
            ctx.eval("delete globalThis.Date; delete Math.random")
            def call(name, *args):
                pipe.send_bytes(_wire([name, args, None]))
                return ctx.parse_json(pipe.recv_bytes().decode())
            for name in names: ctx.add_callable(name, lambda *args, key=name: call(key, *args))
            ctx.set("__in", ctx.parse_json(raw_inputs))
            ctx.eval("Object.assign(globalThis, __in); delete globalThis.__in;"
                     "if (typeof snapshot==='object' && snapshot) for (const k of ['read','view_file']) if (typeof globalThis[k]==='function') {"
                     "const _fn=globalThis[k]; globalThis[k]=(...a)=>a.length===1&&Object.prototype.hasOwnProperty.call(snapshot,a[0])?snapshot[a[0]]:_fn(...a)}")
            reply = ["result", ctx.eval(f"JSON.stringify((function(){{\n{code}\n}})())")]
        except Exception as exc: reply = ["memory" if "out of memory" in str(exc) else "runtime", str(exc)]
        pipe.send_bytes(_wire([*reply, (process_time() - start) * 1000]))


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
            proc = subprocess.Popen([sys.executable, "-m", "shengsheng.sandbox", str(fd := child.fileno())],
                                    cwd=Path(__file__).resolve().parents[1], env={}, pass_fds=(fd,))
        _worker = proc, pipe
        try: ready = pipe.poll(5) and pipe.recv_bytes(5) == b"ready"
        except (EOFError, OSError): ready = False
        if not ready:
            _stop()
            raise SandboxFault("runtime", "sandbox worker failed to start")
    return _worker[1]


def prewarm():
    with _lock: _start()


def _execute(code, inputs, readers, usage):
    with _lock:
        pipe, deadline = _start(), monotonic() + SANDBOX_MAX_WALL_MS / 1000
        try:
            pipe.send_bytes(_wire([code, json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")), list(readers)]))
            while monotonic() < deadline and pipe.poll(max(0, deadline - monotonic())):
                name, value, cpu = json.loads(pipe.recv_bytes(SANDBOX_MAX_MEM_BYTES * 2))
                if monotonic() >= deadline: break
                if cpu is not None:
                    usage["cpu_ms"] = cpu
                    return name, value
                data = readers[name](*value)
                if monotonic() < deadline: pipe.send_bytes(_wire(data.decode() if isinstance(data, bytes) else data))
        finally:
            if "cpu_ms" not in usage: _stop()
        raise SandboxFault("timeout", f"{SANDBOX_MAX_WALL_MS}ms")


def _run(code, inputs, readers, body):
    start, usage, failed = monotonic(), {}, True
    try:
        kind, value = _execute(code, inputs, readers, usage)
        if kind != "result": raise SandboxFault(kind, value)
        canonical(result := json.loads(value))
        if "trigger" in inputs:
            if not isinstance(result, list) or not result or any(
                set(m) != {"role", "content"} or not isinstance(m["content"], str) or m["role"] not in ("system", "user", "assistant") for m in result):
                raise ValueError("invalid message")
        elif "signal" in inputs:
            for path, text in result.get("writes", {}).items():
                if (not path.startswith(SANDBOX_WRITABLE_PREFIXES) or not isinstance(text, str)
                    or {"", ".", ".."}.intersection(path.split("/")) or "\\" in path or "\0" in path
                    or body and body.path(path) != body.root / path):
                    raise SandboxFault("writes", path)
        failed = False
        return result
    except SandboxFault: raise
    except Exception as exc: raise SandboxFault("runtime", str(exc)) from exc
    finally:
        if body is not None:
            body.meter("sandbox", "sandbox", next(iter(inputs)), len(code.encode()), failed=failed, wall_ms=(monotonic() - start) * 1000, **usage)


def run_process_script(code, params, state, read, body): return _run(code, dict(params=params, state=state), dict(read=read), body)


def run_signal_script(code, signal, state, read_fn, *, body=None, inputs=None) -> SignalOutcome:
    owner = getattr(read_fn, "__self__", None)
    return _run(code, {"signal": signal, "state": state, "snapshot": inputs or {}}, {"read": read_fn}, body or getattr(owner, "body", owner if hasattr(owner, "meter") else None))


def run_assemble_script(code, trigger, view, params=None) -> list[dict]:
    inputs = {"trigger": trigger}
    if code.startswith("// paired "):
        paths = code.splitlines()[0].split()[2:]
        if trigger.get("unified"):
            p = trigger["scope"]
            paths += [x for x in (trigger["surface"], f"index/{p}/world.json", f"index/{p}/recent.json") if not view.frozen or x in view.files]
        inputs.update(params=params, costs=dict(trigger["ledger_summary"], files={}) if trigger.get("unified") else view.costs(),
                      snapshot={p: (view.file(p) or b"").decode() for p in paths})
    readers = {"view_file": view.file, "view_events": lambda n: view.events()[-n:] if n > 0 else [], "view_ledger": view.ledger, "view_counts": view.counts}
    return _run(code, inputs, readers, getattr(view, "body", None))


if __name__ == "__main__": _serve(Connection(int(sys.argv[1])))
