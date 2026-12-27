"""Unified External Agent Orchestration (ACP v1 over stdio, Headless CLI JSON, Antigravity SDK).

Implements board #43 & #47 specifications without modifying ``shengsheng/*``:
- **Standard Protocol Layer (ACP v1, JSON-RPC 2.0 over line-delimited stdio)**:
  ``AcpStdioClient`` supports ``initialize`` -> ``session/new`` -> ``session/prompt`` ->
  ``session/update`` streaming aggregation -> ``session/request_permission`` security gate
  -> ``-32000`` auth-required classification -> ``session/cancel`` preemption + process-group
  termination. Works with Antigravity (``agy acp``) and any Zed-compatible ACP server.
- **Headless CLI JSON Layer**:
  ``AgyHeadlessCliAgent`` (``agy -p --output-format json``) and ``GenericCliAgent``
  (``codex exec --json``, ``claude -p --output-format stream-json``, ``opencode run --format json``).
- **Python SDK Layer**:
  ``AntigravitySdkAgent`` wrapping optional ``google.antigravity`` SDK with zero hard dependency.
- **Kernel & DualLayerHarness Adapter**:
  ``ExternalAgentModel`` exposes ``complete(messages, tools=None)`` and ``cancel()``, stores
  full transcripts via ``Body.blob_put`` and ``AGENT_AUTHORSHIP_PROVENANCE`` records under
  ``data/harness/external_agent_runs.jsonl``, keeping ``replay_all(kernel)`` at 100.0%.
- **CLI Entrypoint**:
  ``python3 -m mind_harness.external_agents probe | run``.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import importlib.util
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, TextIO
import uuid

from shengsheng.body import Body, canonical, sha256
from shengsheng.codex import codex_prompt
from shengsheng.events import EventLog

from .schemas import (
    assert_no_secrets,
    detect_runtime_auth_tier,
    is_sha256_hex,
    scan_for_secrets,
)

EXTERNAL_AGENT_ACTOR = "external_agent"
EXTERNAL_AGENT_ORIGIN = "env"
EXTERNAL_RUNS_LOG_PATH = "data/harness/external_agent_runs.jsonl"

DEFAULT_AGY_PATHS: tuple[str, ...] = (
    "/home/antigravity/.local/bin/agy",
    str(Path.home() / ".local" / "bin" / "agy"),
)

_SAFE_PASSTHROUGH_ENV: tuple[str, ...] = (
    "HOME",
    "PATH",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "CODEX_HOME",
    "ANTHROPIC_CONFIG_DIR",
)

_AUTH_ERROR_PATTERNS = re.compile(
    r"(authentication\s+required|not\s+logged\s+in|login\s+required|"
    r"unauthorized|invalid\s+api\s+key|run\s+.*login|unauthenticated)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Exceptions & Data Models
# ---------------------------------------------------------------------------


class ExternalAgentError(RuntimeError):
    """Base error for external agent orchestration."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class ExternalAgentAuthRequired(ExternalAgentError):
    """Raised when an external agent requires sign-in or API credentials (code=401)."""

    def __init__(self, message: str = "External agent authentication required") -> None:
        super().__init__(message, code=401)


class ExternalAgentCancelled(ExternalAgentError):
    """Raised when an external agent turn is preempted/cancelled (code=499)."""

    def __init__(self, message: str = "External agent turn cancelled") -> None:
        super().__init__(message, code=499)


class ExternalAgentUnavailable(ExternalAgentError):
    """Raised when a requested external CLI or SDK is not installed (code=503)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=503)


@dataclass(frozen=True)
class AuthorshipProvenance:
    """AGENT_AUTHORSHIP_PROVENANCE stamp binding generated outputs to replayable transcripts."""

    driver: str
    protocol: str
    model: str
    session_or_conversation_id: str
    transcript_sha256: str
    sandbox_mode: str = "read_only"
    blob_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.protocol not in ("acp", "cli_json", "agy_sdk"):
            raise ValueError(f"Unsupported protocol {self.protocol!r}")
        if not is_sha256_hex(self.transcript_sha256):
            raise ValueError(f"Invalid transcript_sha256: {self.transcript_sha256!r}")
        if self.blob_sha256 is not None and not is_sha256_hex(self.blob_sha256):
            raise ValueError(f"Invalid blob_sha256: {self.blob_sha256!r}")

    def with_blob(self, blob_sha256: str) -> AuthorshipProvenance:
        return AuthorshipProvenance(
            driver=self.driver,
            protocol=self.protocol,
            model=self.model,
            session_or_conversation_id=self.session_or_conversation_id,
            transcript_sha256=self.transcript_sha256,
            sandbox_mode=self.sandbox_mode,
            blob_sha256=blob_sha256,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "driver": self.driver,
            "protocol": self.protocol,
            "model": self.model,
            "session_or_conversation_id": self.session_or_conversation_id,
            "transcript_sha256": self.transcript_sha256,
            "sandbox_mode": self.sandbox_mode,
        }
        if self.blob_sha256 is not None:
            out["blob_sha256"] = self.blob_sha256
        assert_no_secrets(out)
        return out


@dataclass
class ExternalAgentResult:
    text: str
    provenance: AuthorshipProvenance
    thoughts: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    stop_reason: str = "end_turn"
    session_id: str = ""
    permission_decisions: list[dict[str, Any]] = field(default_factory=list)
    raw_events: list[dict[str, Any]] = field(default_factory=list)
    structured_output: Any | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "thoughts": self.thoughts,
            "tool_calls": list(self.tool_calls),
            "prompt_tokens": int(self.prompt_tokens),
            "completion_tokens": int(self.completion_tokens),
            "stop_reason": self.stop_reason,
            "session_id": self.session_id,
            "provenance": self.provenance.to_dict(),
            "permission_decisions": list(self.permission_decisions),
            "structured_output": self.structured_output,
        }


# ---------------------------------------------------------------------------
# Helpers: Binary Resolution, Sanitized Environment, Permission Guard
# ---------------------------------------------------------------------------


def find_agy_binary(env: dict[str, str] | None = None) -> str | None:
    environ = os.environ if env is None else env
    override = environ.get("AGY_BIN", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    search_path = environ.get("PATH") if env is not None and "PATH" in env else None
    found = shutil.which("agy", path=search_path) if search_path is not None else shutil.which("agy")
    if found:
        return found
    for candidate in DEFAULT_AGY_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _build_child_env(
    extra_env: dict[str, str] | None = None,
    *,
    allow_api_keys: bool = False,
) -> dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_PASSTHROUGH_ENV if k in os.environ}
    if allow_api_keys:
        for key_var in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SHENGSHENG_API_KEY"):
            if os.environ.get(key_var, "").strip():
                env[key_var] = os.environ[key_var]
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[str(k)] = str(v)
    return env


def _terminate_process_group(proc: subprocess.Popen[str], grace_s: float = 0.4) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return
    deadline = time.monotonic() + max(0.05, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.02)
    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _estimate_tokens(text: str) -> int:
    return max(1, len(text.encode("utf-8")) // 4) if text else 0


def _is_path_within(candidate: Path, allowed_roots: tuple[Path, ...]) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    for root in allowed_roots:
        try:
            root_res = root.resolve()
        except OSError:
            continue
        if resolved == root_res or root_res in resolved.parents:
            return True
    return False


def _extract_candidate_paths(tool_call: dict[str, Any], cwd: Path) -> list[Path]:
    paths: list[Path] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                p = Path(loc["path"].strip())
                paths.append(p if p.is_absolute() else (cwd / p))
            elif isinstance(loc, str) and loc.strip():
                p = Path(loc.strip())
                paths.append(p if p.is_absolute() else (cwd / p))
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("path", "file_path", "filePath", "target", "target_file", "destination", "cwd"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                p = Path(val.strip())
                paths.append(p if p.is_absolute() else (cwd / p))
    return paths


class PermissionPolicy:
    """Security guardrail for ACP ``session/request_permission`` callbacks.

    - ``read_only``: rejects ALL write/edit/delete/execute/terminal requests.
    - ``scoped_write``: permits file edits ONLY when every target path resolves inside
      ``allowed_paths``; blocks terminal/shell execution unless ``allow_terminal=True``.
    """

    def __init__(
        self,
        *,
        mode: str = "read_only",
        allowed_paths: list[Path | str] | tuple[Path | str, ...] = (),
        allow_terminal: bool = False,
        allow_read_in_readonly: bool = False,
    ) -> None:
        if mode not in ("read_only", "scoped_write"):
            raise ValueError(f"PermissionPolicy.mode must be 'read_only' or 'scoped_write', got {mode!r}")
        self.mode = mode
        self.allowed_paths = tuple(Path(p).resolve() for p in allowed_paths)
        self.allow_terminal = bool(allow_terminal)
        self.allow_read_in_readonly = bool(allow_read_in_readonly)

    @staticmethod
    def _pick_option_id(options: list[dict[str, Any]], *, allow: bool) -> str | None:
        preferred = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        for kind in preferred:
            for opt in options:
                if isinstance(opt, dict) and opt.get("kind") == kind and isinstance(opt.get("optionId"), str):
                    return opt["optionId"]
        for opt in options:
            if not isinstance(opt, dict) or not isinstance(opt.get("optionId"), str):
                continue
            oid = opt["optionId"].lower()
            if allow and "allow" in oid:
                return opt["optionId"]
            if not allow and ("reject" in oid or "deny" in oid):
                return opt["optionId"]
        return None

    def evaluate(self, params: dict[str, Any], *, cwd: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        kind = str(tool_call.get("kind") or "").strip().lower()
        title = str(tool_call.get("title") or "").strip()
        candidate_paths = _extract_candidate_paths(tool_call, cwd)

        is_terminal = kind in ("execute", "terminal", "shell", "command") or any(
            kw in title.lower() for kw in ("shell", "bash", "exec", "terminal", "command")
        )
        is_read_only_op = kind in ("read", "search", "fetch") and not is_terminal

        allow = False
        reason = "read_only_policy_blocks_side_effects"

        if self.mode == "read_only":
            if self.allow_read_in_readonly and is_read_only_op and candidate_paths:
                if not self.allowed_paths or all(_is_path_within(p, self.allowed_paths) for p in candidate_paths):
                    allow = True
                    reason = "allowed_read_within_scope"
            else:
                allow = False
                reason = "read_only_mode_denied"
        else:  # scoped_write
            if is_terminal:
                allow = self.allow_terminal
                reason = "terminal_allowed" if allow else "terminal_denied_in_scoped_write"
            elif not self.allowed_paths:
                allow = False
                reason = "no_allowed_paths_configured"
            elif not candidate_paths:
                allow = False
                reason = "missing_target_path_for_write"
            elif all(_is_path_within(p, self.allowed_paths) for p in candidate_paths):
                allow = True
                reason = "within_allowed_paths"
            else:
                allow = False
                reason = "path_outside_whitelist"

        option_id = self._pick_option_id(options, allow=allow)
        if option_id is not None:
            response = {"outcome": {"outcome": "selected", "optionId": option_id}}
        else:
            response = {"outcome": {"outcome": "cancelled"}}

        audit = {
            "tool_call_id": str(tool_call.get("toolCallId") or ""),
            "kind": kind or "unknown",
            "title": title[:160],
            "paths": [str(p) for p in candidate_paths],
            "decision": "allow" if allow else "reject",
            "option_id": option_id,
            "reason": reason,
        }
        return response, audit


# ---------------------------------------------------------------------------
# Layer 1: Standard ACP v1 JSON-RPC 2.0 over line-delimited stdio
# ---------------------------------------------------------------------------


class AcpStdioClient:
    """Zero-dependency ACP v1 client speaking JSON-RPC 2.0 over line-delimited stdio."""

    def __init__(
        self,
        command: list[str] | tuple[str, ...],
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
        allow_api_keys: bool = False,
        permission_policy: PermissionPolicy | None = None,
        driver_name: str = "acp",
        model_name: str = "acp-default",
        request_timeout_s: float = 120.0,
        cancel_grace_s: float = 0.35,
    ) -> None:
        if not command:
            raise ValueError("AcpStdioClient requires a non-empty command list")
        self.command = [str(c) for c in command]
        self.cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        self.env = _build_child_env(env, allow_api_keys=allow_api_keys)
        self.permission_policy = permission_policy or PermissionPolicy(mode="read_only")
        self.driver_name = driver_name
        self.model_name = model_name
        self.request_timeout_s = float(request_timeout_s)
        self.cancel_grace_s = float(cancel_grace_s)

        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._stderr_lines: list[str] = []
        self._update_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._permission_decisions: list[dict[str, Any]] = []
        self._active_session_id: str | None = None
        self._cancelled = False
        self._closed = False
        self._server_info: dict[str, Any] = {}

    @classmethod
    def from_agent_server_config(
        cls,
        name: str,
        config: dict[str, Any],
        *,
        cwd: Path | str | None = None,
        permission_policy: PermissionPolicy | None = None,
    ) -> AcpStdioClient:
        """Instantiate from a Zed-compatible ``agent_servers`` configuration entry."""
        cmd = config.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError(f"agent_server {name!r} requires non-empty string 'command'")
        args = config.get("args") or []
        if not isinstance(args, list):
            raise ValueError(f"agent_server {name!r} 'args' must be a list")
        extra_env = config.get("env") if isinstance(config.get("env"), dict) else None
        return cls(
            [cmd, *[str(a) for a in args]],
            cwd=cwd,
            env=extra_env,
            permission_policy=permission_policy,
            driver_name=f"acp:{name}",
            model_name=str(config.get("model") or name),
        )

    def __enter__(self) -> AcpStdioClient:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def start(self) -> None:
        if self._proc is not None:
            return
        try:
            self._proc = subprocess.Popen(
                self.command,
                cwd=str(self.cwd),
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise ExternalAgentUnavailable(f"ACP agent binary not found: {self.command[0]}") from exc
        self._closed = False
        self._cancelled = False
        self._reader_thread = threading.Thread(target=self._read_stdout_loop, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr_loop, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            _terminate_process_group(proc, grace_s=self.cancel_grace_s)
            for t in (self._reader_thread, self._stderr_thread):
                if t is not None and t.is_alive() and t is not threading.current_thread():
                    t.join(timeout=0.5)
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe and not pipe.closed:
                        pipe.close()
                except OSError:
                    pass
        self._wake_all_pending({"error": {"code": -32099, "message": "ACP client closed"}})

    def _wake_all_pending(self, payload: dict[str, Any]) -> None:
        with self._state_lock:
            items = list(self._pending.items())
            self._pending.clear()
        for _, (ev, holder) in items:
            holder.update(payload)
            ev.set()

    def _send_json(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise ExternalAgentError("ACP process is not running")
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise ExternalAgentError(f"Failed writing to ACP stdin: {exc}") from exc

    def _read_stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                clean = line.rstrip("\r\n")
                if clean:
                    self._stderr_lines.append(clean[:512])
                    if len(self._stderr_lines) > 64:
                        self._stderr_lines = self._stderr_lines[-64:]
        except OSError:
            pass

    def _read_stdout_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._handle_incoming(msg)
        except OSError:
            pass
        finally:
            stderr_tail = " | ".join(self._stderr_lines[-4:])
            err_msg = f"ACP stdout closed prematurely ({stderr_tail})" if stderr_tail else "ACP stdout closed"
            code = -32000 if _AUTH_ERROR_PATTERNS.search(stderr_tail) else -32098
            self._wake_all_pending({"error": {"code": code, "message": err_msg}})

    def _handle_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        method = msg.get("method")

        # 1. Response to our outgoing JSON-RPC request
        if has_id and method is None:
            req_id = msg["id"]
            with self._state_lock:
                entry = self._pending.pop(req_id, None)
            if entry is not None:
                ev, holder = entry
                holder.update(msg)
                ev.set()
            return

        # 2. Server-to-client RPC request (e.g. session/request_permission)
        if has_id and isinstance(method, str):
            req_id = msg["id"]
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "session/request_permission":
                result, audit = self.permission_policy.evaluate(params, cwd=self.cwd)
                self._permission_decisions.append(audit)
                try:
                    self._send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
                except ExternalAgentError:
                    pass
                return
            # Refuse any host FS or terminal RPC because capabilities were advertised as False
            try:
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Client capability disabled for {method}"},
                    }
                )
            except ExternalAgentError:
                pass
            return

        # 3. Server notification (session/update)
        if isinstance(method, str):
            if method == "session/update":
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                self._update_queue.put(params)

    def _request(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if self._proc is None:
            self.start()
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            holder: dict[str, Any] = {}
            self._pending[req_id] = (ev, holder)

        self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        wait_s = self.request_timeout_s if timeout is None else float(timeout)
        if not ev.wait(timeout=wait_s):
            with self._state_lock:
                self._pending.pop(req_id, None)
            if self._cancelled:
                raise ExternalAgentCancelled(f"ACP {method} cancelled")
            raise ExternalAgentError(f"ACP {method} timed out after {wait_s:.1f}s", code=504)

        if self._cancelled:
            raise ExternalAgentCancelled(f"ACP {method} cancelled")

        if "error" in holder and isinstance(holder["error"], dict):
            err = holder["error"]
            err_code = err.get("code")
            err_msg = str(err.get("message") or "ACP RPC error")
            if err_code == -32000 or _AUTH_ERROR_PATTERNS.search(err_msg):
                raise ExternalAgentAuthRequired(f"ACP authentication required ({err_code}): {err_msg}")
            raise ExternalAgentError(f"ACP {method} error ({err_code}): {err_msg}", code=502)

        res = holder.get("result")
        return res if isinstance(res, dict) else {}

    def initialize(self, *, timeout: float = 20.0) -> dict[str, Any]:
        result = self._request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "shengsheng-mind-harness", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        self._server_info = result
        return result

    def new_session(
        self,
        cwd: Path | str | None = None,
        *,
        mcp_servers: list[dict[str, Any]] | None = None,
        timeout: float = 20.0,
    ) -> str:
        target_cwd = str(Path(cwd).resolve()) if cwd is not None else str(self.cwd)
        result = self._request(
            "session/new",
            {"cwd": target_cwd, "mcpServers": list(mcp_servers or [])},
            timeout=timeout,
        )
        session_id = str(result.get("sessionId") or "").strip()
        if not session_id:
            raise ExternalAgentError("ACP session/new returned empty sessionId")
        self._active_session_id = session_id
        return session_id

    def cancel(self, session_id: str | None = None) -> None:
        self._cancelled = True
        sid = session_id or self._active_session_id
        if sid and self._proc is not None and self._proc.poll() is None:
            try:
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": sid},
                    }
                )
            except ExternalAgentError:
                pass
        if self._proc is not None:
            _terminate_process_group(self._proc, grace_s=self.cancel_grace_s)
        self._wake_all_pending({"error": {"code": -32800, "message": "Cancelled"}})

    def _drain_updates(
        self,
        *,
        text_chunks: list[str],
        thought_chunks: list[str],
        tool_calls: dict[str, dict[str, Any]],
        usage: dict[str, int],
        raw_events: list[dict[str, Any]],
        on_update: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        while True:
            try:
                params = self._update_queue.get_nowait()
            except queue.Empty:
                break
            raw_events.append(params)
            update = params.get("update") if isinstance(params.get("update"), dict) else params
            if on_update is not None:
                on_update(update)
            u_type = str(update.get("sessionUpdate") or update.get("type") or "")
            if u_type == "agent_message_chunk":
                content = update.get("content")
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    text_chunks.append(content["text"])
                elif isinstance(content, str):
                    text_chunks.append(content)
            elif u_type == "agent_thought_chunk":
                content = update.get("content")
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    thought_chunks.append(content["text"])
                elif isinstance(content, str):
                    thought_chunks.append(content)
            elif u_type in ("tool_call", "tool_call_update"):
                tc_id = str(update.get("toolCallId") or f"tc_{len(tool_calls) + 1}")
                entry = tool_calls.setdefault(tc_id, {"id": tc_id, "name": "", "status": "", "args": {}})
                if update.get("title"):
                    entry["name"] = str(update["title"])
                if update.get("kind"):
                    entry["kind"] = str(update["kind"])
                if update.get("status"):
                    entry["status"] = str(update["status"])
                if isinstance(update.get("rawInput"), dict):
                    entry["args"] = dict(update["rawInput"])
            elif u_type == "usage_update":
                u_obj = update.get("usage") if isinstance(update.get("usage"), dict) else update
                for in_key in ("inputTokens", "input_tokens", "prompt_tokens"):
                    if isinstance(u_obj.get(in_key), int):
                        usage["prompt_tokens"] = max(usage["prompt_tokens"], int(u_obj[in_key]))
                for out_key in ("outputTokens", "output_tokens", "completion_tokens"):
                    if isinstance(u_obj.get(out_key), int):
                        usage["completion_tokens"] = max(usage["completion_tokens"], int(u_obj[out_key]))

    def prompt(
        self,
        session_id: str,
        prompt_text: str,
        *,
        timeout: float | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalAgentResult:
        self._active_session_id = session_id
        self._cancelled = False
        decisions_start = len(self._permission_decisions)

        text_chunks: list[str] = []
        thought_chunks: list[str] = []
        tool_calls: dict[str, dict[str, Any]] = {}
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        raw_events: list[dict[str, Any]] = []

        # Poll update queue while awaiting session/prompt response so callbacks fire live
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            holder: dict[str, Any] = {}
            self._pending[req_id] = (ev, holder)

        self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
            }
        )

        wait_s = self.request_timeout_s if timeout is None else float(timeout)
        deadline = time.monotonic() + wait_s
        while not ev.is_set():
            self._drain_updates(
                text_chunks=text_chunks,
                thought_chunks=thought_chunks,
                tool_calls=tool_calls,
                usage=usage,
                raw_events=raw_events,
                on_update=on_update,
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._state_lock:
                    self._pending.pop(req_id, None)
                self.cancel(session_id)
                raise ExternalAgentError(f"ACP session/prompt timed out after {wait_s:.1f}s", code=504)
            ev.wait(timeout=min(0.05, remaining))

        self._drain_updates(
            text_chunks=text_chunks,
            thought_chunks=thought_chunks,
            tool_calls=tool_calls,
            usage=usage,
            raw_events=raw_events,
            on_update=on_update,
        )

        if self._cancelled:
            raise ExternalAgentCancelled("ACP session/prompt cancelled")

        if "error" in holder and isinstance(holder["error"], dict):
            err = holder["error"]
            err_code = err.get("code")
            err_msg = str(err.get("message") or "ACP prompt error")
            if err_code == -32000 or _AUTH_ERROR_PATTERNS.search(err_msg):
                raise ExternalAgentAuthRequired(f"ACP authentication required ({err_code}): {err_msg}")
            raise ExternalAgentError(f"ACP session/prompt failed ({err_code}): {err_msg}", code=502)

        res = holder.get("result") if isinstance(holder.get("result"), dict) else {}
        stop_reason = str(res.get("stopReason") or "end_turn")
        if stop_reason == "cancelled":
            raise ExternalAgentCancelled("ACP session/prompt returned stopReason=cancelled")

        # Also extract usage if attached directly to prompt result
        if isinstance(res.get("usage"), dict):
            u_res = res["usage"]
            for k in ("inputTokens", "input_tokens", "prompt_tokens"):
                if isinstance(u_res.get(k), int):
                    usage["prompt_tokens"] = max(usage["prompt_tokens"], int(u_res[k]))
            for k in ("outputTokens", "output_tokens", "completion_tokens"):
                if isinstance(u_res.get(k), int):
                    usage["completion_tokens"] = max(usage["completion_tokens"], int(u_res[k]))

        full_text = "".join(text_chunks)
        if not full_text and isinstance(res.get("text"), str):
            full_text = res["text"]
        full_thoughts = "".join(thought_chunks)
        decisions = list(self._permission_decisions[decisions_start:])

        if usage["prompt_tokens"] <= 0:
            usage["prompt_tokens"] = _estimate_tokens(prompt_text)
        if usage["completion_tokens"] <= 0:
            usage["completion_tokens"] = _estimate_tokens(full_text)

        transcript_doc = {
            "protocol": "acp",
            "driver": self.driver_name,
            "model": self.model_name,
            "session_id": session_id,
            "prompt": prompt_text,
            "response_text": full_text,
            "stop_reason": stop_reason,
            "permission_decisions": decisions,
            "events": raw_events,
        }
        transcript_sha = sha256(canonical(transcript_doc))
        provenance = AuthorshipProvenance(
            driver=self.driver_name,
            protocol="acp",
            model=self.model_name,
            session_or_conversation_id=session_id,
            transcript_sha256=transcript_sha,
            sandbox_mode=self.permission_policy.mode,
        )
        return ExternalAgentResult(
            text=full_text,
            thoughts=full_thoughts,
            tool_calls=list(tool_calls.values()),
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            stop_reason=stop_reason,
            session_id=session_id,
            provenance=provenance,
            permission_decisions=decisions,
            raw_events=raw_events,
        )

    def run_turn(
        self,
        prompt_text: str,
        *,
        cwd: Path | str | None = None,
        timeout: float | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalAgentResult:
        """Convenience one-shot ACP turn (initialize -> session/new -> session/prompt)."""
        self.start()
        self.initialize(timeout=min(20.0, self.request_timeout_s))
        sid = self.new_session(cwd=cwd or self.cwd, timeout=min(20.0, self.request_timeout_s))
        return self.prompt(sid, prompt_text, timeout=timeout, on_update=on_update)


class AgyAcpAgent:
    """Antigravity ACP driver (``agy acp --process-per-session --disable-telemetry``)."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        model: str = "gemini-helium-high",
        sandbox: bool = True,
        extra_args: list[str] | tuple[str, ...] = (),
        permission_policy: PermissionPolicy | None = None,
        cwd: Path | str | None = None,
        allow_api_keys: bool = True,
        timeout_s: float = 120.0,
    ) -> None:
        self.binary = binary or find_agy_binary()
        self.model = model
        self.sandbox = sandbox
        self.extra_args = tuple(extra_args)
        self.permission_policy = permission_policy or PermissionPolicy(mode="read_only")
        self.cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        self.allow_api_keys = allow_api_keys
        self.timeout_s = timeout_s
        self._active_client: AcpStdioClient | None = None

    def build_command(self) -> list[str]:
        if not self.binary:
            raise ExternalAgentUnavailable("Antigravity CLI (agy) is not installed")
        cmd = [self.binary, "acp", "--process-per-session", "--disable-telemetry"]
        if self.sandbox:
            cmd.append("--sandbox")
        cmd.extend(self.extra_args)
        return cmd

    def cancel(self) -> None:
        if self._active_client is not None:
            self._active_client.cancel()

    def run(
        self,
        prompt_text: str,
        *,
        cwd: Path | str | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> ExternalAgentResult:
        cmd = self.build_command()
        client = AcpStdioClient(
            cmd,
            cwd=cwd or self.cwd,
            allow_api_keys=self.allow_api_keys,
            permission_policy=self.permission_policy,
            driver_name="agy-acp",
            model_name=self.model,
            request_timeout_s=self.timeout_s,
        )
        self._active_client = client
        try:
            with client:
                return client.run_turn(prompt_text, cwd=cwd or self.cwd, on_update=on_update)
        finally:
            self._active_client = None


# ---------------------------------------------------------------------------
# Layer 2: Headless CLI JSON Agents (agy -p / codex / claude / opencode)
# ---------------------------------------------------------------------------


class AgyHeadlessCliAgent:
    """Stateless headless Antigravity CLI driver (``agy -p --output-format json``)."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        model: str | None = "gemini-helium-high",
        effort: str | None = None,
        sandbox: bool = True,
        json_schema: dict[str, Any] | None = None,
        cwd: Path | str | None = None,
        allow_api_keys: bool = True,
        timeout_s: float = 120.0,
    ) -> None:
        self.binary = binary or find_agy_binary()
        self.model = model or "gemini-helium-high"
        self.effort = effort
        self.sandbox = sandbox
        self.json_schema = json_schema
        self.cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        self.allow_api_keys = allow_api_keys
        self.timeout_s = timeout_s
        self._proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        if self._proc is not None:
            _terminate_process_group(self._proc)

    def run(self, prompt_text: str, *, cwd: Path | str | None = None) -> ExternalAgentResult:
        if not self.binary:
            raise ExternalAgentUnavailable("Antigravity CLI (agy) is not installed")
        target_cwd = Path(cwd).resolve() if cwd is not None else self.cwd
        cmd = [self.binary, "-p", prompt_text, "--output-format", "json"]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.sandbox:
            cmd.append("--sandbox")
        if self.json_schema is not None:
            cmd.extend(["--json-schema", json.dumps(self.json_schema, ensure_ascii=False, sort_keys=True)])

        self._cancelled = False
        env = _build_child_env(allow_api_keys=self.allow_api_keys)
        try:
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(target_cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            stdout, stderr = self._proc.communicate(timeout=self.timeout_s)
            rc = self._proc.returncode
        except FileNotFoundError as exc:
            raise ExternalAgentUnavailable(f"Antigravity CLI not found at {self.binary}") from exc
        except subprocess.TimeoutExpired as exc:
            if self._proc is not None:
                _terminate_process_group(self._proc)
            raise ExternalAgentError(f"agy CLI timed out after {self.timeout_s:.1f}s", code=504) from exc
        finally:
            self._proc = None

        if self._cancelled:
            raise ExternalAgentCancelled("agy CLI cancelled")
        combined_err = (stderr or "") + "\n" + (stdout or "")
        if rc != 0:
            if _AUTH_ERROR_PATTERNS.search(combined_err):
                raise ExternalAgentAuthRequired(f"agy CLI authentication required: {stderr.strip() or stdout.strip()[:240]}")
            raise ExternalAgentError(f"agy CLI exited with code {rc}: {stderr.strip()[:240]}", code=502)

        parsed = _parse_cli_json_payload(stdout)
        text = str(parsed.get("response") or parsed.get("text") or "")
        structured = parsed.get("structured_output")
        if not text and structured is not None:
            text = json.dumps(structured, ensure_ascii=False, sort_keys=True)
        conv_id = str(parsed.get("conversation_id") or parsed.get("session_id") or f"agy-{uuid.uuid4().hex[:12]}")
        usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        p_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or _estimate_tokens(prompt_text))
        c_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or _estimate_tokens(text))

        transcript_doc = {
            "protocol": "cli_json",
            "driver": "agy-cli",
            "model": self.model,
            "conversation_id": conv_id,
            "prompt": prompt_text,
            "output": parsed,
        }
        prov = AuthorshipProvenance(
            driver="agy-cli",
            protocol="cli_json",
            model=self.model,
            session_or_conversation_id=conv_id,
            transcript_sha256=sha256(canonical(transcript_doc)),
            sandbox_mode="read_only" if self.sandbox else "scoped_write",
        )
        return ExternalAgentResult(
            text=text,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            stop_reason=str(parsed.get("status") or "completed"),
            session_id=conv_id,
            provenance=prov,
            structured_output=structured,
            raw_events=[parsed],
        )


def _parse_cli_json_payload(stdout: str) -> dict[str, Any]:
    stripped = stdout.strip()
    if not stripped:
        return {"text": ""}
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # JSONL streaming fallback (codex exec --json / claude stream-json / opencode --format json)
    events: list[dict[str, Any]] = []
    text_parts: list[str] = []
    usage: dict[str, int] = {}
    conv_id = ""
    for line in stripped.splitlines():
        ln = line.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)
        if isinstance(ev.get("conversation_id"), str):
            conv_id = ev["conversation_id"]
        elif isinstance(ev.get("session_id"), str):
            conv_id = ev["session_id"]
        elif isinstance(ev.get("thread_id"), str):
            conv_id = ev["thread_id"]
        if ev.get("type") == "item.completed" and isinstance(ev.get("item"), dict):
            if ev["item"].get("type") == "agent_message" and isinstance(ev["item"].get("text"), str):
                text_parts.append(ev["item"]["text"])
        elif ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage.update(ev["usage"])
        elif isinstance(ev.get("result"), str):
            text_parts.append(ev["result"])
        elif isinstance(ev.get("response"), str):
            text_parts.append(ev["response"])
        elif isinstance(ev.get("text"), str):
            text_parts.append(ev["text"])
        if isinstance(ev.get("usage"), dict):
            for k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens"):
                if isinstance(ev["usage"].get(k), int):
                    usage[k] = ev["usage"][k]
    return {
        "response": "".join(text_parts),
        "conversation_id": conv_id,
        "usage": usage,
        "events": events,
    }


class GenericCliAgent:
    """Unified headless CLI adapter for ``codex``, ``claude``, ``opencode``, or custom CLI commands."""

    def __init__(
        self,
        kind: str,
        *,
        binary: str | None = None,
        model: str | None = None,
        custom_command: list[str] | tuple[str, ...] | None = None,
        cwd: Path | str | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        if kind not in ("codex", "claude", "opencode", "custom"):
            raise ValueError(f"Unsupported GenericCliAgent kind: {kind!r}")
        self.kind = kind
        self.binary = binary or (None if kind == "custom" else shutil.which(kind))
        self.model = model or f"{kind}-default"
        self.custom_command = tuple(custom_command) if custom_command else ()
        self.cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        self.timeout_s = timeout_s
        self._proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def _build_argv(self, prompt_text: str) -> tuple[list[str], str | None]:
        if self.kind == "custom":
            if not self.custom_command:
                raise ValueError("GenericCliAgent(kind='custom') requires custom_command")
            return [str(c) for c in self.custom_command], prompt_text
        if not self.binary:
            raise ExternalAgentUnavailable(f"CLI binary {self.kind!r} is not installed")
        if self.kind == "codex":
            return (
                [self.binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json", "-"],
                prompt_text,
            )
        if self.kind == "claude":
            return (
                [self.binary, "-p", prompt_text, "--output-format", "stream-json"],
                None,
            )
        # opencode
        return ([self.binary, "run", "--format", "json", prompt_text], None)

    def cancel(self) -> None:
        self._cancelled = True
        if self._proc is not None:
            _terminate_process_group(self._proc)

    def run(self, prompt_text: str, *, cwd: Path | str | None = None) -> ExternalAgentResult:
        argv, stdin_text = self._build_argv(prompt_text)
        target_cwd = Path(cwd).resolve() if cwd is not None else self.cwd
        self._cancelled = False
        try:
            self._proc = subprocess.Popen(
                argv,
                cwd=str(target_cwd),
                env=_build_child_env(allow_api_keys=True),
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            stdout, stderr = self._proc.communicate(input=stdin_text, timeout=self.timeout_s)
            rc = self._proc.returncode
        except FileNotFoundError as exc:
            raise ExternalAgentUnavailable(f"CLI binary not found: {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            if self._proc is not None:
                _terminate_process_group(self._proc)
            raise ExternalAgentError(f"{self.kind} CLI timed out", code=504) from exc
        finally:
            self._proc = None

        if self._cancelled:
            raise ExternalAgentCancelled(f"{self.kind} CLI cancelled")
        if rc != 0:
            combined = f"{stderr}\n{stdout}"
            if _AUTH_ERROR_PATTERNS.search(combined):
                raise ExternalAgentAuthRequired(f"{self.kind} authentication required: {stderr.strip()[:200]}")
            raise ExternalAgentError(f"{self.kind} CLI failed (rc={rc}): {stderr.strip()[:200]}", code=502)

        parsed = _parse_cli_json_payload(stdout)
        text = str(parsed.get("response") or parsed.get("text") or "")
        conv_id = str(parsed.get("conversation_id") or f"{self.kind}-{uuid.uuid4().hex[:12]}")
        usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        p_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or _estimate_tokens(prompt_text))
        c_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or _estimate_tokens(text))

        transcript_doc = {
            "protocol": "cli_json",
            "driver": self.kind,
            "model": self.model,
            "conversation_id": conv_id,
            "prompt": prompt_text,
            "output": parsed,
        }
        prov = AuthorshipProvenance(
            driver=self.kind,
            protocol="cli_json",
            model=self.model,
            session_or_conversation_id=conv_id,
            transcript_sha256=sha256(canonical(transcript_doc)),
            sandbox_mode="read_only",
        )
        return ExternalAgentResult(
            text=text,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            session_id=conv_id,
            provenance=prov,
            raw_events=parsed.get("events", [parsed]),
        )


# ---------------------------------------------------------------------------
# Layer 3: Optional Google Antigravity Python SDK Agent
# ---------------------------------------------------------------------------


class AntigravitySdkAgent:
    """In-process adapter for the optional ``google.antigravity`` Python SDK."""

    def __init__(
        self,
        *,
        model: str = "gemini-helium-high",
        max_tokens: int = 8192,
        max_calls: int = 8,
        cwd: Path | str | None = None,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        self.max_calls = max_calls
        self.cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()

    @staticmethod
    def is_available() -> bool:
        return importlib.util.find_spec("google.antigravity") is not None

    def cancel(self) -> None:
        pass

    def run(self, prompt_text: str, *, cwd: Path | str | None = None) -> ExternalAgentResult:
        if not self.is_available():
            raise ExternalAgentUnavailable(
                "Python package 'google-antigravity' is not installed; install via pip or use agy-acp/agy-cli"
            )
        import google.antigravity as agy_sdk  # type: ignore[import-not-found]

        async def _exec() -> tuple[str, str]:
            cfg_cls = getattr(agy_sdk, "LocalAgentConfig", None)
            agent_cls = getattr(agy_sdk, "Agent", None)
            if cfg_cls is None or agent_cls is None:
                raise ExternalAgentUnavailable("Installed google.antigravity package missing Agent/LocalAgentConfig")
            cfg = cfg_cls(model=self.model)
            async with agent_cls(config=cfg) as agent:
                resp = await agent.run(prompt_text)
            text = str(getattr(resp, "text", resp))
            sid = str(getattr(resp, "session_id", "") or f"agysdk-{uuid.uuid4().hex[:12]}")
            return text, sid

        text, sid = asyncio.run(_exec())
        transcript_doc = {
            "protocol": "agy_sdk",
            "driver": "agy-sdk",
            "model": self.model,
            "session_id": sid,
            "prompt": prompt_text,
            "response_text": text,
        }
        prov = AuthorshipProvenance(
            driver="agy-sdk",
            protocol="agy_sdk",
            model=self.model,
            session_or_conversation_id=sid,
            transcript_sha256=sha256(canonical(transcript_doc)),
            sandbox_mode="read_only",
        )
        return ExternalAgentResult(
            text=text,
            prompt_tokens=_estimate_tokens(prompt_text),
            completion_tokens=_estimate_tokens(text),
            session_id=sid,
            provenance=prov,
        )


# ---------------------------------------------------------------------------
# Kernel & DualLayerHarness Model Adapter (100% Replayable + Provenance)
# ---------------------------------------------------------------------------


def _parse_optional_tool_calls(text: str, tools: list[dict[str, Any]] | None) -> tuple[str, list[dict[str, Any]]]:
    if not tools:
        return text, []
    allowed = {t["function"]["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("function"), dict)}
    stripped = text.strip()
    if not stripped.startswith("{"):
        return text, []
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return text, []
    if not isinstance(parsed, dict) or "calls" not in parsed or not isinstance(parsed.get("calls"), list):
        return text, []
    calls: list[dict[str, Any]] = []
    for idx, call in enumerate(parsed["calls"]):
        if not isinstance(call, dict) or call.get("name") not in allowed:
            continue
        raw_args = call.get("arguments", call.get("args", {}))
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except ValueError:
                continue
        elif isinstance(raw_args, dict):
            args = dict(raw_args)
        else:
            continue
        if isinstance(args, dict):
            calls.append({"id": f"ext_call_{idx}", "name": call["name"], "args": args})
    reply_text = parsed.get("text") if isinstance(parsed.get("text"), str) else text
    return reply_text, calls


class ExternalAgentModel:
    """Drop-in ``shengsheng.Kernel`` / ``DualLayerHarness`` model backed by an external agent.

    Preserves 100% ``replay_all(kernel)`` fidelity:
    - Uses ``codex_prompt(messages, tools)`` for text-only wakes and supplies ``driver_input``
      so ``replay_call`` validates ``driver_ok == True``.
    - Stores complete JSON-RPC/CLI transcripts into ``Body.blob_put`` and appends
      ``AGENT_AUTHORSHIP_PROVENANCE`` entries to ``data/harness/external_agent_runs.jsonl``.
    - Exposes ``cancel()`` for ``Kernel.preempt()``.
    """

    def __init__(
        self,
        agent: Any,
        *,
        name: str | None = None,
        body: Body | None = None,
        events: EventLog | None = None,
        cwd: Path | str | None = None,
    ) -> None:
        self.agent = agent
        self.body = body
        self.events = events
        self.cwd = Path(cwd).resolve() if cwd is not None else None
        agent_model = getattr(agent, "model", None) or getattr(agent, "model_name", "external")
        agent_driver = getattr(agent, "driver_name", None) or getattr(agent, "kind", type(agent).__name__)
        self.name = name or f"external:{agent_driver}:{agent_model}"
        self.last_result: ExternalAgentResult | None = None
        self.last_provenance: AuthorshipProvenance | None = None

    def cancel(self) -> None:
        cancel_fn = getattr(self.agent, "cancel", None)
        if callable(cancel_fn):
            cancel_fn()

    def _invoke_agent(self, prompt_text: str) -> ExternalAgentResult:
        if isinstance(self.agent, AcpStdioClient):
            return self.agent.run_turn(prompt_text, cwd=self.cwd)
        run_fn = getattr(self.agent, "run", None)
        if callable(run_fn):
            return run_fn(prompt_text, cwd=self.cwd)
        raise TypeError(f"Unsupported external agent object: {type(self.agent).__name__}")

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        is_text_only = not any(
            isinstance(m.get("content"), list) and any(p.get("type") != "text" for p in m["content"])
            for m in messages
        )
        if is_text_only:
            prompt_text = codex_prompt(messages, tools)
        else:
            prompt_text = json.dumps({"messages": messages, "tools": tools or []}, ensure_ascii=False, sort_keys=True)

        result = self._invoke_agent(prompt_text)
        text, parsed_calls = _parse_optional_tool_calls(result.text, tools)
        provenance = result.provenance

        if self.body is not None:
            transcript_payload = {
                "ts": self.body.clock(),
                "model_name": self.name,
                "provenance": provenance.to_dict(),
                "prompt_sha256": sha256(prompt_text.encode("utf-8")),
                "response_text": text,
                "permission_decisions": result.permission_decisions,
                "events_count": len(result.raw_events),
            }
            if scan_for_secrets(transcript_payload):
                raise ExternalAgentError("External agent transcript contained secret material", code=500)
            blob_sha = self.body.blob_put(canonical(transcript_payload), EXTERNAL_AGENT_ACTOR, origin=EXTERNAL_AGENT_ORIGIN)
            provenance = provenance.with_blob(blob_sha)
            run_row = {
                "ts": self.body.clock(),
                "model_name": self.name,
                "provenance": provenance.to_dict(),
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "permission_decisions": result.permission_decisions,
            }
            self.body.append(
                EXTERNAL_RUNS_LOG_PATH,
                canonical(run_row) + b"\n",
                EXTERNAL_AGENT_ACTOR,
                origin=EXTERNAL_AGENT_ORIGIN,
            )
            if self.events is not None:
                self.events.append(
                    "external_agent_call",
                    {
                        "driver": provenance.driver,
                        "protocol": provenance.protocol,
                        "model": provenance.model,
                        "session_id": provenance.session_or_conversation_id,
                        "transcript_sha256": provenance.transcript_sha256,
                        "blob_sha256": blob_sha,
                    },
                    EXTERNAL_AGENT_ACTOR,
                    origin=EXTERNAL_AGENT_ORIGIN,
                )

        result.provenance = provenance
        self.last_result = result
        self.last_provenance = provenance

        out: dict[str, Any] = {
            "text": text,
            "prompt_tokens": max(1, int(result.prompt_tokens or _estimate_tokens(prompt_text))),
            "completion_tokens": max(1, int(result.completion_tokens or _estimate_tokens(text))),
            "tool_calls": parsed_calls,
        }
        if is_text_only:
            out["driver_input"] = prompt_text
        return out


# ---------------------------------------------------------------------------
# Discovery / Probe & CLI (python3 -m mind_harness.external_agents)
# ---------------------------------------------------------------------------


def probe_external_agents(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Read-only probe of available external agents, ACP/SDK packages, and Zero-Login tier."""
    environ = os.environ if env is None else env
    search_path = environ.get("PATH") if env is not None and "PATH" in env else None

    def _which(name: str) -> str | None:
        return shutil.which(name, path=search_path) if search_path is not None else shutil.which(name)

    agy_bin = find_agy_binary(environ)
    codex_bin = _which("codex")
    claude_bin = _which("claude")
    opencode_bin = _which("opencode")

    agy_version: str | None = None
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                agy_version = (proc.stdout or proc.stderr).strip().splitlines()[0][:120]
        except (OSError, subprocess.TimeoutExpired):
            pass

    has_gemini_key = bool(str(environ.get("GEMINI_API_KEY", "")).strip())
    has_agy_sdk = AntigravitySdkAgent.is_available()
    has_acp_pkg = importlib.util.find_spec("acp") is not None

    agents = {
        "agy-acp": {
            "available": bool(agy_bin),
            "binary": agy_bin,
            "version": agy_version,
            "protocol": "acp",
            "default_args": ["acp", "--process-per-session", "--disable-telemetry", "--sandbox"],
        },
        "agy-cli": {
            "available": bool(agy_bin),
            "binary": agy_bin,
            "version": agy_version,
            "protocol": "cli_json",
        },
        "agy-sdk": {
            "available": has_agy_sdk,
            "protocol": "agy_sdk",
            "package": "google-antigravity",
        },
        "codex": {"available": bool(codex_bin), "binary": codex_bin, "protocol": "cli_json"},
        "claude": {"available": bool(claude_bin), "binary": claude_bin, "protocol": "cli_json"},
        "opencode": {"available": bool(opencode_bin), "binary": opencode_bin, "protocol": "cli_json"},
    }
    tier = detect_runtime_auth_tier(environ) if env is None else (
        "local_cli"
        if any(agents[k]["available"] for k in ("agy-acp", "codex", "claude"))
        else (
            "byok"
            if any(
                str(environ.get(k, "")).strip()
                for k in ("SHENGSHENG_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "LLM_API_KEY")
            )
            else "offline_ready"
        )
    )
    payload = {
        "ok": True,
        "zero_login_ready": True,
        "runtime_auth_tier": tier,
        "acp_stdlib_client_ready": True,
        "acp_python_pkg_installed": has_acp_pkg,
        "gemini_api_key_present": has_gemini_key,
        "agents": agents,
    }
    assert_no_secrets(payload)
    return payload


def _cli_main(argv: list[str] | None = None, *, stdout: TextIO | None = None) -> int:
    out = sys.stdout if stdout is None else stdout
    parser = argparse.ArgumentParser(
        prog="mind_harness.external_agents",
        description="Probe or run external ACP / Antigravity / CLI agents with replayable provenance.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="Inspect available external agents (agy-acp, agy-cli, agy-sdk, codex, claude, opencode)")

    p_run = sub.add_parser("run", help="Run a one-shot prompt against an external agent")
    p_run.add_argument(
        "--agent",
        choices=("agy-acp", "agy-cli", "agy-sdk", "codex", "claude", "opencode", "acp"),
        default="agy-acp",
    )
    p_run.add_argument("--prompt", required=True)
    p_run.add_argument("--cwd", default=".")
    p_run.add_argument("--model", default="gemini-helium-high")
    p_run.add_argument("--mode", choices=("read_only", "scoped_write"), default="read_only")
    p_run.add_argument("--allow-path", action="append", default=[])
    p_run.add_argument("--command-json", help="JSON array argv for --agent acp")
    args = parser.parse_args(argv)

    if args.cmd == "probe":
        out.write(json.dumps(probe_external_agents(), ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        return 0

    policy = PermissionPolicy(mode=args.mode, allowed_paths=args.allow_path)
    if args.agent == "acp":
        if not args.command_json:
            parser.error("--agent acp requires --command-json")
        cmd = json.loads(args.command_json)
        with AcpStdioClient(cmd, cwd=args.cwd, permission_policy=policy, model_name=args.model) as client:
            res = client.run_turn(args.prompt, cwd=args.cwd)
    elif args.agent == "agy-acp":
        res = AgyAcpAgent(model=args.model, permission_policy=policy, cwd=args.cwd).run(args.prompt, cwd=args.cwd)
    elif args.agent == "agy-cli":
        res = AgyHeadlessCliAgent(model=args.model, cwd=args.cwd).run(args.prompt, cwd=args.cwd)
    elif args.agent == "agy-sdk":
        res = AntigravitySdkAgent(model=args.model, cwd=args.cwd).run(args.prompt, cwd=args.cwd)
    else:
        res = GenericCliAgent(args.agent, model=args.model, cwd=args.cwd).run(args.prompt, cwd=args.cwd)

    out.write(json.dumps(res.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
