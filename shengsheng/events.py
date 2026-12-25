"""Append-only, hash-chained event log: the agent's history."""

import json

from .body import KERNEL, canonical, count_lines, json_rows, resolve_origin, sha256

LOG = "log/events.jsonl"
GENESIS = "0" * 64


class EventLog:
    def __init__(self, body):
        self.body = body
        p = body.path(LOG)
        self._seq = count_lines(p)
        self._last = json.loads(p.read_bytes().splitlines()[-1])["hash"] if self._seq else GENESIS

    @property
    def seq(self):
        return self._seq

    def append(self, kind, data, actor, origin=None):
        origin = resolve_origin(actor, origin)
        event = {"seq": self._seq + 1, "ts": self.body.clock(), "type": kind,
                 "data": data, "prev": self._last, "origin": origin}
        event["hash"] = sha256(canonical(event))
        self.body.append(LOG, canonical(event) + b"\n", KERNEL)
        self._seq, self._last = event["seq"], event["hash"]
        return event

    def read(self, actor, upto=None):
        return json_rows(self.body.read(LOG, actor), upto) if self.body.exists(LOG) else []

    def verify(self, actor):
        prev = GENESIS
        for n, event in enumerate(self.read(actor), 1):
            body = {k: v for k, v in event.items() if k != "hash"}
            if event["seq"] != n or event["prev"] != prev or event["hash"] != sha256(canonical(body)):
                return False
            prev = event["hash"]
        return True
