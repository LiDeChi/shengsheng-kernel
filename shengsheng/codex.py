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


def response_schema(names):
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
    def __init__(self, model=None): self.name = model or os.environ.get("SHENGSHENG_CODEX_MODEL") or "gpt-6.3-astra"

    def _command(self, cwd, names=None):
        options = dict(cwd=cwd, env={k: os.environ[k] for k in ENV_KEYS if k in os.environ})
        if names is None: return ["codex", "login", "status"], options, 10
        (schema := Path(cwd) / "response.json").write_text(json.dumps(response_schema(names)), encoding="utf-8")
        return ["codex", "exec", "--model", self.name, *CONFIG["options"], str(schema), "-"], options, 150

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
        pipe = asyncio.subprocess.PIPE
        proc = await asyncio.create_subprocess_exec(*cmd, **options, start_new_session=True, stdin=pipe, stdout=pipe, stderr=pipe)
        try:
            async with asyncio.timeout(timeout): stdout, stderr = await proc.communicate((prompt or "").encode())
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError): os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise
        return _result(proc.returncode, stdout.decode(), stderr.decode(), names, prompt)

    async def run(self, messages, tools=None, **kwargs):
        prompt = codex_prompt(messages, tools)
        with TemporaryDirectory() as cwd:
            await self._async_run(cwd)
            return await self._async_run(cwd, [t["function"]["name"] for t in tools or []], prompt)


def _result(code, stdout, stderr, names, prompt):
    if names is None:
        if code or "logged in using chatgpt" not in (stdout + stderr).lower(): raise LoginRequired("Run codex login and select Sign in with ChatGPT")
        return
    if code: raise RuntimeError("Codex execution failed")
    return dict(parse_turn(stdout, names), driver_input=prompt)


def parse_turn(output, names):
    final = usage = None
    for event in map(json.loads, output.splitlines()):
        item = event.get("item") or {}
        if event["type"] == "item.completed" and item.get("type") == "agent_message": final = item["text"]
        elif event["type"] == "turn.completed": usage = event["usage"]
        elif event["type"] == "turn.failed": raise RuntimeError("Codex turn failed")
    if not final or not usage: raise ValueError("Incomplete Codex turn")
    answer, calls = json.loads(final), []
    for call in answer.get("calls", []):
        if call["name"] not in names: raise ValueError("Unlisted surface tool")
        calls.append({"id": f"call_{len(calls)}", "name": call["name"], "args": ARGUMENTS.validate_json(call["arguments"])})
    if not isinstance(answer["text"], str) or not (answer["text"].strip() or calls): raise ValueError("Empty Codex reply")
    return {"text": answer["text"], "tool_calls": calls, "prompt_tokens": int(usage["input_tokens"]), "completion_tokens": int(usage["output_tokens"])}
