"""Token accounting for every model. The execution path loads no concrete backend."""
import json
from tiktoken import get_encoding

from metrics import SPEC

INPUT_LIMIT = SPEC["metrics"]["runtime.dry_wake_pct"]["turn_token_cap"]
BODY_TOOL_NAME = "body_write_or_evolve"


def count_prompt(messages, tools=None):
    # A data URI is transported as bytes but billed as an image, not as text.
    parts = [{**m, "content": [p for p in m["content"] if p.get("type") == "text"]}
             if isinstance(m.get("content"), list) else m for m in messages]
    text = json.dumps([parts, tools or []], ensure_ascii=False, separators=(",", ":"))
    return len(get_encoding("o200k_base").encode_ordinary(text))


def __getattr__(name):
    if name == "EchoModel":
        from bridges.echo import EchoModel
        return EchoModel
    if name == "OpenAICompatModel":
        from bridges.openai_model import OpenAICompatModel
        return OpenAICompatModel
    raise AttributeError(name)
