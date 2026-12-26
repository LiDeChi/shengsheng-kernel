"""Local two-source reading probe for a dedicated, initialized growth body."""

import json
import re
from pathlib import Path

from shengsheng.assembler import file_counts
from shengsheng.kernel import GUARD, TRIGGERS
from shengsheng.process import Tools
from shengsheng.sandbox import SandboxFault

DEFAULT_PROJECT = "proj-default"
POLICY = "data/perception/policy.json"
ASSETS = Path(__file__).parent
AUDITOR = "perception-audit"


def _root(project):
    if project == "all" or not isinstance(project, str) or not re.fullmatch(r"[\w.-]{1,120}", project):
        raise ValueError("expected a Desk project id")
    return f"data/perception/p-{project}/"


def install(kernel, *, learn=True, retract=False):
    """Install once. Reopening the same body never reenables vetoed triggers or erases feedback."""
    if not kernel.evolve or not kernel.body.exists(GUARD):
        raise ValueError("initialize a Kernel with evolve=True first")
    if type(learn) is not bool or type(retract) is not bool:
        raise ValueError("learn and retract must be boolean")
    files = {str(p.relative_to(ASSETS)): p.read_text(encoding="utf-8")
             for p in (ASSETS / "data").rglob("*") if p.is_file()}
    files[POLICY] = json.dumps(dict(json.loads(files[POLICY]), learn=learn, retract=retract), ensure_ascii=False)
    body = kernel.body
    with kernel.lock:
        for path, source in files.items():
            if body.exists(path) and body.read(path, AUDITOR).decode() != source:
                raise ValueError(f"preserving existing {path}, use a dedicated body")
        missing = {path: source for path, source in files.items() if not body.exists(path)}
        if missing:
            kernel._evolve({"writes": missing}, "designer")


def job(project=DEFAULT_PROJECT):
    """Arguments for the mind's body_run_process tool after the gate has saved a window."""
    root = _root(project)
    return dict(template_path=root + "decision.js", params={}, output_path=root + "decision.json")


def inspect(kernel, project=DEFAULT_PROJECT):
    """Non-adopting view. 'issued' denotes a proposal, never proof of delivery or use."""
    root, body = _root(project), kernel.body
    with kernel.lock:
        policy = body.read_json(POLICY, AUDITOR)
        saved = body.read_json(root + "state.json", AUDITOR, policy["initial"])
        issued = body.read_json(root + "decision.json", AUDITOR, {}).get("issued")
        if issued and issued["id"] == (saved["pending"] or {}).get("id"):
            saved.update(pending=None, issued=issued)
        review = body.read_json(root + "review.json", AUDITOR, {})
        channels = review.get("channels", {"repeat": {"enabled": True}, "help": {"enabled": True}})
        return dict(saved, channels=channels, learn=policy["learn"])


def _process(kernel, template_path, params, output_path):
    """Only pure local JS here. On timeout Tools has not yet committed a process artifact."""
    try:
        return Tools(kernel).body_run_process(template_path, params, output_path)
    except SandboxFault as exc:
        if exc.kind != "timeout":
            raise
        kernel.events.append("perception_retry", {"template": template_path, "reason": str(exc)}, "mind")
        return Tools(kernel).body_run_process(template_path, params, output_path)


def _review(kernel, root, restoring=False, start=False):
    body = kernel.body
    if not body.exists(root + "state.json"):
        raise ValueError("no windows for this project")
    if not any(t["id"] == "on_signal" and t.get("enabled", True) for t in body.read_json(TRIGGERS, AUDITOR)):
        raise ValueError("cannot resume a globally vetoed probe")
    policy = body.read_json(POLICY, AUDITOR)
    if restoring and not policy["learn"]:
        raise ValueError("cannot change a frozen body")
    path = root + "review.json"
    reads = file_counts(body.ledger_rows()).get(root + "decision.json", {}).get("read", 0)
    params = dict(reads=reads, learn=int(policy["learn"]), minRejected=policy["minRejected"])
    if restoring:
        # Never schedule the restoration flag itself.
        _process(kernel, root + "review.js", dict(params, restore=1), path)
    params.update(interval_s=policy["reviewInterval"], start=int(start))
    _process(kernel, root + "review.js", params, path)
    return body.read_json(path, AUDITOR)


def review(kernel, project=DEFAULT_PROJECT):
    """Run an idle review now and schedule periodic zero-model reviews."""
    with kernel.lock:
        return _review(kernel, _root(project))


def restore(kernel, project=DEFAULT_PROJECT):
    """Reopen repeat proposals for future trials without discarding the user's corrections."""
    with kernel.lock:
        return _review(kernel, _root(project), restoring=True)


def decide(kernel, project=DEFAULT_PROJECT):
    """Called by the main model's complete() callback, outside the Desk lock."""
    root, body = _root(project), kernel.body
    with kernel.lock:
        if not body.exists(root + "state.json"):
            return {"action": "quiet", "reason": "no_observations"}
        triggers = {t["id"]: t for t in body.read_json(TRIGGERS, AUDITOR)}
        if not triggers.get("on_signal", {}).get("enabled", False):
            return {"action": "quiet", "reason": "veto"}
        if root + "review.json" not in triggers:
            review = _review(kernel, root, start=True)
        else:
            review = body.read_json(root + "review.json", AUDITOR)
        # Kernel.body_run_process takes the same non-recursive lock. Use its implementation
        # directly so issue + read is one atomic operation relative to Desk signals.
        request = job(project)
        request["params"]["enabled"] = int(review["channels"]["repeat"]["enabled"])
        path = _process(kernel, **request)
        decision = body.read_json(path, "mind")
        if decision["action"] == "compare":
            kernel._evolve(dict(
                writes={root + "adopted.json": json.dumps(decision["issued"])},
                expectation={"target": root + decision["id"],
                             "expected_signal": json.dumps(decision["expect"])}))
        return decision
