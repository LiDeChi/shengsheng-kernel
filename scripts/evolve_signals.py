"""Compare a sealed trajectory in a disposable copy. Use --archive baseline or S3 with --contrast."""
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
from contextlib import redirect_stdout
from pathlib import Path

from check_growth import static_checks
from scripts.verify_archive import SAMPLES, check_inputs, sample, verify_archive
from shengsheng.body import KERNEL, canonical, sha256
from shengsheng.kernel import Kernel, DEFAULTS
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from shengsheng.sandbox import run_signal_script, SandboxFault

ACTIVE = "data/habitat/signals.json"
CORE = {"attention_pin", "object_move", "param_change"}
PERFORMANCE = ("scroll_drop_rate", "morph_drop_rate", "iframe_remounts", "focus_drift_px")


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
        studio = body.root.parent / "paper/studio"
        if studio.is_dir():
            shutil.copytree(studio, root / "paper/studio")
        clone = Kernel(copy, EchoModel())
        clone.body.write_json(ACTIVE, policy, KERNEL)
        if replay_all(clone) != replay:
            raise ValueError("candidate replay diverged")
        with redirect_stdout(sys.stderr), paired(Path(__file__).resolve().parents[1], root, probe=True) as (page, _):
            origin = page.url
            page.close()
            local = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "CHROMIUM_PATH")
                     if k in os.environ}
            result = subprocess.run(["node", "qa/ui_coherence.mjs", origin], cwd=freestyle, timeout=150,
                                    capture_output=True, text=True, env=local)
        if json.loads((copy / ACTIVE).read_bytes()) != policy:
            raise ValueError("policy changed during contrast")
    if not result.stdout.strip():
        print(result.stderr[-1600:], file=sys.stderr)
        raise ValueError("UI probe returned no report")
    report = json.loads(result.stdout.splitlines()[-1])
    if result.returncode and not report["failures"]:
        raise ValueError("UI probe failed")
    subject = "studio" if studio.is_dir() and report.get("studio") else "actor"
    if not report.get(subject):
        raise ValueError("paired work unavailable")
    detail = {k:v for k,v in report[subject].items() if k != "styles"}
    return {**{k:report[k] for k in PERFORMANCE}, "failures":report["failures"], subject:detail,
            "focus":report.get("focus"), "scroll":report.get("scroll_samples"), "morph":report.get("morph_samples")}


def history(kernel, project):
    """Play the recorded projection inputs in log order, including lock changes."""
    favorites = {}
    for event in kernel.events.read(KERNEL):
        data, kind = event["data"], event["type"]
        if kind == "favorite":
            receipt = kernel.body.read_json(f"calls/requests/{data['call_id']}.json", KERNEL)
            path, digest = receipt["path"], receipt["request"]
            if digest:
                obj = favorites[path] = json.loads(kernel.body.blob_get(digest, KERNEL))
            else:
                obj = favorites.pop(path, {})
            data = dict(project=obj.get("projectId"), favorite=dict(path=path, enabled=bool(digest),
                        stageId=obj.get("stageId") or obj.get("object_id")))
        elif kind not in ("paper_signal", "desk_signal"):
            continue
        if data.get("project") == project:
            yield event["seq"], data


def projection(body, script, ruleset):
    """A private state and write overlay per policy. Never write trial effects into the user's body."""
    inputs = {p: body.read(p,KERNEL).decode() for p in DEFAULTS["local_inputs"] if body.exists(p)}
    inputs[ACTIVE] = canonical(ruleset).decode()
    inputs["data/habitat/focus.json"] = "{}"
    state = None

    def read(path):
        body.private(path)
        return body.read(path,KERNEL) if body.exists(path) else None

    def step(signal):
        nonlocal state
        reading = signal.get("reading", {})
        if reading.get("kind") in ("param_change","object_move"):
            path = f"data/souls/{signal['project']}/{reading['target_id']}.json"
            if path not in inputs and body.exists(path):
                inputs[path] = body.read(path,KERNEL).decode()
        try:
            result = run_signal_script(script, signal, state, read, inputs=inputs)
        except SandboxFault as exc:
            if exc.kind != "timeout":
                raise
            result = run_signal_script(script, signal, state, read, inputs=inputs)
        state = result["state"]
        inputs.update(result["writes"])
        return result

    return step


def invariant(result, project, kind):
    # The richer observation and this kind's candidate counter are the only expected differences.
    writes = dict(result["writes"])
    writes.pop("data/habitat/focus.json")
    writes.pop(f"data/habitat/{project}/candidate/{kind}.json", None)
    state = dict(result["state"]["p:"+project])
    state["unknown"] = {k:v for k,v in state.get("unknown",{}).items() if k != ":"+kind}
    state["focus"] = {k:v for k,v in state["focus"].items() if k != "observation"}
    return dict(result, writes=writes, state=state)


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
        assets = body.glob("data/collection/*.json") + body.glob("data/souls/*/*.json") + ["data/habitat/residents.json", "wake/signal.json"]
        return {p: sha256(body.read(p,KERNEL)) for p in assets}

    initial = protected()
    if not body.glob("data/collection/*.json") or not any(e["data"]["reading"]["kind"] == "attention_pin" for e in rows):
        return record("missing_pin_or_collection")
    replay = replay_all(kernel)
    checks = static_checks()
    if (not replay["calls"] or replay["failed"] or not replay["log_chain_ok"] or checks["agent.kernel_loc"]>1750
            or checks["agent.hint_violations"] or checks["agent.mock_leak_rate"]):
        return record("blocked", replay=replay, checks=checks)
    script = body.read("data/on_signal.js", KERNEL).decode()
    proposed = body.read_json(path,KERNEL)
    if sha256(canonical(proposed)) != digest:
        return record("changed_candidate")
    # Merge duplicate selectors. Compare the simplified form with both original programs.
    simple = {**proposed,scope:{k:list(dict.fromkeys(v)) for k,v in proposed[scope].items() if v}}
    baseline, trial, compact = (projection(body,script,policy) for policy in (before,proposed,simple))
    gain = samples = 0
    previous_pair = (None, None)
    for seq, signal in history(kernel, project):
        samples += 1
        old, new = baseline(signal), trial(signal)
        if new != compact(signal):
            return record("simplification_failed", event=seq)
        if invariant(old,project,kind) != invariant(new,project,kind):
            return record("regression", event=seq)
        pair = tuple(r["state"]["p:"+project]["focus"].get("observation") for r in (old,new))
        reading = signal.get("reading",{})
        if pair != previous_pair:
            if reading.get("kind") == kind:
                def coverage(value):
                    try: return dict(json.loads(value)[2])
                    except (ValueError, TypeError, IndexError): return {}
                if coverage(pair[1]) != reading["payload"]:
                    return record("lossy", event=seq)
                gain += len(coverage(pair[1])) - len(coverage(pair[0]))
            elif pair[0] != pair[1]:
                return record("regression", event=seq)
        previous_pair = pair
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
        return record("contrast_failed", reason=type(error).__name__, samples=samples, gain=gain, replay=replay)
    if first["failures"] or second["failures"]:
        return record("contrast_failed", first=first, second=second, samples=samples, gain=gain, replay=replay)
    if (any(second[k] > first[k] for k in PERFORMANCE) or protected() != initial
            or paper.read_bytes() != workspace or body.read_json(ACTIVE,KERNEL) != before):
        return record("regression", first=first, second=second)
    selected = base + "selected/" + sha256(canonical(simple)) + ".json"
    if not body.exists(selected):
        body.write_json(selected, simple, KERNEL)
        body.path(selected).chmod(0o444)
    if body.read_json(selected,KERNEL) != simple or body.path(selected).stat().st_mode & 0o222:
        return record("changed_selection")
    body.write_json(ACTIVE, simple, KERNEL)
    return record("selected", selected=selected, samples=samples, gain=gain,
                  selectors_before=sum(map(len,proposed[scope].values())),
                  selectors_after=sum(map(len,simple[scope].values())), protected_files=len(initial), first=first, second=second, replay=replay, checks=checks)


def run(args):
    data = verify_archive()
    if not args.contrast:
        return evolve(Kernel(args.body, EchoModel()), args.project, args.freestyle)

    name, steps, expected, files = sample(data, args.archive, args.body, args.project)
    if args.body:
        check_inputs(args.body.parent, files)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        for rel, content in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        check_inputs(root, files)
        kernel = Kernel(root / "body", EchoModel())
        result = evolve(kernel, args.project, args.freestyle, contrast=True)
        after = replay_all(kernel)
        final = files.copy()
        if result["decision"] == "selected":
            final["body/" + ACTIVE] = kernel.body.path(result["selected"]).read_bytes()
        check_inputs(root, final, after=True)
        if args.body:
            check_inputs(args.body.parent, files)
        verify_archive()
        result.update(archive=name, replay_after=after)
        if result["decision"] == "selected":
            if result["samples"] != steps or result["replay"] != expected or after != expected:
                raise ValueError("Step count or replay differs from sealed baseline")
            result["status"] = "contrast_ok"
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("body", type=Path, nargs="?", help="stopped body, pristine for --contrast")
    source.add_argument("--archive", choices=SAMPLES, help="run --contrast on a temporary sealed copy")
    parser.add_argument("--project",default="proj-default")
    parser.add_argument("--freestyle",type=Path,default=Path("../freestyle"))
    parser.add_argument("--contrast", action="store_true", help="launch both isolated paired UI checks and consider promotion")
    args = parser.parse_args()
    if args.archive and not args.contrast:
        parser.error("--archive requires --contrast")
    if args.contrast and args.body and args.body.name != "body":
        parser.error("a paired archive must have sibling body/ and paper/ directories")
    report = run(args)
    print(json.dumps(report))
    if args.contrast and report.get("status") != "contrast_ok":
        sys.exit(1)
