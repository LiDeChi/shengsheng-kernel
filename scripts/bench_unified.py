"""Measure real QuickJS projections against an increasing durable history (no model calls)."""
import argparse
import json
import tempfile
from collections import defaultdict
from pathlib import Path
from statistics import median

from shengsheng.assembler import LiveView, ledger_totals
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.sandbox import run_assemble_script


def measure(root, rounds):
    kernel = Kernel(root, EchoModel(), evolve=True)
    kernel.init()
    desk, body, project = Desk(kernel), kernel.body, "proj-default"
    desk.surface(project, dict(sessionId="sample", surfaceTools=[], desk=[dict(id="paper")]))
    world = Path(root)/"world"
    world.mkdir()
    scripts = {name: (body.path("data/habitat/deliver.js" if name=="deliver" else "data/"+name+".js")).read_bytes()
               for name in ("on_signal", "assemble", "deliver")}
    _, params = kernel.rules.load(kernel.rules.head("kernel"), "kernel")
    charges, offset, samples, chars = {}, 0, defaultdict(list), 0
    for version in range(1, rounds+1):
        text = json.dumps(dict(entity="project", status=str(version), revision=version))
        chars += len(text)
        (world/"track.json").write_text(text)
        mark = dict(trigger="world", kind="file_changed", address="file:world/track.json",
                    last_seq=body.ledger_seq, signal=dict(project=project))
        kernel.on_signal(mark, queue=False)
        if not kernel.signal_wake:
            raise RuntimeError(f"signal {version} not processed")
        rows, offset = body.since("ledger/costs.jsonl", offset)
        ledger_totals(rows, lambda row: row["op"], charges)
        trigger = dict(project=project, scope=project, unified=True, paper=True, surface="desk/surface.json",
                       ledger_summary=charges, reasons=[mark], dirty=[mark])
        view = LiveView(body, kernel.events, trigger)
        run_assemble_script(scripts["assemble"].decode(), trigger, view, params)
        state = desk.read("index/proj-default/world.json")
        args = dict(stageId="studio-app", intent="Inspect changes", title="Review", world=state)
        if not kernel.publish(project, str(version), [dict(name="stage_work", args=args, status="done")],
                              requested=False, origin="env"):
            raise RuntimeError(f"delivery {version} failed")
    # One final audit of the complete log, outside the measurement loop.
    for row in body.ledger_rows():
        if row["op"] == "sandbox":
            key = next(name for name, code in scripts.items() if len(code)==row["bytes"])
            samples[key].append(row)
    result = dict(rounds=rounds, input_chars=chars, outbox=len(desk.batches[project]),
                  versions=len(list((Path(root)/"index/proj-default/facts/project").glob("status.json*"))))
    for key, rows in samples.items():
        times = [r["wall_ms"] for r in rows]
        completed = [r["wall_ms"] for r in rows if not r["failed"]]
        result[key] = dict(calls=len(rows), failures=sum(r["failed"] for r in rows),
                           peak_ms=max(times), median_ms=median(times), cpu_peak_ms=max(r.get("cpu_ms",0) for r in rows),
                           p99_ms=sorted(times)[int(.99 * len(times))],
                           milestones_ms={i:completed[i-1] for i in (1,10,100,1000,rounds) if i<=len(completed)})
    print(json.dumps(result, indent=2))
    return result["versions"]==result["outbox"]==rounds and all(
        len(samples[name])==rounds and not result[name]["failures"] and result[name]["peak_ms"]<10 for name in scripts)


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=1000)
    with tempfile.TemporaryDirectory() as root:
        raise SystemExit(0 if measure(root, parser.parse_args().rounds) else 1)
