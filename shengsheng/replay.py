"""Rebuilds the context of recorded model calls from files alone and checks it against what was sent."""

import json

from .assembler import FrozenView, assemble, context_hash

ACTOR = "replay"


def replay_call(kernel, call_id):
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
    derived, segments = assemble(assembly, params, view)
    tools = None
    if view.desk:
        tools = json.loads(view.file("desk/current.json")).get("surfaceTools") or None
    driver_ok = True
    if "driver_input" in manifest:
        from .codex import codex_prompt
        driver_ok = body.blob_get(manifest["driver_input"], ACTOR).decode() == codex_prompt(derived, tools)
    return {
        "call_id": call_id,
        "rules_version": manifest["rules_version"],
        "stored_ok": context_hash(stored) == manifest["context_hash"],
        "derived_ok": (context_hash(derived) == manifest["context_hash"] and segments == manifest["segments"]
                       and tools == manifest.get("tools") and driver_ok),
        "messages": derived,
    }


def replay_all(kernel):
    ids = [rel.split("/")[-1][:-5] for rel in kernel.body.glob("calls/*.json")]
    results = [replay_call(kernel, call_id) for call_id in ids]
    failed = [r["call_id"] for r in results if not (r["stored_ok"] and r["derived_ok"])]
    return {"calls": len(results), "failed": failed, "log_chain_ok": kernel.events.verify(ACTOR)}
