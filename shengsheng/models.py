"""Model backends share the Desk's final text, deferred calls and usage envelope."""

import asyncio, json, os
from urllib.parse import urlsplit

import httpx
import pydantic_ai
from openai import AsyncOpenAI
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import ImageUrl, ModelRequest, ModelResponse, SystemPromptPart, TextPart, TextPartDelta, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import ExternalToolset
from pydantic_ai.usage import RunUsage, UsageLimits
from pydantic_core import from_json
from tiktoken import get_encoding

from .body import canonical, sha256
from .pulse import SPEC

INPUT_LIMIT = SPEC["metrics"]["runtime.dry_wake_pct"]["turn_token_cap"]


class EchoModel:
    name = "echo"
    calls = 0

    def complete(self, messages, tools=None):
        self.calls += 1
        self.last = messages
        chars = sum(len(m["content"]) for m in messages)
        text = f"echo:{sha256(canonical(messages))[:12]}"
        return dict(text=text, prompt_tokens=chars // 4, completion_tokens=len(text) // 4, tool_calls=[])


def _message(message):
    role, content = message["role"], message["content"]
    if role == "assistant": return ModelResponse(parts=[TextPart(content)])
    if role == "system": return ModelRequest(parts=[SystemPromptPart(content)])
    if isinstance(content, list):
        content = [p["text"] if p["type"] == "text" else ImageUrl(url=p["image_url"]["url"]) for p in content]
    return ModelRequest(parts=[UserPromptPart(content)])


def count_prompt(messages, tools=None):
    # A data URI is transported as bytes but billed as an image, not as text.
    parts = [{**m, "content": [p for p in m["content"] if p.get("type") == "text"]}
             if isinstance(m.get("content"), list) else m for m in messages]
    text = json.dumps([parts, tools or []], ensure_ascii=False, separators=(",", ":"))
    return len(get_encoding("o200k_base").encode_ordinary(text))


class OpenAICompatModel:
    max_tokens = None

    def __init__(self, api_key=None, base_url=None, model=None, timeout=120):
        self.api_key = api_key or os.environ["SHENGSHENG_API_KEY"]
        self.base_url = (base_url or os.getenv("SHENGSHENG_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.name = model or os.environ["SHENGSHENG_MODEL"]
        endpoint = urlsplit(self.base_url)
        if endpoint.scheme != "https" and not (endpoint.scheme == "http" and endpoint.hostname in {"localhost", "127.0.0.1", "::1"} and not endpoint.username):
            raise ValueError("Remote model endpoints require HTTPS")
        self.timeout = timeout

    def complete(self, messages, tools=None, *, max_tokens=None):
        return asyncio.run(self.run(messages, tools, max_tokens=max_tokens))

    async def run(self, messages, tools=None, *, execute=None, record=None, delta=None, max_tokens=None, preview=None):
        pydantic_ai.BANNER_ENABLED = False

        async def outgoing(request):
            payload = json.loads(request.content)
            if count_prompt(payload["messages"], payload.get("tools")) > INPUT_LIMIT:
                raise ValueError("input exceeds local token ceiling")
            if record: record(payload)

        async def stream(ctx, events):
            chunks = {}
            async for event in events:
                part, change = getattr(event, "part", None), getattr(event, "delta", None)
                if preview:
                    # Only project complete, validated metadata. Never interpret partial HTML.
                    if event.event_kind == "part_start" and getattr(part, "tool_name", None) == "stage_work":
                        chunks[event.index] = part.args or ""
                    if event.event_kind == "part_delta" and event.index in chunks and isinstance(getattr(change,"args_delta",None), str):
                        raw = chunks[event.index] = chunks[event.index] + change.args_delta
                        if len(raw)>32768 or '"html"' in raw: del chunks[event.index]
                        if any(c in change.args_delta for c in ',]') and raw.lstrip().startswith('{'):
                            try: draft = from_json(raw, allow_partial=True)
                            except ValueError: continue
                            if draft.get("title") and draft.get("stageId"): await asyncio.to_thread(preview, draft)
                elif event.event_kind=="part_start" and isinstance(part, TextPart) and part.content: await asyncio.to_thread(delta, part.content)
                elif isinstance(change, TextPartDelta) and change.content_delta: await asyncio.to_thread(delta, change.content_delta)

        definitions = [ToolDefinition(name=f["name"], parameters_json_schema=f.get("parameters", {}),
                                      description=f.get("description")) for f in (t["function"] for t in tools or [])]
        async with httpx.AsyncClient(event_hooks=dict(request=[outgoing]), timeout=self.timeout) as http:
            sdk = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key, http_client=http, max_retries=0)
            agent = Agent(OpenAIChatModel(self.name, provider=OpenAIProvider(openai_client=sdk), profile={"openai_chat_send_back_thinking_parts": False} if os.getenv("SHENGSHENG_COMPACT_TOOLS")=="1" else None),
                          toolsets=[ExternalToolset(definitions)] if tools else [],
                          output_type=[str, DeferredToolRequests] if tools else str, retries=0)
            history, usage, pending, calls, internal = list(map(_message, messages)), RunUsage(), None, [], []
            limits = UsageLimits(request_limit=4, per_request_input_tokens_limit=INPUT_LIMIT)
            cap = max_tokens or self.max_tokens
            while True:
                before = usage.input_tokens, usage.output_tokens
                # Keep streamed first drafts. Collect a continuation after a tool result as one
                # complete batch so interleaved parallel calls cannot lose argument fragments.
                result = await agent.run(message_history=history, deferred_tool_results=pending, usage=usage,
                                         model_settings={"max_tokens": cap} if cap else {"parallel_tool_calls": True} if preview else None, usage_limits=limits,
                                         event_stream_handler=stream if delta or (preview and pending is None) else None)
                if record: record(None, usage.input_tokens - before[0], usage.output_tokens - before[1])
                if isinstance(result.output, str):
                    text = result.output
                    break
                text = "\n".join(p.content for p in result.response.parts if isinstance(p, TextPart))
                replies = {}
                for part in result.output.calls:
                    call = dict(id=part.tool_call_id, name=part.tool_name, args=part.args_as_dict())
                    if execute and call["name"] in execute:
                        internal.append(call)
                        replies[call["id"]] = await asyncio.to_thread(execute[call["name"]], **call["args"])
                    else:
                        calls.append(call)
                        replies[call["id"]] = "Queued for delivery."
                if (preview or text.strip()) and calls or not internal and not any(c["name"] == "upward_signal" for c in calls): break
                history, pending = result.all_messages(), DeferredToolResults(calls=replies)
        if not text.strip() and not calls: raise ValueError("Empty model reply")
        return dict(text=text, tool_calls=calls, internal_calls=internal,
                    prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens)
