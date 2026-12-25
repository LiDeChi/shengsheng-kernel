"""Model backends. complete(messages, tools=None) -> {"text", "prompt_tokens", "completion_tokens", "tool_calls"}.

tool_calls is a list of {"id", "name", "args"}; tools are OpenAI-style function definitions."""

import json
import os
import urllib.request
from urllib.parse import urlsplit

from .body import canonical, sha256


class EchoModel:
    """Deterministic stand-in that needs no key. Used for tests and replay experiments."""

    name = "echo"

    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        self.last = messages
        chars = sum(len(m["content"]) for m in messages)
        text = f"echo:{sha256(canonical(messages))[:12]}"
        return {"text": text, "prompt_tokens": chars // 4, "completion_tokens": len(text) // 4, "tool_calls": []}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class OpenAICompatModel:
    """Bring-your-own-key chat completions endpoint (SHENGSHENG_API_KEY, SHENGSHENG_BASE_URL, SHENGSHENG_MODEL)."""

    def __init__(self, api_key=None, base_url=None, model=None, timeout=120):
        self.api_key = api_key or os.environ["SHENGSHENG_API_KEY"]
        self.base_url = (base_url or os.environ.get("SHENGSHENG_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.name = model or os.environ["SHENGSHENG_MODEL"]
        endpoint = urlsplit(self.base_url)
        local = endpoint.hostname in {"localhost", "127.0.0.1", "::1"} and not endpoint.username
        if endpoint.scheme != "https" and not (local and endpoint.scheme == "http"):
            raise ValueError("Remote model endpoints require HTTPS")
        self.timeout = timeout

    def complete(self, messages, tools=None, *, max_tokens=None):
        limit = {"max_tokens": max_tokens} if max_tokens else {}
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps({**limit, "model": self.name, "messages": messages, **({"tools": tools} if tools else {})}).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(req, timeout=self.timeout) as resp:
            body = json.load(resp)
        usage = body.get("usage") or {}
        message = body["choices"][0]["message"]
        calls = []
        for call in message.get("tool_calls") or []:
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
            except ValueError:
                continue
            calls.append({"id": call.get("id", ""), "name": call["function"]["name"], "args": args})
        return {
            "tool_calls": calls,
            "text": message.get("content") or "",
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
        }
