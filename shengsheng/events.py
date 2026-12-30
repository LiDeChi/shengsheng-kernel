"""Append-only, hash-chained event log: the agent's history."""

import json

from .body import KERNEL, canonical, json_rows, require, resolve_origin, sha256

LOG = "log/events.jsonl"
GENESIS = "0" * 64


class EventLog:
    def __init__(self, body):
        self.body = body
        raw = path.read_bytes() if (path := body.path(LOG)).exists() else b""
        self.seq = raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))
        self._last = json.loads(raw.removesuffix(b"\n").rsplit(b"\n", 1)[-1])["hash"] if raw else GENESIS

    def append(self, kind, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        event = {"seq": self.seq + 1, "ts": self.body.clock(), "type": kind,
                 "data": data, "prev": self._last, "origin": origin}
        event["hash"] = sha256(canonical(event))
        self.body.append(LOG, canonical(event) + b"\n", KERNEL)
        self.seq, self._last = event["seq"], event["hash"]
        return event

    def read(self, actor, upto=None):
        return json_rows(self.body.read(LOG, actor), upto) if self.body.exists(LOG) else []

    def verified(self, actor, *, error=None):
        """Use the same records for verification and recovery."""
        rows, prev = self.read(actor), GENESIS
        for n, event in enumerate(rows, 1):
            digest = event.pop("hash")
            if event["seq"] != n or event["prev"] != prev or digest != sha256(canonical(event)):
                require(error is None, error)
                return None
            event["hash"] = prev = digest
        return rows

    def verify(self, actor): return self.verified(actor) is not None

    def response(self, actor, event):
        # Only use records from verified(). A call file alone is not a receipt.
        if event["type"] != "model_response": return
        data = event["data"]
        call = self.body.read_json(f"calls/{data['call_id']}.json", actor)
        if call and sha256(canonical(call)) == data.get("receipt"): return call

    def responses(self, actor, *, quiet_only=False, newest=False):
        events = self.verified(actor) or ()
        rows = reversed(events) if newest else events
        return filter(None, (self.response(actor,e) for e in rows if not quiet_only or e["data"].get("quiet")))
