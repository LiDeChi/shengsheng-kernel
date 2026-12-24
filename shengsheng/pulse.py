# Pulse inputs are metric maps, with numeric or {value, culprits} entries.
import json
import math
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "metrics/spec.json").read_text())


def pulse_payload(root):
    path = Path(root) / ".telemetry/pulse_history.jsonl"
    history = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return dict(spec=SPEC, latest=history[-1] if history else {}, history=history)


def deviation(name, samples):
    policy = SPEC["trend_policy"]
    rule = SPEC["metrics"][name]
    sign = 1 if rule["dir"] == "low" else -1
    values = list(samples.values())
    value = values[-1]
    window = values[-policy["window_runs"]:]
    slope = statistics.linear_regression(range(len(window)), window).slope if len(window) > 1 else 0
    gap = sign * (rule["red"] - value)
    margin = 100 * gap / (rule["red"] or 1)
    eta = max(0, gap / (sign * slope)) if sign * slope > 0 else None
    start = len(values) - 1
    while start and sign * (values[start] - values[start - 1]) > 0:
        start -= 1
    worsening = len(values) - 1 - start >= policy["min_monotonic_steps"]
    status = "NEAR_LIMIT" if margin <= 20 and not (rule["green"] == rule["red"] == 0 and gap >= 0) else "GREEN"
    if worsening and eta is not None and eta <= policy["eta_warn_runs"]:
        status = "TREND_DRIFT"
    return dict(status="RED_BREACH" if gap < 0 else status, headroom_pct=margin, slope_5=slope, eta_runs=eta,
                inflection_version=list(samples)[start] if worsening else None)


def record(root, git_sha, measurements, **metadata):
    directory = Path(root) / ".telemetry"
    directory.mkdir(exist_ok=True)
    inputs = {}
    for path in sorted((directory / "inputs").glob("*.json")):
        for name, reading in json.loads(path.read_text()).items():
            item = reading if isinstance(reading, dict) else dict(value=reading)
            inputs[name] = dict(item, culprits=item.get("culprits") or [f"{path}#{name}"])
    rows = {}
    history = pulse_payload(root)["history"]
    version = git_sha or metadata["rules_version"]
    for name in SPEC["metrics"]:
        item = measurements.get(name, inputs.get(name))
        item = item if isinstance(item, dict) else dict(value=item)
        value = item.get("value")
        if type(value) not in (int, float) or not math.isfinite(value):
            rows[name] = dict(status="MISSING", value=None, culprits=[], headroom_pct=None,
                              slope_5=None, eta_runs=None, inflection_version=None)
            continue
        samples = {version: value}
        for past in reversed(history):
            previous = past["metrics"][name]["value"]
            if previous is not None:
                samples.setdefault(past.get("git_sha") or past.get("rules_version"), previous)
        rows[name] = dict(value=value, culprits=item.get("culprits") or [f"{version}#{name}"],
                          **deviation(name, dict(reversed(samples.items()))))
    latest = dict(git_sha=git_sha, metrics=rows, **metadata)
    line = json.dumps(latest, ensure_ascii=False, allow_nan=False) + "\n"
    with (directory / "pulse_history.jsonl").open("a") as stream:
        stream.write(line)
    (directory / "deviation_latest.json").write_text(line)
    return latest


def format_agent_pulse(latest):
    metrics = latest.get("metrics", {})
    statuses = [row["status"] for row in metrics.values()]
    missing = len(SPEC["metrics"]) - len(metrics) + statuses.count("MISSING")
    lines = [f"GREEN {statuses.count('GREEN')} MISSING {missing}"]
    if latest.get("gate_failed"):
        lines.append(f"GATE FAILED net={latest['net_loc']} outside={latest['out_of_scope']} frozen={latest['frozen_changes']}")
    for name, row in metrics.items():
        if row["status"] in ("RED_BREACH", "TREND_DRIFT", "NEAR_LIMIT"):
            lines.append(f"{name} {row['status']} {row['value']} slope_5={row['slope_5']:.4g} "
                         f"eta={row['eta_runs']} inflection_version={row['inflection_version']} {row['culprits']}")
    return "\n".join(lines)


if __name__ == "__main__":
    payload = pulse_payload(Path.cwd())
    print(format_agent_pulse(payload["latest"]) if "--agent" in sys.argv else json.dumps(payload))
