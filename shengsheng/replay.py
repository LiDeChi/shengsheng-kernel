"""Rebuilds the context of recorded model calls from files alone and checks it against what was sent."""

import json

from .body import canonical, sha256
from .kernel import codex_prompt, offered_tools
from .assembler import SCRIPT, FrozenView, assemble, context_hash

ACTOR = "replay"


def replay_call(kernel, call_id, receipts=None):
    body = kernel.body
    manifest = body.read_json(f"calls/{call_id}.json", ACTOR)
    stored = []
    for segment in manifest["segments"]:
        content = body.blob_get(segment["sha256"], ACTOR).decode()
        if segment.get("multimodal"):
            content = json.loads(content)
        stored.append({"role": segment["role"], "content": content})
    assembly, params = kernel.rules.load(manifest["rules_version"], ACTOR)
    view = FrozenView(body, kernel.events, manifest)
    if "script_sha256" not in manifest:
        view.script_sha256 = manifest["files"].get(SCRIPT)
    derived, segments = assemble(assembly, params, view)
    script_ok = not view.script_sha256 or view.script_sha256 == segments[0]["sources"][0]["sha256"]
    tools = offered_tools(view)
    receipts = _receipts(kernel) if receipts is None else receipts
    receipt_ok = "body_tool" not in manifest["trigger"] or sha256(canonical(manifest)) == receipts.get(call_id)
    driver = manifest.get("driver_input")
    driver_ok = not driver or body.blob_get(driver, ACTOR).decode() == codex_prompt(derived, tools)
    return {
        "call_id": call_id,
        "rules_version": manifest["rules_version"],
        "stored_ok": context_hash(stored) == manifest["context_hash"],
        "derived_ok": (script_ok and context_hash(derived) == manifest["context_hash"] and segments == manifest["segments"]
                       and tools == manifest.get("tools") and driver_ok and receipt_ok),
        "messages": derived,
    }


def _receipts(kernel):
    return {e["data"]["call_id"]: e["data"].get("receipt") for e in kernel.events.read(ACTOR) if e["type"] == "model_response"}


def replay_all(kernel):
    receipts = _receipts(kernel)
    results = [replay_call(kernel, rel.split("/")[-1][:-5], receipts) for rel in kernel.body.glob("calls/*.json")]
    failed = [r["call_id"] for r in results if not (r["stored_ok"] and r["derived_ok"])]
    return {"calls": len(results), "failed": failed, "log_chain_ok": kernel.events.verify(ACTOR)}
