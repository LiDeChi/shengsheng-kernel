"""Validate recorded turns, including tool continuations, without contacting a provider."""
import json

from .assembler import LiveView, SCRIPT, assemble, context_hash
from .body import BodyError, canonical, sha256
from .codex import codex_prompt
from .kernel import offered_tools

ACTOR = "replay"


ARTIFACTS = {"process", "world_fetch", "favorite", "facts", "world_signal", "studio_seal"}


def _receipts(kernel):
    events = kernel.events.verified(ACTOR)
    if events is None: return None
    return {e["data"]["call_id"]: e["data"].get("receipt") for e in events
            if e["type"] in ("model_request", "model_response") or e["type"] in ARTIFACTS}


def _verify_request(body, name, receipts, artifacts=None):
    try:
        if not (entry := body.read_json(f"calls/requests/{name}.json", ACTOR)) or sha256(canonical(entry)) != receipts.get(name): return False
        hashes = [entry["request"], *entry.get("tool_reads", {}).values(), *entry.get("files", {}).values()]
        if any(sha256(body.blob_get(d, ACTOR)) != d for d in hashes if d): return False
        if entry.get("kind") in ARTIFACTS and artifacts is not None:
            if entry["request"]: artifacts[entry["path"]] = body.blob_get(entry["request"], ACTOR)
            else: artifacts.pop(entry["path"], None)
        return True
    except (BodyError, OSError, KeyError, ValueError, TypeError): return False


def replay_call(kernel, call_id, receipts=None, pending=None):
    body = kernel.body
    manifest = body.read_json(f"calls/{call_id}.json", ACTOR)
    if receipts is None: receipts = _receipts(kernel) or {}
    authenticated = sha256(canonical(manifest)) == receipts.get(call_id)
    steps = [step["id"] for step in manifest.get("steps", [])]
    if pending is not None: pending.difference_update([call_id, *steps])
    snap = manifest if authenticated else dict(manifest, assembly_fault=None, script_output=None, step_runs={}, context_hash=None)
    view = LiveView(body, kernel.events, manifest["trigger"], snap)
    stored = []
    for segment in manifest["segments"]:
        content = body.blob_get(segment["sha256"], ACTOR).decode()
        stored.append(dict(role=segment["role"], content=json.loads(content) if segment.get("multimodal") else content))
    tools = offered_tools(view)
    derived, segments = assemble(*kernel.rules.load(manifest["rules_version"], ACTOR), view, tools)
    driver = manifest.get("driver_input")
    timeout = (view.assembly_fault or "").startswith("timeout:")
    blobs = [view.script_output, manifest.get("response"), *view.files.values()] if view.modern else []
    valid = (authenticated or "body_tool" not in manifest["trigger"]) and (
        all(sha256(body.blob_get(d, ACTOR)) == d for d in blobs if d) and
        segments == manifest["segments"] and context_hash(derived) == manifest["context_hash"]
        and (manifest.get("script_sha256", view.files.get(SCRIPT)) == view.script_sha256)
        and manifest.get("assembly_timed_out", timeout) == timeout and tools == manifest.get("tools")
        and (not driver or body.blob_get(driver, ACTOR).decode() ==
             codex_prompt(derived, tools, autonomous=manifest.get("autonomous", False)))
        and all(_verify_request(body, name, receipts) for name in steps))
    return dict(call_id=call_id, rules_version=manifest["rules_version"], messages=derived,
                stored_ok=context_hash(stored) == manifest["context_hash"], derived_ok=bool(valid))


def replay_all(kernel, artifacts=None):
    verified = _receipts(kernel)
    chain, receipts = verified is not None, verified or {}
    calls = [rel.split("/")[-1][:-5] for rel in kernel.body.glob("calls/*.json")]
    failed, pending, restored = [], set(receipts), {}
    for name in calls:
        try:
            if (result := replay_call(kernel, name, receipts, pending))["stored_ok"] and result["derived_ok"]: continue
        except (BodyError, OSError, KeyError, ValueError, TypeError): pass
        failed.append(name)
    failed.extend(n for n in receipts if n in pending and not _verify_request(kernel.body, n, receipts, restored))
    failed.extend(path for path, value in restored.items() if path.startswith(("data/authors/", "world/")) and (not kernel.body.exists(path) or kernel.body.read(path, ACTOR) != value))
    if artifacts is not None and chain and not failed: artifacts.update(restored)
    return dict(calls=len(calls), failed=failed, log_chain_ok=chain)
