"""Versioned context-assembly rules. Mechanism (assembly.json) and values (params.json) are separate files."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError, validators
from bridges.desk_protocol import enabled

from .body import KERNEL, SHARE, require

HEAD = "rules/HEAD"
SCHEMA = json.loads(Path(__file__).with_name("assembly.schema.json").read_text())
CHANNELS = tuple(SCHEMA["properties"]["channels"]["required"])
# JSON Schema permits 1.0 as an integer. Channel windows must support Python slicing.
types = Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, v: type(v) is int)
validator = validators.extend(Draft202012Validator, type_checker=types)(SCHEMA)


class RuleError(ValueError): pass


def resolve(value, params):
    if isinstance(value, list): return [resolve(v, params) for v in value]
    if isinstance(value, str) and value.startswith("$"):
        require(value[1:] in params, f"unknown param {value}", RuleError)
        return params[value[1:]]
    return value


def resolved_steps(assembly, params):
    return [{k: resolve(v, params) for k, v in step.items()} for step in assembly["steps"]]


def validate(assembly, params):
    try:
        require(isinstance(params, dict) and isinstance(assembly["steps"], list), "expected params and steps", RuleError)
        steps = resolved_steps(assembly, params)
        validator.validate(dict(params, steps=steps))
        require(len({step["id"] for step in steps}) == len(steps), "duplicate step", RuleError)
    except (AttributeError, KeyError, TypeError, ValidationError) as exc:
        raise RuleError(str(exc)) from exc


class Rules:
    def __init__(self, body, events):
        self.body, self.events = body, events
        if body.exists(HEAD): self._access(self.load(self.head(KERNEL), KERNEL)[1])

    def _access(self, params):
        # The single writer changes the active revision under the same lock as signal dispatch.
        self.body.notes_allowed = enabled(params.get("channels", {}).get("memory", {}))

    def head(self, actor):
        return self.body.read(HEAD, actor).decode().strip()

    def activation(self):
        """A rollback has a new receipt even if it restores the same files."""
        log = self.events.verified(KERNEL, error="invalid rule history")
        return next(e["hash"] for e in reversed(log) if e["type"] in ("rule_change", "rule_rollback"))

    def load(self, version, actor):
        base = f"rules/versions/{version}/"
        return tuple(self.body.read_json(base + file, actor) for file in ("assembly.json", "params.json"))

    def _activate(self, version, params, actor, kind, event):
        if self.body.links.get(SHARE): self.body.bind(SHARE, {})
        self.body.write(HEAD, version.encode(), KERNEL)
        self._access(params)
        self.events.append(kind, event, actor)
        return version

    def commit(self, assembly, params, actor, probation=0):
        """Validate and store a new immutable version, then point HEAD at it."""
        validate(assembly, params)
        prev = self.head(actor) if self.body.exists(HEAD) else None
        version = f"{len(self.body.glob('rules/versions/*/assembly.json')) + 1:04d}"
        for name, value in (("assembly", assembly), ("params", params)):
            self.body.write_json(f"rules/versions/{version}/{name}.json", value, KERNEL)
        return self._activate(version, params, actor, "rule_change", dict(version=version, prev=prev))

    def set_param(self, name, value, actor, probation=0):
        assembly, params = self.load(self.head(actor), actor)
        return self.commit(assembly, {**params, name: value}, actor, probation)

    def checkout(self, version, actor, reason):
        """Point HEAD back at an existing version. Versions are never deleted."""
        require(self.body.exists(f"rules/versions/{version}/assembly.json"), f"no rule version {version}")
        event = {"from": self.head(actor), "to": version, "reason": reason}
        return self._activate(version, self.load(version, KERNEL)[1], actor, "rule_rollback", event)
