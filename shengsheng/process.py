"""Private capability set for a single mind turn."""
import asyncio, ipaddress, json, math, os, re, ssl

import httpx
from .body import KERNEL, BodyError, canonical
from .sandbox import SandboxFault, run_process_script
from .rules import schema

PROCESS, LISTENER = schema("process"), "data/listener.json"
HOSTS = "docs.python.org,www.rfc-editor.org,developer.mozilla.org,www.w3.org"


def dereference(pointer, read):
    if not isinstance(pointer, str): raise ValueError("expected a file pointer")
    if not (m := re.fullmatch(r"((?:data|index)/[^#\\]+)(?:#L([1-9]\d*)-L([1-9]\d*))?", pointer)): raise ValueError("invalid pointer")
    if m[2] and int(m[2]) > int(m[3]): raise ValueError("invalid line range")
    if (data := read(m[1])) is None: return None
    text = data.decode(errors="replace")
    return "\n".join(text.splitlines()[int(m[2]) - 1:int(m[3])]) if m[2] else text


async def fetch(url, transport=None):
    target = httpx.URL(url)
    host = target.host
    if target.scheme != "https" or target.userinfo or target.port or target.fragment or host not in os.getenv("SHENGSHENG_WORLD_HOSTS", HOSTS).split(","):
        raise ValueError("expected an allowed HTTPS origin")
    proxy = None if transport else os.getenv("SHENGSHENG_WORLD_PROXY")
    async with asyncio.timeout(8), httpx.AsyncClient(trust_env=False, transport=transport, proxy=proxy, verify=ssl.create_default_context() if proxy else True, timeout=5) as client:
        ip = ipaddress.ip_address((await asyncio.get_running_loop().getaddrinfo(host, 443))[0][4][0])
        if not ip.is_global or ip.is_multicast: raise ValueError("non-public address")
        async with client.stream("GET", target if proxy else target.copy_with(host=str(ip)), headers={"Host": host, "Accept-Encoding": "identity"}, extensions={"sni_hostname": host}) as response:
            response.raise_for_status()
            if response.headers.get("Content-Type", "").partition(";")[0].lower() not in ("text/plain", "text/markdown", "text/html", "application/json", "application/xml", "text/xml"):
                raise ValueError("expected document text")
            raw = bytearray()
            async for chunk in response.aiter_raw():
                if len(raw) + len(chunk) > 524288: raise ValueError("document too large")
                raw.extend(chunk)
            return raw.decode("utf-8")


class Tools:
    def __init__(self, kernel):
        self.kernel, self.body, self.staged, self.reads, self.actions = kernel, kernel.body, {}, {}, []

    def read(self, path, actor="process"):
        self.body.private(path)
        data = self.staged[path].encode() if path in self.staged else self.body.read(path, actor) if self.body.exists(path) else None
        if path in self.staged: self.body.meter(actor, "read", path, len(data), staged=True)
        self.reads[path] = self.body.blob_put(data, KERNEL) if data is not None else None
        return data

    def execute(self, name, **args):
        with self.kernel.lock:
            if self.kernel.active is not self.flight or self.flight.cancelled(): raise asyncio.CancelledError
            try:
                if name == "body_read": return dereference(args["path"], lambda p: self.read(p, "mind"))
                if name == "body_write_or_evolve":
                    self.actions.append(self.kernel._checked(args))
                    self.staged.update(args.get("writes", {}))
                    return "Staged for commit."
                return getattr(self, name)(**args)
            except (BodyError, SandboxFault, KeyError, ValueError, TypeError, OSError, httpx.HTTPError) as exc:
                return {"error": str(exc)[:256]}

    def world_fetch(self, url, slug):
        if not re.fullmatch(r"[\w-]{1,96}", slug): raise ValueError("invalid slug")
        path, intent = f"data/world/{slug}.md", f"desk/fetch/{slug}.json"
        self.body.write_json(intent, dict(replay="safe", url=url, slug=slug), KERNEL)
        try:
            self.kernel.artifact("world_fetch", path, self.kernel.wait(fetch(url, self.kernel.transport)).encode(), KERNEL, url=url)
            return path
        finally: self.body.path(intent).unlink(missing_ok=True)

    def body_run_process(self, template_path, params, output_path):
        self.body.private(output_path, write=True)
        if not template_path.startswith("data/") or output_path == template_path or not output_path.startswith("data/") or output_path in self.staged:
            raise ValueError("expected separate data paths")
        if not isinstance(params, dict) or not all(type(n) in (int, float) and math.isfinite(n) for n in params.values()): raise ValueError("numeric params required")
        threshold = params.get("threshold", params.get("residual_threshold", 1))
        if not 0 <= threshold <= 1 or params.get("interval_s", 0) < 0: raise ValueError("invalid threshold or interval")
        code, read = (self.read(template_path) or b"").decode(), lambda p: dereference(p, self.read)
        job = dict(template_path=template_path, params=params, output_path=output_path)
        if template_path.endswith(".js"):
            state = json.loads(self.read(output_path) or "null")
            result = run_process_script(code, params, state, read, self.body)
            if isinstance(result, dict) and "residual" in result:
                residual, states, pointer = result["residual"], result["states"], result["pointer"]
                values = list(states.values()) if isinstance(states, dict) else [s["probability"] if isinstance(s, dict) else s for s in states]
                if not all(type(n) in (int, float) and 0 <= n <= 1 for n in [residual, *values]) or not math.isclose(sum(values) + residual, 1) or read(pointer) is None:
                    raise ValueError("invalid distribution or pointer")
                job.update(residual=residual, pointer=pointer)
            data = canonical(result)
        else:
            if not PROCESS.is_valid(spec := json.loads(code)): raise ValueError("expected 1–8 model steps")
            steps, pointers, local = spec.get("steps", [spec.get("prompt", "")]), spec.get("pointers", []), "/".join(template_path.split("/")[:3]) + "/"
            if template_path.startswith("data/worlds/") and any(not p.startswith(local) for p in pointers): raise ValueError("outside local world")
            messages = [dict(role="system", content=spec.get("brief", "")), dict(role="user", content=canonical(dict(params=params, files={p: read(p) for p in pointers})).decode())]
            for step in steps:
                messages.append(dict(role="user", content=step))
                reply = self.kernel._infer(messages.copy(), None, dict(files=self.reads), "process")
                job.setdefault("steps", []).extend(reply["steps"])
                messages.append(dict(role="assistant", content=reply["text"]))
            data = reply["text"].encode()
        self.kernel.artifact("process", output_path, data, "process", job=job, files=self.reads)
        if template_path.endswith(".js"):
            self.kernel._install(output_path, "process", due=self.body.clock() + params.get("interval_s", 0), **job)
            if (state.get("residual", 0) if isinstance(state, dict) else 0) <= threshold < job.get("residual", 0): self.kernel.enqueue(dict(kind="residual", **job))
        return output_path
