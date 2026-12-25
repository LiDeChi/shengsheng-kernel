"""Model backends share the Desk's final text, deferred calls and usage envelope."""

import asyncio
import json
import os
from typing import Annotated
from urllib.parse import urlsplit

import httpx
import pydantic_ai
from openai import AsyncOpenAI
from pydantic import Field
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, ModelRetry, RunContext
from pydantic_ai.messages import ImageUrl, ModelRequest, ModelResponse, SystemPromptPart, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import ExternalToolset
from pydantic_ai.usage import RunUsage, UsageLimits
from tiktoken import get_encoding

from .body import BodyError, canonical, sha256
from .pulse import SPEC

INPUT_LIMIT = SPEC["metrics"]["runtime.dry_wake_pct"]["turn_token_cap"]
BODY_TOOL_NAME = "body_write_or_evolve"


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


def _message(message):
    role, content = message["role"], message["content"]
    if role == "assistant":
        return ModelResponse(parts=[TextPart(content)])
    if role == "system":
        return ModelRequest(parts=[SystemPromptPart(content)])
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
    """Pydantic AI tool runs against a configured OpenAI-compatible endpoint."""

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

    async def run(self, messages, tools=None, *, read=None, evolve=None, record=None, max_tokens=None):
        pydantic_ai.BANNER_ENABLED = False
        async def outgoing(request):
            payload = json.loads(request.content)
            if count_prompt(payload["messages"], payload.get("tools")) > INPUT_LIMIT:
                raise ValueError("input exceeds local token ceiling")
            if record:
                record(dict(phase="request", request=payload))

        async def incoming(response):
            if response.is_success:
                await response.aread()
                usage = response.json().get("usage") or {}
                if record:
                    record(dict(phase="response", prompt_tokens=usage.get("prompt_tokens", 0),
                                completion_tokens=usage.get("completion_tokens", 0)))

        functions = [tool["function"] for tool in tools or []]
        external = [ToolDefinition(name=f["name"], parameters_json_schema=f.get("parameters", {}),
                                   description=f.get("description")) for f in functions if f["name"] != BODY_TOOL_NAME]
        hooks = dict(request=[outgoing], response=[incoming])
        async with httpx.AsyncClient(follow_redirects=False, event_hooks=hooks, timeout=self.timeout) as http:
            sdk = AsyncOpenAI(base_url=self.base_url, api_key=self.api_key, http_client=http, max_retries=0)
            agent = Agent(OpenAIChatModel(self.name, provider=OpenAIProvider(openai_client=sdk)),
                          toolsets=[ExternalToolset(external)] if external else [],
                          output_type=[str, DeferredToolRequests] if external else str)
            if evolve and any(f["name"] == BODY_TOOL_NAME for f in functions):
                @agent.tool(sequential=True)
                def body_write_or_evolve(ctx: RunContext, writes: dict[str, str] | None = None,
                                         next_timer_s: Annotated[int, Field(ge=0, le=86400)] | None = None,
                                         expectation: dict[str, str] | None = None) -> str:
                    """Stage note or script writes under data/ or index/ and schedule a wake."""
                    action = dict(writes=writes or {}, next_timer_s=next_timer_s, expectation=expectation)
                    try:
                        evolve(action)
                    except (BodyError, ValueError) as error:
                        raise ModelRetry(str(error)) from error
                    return "Staged for commit after this turn."

                @agent.tool(sequential=True)
                def body_read(ctx: RunContext, path: str) -> str | None:
                    """Read an existing note under data/ or index/."""
                    try:
                        return read(path) if read else None
                    except (BodyError, ValueError) as error:
                        raise ModelRetry(str(error)) from error
            token_limit = max_tokens or self.max_tokens
            history = [_message(m) for m in messages]
            usage, pending, calls, internal = RunUsage(), None, [], []
            limits = UsageLimits(request_limit=4, per_request_input_tokens_limit=INPUT_LIMIT)
            while True:
                result = await agent.run(message_history=history, deferred_tool_results=pending,
                                         model_settings={"max_tokens": token_limit} if token_limit is not None else {},
                                         usage_limits=limits, usage=usage)
                output = result.output
                internal.extend(dict(id=p.tool_call_id, name=p.tool_name, args=p.args_as_dict())
                                for message in result.new_messages() if isinstance(message, ModelResponse)
                                for p in message.parts if isinstance(p, ToolCallPart)
                                and p.tool_name in (BODY_TOOL_NAME, "body_read"))
                if isinstance(output, str):
                    text = output
                    break
                calls.extend(dict(id=c.tool_call_id, name=c.tool_name, args=c.args_as_dict()) for c in output.calls)
                text = "\n".join(p.content for p in result.response.parts if isinstance(p, TextPart))
                if text.strip() or not internal:
                    break
                # A mixed turn can pause immediately after a private tool. Confirm
                # only that the UI calls were queued, never that the UI ran them.
                history = result.all_messages()
                pending = DeferredToolResults(calls={c.tool_call_id: "Queued for Freestyle after this turn."
                                                      for c in output.calls})
        if not text.strip() and (internal or not calls):
            raise ValueError("Empty model reply")
        return dict(text=text, tool_calls=calls, internal_calls=internal,
                    prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens)
