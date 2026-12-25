"""Append-only, hash-chained event log: the agent's history."""

import json

from .body import KERNEL, canonical, json_rows, resolve_origin, sha256

LOG = "log/events.jsonl"
GENESIS = "0" * 64


class EventLog:
    def __init__(self, body):
        self.body = body
        path = body.path(LOG)
        raw = path.read_bytes() if path.exists() else b""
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

    def verify(self, actor):
        prev = GENESIS
        for n, event in enumerate(self.read(actor), 1):
            digest = event.pop("hash")
            if event["seq"] != n or event["prev"] != prev or digest != sha256(canonical(event)):
                return False
            prev = digest
        return True
