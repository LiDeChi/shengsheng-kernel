"""User-controlled private material and separate, source-bound conversation decisions."""

import re
from bridges.listener import listen, experience_turn

from .body import canonical, sha256
from bridges.desk_protocol import RelationshipError, require, parse_change, edit, empty_entry, next_entry, _bounded, continuity

_ROOT = "desk/relationship"


def _path(project, subject=None):
    require(isinstance(project, str) and project not in ("all", ".", "..") and re.fullmatch(r"[\w.-]{1,120}", project))
    if subject is not None:
        return f"{_ROOT}/notes/{sha256(canonical([project,subject]))}.json"
    return f"{_ROOT}/{sha256(project.encode())}.json"


def _load(body, project, subject=None):
    initial = empty_entry() if subject else dict(v=1, revision=0, material="", correction="", edits="", quietUntil=0, withdrawn=False)
    return body.read_json(_path(project,subject), "desk", dict(state=initial, receipts={}))


def state(body, project):
    return _load(body, project)["state"]


def apply(body, project, request, subject=None):
    record = _load(body, project, subject)
    current, receipts = record["state"], record["receipts"]
    if subject and request["action"] == "read":
        return current
    key, base, change = edit(request) if subject else parse_change(project, request)
    digest = sha256(canonical([base, change]))
    if key in receipts:
        require(receipts[key] == digest, 409, "REQUEST_CONFLICT")
        return current
    require(current["revision"] == base, 409, "STALE_ENCOUNTER" if subject else "STALE_RELATIONSHIP")
    if change["kind"] == "ask":
        return current
    updated = next_entry(change, current, body.clock())
    receipts[key] = digest
    body.quiet_until = None
    body.write_json(_path(project,subject), dict(state=updated, receipts=receipts), "desk")
    return updated


def quiet(body, project=None):
    """Unscoped legacy reminders cannot reliably exclude a muted recipient."""
    # Only the paired host writes these records. Do not reread private text on every tick.
    if getattr(body, "quiet_until", None) is None:
        body.quiet_until = {p: body.read_json(p, "desk")["state"]["quietUntil"]
                            for p in body.glob(f"{_ROOT}/*.json")}
    until = (body.quiet_until.get(_path(project), 0) if isinstance(project, str) and project
             else max(body.quiet_until.values(), default=0))
    return max(until, chat_quiet_until(body, project)) > body.clock() * 1000


def chat_quiet_until(body, project):
    if not hasattr(body, "chat_pauses"):
        # Standalone tick/run does not open a Desk. Recover only confirmed quiet requests.
        from .events import EventLog
        body.chat_pauses = {call["trigger"]["reasons"][0]["project"]: call["continuity"]["quietUntil"]
                            for call in EventLog(body).responses("kernel", quiet_only=True)}
    pauses = body.chat_pauses
    return pauses.get(project, 0) if project else max(pauses.values(), default=0)


def active(current, revision):
    return type(revision) is int and revision > 0 and current["revision"] == revision and not current["withdrawn"]


def private_input(body, project, revision, question):
    record = _load(body, project)
    require(active(record["state"], revision), 409, "STALE_RELATIONSHIP")
    return dict(record["state"], question=question, previous=record.get("decision"))


def decision(body, project, revision):
    record = _load(body, project)
    return record.get("decision") if active(record["state"], revision) else None


def remember(body, project, revision, call_id, decision):
    record = _load(body, project)
    if not active(record["state"], revision):
        return False
    require(isinstance(decision, dict) and isinstance(call_id, str) and call_id)
    # Calls may be retried out of order. Keep only their IDs and the latest judgment.
    calls = record.setdefault("calls", [])
    if call_id in calls:
        return False
    calls.append(call_id)
    record["decision"] = decision
    body.write_json(_path(project), record, "desk")
    return True


# Ordinary chat uses authenticated call records, never the private panel's material.
DIALOGUE = "desk/relationship/dialogue"
POLICY = "data/dialogue.md"


def change(proposal, user, previous, call_id, timestamp):
    """Accept only grounded updates. A model interpretation never becomes a user quote."""
    from datetime import datetime, timedelta
    if not isinstance(proposal, dict):
        return
    quote = proposal.get("quote")
    result = continuity(proposal, previous, call_id) if _bounded(quote, 500) and quote in user else {}
    pause = proposal.get("quietQuote")
    if _bounded(pause, 200) and pause in user:
        tomorrow = datetime.fromtimestamp(timestamp).date() + timedelta(days=1)
        result.update(quietQuote=pause, quietUntil=int(datetime.combine(tomorrow, datetime.min.time()).timestamp() * 1000))
    return result or None
