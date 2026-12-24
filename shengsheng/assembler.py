"""Builds a model context from rules and a view of the body, and records where every part came from.

The same code runs live (LiveView) and in replay (FrozenView), so a recorded call can be re-derived.
"""

import json

from .body import canonical, sha256
from .rules import resolve

ACTOR = "assembler"


class LiveView:
    """Reads the body as it is now, bounded by the log and ledger positions at the start of assembly."""

    def __init__(self, body, events, trigger):
        self.body = body
        self.trigger = trigger
        self.log_seq = events.seq
        self.ledger_seq = body.ledger_seq
        self._events = events
        self.files = {}

    def file(self, rel):
        if not self.body.exists(rel):
            self.files[rel] = None
            return None
        data = self.body.read(rel, ACTOR)
        self.files[rel] = self.body.blob_put(data, ACTOR)
        return data

    def events(self):
        return self._events.read(ACTOR, upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


class FrozenView:
    """Serves exactly what a recorded call saw: files by content hash, log and ledger up to the recorded positions."""

    def __init__(self, body, events, manifest):
        self.body = body
        self.trigger = manifest["trigger"]
        self.log_seq = manifest["log_seq"]
        self.ledger_seq = manifest["ledger_seq"]
        self._events = events
        self._recorded = manifest["files"]
        self.files = {}

    def file(self, rel):
        digest = self._recorded[rel]
        self.files[rel] = digest
        return None if digest is None else self.body.blob_get(digest, "replay")

    def events(self):
        return self._events.read("replay", upto=self.log_seq)

    def ledger(self):
        return self.body.ledger_rows(upto=self.ledger_seq)


def _file(step, view):
    data = view.file(step["path"])
    text = "" if data is None else data.decode("utf-8", errors="replace")
    return text, [{"address": f"file:{step['path']}", "sha256": view.files[step["path"]]}]


def _delivered_history(events):
    # Assembly ends inside the current wake, before its response exists.
    delivered = set()
    current = None
    for event in events:
        if event["type"] == "wake":
            current = event["seq"]
        elif event["type"] == "model_response":
            delivered.add(current)
    delivered.add(current)
    return [event for event in events
            if event["type"] != "wake" or event["seq"] in delivered]


def _log_tail(step, view):
    events = view.events()
    if view.trigger.get("delivered_history"):
        events = _delivered_history(events)
    # Inbox events describe arrivals. Only the wake contains the dispatched prefix.
    if view.trigger.get("history_from_wakes"):
        events = [e for e in events if e["type"] != "user_message"]
    types = step.get("types")
    if types and "user_message" in types and view.trigger.get("project_inbox"):
        projected = []
        for event in events:
            if event["type"] == "wake":
                for reason in event["data"]["reasons"]:
                    if reason.get("kind") == "inbox" and "text" in reason:
                        projected.append({**event, "type": "user_message", "data": reason})
            projected.append(event)
        events = projected
    if types:
        events = [e for e in events if e["type"] in types]
    events = events[-step["n"]:] if step["n"] else []
    text = "\n".join(f"[{e['seq']} {e['type']}] {json.dumps(e['data'], ensure_ascii=False, sort_keys=True)}" for e in events)
    if "history_chars" in view.trigger:
        text = text[-view.trigger["history_chars"]:]
    span = f"{events[0]['seq']}-{events[-1]['seq']}" if events else "empty"
    return text, [{"address": f"log:events#{span}", "sha256": sha256(text.encode())}]


def _ledger_summary(step, view):
    totals = {}
    for row in view.ledger():
        t = totals.setdefault(row["op"], {"count": 0, "bytes": 0, "tokens": 0})
        t["count"] += 1
        t["bytes"] += row.get("bytes", 0)
        t["tokens"] += row.get("prompt_tokens", 0) + row.get("completion_tokens", 0)
    text = json.dumps(totals, sort_keys=True)
    return text, [{"address": f"ledger:costs#1-{view.ledger_seq}", "sha256": sha256(text.encode())}]


def _trigger(step, view):
    text = json.dumps(view.trigger, ensure_ascii=False, sort_keys=True)
    return text, [{"address": "trigger", "sha256": sha256(text.encode())}]


SOURCES = {"file": _file, "log_tail": _log_tail, "ledger_summary": _ledger_summary, "trigger": _trigger}


def assemble(assembly, params, view):
    """Returns (messages, segments). Segments say which rule step and which addresses produced each message."""
    messages, segments = [], []
    for raw in assembly["steps"]:
        step = {k: resolve(v, params) for k, v in raw.items()}
        text, sources = SOURCES[step["source"]](step, view)
        if step.get("label"):
            text = f"## {step['label']}\n{text}"
        role = step.get("role", "user")
        messages.append({"role": role, "content": text})
        segments.append({"id": step["id"], "role": role, "sha256": sha256(text.encode()), "sources": sources})
    return messages, segments


def context_hash(messages):
    return sha256(canonical(messages))
