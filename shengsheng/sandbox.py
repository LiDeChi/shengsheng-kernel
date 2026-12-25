"""Fresh QuickJS runtime per invocation. Only the parent performs metered reads."""
import json
import multiprocessing
import resource
import time

import quickjs

from .body import canonical
from .contracts import (SANDBOX_MAX_MEM_BYTES, SANDBOX_MAX_WALL_MS,
                        SANDBOX_WRITABLE_PREFIXES, SignalOutcome)


class SandboxFault(Exception):
    def __init__(self, kind, detail):
        self.kind, self.detail = kind, detail
        super().__init__(f"{kind}: {detail}")


def _worker(pipe, code, inputs, names):
    def request(name, *args):
        pipe.send((name, args))
        return ctx.parse_json(pipe.recv())

    try:
        ctx = quickjs.Context()
        ctx.set_memory_limit(SANDBOX_MAX_MEM_BYTES)
        ctx.eval("delete globalThis.Date; delete Math.random")
        for name in names:
            ctx.add_callable(name, lambda *args, key=name: request(key, *args))
        for name, value in inputs.items():
            ctx.set(name, ctx.parse_json(canonical(value).decode()))
        result = ctx.eval(f"JSON.stringify((function(){{\n{code}\n}})())")
        pipe.send(("result", result))
    except Exception as exc:
        pipe.send(("error", str(exc)))


def _execute(code, inputs, readers):
    # QuickJS's CPU timer forbids Python callbacks. Enforce elapsed time outside the VM.
    fork = multiprocessing.get_context("fork")
    parent, child = fork.Pipe()
    worker = fork.Process(target=_worker, args=(child, code, inputs, tuple(readers)))
    deadline = time.monotonic() + SANDBOX_MAX_WALL_MS / 1000
    worker.start()
    child.close()
    try:
        while time.monotonic() < deadline and parent.poll(deadline - time.monotonic()):
            name, value = parent.recv()
            if name == "error":
                kind = "memory" if "out of memory" in value else "runtime"
                raise SandboxFault(kind, value)
            if name == "result":
                return json.loads(value)
            data = readers[name](*value)
            parent.send(json.dumps(data.decode() if isinstance(data, bytes) else data))
        raise SandboxFault("timeout", f"{SANDBOX_MAX_WALL_MS}ms")
    finally:
        parent.close()
        worker.kill()
        worker.join()


def _children_cpu_ms():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000


def _run(code, inputs, readers, body):
    start = time.monotonic()
    cpu_start = _children_cpu_ms()
    failed = True
    try:
        result = _execute(code, inputs, readers)
        canonical(result)
        if "trigger" in inputs:
            if not isinstance(result, list) or not result:
                raise ValueError("expected messages")
            for message in result:
                if set(message) != {"role", "content"}:
                    raise ValueError("expected role and content")
                if not isinstance(message["content"], str) or message["role"] not in ("system", "user", "assistant"):
                    raise ValueError("invalid message")
            from .kernel import BODY_TOOL, input_bound
            if inputs["trigger"].get("body_tool") and input_bound(result, [BODY_TOOL]) > 6000:
                raise ValueError("input exceeds token ceiling")
        else:
            for path, text in result.get("writes", {}).items():
                if not path.startswith(SANDBOX_WRITABLE_PREFIXES) or not isinstance(text, str):
                    raise SandboxFault("writes", path)
                if {"", ".", ".."}.intersection(path.split("/")) or "\\" in path or "\0" in path:
                    raise SandboxFault("writes", path)
                if body and body.path(path) != body.root / path:
                    raise SandboxFault("writes", path)
        failed = False
        return result
    except SandboxFault:
        raise
    except Exception as exc:
        raise SandboxFault("runtime", str(exc)) from exc
    finally:
        if body is not None:
            body.meter("sandbox", "sandbox", next(iter(inputs)), len(code.encode()),
                       cpu_ms=_children_cpu_ms() - cpu_start,
                       failed=failed, wall_ms=(time.monotonic() - start) * 1000)


def run_signal_script(code, signal, state, read_fn, *, body=None) -> SignalOutcome:
    owner = getattr(read_fn, "__self__", None)
    body = body or getattr(owner, "body", owner if hasattr(owner, "meter") else None)
    return _run(code, {"signal": signal, "state": state}, {"read": read_fn}, body)


def run_assemble_script(code, trigger, view) -> list[dict]:
    readers = {"view_file": view.file, "view_events": lambda n: view.events()[-n:] if n > 0 else [],
               "view_ledger": view.ledger}
    return _run(code, {"trigger": trigger}, readers, getattr(view, "body", None))
