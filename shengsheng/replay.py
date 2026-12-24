"""Rebuilds the context of recorded model calls from files alone and checks it against what was sent."""

from .assembler import FrozenView, assemble, context_hash

ACTOR = "replay"


def replay_call(kernel, call_id):
    body = kernel.body
    manifest = body.read_json(f"calls/{call_id}.json", ACTOR)
    stored = [{"role": s["role"], "content": body.blob_get(s["sha256"], ACTOR).decode()} for s in manifest["segments"]]
    assembly, params = kernel.rules.load(manifest["rules_version"], ACTOR)
    derived, _ = assemble(assembly, params, FrozenView(body, kernel.events, manifest))
    return {
        "call_id": call_id,
        "rules_version": manifest["rules_version"],
        "stored_ok": context_hash(stored) == manifest["context_hash"],
        "derived_ok": context_hash(derived) == manifest["context_hash"],
        "messages": derived,
    }


def replay_all(kernel):
    ids = [rel.split("/")[-1][:-5] for rel in kernel.body.glob("calls/*.json")]
    results = [replay_call(kernel, call_id) for call_id in ids]
    failed = [r["call_id"] for r in results if not (r["stored_ok"] and r["derived_ok"])]
    return {"calls": len(results), "failed": failed, "log_chain_ok": kernel.events.verify(ACTOR)}
