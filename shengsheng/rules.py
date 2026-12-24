"""Versioned context-assembly rules. Mechanism (assembly.json) and values (params.json) are separate files."""

import json

from .body import KERNEL, BodyError

HEAD = "rules/HEAD"
STATE = "rules/state.json"
SOURCES = {
    "file": {"path"},
    "log_tail": {"n"},
    "ledger_summary": set(),
    "trigger": set(),
    "json_field": {"path", "field"},
    "channels": {"path", "rules"},
}
CHANNELS = ("history", "memory", "workspace", "environment", "interactions", "component", "tools")
CHANNEL_FIELDS = {
    "capture": ("on", "off"),
    "delivery": ("full", "brief", "count", "off"),
    "order": ("newest", "oldest"),
    "placement": ("first", "last"),
    "window": 64,
    "minimum": 100,
    "weight": 100,
    "budget": 20000,
}
ROLES = {"system", "user"}


class RuleError(Exception):
    pass


def resolve(value, params):
    if isinstance(value, str) and value.startswith("$"):
        if value[1:] not in params:
            raise RuleError(f"unknown param {value}")
        return params[value[1:]]
    if isinstance(value, list):
        return [resolve(v, params) for v in value]
    return value


def validate_channel(rule):
    if not isinstance(rule, dict) or rule.keys() != CHANNEL_FIELDS.keys():
        raise RuleError(f"a channel rule needs exactly {sorted(CHANNEL_FIELDS)}")
    for field, allowed in CHANNEL_FIELDS.items():
        value = rule[field]
        if isinstance(allowed, tuple):
            ok = value in allowed
        else:
            ok = type(value) is int and 0 <= value <= allowed
        if not ok:
            raise RuleError(f"channel field {field}: bad value {value!r}")


def validate(assembly, params):
    if not isinstance(params, dict):
        raise RuleError("params must be an object")
    if "channels" in params:
        if not isinstance(params["channels"], dict) or set(params["channels"]) != set(CHANNELS):
            raise RuleError("desk settings need all seven channels")
        for rule in params["channels"].values():
            validate_channel(rule)
    steps = assembly.get("steps") if isinstance(assembly, dict) else None
    if not isinstance(steps, list) or not steps:
        raise RuleError("assembly needs a non-empty steps list")
    seen = set()
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("id"), str) or step["id"] in seen:
            raise RuleError("each step needs a unique string id")
        seen.add(step["id"])
        source = step.get("source")
        if source not in SOURCES:
            raise RuleError(f"step {step['id']}: unknown source {source!r}")
        missing = SOURCES[source] - step.keys()
        if missing:
            raise RuleError(f"step {step['id']}: missing {sorted(missing)}")
        if step.get("role", "user") not in ROLES:
            raise RuleError(f"step {step['id']}: bad role")
        resolved = {k: resolve(v, params) for k, v in step.items()}
        if source == "log_tail" and not (isinstance(resolved["n"], int) and resolved["n"] >= 0):
            raise RuleError(f"step {step['id']}: n must be a non-negative integer")
        if source == "channels":
            if not isinstance(resolved["rules"], dict) or not resolved["rules"]:
                raise RuleError(f"step {step['id']}: rules must be a non-empty object")
            for rule in resolved["rules"].values():
                validate_channel(rule)
        if source in ("file", "json_field", "channels") and not isinstance(resolved["path"], str):
            raise RuleError(f"step {step['id']}: path must be a string")


class Rules:
    def __init__(self, body, events):
        self.body = body
        self.events = events

    def head(self, actor):
        return self.body.read(HEAD, actor).decode().strip()

    def load(self, version, actor):
        base = f"rules/versions/{version}"
        return (json.loads(self.body.read(f"{base}/assembly.json", actor)),
                json.loads(self.body.read(f"{base}/params.json", actor)))

    def state(self, actor):
        return self.body.read_json(STATE, actor, default={"prev": None, "probation": 0})

    def commit(self, assembly, params, actor, probation=0):
        """Validate and store a new immutable version, then point HEAD at it."""
        validate(assembly, params)
        prev = self.head(actor) if self.body.exists(HEAD) else None
        version = f"{len(self.body.glob('rules/versions/*/assembly.json')) + 1:04d}"
        self.body.write_json(f"rules/versions/{version}/assembly.json", assembly, KERNEL)
        self.body.write_json(f"rules/versions/{version}/params.json", params, KERNEL)
        self.body.write(HEAD, version.encode(), KERNEL)
        self.body.write_json(STATE, {"prev": prev, "probation": probation if prev else 0}, KERNEL)
        self.events.append("rule_change", {"version": version, "prev": prev}, actor)
        return version

    def set_param(self, name, value, actor, probation=0):
        assembly, params = self.load(self.head(actor), actor)
        return self.commit(assembly, {**params, name: value}, actor, probation)

    def checkout(self, version, actor, reason):
        """Point HEAD back at an existing version. Versions are never deleted."""
        if not self.body.exists(f"rules/versions/{version}/assembly.json"):
            raise BodyError(f"no rule version {version}")
        current = self.head(actor)
        self.body.write(HEAD, version.encode(), KERNEL)
        self.body.write_json(STATE, {"prev": None, "probation": 0}, KERNEL)
        self.events.append("rule_rollback", {"from": current, "to": version, "reason": reason}, actor)
        return version

    def rollback(self, actor, reason):
        state = self.state(actor)
        if not state["prev"]:
            raise BodyError("no previous rule version to roll back to")
        bad = self.head(actor)
        self.body.write(HEAD, state["prev"].encode(), KERNEL)
        self.body.write_json(STATE, {"prev": None, "probation": 0}, KERNEL)
        self.events.append("rule_rollback", {"from": bad, "to": state["prev"], "reason": reason}, actor)
        return state["prev"]

    def survived(self, actor):
        state = self.state(actor)
        if state["probation"] > 0:
            state["probation"] -= 1
            if state["probation"] == 0:
                state["prev"] = None
            self.body.write_json(STATE, state, KERNEL)
