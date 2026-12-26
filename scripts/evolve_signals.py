"""Offline contrast for Desk signal projection rules. Run against a stopped paired body."""
import argparse
import csv
import io
import json
import os
import shutil
import subprocess
import tempfile
import sys
from collections import Counter
from pathlib import Path

from check_growth import static_checks
from shengsheng.body import KERNEL, canonical, sha256
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.sandbox import run_signal_script

ACTIVE = "data/habitat/signals.json"
CORE = {"attention_pin", "object_move", "param_change"}


def measure(freestyle, body, policy, replay, workspace):
    """Compare isolated copies. The live body stays stopped through both UI checks."""
    sys.path.insert(0, str(freestyle.resolve() / "qa"))
    from paired_desk_e2e import paired
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        copy = shutil.copytree(body.root, root / "body")
        # The paired server binds Desk to the real local workspace. Never
        # manufacture a replacement owner or carry account/session files.
        (root / "paper").mkdir()
        (root / "paper/local-workspace.json").write_bytes(workspace)
        clone = Kernel(copy, EchoModel())
        clone.body.write_json(ACTIVE, policy, KERNEL)
        if replay_all(clone) != replay:
            raise ValueError("candidate replay diverged")
        with paired(Path(__file__).resolve().parents[1], root, probe=False) as (page, _):
            origin = page.url
            page.close()
            local = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "CHROMIUM_PATH")
                     if k in os.environ}
            result = subprocess.run(["node", "qa/ui_coherence.mjs", origin], cwd=freestyle, timeout=150,
                                    capture_output=True, text=True, env=local)
        if json.loads((copy / ACTIVE).read_bytes()) != policy:
            raise ValueError("policy changed during contrast")
    report = json.loads(result.stdout.splitlines()[-1])
    if result.returncode and not report["failures"]:
        raise ValueError("UI probe failed")
    return {k: report[k] for k in ("scroll_drop_rate", "morph_drop_rate", "iframe_remounts", "focus_drift_px", "failures")}


def evolve(kernel, project, freestyle=None, contrast=False):
    body = kernel.body
    base = "desk/evolution/" + sha256(project.encode()) + "/"
    trials, lineage = base + "trials.jsonl", base + "lineage.csv"
    rows = [e for e in kernel.events.read(KERNEL) if e["type"] == "paper_signal" and e["data"]["project"] == project]
    before = body.read_json(ACTIVE, KERNEL)
    scope = ":" + project
    rules = before.get(scope, {})
    counts = Counter(r["data"]["reading"]["kind"] for r in rows)
    unknown = [k for k,n in counts.most_common() if k not in CORE and ":" + k not in rules and n >= 3]
    if not unknown:
        return {"decision": "no_candidate", "readings": len(rows)}
    kind = unknown[0]
    previous = canonical(before)
    parent = sha256(previous)
    start = base + "start/" + parent + ".json"
    if not body.exists(start):
        body.write(start, previous, KERNEL)
        body.path(start).chmod(0o444)
    if body.read(start, KERNEL) != previous or body.path(start).stat().st_mode & 0o222:
        raise ValueError("baseline changed")
    misses = [e for e in rows if e["data"]["reading"]["kind"] == kind]
    miss = misses[-1]["data"]["reading"]
    keys = Counter(k for e in misses for k in e["data"]["reading"]["payload"])
    near = min((e for e in rows if e["data"]["reading"]["kind"] in CORE), default=None,
               key=lambda e: (e["data"]["reading"]["target_id"] != miss["target_id"],
                              len(set(keys) ^ set(e["data"]["reading"]["payload"])),
                              abs(e["seq"] - misses[-1]["seq"])))
    # The candidate is declarative. A signal name never becomes executable code.
    candidate = {**before, scope: {**rules, ":" + kind: [k for k,_ in keys.most_common()]}}
    digest = sha256(canonical(candidate))
    path = base + "candidate/" + digest + ".json"

    def record(decision, **extra):
        item = dict(ts=body.clock(), parent=parent, sha=digest, kind=kind, decision=decision,
                    missing=misses[-1]["seq"], near_miss=near["seq"] if near else None, **extra)
        body.append(trials, canonical(item) + b"\n", KERNEL)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=["ts", "parent", "sha", "kind", "decision"], extrasaction="ignore")
        if not body.exists(lineage):
            writer.writeheader()
        writer.writerow(item)
        body.append(lineage, buf.getvalue().encode(), KERNEL)
        return item

    attempts = [json.loads(line) for line in body.read(trials,KERNEL).splitlines()] if body.exists(trials) else []
    prior = [r for r in attempts if r["parent"] == parent and r["kind"] == kind and r["decision"] != "candidate"]
    if len(prior) >= 2 and all(r["decision"] in {"no_gain","change_structure"} for r in prior[-2:]):
        return record("change_structure")
    body.write_json(path, candidate, KERNEL)
    if not contrast:
        return record("candidate")
    if near is None:
        return record("missing_contrast")

    def protected():
        assets = body.glob("data/collection/*.json") + ["data/habitat/residents.json", "wake/signal.json"]
        return {p: sha256(body.read(p,KERNEL)) for p in assets}

    initial = protected()
    if len(initial) < 3 or not any(e["data"]["reading"]["kind"] == "attention_pin" for e in rows):
        return record("missing_pin_or_collection")
    replay = replay_all(kernel)
    checks = static_checks()
    if (not replay["calls"] or replay["failed"] or not replay["log_chain_ok"] or checks["agent.kernel_loc"]>1800
            or checks["agent.hint_violations"] or checks["agent.mock_leak_rate"]):
        return record("blocked", replay=replay, checks=checks)
    script = body.read("data/on_signal.js", KERNEL).decode()
    read = lambda p: body.read(p,KERNEL)
    def project_reading(signal, ruleset):
        result = run_signal_script(script, signal, None, read, inputs={ACTIVE:canonical(ruleset).decode()})
        return json.loads(result["writes"]["data/habitat/focus.json"])

    proposed = body.read_json(path,KERNEL)
    if sha256(canonical(proposed)) != digest:
        return record("changed_candidate")
    # Merge duplicate selectors. Compare the simplified form with both original programs.
    simple = {**proposed,scope:{k:list(dict.fromkeys(v)) for k,v in proposed[scope].items() if v}}
    gain = 0
    for event in rows:
        signal = event["data"]
        old, new = (project_reading(signal, policy) for policy in (before, proposed))
        if new != project_reading(signal, simple):
            return record("simplification_failed")
        if signal["reading"]["kind"] != kind:
            if old != new:
                return record("regression", event=event["seq"])
            continue
        def coverage(state):
            try: return dict(json.loads(state["observation"])[2])
            except (ValueError, TypeError, IndexError): return {}
        if coverage(new) != signal["reading"]["payload"]:
            return record("lossy", event=event["seq"])
        gain += len(coverage(new)) - len(coverage(old))
    if gain <= 0:
        return record("no_gain")
    paper = body.root.parent / "paper/local-workspace.json"
    if not paper.is_file():
        return record("missing_workspace")
    workspace = paper.read_bytes()
    if json.loads(workspace)["instanceId"] != body.read_json("meta/mind.json", KERNEL).get("owner"):
        return record("workspace_mismatch")
    try:
        first = measure(freestyle, body, before, replay, workspace)
        second = measure(freestyle, body, simple, replay, workspace)
    except Exception as error:
        return record("contrast_failed", reason=type(error).__name__)
    if first["failures"] or second["failures"]:
        return record("contrast_failed", first=first, second=second)
    if (any(second[k] > first[k] for k in first if k != "failures") or protected() != initial
            or paper.read_bytes() != workspace or body.read_json(ACTIVE,KERNEL) != before):
        return record("regression", first=first, second=second)
    selected = base + "selected/" + sha256(canonical(simple)) + ".json"
    body.write_json(selected, simple, KERNEL)
    body.path(selected).chmod(0o444)
    body.write_json(ACTIVE, simple, KERNEL)
    return record("selected", selected=selected, gain=gain, first=first, second=second, replay=replay, checks=checks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("body",type=Path)
    parser.add_argument("--project",default="proj-default")
    parser.add_argument("--freestyle",type=Path,default=Path("../freestyle"))
    parser.add_argument("--contrast", action="store_true", help="launch both isolated paired UI checks and consider promotion")
    args = parser.parse_args()
    print(json.dumps(evolve(Kernel(args.body,EchoModel()),args.project,args.freestyle,args.contrast)))
