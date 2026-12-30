"""Normalize synchronous and cancellable model drivers. No body or account access."""
import asyncio
from functools import cache
from threading import Thread


@cache
def _loop():
    loop = asyncio.new_event_loop()
    Thread(target=loop.run_forever, daemon=True, name="shengsheng-model").start()
    return loop


def usage(row):
    return {key: row[key] for key in ("prompt_tokens", "completion_tokens")}


def prepare(model, messages, tools, *, paired, delegate, dialogue, record, read, evolve):
    """Give the host a blocking result function and an optional cancellation handle."""
    run = getattr(model, "run", None)
    if run and (paired or not getattr(model, "cli", False)) and not delegate:
        options = {"dialogue": True} if dialogue else {}
        operation = run(messages, tools, read=read, evolve=evolve, record=record, **options)
        future = asyncio.run_coroutine_threadsafe(operation, _loop())
        return future.result, future.cancel

    def complete():
        if delegate:
            record(dict(phase="request", request=dict(messages=messages, tools=tools)))
        result = model.complete(messages, tools) if tools else model.complete(messages)
        if delegate:
            record(dict(phase="response", **usage(result)))
        return result

    return complete, getattr(model, "cancel", None)
