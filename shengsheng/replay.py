"""Validate recorded turns, including tool continuations, without contacting a provider."""
import json

from .assembler import SCRIPT, LiveView, assemble, context_hash
from .body import canonical, sha256
from .codex import codex_prompt
from .kernel import offered_tools
from .paper import replay_paper

ACTOR = "replay"


def _receipts(kernel):
    return {e["data"]["call_id"]: e["data"].get("receipt") for e in kernel.events.read(ACTOR)
            if e["type"] in ("model_request", "model_response", "process", "world_fetch", "favorite", "facts", "world_signal", "studio_seal")}


def _verify_request(body, name, receipts, artifacts=None):
    try:
        if not (entry := body.read_json(f"calls/requests/{name}.json", ACTOR)) or sha256(canonical(entry)) != receipts.get(name): return False
        hashes = [entry["request"], *entry.get("tool_reads", {}).values(), *entry.get("files", {}).values()]
        if any(sha256(body.blob_get(d, ACTOR)) != d for d in hashes if d): return False
        if entry.get("kind") in ("world_fetch", "favorite", "facts", "world_signal", "process", "studio_seal") and artifacts is not None:
            if entry["request"]: artifacts[entry["path"]] = body.blob_get(entry["request"], ACTOR)
            else: artifacts.pop(entry["path"], None)
        return True
    except (OSError, KeyError, ValueError, TypeError): return False


def replay_call(kernel, call_id, receipts=None, pending=None):
    manifest = (body := kernel.body).read_json(f"calls/{call_id}.json", ACTOR)
    if receipts is None: receipts = _receipts(kernel) if kernel.events.verify(ACTOR) else {}
    authenticated, steps = sha256(canonical(manifest)) == receipts.get(call_id), [step["id"] for step in manifest.get("steps", [])]
    if pending is not None:
        pending.difference_update([call_id, *steps])
        if not authenticated: raise ValueError("unverified manifest")
    snap = manifest if authenticated else dict(manifest, assembly_fault=None, script_output=None, context_hash=None)
    view = LiveView(body, kernel.events, manifest["trigger"], snap)
    stored = [dict(role=s["role"], content=json.loads(c) if s.get("multimodal") else c)
              for s in manifest["segments"] for c in (body.blob_get(s["sha256"], ACTOR).decode(),)]
    tools = manifest["tools"] if authenticated and view.trigger.get("habitat") and not view.trigger.get("studio") else offered_tools(view)
    derived, segments = assemble(*kernel.rules.load(manifest["rules_version"], ACTOR), view, tools)
    if "paper" in manifest:
        derived, segments = replay_paper(body, manifest, derived, segments, tools)
    driver, timeout = manifest.get("driver_input"), (view.assembly_fault or "").startswith("timeout:")
    blobs = [view.script_output, manifest.get("response"), *view.files.values()]
    valid = authenticated and (all(sha256(body.blob_get(d, ACTOR)) == d for d in blobs if d) and segments == manifest["segments"]
        and context_hash(derived) == manifest["context_hash"] and (not manifest["script_sha256"] or manifest["script_sha256"] == view.files.get(SCRIPT))
        and manifest.get("assembly_timed_out", timeout) == timeout and tools == manifest.get("tools")
        and (not driver or body.blob_get(driver, ACTOR).decode() == codex_prompt(derived, None if "paper" in manifest else tools))
        and all(_verify_request(body, name, receipts) for name in steps))
    return dict(call_id=call_id, rules_version=manifest["rules_version"], messages=derived,
                stored_ok=context_hash(stored) == manifest["context_hash"], derived_ok=bool(valid))


def replay_all(kernel, artifacts=None):
    receipts = _receipts(kernel) if (chain := kernel.events.verify(ACTOR)) else {}
    calls = [rel.split("/")[-1][:-5] for rel in kernel.body.glob("calls/*.json")]
    failed, pending, restored = [], set(receipts), {}
    for name in calls:
        try:
            if (result := replay_call(kernel, name, receipts, pending))["stored_ok"] and result["derived_ok"]: continue
        except (OSError, KeyError, ValueError, TypeError): pass
        failed.append(name)
    failed.extend(n for n in receipts if n in pending and not _verify_request(kernel.body, n, receipts, restored))
    failed.extend(path for path, value in restored.items() if path.startswith(("data/authors/", "world/")) and (not kernel.body.exists(path) or kernel.body.read(path, ACTOR) != value))
    if artifacts is not None and chain and not failed: artifacts.update(restored)
    return dict(calls=len(calls), failed=failed, log_chain_ok=chain)
