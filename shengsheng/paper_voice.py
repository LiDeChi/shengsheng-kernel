"""Subscription-only discovery and the read-only Pi voice. No workspace or agent sessions."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from .codex import CodexModel, LoginRequired, UsageLimitReached, _failure, codex_prompt, run_cli

# A slug alone cannot authorize a request. Each runner must also list the exact model.
MODELS = ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra",
          "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-luna", "gpt-5.6-terra")
PI_PROVIDER = "openai-codex"
PI_AUTH = ["pi", "auth", "check", "--provider", PI_PROVIDER, "--no-refresh", "--json"]
PI_CLI = ["pi", "--no-tools", "--no-extensions", "--no-mcp", "--no-skills", "--no-context-files",
          "--no-prompt-templates", "--no-themes", "--no-approve", "--no-session", "--offline"]
PI_LIST = [*PI_CLI, "--list-models", PI_PROVIDER]


class PiLoginRequired(LoginRequired): pass
class PiUsageLimit(UsageLimitReached): pass


# A local "ready" probe can outlive server-side OAuth revocation. A new login
# changes the file timestamp. Never open credentials or cache secrets.
_rejected_login = None
PI_REJECTION = "desk/pi-rejected.json"


def reject_pi_login(stamp):
    global _rejected_login
    if stamp is not None and stamp == pi_login_state()[0]:
        _rejected_login = stamp


def pi_login_state():
    try: stamp = (Path.home()/".pi/agent/auth.json").stat().st_mtime_ns
    except OSError: stamp = 0
    return stamp, _rejected_login == stamp


def _pi_failure(reason, login):
    if "authentication token has expired" in str(reason).lower(): reason = "token_expired"
    try: _failure(reason)
    except LoginRequired as exc:
        reject_pi_login(pi_login_state()[0] if login is None else login)
        raise PiLoginRequired() from exc
    except UsageLimitReached as exc: raise PiUsageLimit() from exc


def _pi_options(cwd):
    home = Path.home()
    if pi_login_state()[1]: raise PiLoginRequired()
    # Never let a custom provider URL, API key, or header change this OAuth route.
    path = home / ".pi/agent/models.json"
    if path.exists():
        config = json.loads(path.read_bytes()).get("providers", {}).get(PI_PROVIDER, {})
        if set(config) - {"modelOverrides"} or any(set(m) - {"contextWindow", "maxTokens", "name"}
                for m in config.get("modelOverrides", {}).values()):
            raise ValueError("Custom Pi provider")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "USER", "TMPDIR") if k in os.environ}
    return dict(cwd=cwd, env=dict(env, PI_OFFLINE="1", PI_CODING_AGENT_DIR=str(home / ".pi/agent")))


def _pi_auth(code, output, _stderr):
    info = json.loads(output) if not code else {}
    if any(info.get(k) != v for k, v in dict(provider=PI_PROVIDER, authType="oauth", status="ready").items()):
        raise PiLoginRequired("Pi requires ChatGPT OAuth")


def _pi_models(code, output, _stderr):
    if code: raise ValueError("Pi catalog unavailable")
    return {row[1] for line in output.splitlines() if len(row := line.split()) >= 2 and row[0] == PI_PROVIDER}


def _codex_models():
    home = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex").expanduser()
    return {m["slug"] for m in json.loads((home/"models_cache.json").read_bytes())["models"]
            if m.get("visibility") == "list" and any(v.get("effort") == "low" for v in m["supported_reasoning_levels"])}


def paper_provider(runner):
    name, connect = {"codex": ("Codex", "运行 codex login，选择用 ChatGPT 登录。"),
                     "pi": ("Pi", "运行 pi auth login openai-codex，用 ChatGPT 订阅登录。")}[runner]
    try:
        if runner == "codex":
            CodexModel().check_login()
            ids = _codex_models()
        else:
            with tempfile.TemporaryDirectory() as cwd:
                options = _pi_options(cwd)
                def probe(command):
                    p = subprocess.run(command, **options, stdin=subprocess.DEVNULL, capture_output=True,
                                       encoding="utf-8", timeout=8)
                    return p.returncode, p.stdout, p.stderr
                _pi_auth(*probe(PI_AUTH))
                ids = _pi_models(*probe(PI_LIST))
        models = [dict(id=m, name=m.rsplit("-", 1)[0].upper() + " " + m.rsplit("-", 1)[1].title())
                  for m in MODELS if m in ids]
        reason = "" if models else "未发现支持的订阅模型。"
    except LoginRequired:
        return dict(id=runner, name=name, available=False, reason="需要用 ChatGPT 订阅登录。", connect=connect,
                    models=[], error=f"{runner.upper()}_LOGIN_REQUIRED")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, KeyError) as exc:
        models = []
        reason = (f"没有找到 {name}，请先安装。" if isinstance(exc, FileNotFoundError) and exc.filename == runner else
                  "无法确认订阅模型清单，请检查本机配置后重试。")
    return dict(id=runner, name=name, available=bool(models), reason=reason, connect=connect, models=models)


def pi_answer(output, model, voice, login=None):
    message = None
    for event in map(json.loads, output.splitlines()):
        kind = event["type"]
        if kind == "message_end" and event["message"]["role"] == "assistant":
            if message: raise ValueError("Multiple Pi answers")
            message = event["message"]
            if message.get("stopReason") == "error": _pi_failure(message.get("errorMessage", ""), login)
        if kind.startswith(("tool_execution", "auto_retry")) or event.get("willRetry"):
            raise ValueError("Unexpected Pi operation")
    if not message or message["provider"] != PI_PROVIDER or message["model"] != model or message["stopReason"] != "stop":
        raise ValueError("Wrong or incomplete Pi answer")
    if any(block["type"] not in ("thinking", "text") for block in message["content"]):
        raise ValueError("Pi voice cannot use tools")
    answer = json.loads("".join(b["text"] for b in message["content"] if b["type"] == "text"))
    fields = {"text", "consult"} if voice == "auto" else {"text"}
    if not isinstance(answer, dict) or set(answer) != fields or not isinstance(answer["text"], str):
        raise ValueError("Invalid Pi reply")
    usage = message["usage"]
    return dict(answer, tool_calls=[], prompt_tokens=usage["input"] + usage.get("cacheRead", 0) + usage.get("cacheWrite", 0),
                completion_tokens=usage["output"])


class PiVoice:
    cli = True

    def __init__(self, model, *, voice):
        if model not in MODELS or voice not in ("auto", "reply"): raise ValueError("Invalid Pi route")
        self.name, self.voice = model, voice

    async def run(self, messages, tools=None):
        if tools: raise ValueError("Voice has no tools")
        prompt = codex_prompt(messages, None)
        with tempfile.TemporaryDirectory() as cwd:
            options = _pi_options(cwd)
            _pi_auth(*await run_cli(PI_AUTH, options, 8))
            if self.name not in _pi_models(*await run_cli(PI_LIST, options, 8)):
                raise ValueError("Unavailable Pi model")
            command = [*PI_CLI, "--mode", "json", "--print", "--provider", PI_PROVIDER, "--model", self.name,
                       "--thinking", "low", "--system-prompt", "Answer only as requested in the supplied messages. Return JSON only."]
            login = pi_login_state()[0]
            code, output, error = await run_cli(command, options, 150, prompt)
            if code: _pi_failure(error, login)
            return dict(pi_answer(output, self.name, self.voice, login), driver_input=prompt)
