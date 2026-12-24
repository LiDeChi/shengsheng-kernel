"""Append-only, hash-chained event log: the agent's history."""

import json

from .body import canonical, count_lines, sha256

LOG = "log/events.jsonl"
GENESIS = "0" * 64


class EventLog:
    def __init__(self, body):
        self.body = body
        p = body.path(LOG)
        self._seq = count_lines(p)
        self._last = GENESIS
        if self._seq:
            self._last = json.loads(p.read_bytes().splitlines()[-1])["hash"]

    @property
    def seq(self):
        return self._seq

    def append(self, kind, data, actor):
        self._seq += 1
        event = {"seq": self._seq, "ts": self.body.clock(), "type": kind, "data": data, "prev": self._last}
        event["hash"] = sha256(canonical(event))
        self._last = event["hash"]
        self.body.append(LOG, canonical(event) + b"\n", actor)
        return event

    def read(self, actor, upto=None):
        if not self.body.exists(LOG):
            return []
        events = [json.loads(line) for line in self.body.read(LOG, actor).splitlines() if line]
        return events if upto is None else [e for e in events if e["seq"] <= upto]

    def verify(self, actor):
        prev = GENESIS
        for n, event in enumerate(self.read(actor), 1):
            body = {k: v for k, v in event.items() if k != "hash"}
            if event["seq"] != n or event["prev"] != prev or event["hash"] != sha256(canonical(body)):
                return False
            prev = event["hash"]
        return True
