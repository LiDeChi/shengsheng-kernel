"""Local, signed-in Codex CLI driver. Authentication stays with Codex."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter
from shengsheng.codex import codex_prompt

ARGUMENTS = TypeAdapter(dict)
ENV_KEYS = ("HOME PATH USER CODEX_HOME LANG TMPDIR SYSTEMROOT USERPROFILE LOCALAPPDATA APPDATA "
            "XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS").split()
CLOUD_NETWORK = ("HTTPS_PROXY HTTP_PROXY NO_PROXY https_proxy http_proxy no_proxy "
                 "SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE NODE_EXTRA_CA_CERTS "
                 "CODEX_CA_CERTIFICATE CODEX_PROXY_CERT").split()


class LoginRequired(RuntimeError):
    code = 401


class InferenceTimeout(TimeoutError):
    """The signed-in CLI started inference but did not return in time."""


def response_schema(names, dialogue=False):
    call = {"type": "object", "required": ["name", "arguments"], "additionalProperties": False,
            "properties": {"name": {"type": "string", "enum": names},
                           "arguments": {"type": "string", "description": "JSON-encoded object of function arguments"}}}
    properties = {"text": {"type": "string"}}
    if dialogue:
        if dialogue == "controls":
            fields = {
                "change": {"type": "string", "enum": ["keep", "forget"],
                           "description": "记忆已停用。只有本人在本轮明确撤回原约定才选 forget，否则 keep。"},
                "quote": {"type": "string", "description": "只逐字摘录本人在本轮的撤回要求，否则空串。"},
                "quietQuote": {"type": "string", "description": "只逐字摘录本人本轮明确要求今天勿主动提醒的原话，否则空串。"}
            }
        else:
            fields = {key: {"type": "string"} for key in ("quote", "interpretation", "reason", "next", "clue", "quietQuote")}
            fields["quote"]["description"] = ("start 和 correct 只在本人本轮明确愿意保留或纠正时使用，须逐字保留完整本人原话和限制。"
                                               "片段不授权保存。forget 只引用本人本次的撤回原话。")
            fields["change"] = {"type": "string", "enum": ["keep", "start", "correct", "forget"]}
        properties["continuity"] = dict(type="object", properties=fields,
                                        required=list(fields), additionalProperties=False)
    if names:
        properties["calls"] = {"type": "array", "items": call}
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


MAIN_MODEL = "gpt-6.3-astra"


class CodexModel:
    cli = True
    inference_timeout = InferenceTimeout
    supports_continuity = True
    supports_controls = True
    supports_wake_context = True

    def __init__(self, model=None):
        self.name = model or os.environ.get("SHENGSHENG_CODEX_MODEL") or MAIN_MODEL

    def _command(self, cwd, names=None, dialogue=False):
        # Only opt in on the managed machine. Never import API keys or provider overrides.
        keys = ENV_KEYS + CLOUD_NETWORK if os.getenv("SHENGSHENG_CODEX_CLOUD") == "1" else ENV_KEYS
        options = dict(cwd=cwd, env={k: os.environ[k] for k in keys if k in os.environ})
        if names is None:
            return ["codex", "login", "status"], options, 10
        schema = Path(cwd) / "response.json"
        schema.write_text(json.dumps(response_schema(names, dialogue)), encoding="utf-8")
        effort = ["--effort", "low"] if self.name == "gpt-6-luna" else []
        return ["codex", "exec", *effort, "--model", self.name, "--ignore-user-config", "--ephemeral",
                "--skip-git-repo-check", "--sandbox", "read-only", "--no-subagents", "--no-read-memories", "--web-search", "disabled",
                "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "apps", "--disable", "plugins",
                "-c", 'forced_login_method="chatgpt"', "--json", "--output-schema", str(schema), "-"], options, 150

    def _sync(self, cwd, names=None, prompt=None):
        cmd, options, timeout = self._command(cwd, names)
        try:
            result = subprocess.run(cmd, **options, input=prompt, capture_output=True, encoding="utf-8", timeout=timeout)
        except subprocess.TimeoutExpired:
            if names is None:
                raise TimeoutError("Subscription login check timed out") from None
            raise InferenceTimeout("Subscription inference timed out") from None
        return _result(result.returncode, result.stdout, result.stderr, names, prompt)

    def check_login(self):
        with TemporaryDirectory() as cwd:
            self._sync(cwd)

    def complete(self, messages, tools=None, *, autonomous=False):
        prompt = codex_prompt(messages, tools, autonomous=autonomous)
        self.check_login()
        with TemporaryDirectory() as cwd:
            return self._sync(cwd, [tool["function"]["name"] for tool in tools or []], prompt)

    async def _async_run(self, cwd, names=None, prompt=None, dialogue=False):
        cmd, options, timeout = self._command(cwd, names, dialogue)
        pipe = asyncio.subprocess.PIPE
        process = await asyncio.create_subprocess_exec(*cmd, **options, start_new_session=True,
                                                       stdin=pipe, stdout=pipe, stderr=pipe)
        try:
            async with asyncio.timeout(timeout):
                stdout, stderr = await process.communicate((prompt or "").encode())
        except (TimeoutError, asyncio.CancelledError) as exc:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            if names is not None and isinstance(exc, TimeoutError):
                raise InferenceTimeout("Subscription inference timed out") from None
            raise
        return _result(process.returncode, stdout.decode(), stderr.decode(), names, prompt)

    async def run(self, messages, tools=None, **kwargs):
        prompt = codex_prompt(messages, tools, autonomous=kwargs.get("autonomous", False))
        with TemporaryDirectory() as cwd:
            await self._async_run(cwd)
            return await self._async_run(cwd, [tool["function"]["name"] for tool in tools or []], prompt,
                                         kwargs.get("dialogue", False))


def _result(code, stdout, stderr, names, prompt):
    if names is None:
        if code or not any(line.strip().lower() == "logged in using chatgpt"
                           for line in (stdout + "\n" + stderr).splitlines()):
            raise LoginRequired("Run codex login and select Sign in with ChatGPT")
        return
    if code:
        raise RuntimeError("Codex execution failed")
    return dict(parse_turn(stdout, names), driver_input=prompt)


def parse_turn(output, names):
    final = usage = None
    for event in map(json.loads, output.splitlines()):
        item = event.get("item") or {}
        if event["type"] == "item.completed" and item.get("type") == "agent_message":
            final = item["text"]
        elif event["type"] == "turn.completed":
            usage = event["usage"]
        elif event["type"] == "turn.failed":
            raise RuntimeError("Codex turn failed")
    if not final or not usage:
        raise ValueError("Incomplete Codex turn")
    answer = json.loads(final)
    calls = []
    for call in answer.get("calls", []):
        if call["name"] not in names:
            raise ValueError("Unlisted surface tool")
        args = ARGUMENTS.validate_json(call["arguments"])
        calls.append({"id": f"call_{len(calls)}", "name": call["name"], "args": args})
    if not isinstance(answer["text"], str) or not (answer["text"].strip() or calls):
        raise ValueError("Empty Codex reply")
    return {"text": answer["text"], "tool_calls": calls, "continuity": answer.get("continuity"),
            "prompt_tokens": int(usage["input_tokens"]), "completion_tokens": int(usage["output_tokens"])}
