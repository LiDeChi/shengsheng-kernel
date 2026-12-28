"""Loopback OpenAI-compatible HTTP bridge backed by local subscription `agy acp` (non-Carbon only).

Uses isolated `session/new` per request on warm `agy acp --include-default-customizations=false`
workers (~32ms per fresh session, zero cross-request history leakage). Strictly refuses Carbon
models and sets ENABLE_BILLABLE_GCP_API=false. Supports both stream=false and stream=true (SSE),
tool calls via structured JSON, and exact tiktoken o200k_base usage accounting.
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tiktoken import get_encoding


def _find_agy():
    for cand in (shutil.which("agy"), str(Path.home() / ".local/bin/agy")):
        if cand and Path(cand).is_file():
            return cand
    raise RuntimeError("agy CLI not found")


def _extract_json_block(text):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S | re.I)
    if m:
        try:
            return json.loads(m.group(1))
        except ValueError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except ValueError:
            pass
    return None


def _render_prompt(messages, tools):
    parts = [
        "You are serving a stateless OpenAI-compatible single-turn completion API.",
        "Do NOT call any IDE, filesystem, shell, browser, or MCP tools. Answer directly and concisely from the messages below only.",
    ]
    if tools:
        tool_specs = [t["function"] for t in tools if isinstance(t, dict) and "function" in t]
        parts.append(
            "AVAILABLE FUNCTIONS (JSON definitions):\n"
            + json.dumps(tool_specs, ensure_ascii=False)
            + '\nRespond ONLY with a single raw JSON object (no markdown fences): '
            + '{"content": "<reply text>", "tool_calls": [{"name": "<function_name>", "arguments": {...}}]}. '
            + 'If no function call is needed, set "tool_calls": []. Use ONLY names listed in AVAILABLE FUNCTIONS.'
        )
    parts.append("--- MESSAGES ---")
    for msg in messages:
        role = msg.get("role", "user").upper()
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        if msg.get("tool_calls"):
            content = (content + "\n[TOOL_CALLS] " + json.dumps(msg["tool_calls"], ensure_ascii=False)).strip()
        parts.append(f"[{role}]\n{content}")
    return "\n\n".join(parts)


class _AcpWorker:
    def __init__(self, agy_bin):
        self.agy_bin = agy_bin
        self.tmp = tempfile.TemporaryDirectory(prefix="agy-acp-")
        self.cwd = self.tmp.name
        self.proc = None
        self.seq = 0
        self._start()

    def _start(self):
        env = {k: os.environ[k] for k in ("HOME", "PATH", "USER", "TMPDIR", "LANG") if k in os.environ}
        env["ENABLE_BILLABLE_GCP_API"] = "false"
        self.proc = subprocess.Popen(
            [self.agy_bin, "acp", "--include-default-customizations=false"],
            cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        self.seq = 0
        self._rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    def _rpc(self, method, params):
        self.seq += 1
        mid = self.seq
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        chunks = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("agy acp worker exited unexpectedly")
            msg = json.loads(line)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"agy acp error ({method}): {msg['error']}")
                return msg.get("result", {}), chunks
            # Reject any unsolicited tool/permission requests cleanly so model answers directly.
            if "id" in msg and msg.get("method"):
                self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "Tools disabled in API mode"}}) + "\n")
                self.proc.stdin.flush()
            else:
                chunks.append(msg)

    def complete(self, model, messages, tools=None):
        if "carbon" in model.lower():
            raise ValueError(f"Carbon model forbidden for evals: {model}")
        if self.proc is None or self.proc.poll() is not None:
            self._start()
        sess, _ = self._rpc("session/new", {"cwd": self.cwd, "mcpServers": []})
        sid = sess["sessionId"]
        self._rpc("session/set_model", {"sessionId": sid, "modelId": model})
        prompt = _render_prompt(messages, tools)
        _, events = self._rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]})
        raw_text = "".join(
            e.get("params", {}).get("update", {}).get("content", {}).get("text", "")
            for e in events
            if e.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk"
        ).strip()
        enc = get_encoding("o200k_base")
        p_tok = len(enc.encode_ordinary(json.dumps([messages, tools or []], ensure_ascii=False, separators=(",", ":"))))
        tool_calls = []
        content = raw_text
        if tools:
            allowed = {t["function"]["name"] for t in tools if isinstance(t, dict) and "function" in t}
            parsed = _extract_json_block(raw_text)
            if isinstance(parsed, dict) and ("content" in parsed or "tool_calls" in parsed):
                content = str(parsed.get("content") or "")
                for idx, tc in enumerate(parsed.get("tool_calls") or []):
                    if isinstance(tc, dict) and tc.get("name") in allowed:
                        args = tc.get("arguments", {})
                        if not isinstance(args, str):
                            args = json.dumps(args, ensure_ascii=False)
                        tool_calls.append({
                            "id": f"call_{uuid.uuid4().hex[:12]}_{idx}",
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": args},
                        })
        c_src = content + (json.dumps(tool_calls, ensure_ascii=False) if tool_calls else "")
        c_tok = max(1, len(enc.encode_ordinary(c_src)))
        return dict(content=content, tool_calls=tool_calls, prompt_tokens=p_tok, completion_tokens=c_tok)

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.tmp.cleanup()


def start_bridge(default_model="gemini-4-neon-low", port=0, max_parallel=4):
    if "carbon" in default_model.lower():
        raise ValueError("Carbon models are forbidden in agy_openai_bridge")
    agy_bin = _find_agy()
    pool = queue.Queue()
    workers = []
    pool_lock = threading.Lock()

    def borrow():
        try:
            return pool.get_nowait()
        except queue.Empty:
            with pool_lock:
                if len(workers) < max_parallel:
                    w = _AcpWorker(agy_bin)
                    workers.append(w)
                    return w
            return pool.get()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            if not self.path.rstrip("/").endswith("/chat/completions"):
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            model = req.get("model") or default_model
            if "carbon" in model.lower():
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"Carbon model forbidden"}}')
                return
            stream = bool(req.get("stream"))
            worker = borrow()
            try:
                last_err = None
                res = None
                for attempt in range(2):
                    try:
                        res = worker.complete(model, req.get("messages", []), req.get("tools"))
                        break
                    except Exception as exc:
                        last_err = exc
                        worker._start()
                if res is None:
                    raise last_err
                cid = "chatcmpl-" + uuid.uuid4().hex[:16]
                now = int(time.time())
                usage = {
                    "prompt_tokens": res["prompt_tokens"],
                    "completion_tokens": res["completion_tokens"],
                    "total_tokens": res["prompt_tokens"] + res["completion_tokens"],
                }
                finish = "tool_calls" if res["tool_calls"] else "stop"
                if stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    delta = {"role": "assistant"}
                    if res["content"]:
                        delta["content"] = res["content"]
                    if res["tool_calls"]:
                        delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(res["tool_calls"])]
                    chunks = [
                        {"id": cid, "object": "chat.completion.chunk", "created": now, "model": model,
                         "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                        {"id": cid, "object": "chat.completion.chunk", "created": now, "model": model,
                         "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage},
                    ]
                    for ch in chunks:
                        self.wfile.write(b"data: " + json.dumps(ch, ensure_ascii=False).encode("utf-8") + b"\n\n")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    msg = {"role": "assistant", "content": res["content"] or None}
                    if res["tool_calls"]:
                        msg["tool_calls"] = res["tool_calls"]
                    elif msg["content"] is None:
                        msg["content"] = ""
                    body = {
                        "id": cid, "object": "chat.completion", "created": now, "model": model,
                        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                        "usage": usage,
                    }
                    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
            except Exception as exc:
                raw = json.dumps({"error": {"message": str(exc)[:400]}}).encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            finally:
                pool.put(worker)

    class BridgeServer(ThreadingHTTPServer):
        def server_close(self):
            super().server_close()
            for w in workers:
                w.close()

    server = BridgeServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gemini-4-neon-low")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--max-parallel", type=int, default=4)
    args = parser.parse_args()
    server = start_bridge(args.model, args.port, args.max_parallel)
    print(json.dumps({"base_url": f"http://127.0.0.1:{server.server_port}/v1", "model": args.model}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
