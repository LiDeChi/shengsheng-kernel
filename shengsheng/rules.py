"""Versioned context-assembly rules. Mechanism (assembly.json) and values (params.json) are separate files."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError, validators

from .body import KERNEL, BodyError

HEAD = "rules/HEAD"
SCHEMA = json.loads(Path(__file__).with_name("assembly.schema.json").read_text())
CHANNELS = tuple(SCHEMA["properties"]["channels"]["required"])
# JSON Schema permits 1.0 as an integer. Channel windows must support Python slicing.
types = Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, v: type(v) is int)
validator = validators.extend(Draft202012Validator, type_checker=types)(SCHEMA)


class RuleError(ValueError):
    pass


def resolve(value, params):
    if isinstance(value, list):
        return [resolve(v, params) for v in value]
    if isinstance(value, str) and value.startswith("$"):
        if value[1:] not in params:
            raise RuleError(f"unknown param {value}")
        return params[value[1:]]
    return value


def resolved_steps(assembly, params):
    return [{k: resolve(v, params) for k, v in step.items()} for step in assembly["steps"]]


def validate(assembly, params):
    try:
        if not isinstance(params, dict) or not isinstance(assembly["steps"], list):
            raise RuleError("expected params and steps")
        steps = resolved_steps(assembly, params)
        validator.validate(dict(params, steps=steps))
        if len({step["id"] for step in steps}) != len(steps):
            raise RuleError("duplicate step")
    except (AttributeError, KeyError, TypeError, ValidationError) as exc:
        raise RuleError(str(exc)) from exc


class Rules:
    def __init__(self, body, events):
        self.body, self.events = body, events

    def head(self, actor):
        return self.body.read(HEAD, actor).decode().strip()

    def load(self, version, actor):
        return tuple(self.body.read_json(f"rules/versions/{version}/{name}.json", actor)
                     for name in ("assembly", "params"))

    def commit(self, assembly, params, actor, probation=0):
        """Validate and store a new immutable version, then point HEAD at it."""
        validate(assembly, params)
        prev = self.head(actor) if self.body.exists(HEAD) else None
        version = f"{len(self.body.glob('rules/versions/*/assembly.json')) + 1:04d}"
        for name, value in (("assembly", assembly), ("params", params)):
            self.body.write_json(f"rules/versions/{version}/{name}.json", value, KERNEL)
        self.body.write(HEAD, version.encode(), KERNEL)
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
        self.events.append("rule_rollback", {"from": current, "to": version, "reason": reason}, actor)
        return version
