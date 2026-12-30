"""Normalize synchronous and cancellable model drivers. No body or account access."""
import asyncio
from functools import cache
from importlib import import_module
from threading import Thread


def legacy_exports(module, *allowed):
    """Keep historical imports lazy. Replay never needs to load a live provider."""
    def resolve(name):
        if name.startswith("__") or allowed and name not in allowed:
            raise AttributeError(name)
        return getattr(import_module(module), name)
    return resolve


@cache
def _loop():
    loop = asyncio.new_event_loop()
    Thread(target=loop.run_forever, daemon=True, name="shengsheng-model").start()
    return loop


def usage(row):
    return {key: row[key] for key in ("prompt_tokens", "completion_tokens")}


def prepare(model, messages, tools, *, paired, delegate, dialogue, record, read, evolve, autonomous=False):
    """Give the host a blocking result function and an optional cancellation handle."""
    run = getattr(model, "run", None)
    options = {"autonomous": True} if autonomous and getattr(model, "supports_wake_context", False) else {}
    if run and (paired or not getattr(model, "cli", False)) and not delegate:
        if dialogue is True or dialogue == "controls" and getattr(model, "supports_controls", False):
            options["dialogue"] = dialogue
        operation = run(messages, tools, read=read, evolve=evolve, record=record, **options)
        future = asyncio.run_coroutine_threadsafe(operation, _loop())
        return future.result, future.cancel

    def complete():
        if delegate:
            record(dict(phase="request", request=dict(messages=messages, tools=tools)))
        result = model.complete(messages, tools, **options) if tools else model.complete(messages, **options)
        if delegate:
            record(dict(phase="response", **usage(result)))
        return result

    return complete, getattr(model, "cancel", None)
