"""Local, signed-in Codex CLI driver. Authentication stays with Codex."""

import asyncio, json, os, signal, subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter

ARGUMENTS = TypeAdapter(dict)
ENV_KEYS = "HOME PATH USER CODEX_HOME LANG TMPDIR SYSTEMROOT USERPROFILE LOCALAPPDATA APPDATA XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS".split()
CONFIG = json.loads(Path(__file__).with_name("codex.schema.json").read_text())


class LoginRequired(RuntimeError): code = 401
class UsageLimitReached(RuntimeError): code = 429
class CodexRefused(RuntimeError): pass


def _failure(reason):
    detail = str(reason).lower()
    if any(x in detail for x in ("usage limit", "rate limit", "rate_limit", "quota", "429")):
        raise UsageLimitReached("Codex subscription usage limit reached")
    if any(x in detail for x in ("unauthorized", "401", "not logged in", "token_expired", "sign in again")):
        raise LoginRequired("Run codex login and select Sign in with ChatGPT")
    raise CodexRefused("Codex service refused or failed the request")


def response_schema(names, decide=False):
    if decide:
        return dict(type="object", properties=dict(text=dict(type="string"), consult=dict(type="boolean")),
                    required=["text", "consult"], additionalProperties=False)
    if not names: return CONFIG["plain"]
    schema = json.loads(json.dumps(CONFIG["with_tools"]))
    schema["properties"]["calls"]["items"]["properties"]["name"]["enum"] = names
    return schema


def codex_prompt(messages, tools):
    if any(isinstance(m["content"], list) and any(p["type"] != "text" for p in m["content"]) for m in messages):
        raise ValueError("Codex subscription mode currently accepts text only")
    return CONFIG["prompt"] + json.dumps({"messages": messages, "tools": tools or []}, ensure_ascii=False, sort_keys=True)


class CodexModel:
    cli = True
    def __init__(self, model=None, *, voice=None):
        self.name = model or os.environ.get("SHENGSHENG_CODEX_MODEL") or "gpt-6.3-astra"
        self.voice = voice

    def _command(self, cwd, names=None):
        options = dict(cwd=cwd, env={k: os.environ[k] for k in ENV_KEYS if k in os.environ})
        if names is None: return ["codex", "login", "status"], options, 10
        (schema := Path(cwd) / "response.json").write_text(json.dumps(response_schema(names, self.voice == "auto")), encoding="utf-8")
        if self.voice and names: raise ValueError("Voice has no tools")
        flags = ["-c", 'model_reasoning_effort="low"', "--no-read-memories", "--no-subagents", "--disable", "memories", "--disable", "multi_agent_v2",
                 "--disable", "browser_use", "--disable", "image_generation", "--disable", "view_image"] if self.voice else []
        return ["codex", "exec", "--model", self.name, *flags, *CONFIG["options"], str(schema), "-"], options, 150

    def _sync(self, cwd, names=None, prompt=None):
        cmd, options, timeout = self._command(cwd, names)
        res = subprocess.run(cmd, **options, input=prompt, capture_output=True, encoding="utf-8", timeout=timeout)
        return _result(res.returncode, res.stdout, res.stderr, names, prompt)

    def check_login(self):
        with TemporaryDirectory() as cwd: self._sync(cwd)

    def complete(self, messages, tools=None):
        prompt = codex_prompt(messages, tools)
        self.check_login()
        with TemporaryDirectory() as cwd: return self._sync(cwd, [t["function"]["name"] for t in tools or []], prompt)

    async def _async_run(self, cwd, names=None, prompt=None):
        cmd, options, timeout = self._command(cwd, names)
        return _result(*await run_cli(cmd, options, timeout, prompt), names, prompt)

    async def run(self, messages, tools=None, **kwargs):
        prompt = codex_prompt(messages, tools)
        with TemporaryDirectory() as cwd:
            await self._async_run(cwd)
            return await self._async_run(cwd, [t["function"]["name"] for t in tools or []], prompt)


async def run_cli(cmd, options, timeout, prompt=None):
    pipe = asyncio.subprocess.PIPE
    # Keep the process handle even if Stop arrives while the OS is spawning it.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *cmd, **options, start_new_session=True, stdin=pipe, stdout=pipe, stderr=pipe))
    try:
        proc = await asyncio.shield(spawn)
        async with asyncio.timeout(timeout): stdout, stderr = await proc.communicate((prompt or "").encode())
    except (TimeoutError, asyncio.CancelledError):
        proc = await spawn
        with suppress(ProcessLookupError): os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        raise
    return proc.returncode, stdout.decode(), stderr.decode()


def _result(code, stdout, stderr, names, prompt):
    if names is None:
        if code or "logged in using chatgpt" not in (stdout + stderr).lower(): raise LoginRequired("Run codex login and select Sign in with ChatGPT")
        return
    if code: _failure(stdout + stderr)
    return dict(parse_turn(stdout, names), driver_input=prompt)


def parse_turn(output, names):
    final = usage = None
    for event in map(json.loads, output.splitlines()):
        item = event.get("item") or {}
        if event["type"] == "item.completed" and item.get("type") == "agent_message": final = item["text"]
        elif event["type"] == "turn.completed": usage = event["usage"]
        elif event["type"] == "turn.failed" or item.get("type") == "refusal": _failure(event)
    if not final or not usage: raise ValueError("Incomplete Codex turn")
    answer, calls = json.loads(final), []
    if not isinstance(answer, dict) or set(answer) - {"text", "calls", "consult"}: raise ValueError("Invalid Codex reply")
    for call in answer.get("calls", []):
        if call["name"] not in names: raise ValueError("Unlisted surface tool")
        calls.append({"id": f"call_{len(calls)}", "name": call["name"], "args": ARGUMENTS.validate_json(call["arguments"])})
    if not isinstance(answer["text"], str) or not (answer["text"].strip() or calls or answer.get("consult") is True): raise ValueError("Empty Codex reply")
    return {**({"consult": answer["consult"]} if "consult" in answer else {}), "text": answer["text"], "tool_calls": calls, "prompt_tokens": int(usage["input_tokens"]), "completion_tokens": int(usage["output_tokens"])}
