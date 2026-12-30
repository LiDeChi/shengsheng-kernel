"""Deterministic local test provider. Never selected for non-inference commands."""
from shengsheng.body import canonical, sha256


class EchoModel:
    name = "echo"

    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        self.last = messages
        chars = sum(len(m["content"]) for m in messages)
        text = f"echo:{sha256(canonical(messages))[:12]}"
        return dict(text=text, prompt_tokens=chars // 4, completion_tokens=len(text) // 4, tool_calls=[])
