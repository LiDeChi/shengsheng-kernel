"""Publish a verified Inspect arm to Pulse history and snapshot complete heldout arms."""
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from shengsheng.pulse import ROOT, SPEC, format_agent_pulse, pulse_payload, record


def publish(folder, arm, model, samples):
    expected = {sample.id for sample in samples}
    splits = {sample.metadata["split"] for sample in samples}
    heldout = {f"S{case}-heldout-{seed}-{arm}" for case in range(1, 5) for seed in range(5)}
    cohort = "heldout" if splits == {"heldout"} and expected == heldout and len(samples) == len(heldout) else "partial"
    results, values = {}, defaultdict(list)
    dry = wakes = requests = peak = 0
    for path in folder.glob("*/sample.json"):
        sample = json.loads(path.read_text())
        if sample["model"] != model or sample["evolve"] != (arm == "evolve"):
            continue
        name = f"{sample['name']}-{sample['split']}-{sample['seed']}-{arm}"
        if name not in expected or name in results:
            raise ValueError(f"Unexpected or duplicate sample {name}")
        run = path.parent
        metrics = json.loads((run / "metrics.json").read_text())
        for variant in ([run, run / "bare"] if sample["name"] == "S4" else [run]):
            replay = json.loads((variant / "replay.json").read_text())
            calls = sorted((variant / "calls").glob("*.json"))
            if not calls or replay != dict(calls=len(calls), failed=[], log_chain_ok=True):
                raise ValueError(f"Unverified sample {variant}")
            for call in calls:
                manifest = json.loads(call.read_text())
                steps = manifest["steps"]
                requests += len(steps)
                peak = max(peak, *(step["prompt_tokens"] for step in steps))
                wakes += 1
                text = (variant / "blobs" / manifest["response"]).read_text()
                dry += int(not text.strip() and not manifest["tool_calls"] and not manifest["internal_calls"])
        results[name] = dict(run=run.name, metrics=metrics)
        for key, reading in metrics.items():
            if key in SPEC["metrics"]:
                values[key].append(reading)
    if set(results) != expected:
        raise ValueError(f"Missing samples {expected - results.keys()}")
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    aggregate = {"runtime.brake_p99_ms": max, "content.causal_breaks": sum}
    readings = {k: aggregate.get(k, mean)(v) for k, v in values.items()}
    readings["runtime.dry_wake_pct"] = 100 * dry / wakes
    # Reuse only measurements made on this revision and explicitly recorded as local checks.
    for row in reversed(pulse_payload(Path.cwd())["history"]):
        if row.get("git_sha") == version and row.get("stage") == "runtime-checks":
            readings.update({k: row["metrics"][k] for k in ("agent.kernel_loc", "agent.mock_leak_rate",
                             "agent.hint_violations", "agent.rework_rounds", "ui.drop_and_drift",
                             "ui.style_escapes", "ui.size_anomalies")})
            break
    latest = record(Path.cwd(), version, readings, arm=arm, model=model, cohort=cohort,
                    wakes=wakes, requests=requests, max_prompt_tokens=peak, **{cohort: results})
    report = json.dumps(latest, ensure_ascii=False, indent=2) + "\n"
    (folder / f"{arm}-audit.json").write_text(report)
    if cohort == "heldout":
        slug = re.sub(r"[^a-zA-Z0-9_.-]", "_", model)
        runs = Path("metrics/runs")
        runs.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=runs) as staging:
            snapshot = Path(staging) / "result.json"
            snapshot.write_text(report)
            snapshot.replace(runs / f"{slug}-{arm}.json")
    (folder / f"{arm}-pulse.txt").write_text(format_agent_pulse(latest) + "\n")
