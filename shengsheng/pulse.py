# Pulse inputs are metric maps, with numeric or {value, culprits} entries.
import json, math, statistics, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "metrics/spec.json").read_text())
MISSING = dict(status="MISSING", value=None, culprits=[], headroom_pct=None,
               slope_5=None, eta_runs=None, inflection_version=None)


def pulse_payload(root):
    path = Path(root) / "metrics/pulse_history.jsonl"
    history = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return dict(spec=SPEC, latest=history[-1] if history else {}, history=history)


def deviation(name, samples):
    policy, rule = SPEC["trend_policy"], SPEC["metrics"][name]
    sign = 1 if rule["dir"] == "low" else -1
    values = list(samples.values())
    window = values[-policy["window_runs"]:]
    slope = statistics.linear_regression(range(len(window)), window).slope if len(window) > 1 else 0
    gap = sign * (rule["red"] - values[-1])
    margin = 100 * gap / (rule["red"] or 1)
    eta = max(0, gap / (sign * slope)) if sign * slope > 0 else None
    start = len(values) - 1
    while start and sign * (values[start] - values[start - 1]) > 0:
        start -= 1
    worsening = len(values) - 1 - start >= policy["min_monotonic_steps"]
    status = "NEAR_LIMIT" if margin <= 20 and not (rule["green"] == rule["red"] and gap >= 0) else "GREEN"
    if worsening and eta is not None and eta <= policy["eta_warn_runs"]:
        status = "TREND_DRIFT"
    return dict(status="RED_BREACH" if gap < 0 else status, headroom_pct=margin, slope_5=slope, eta_runs=eta,
                inflection_version=list(samples)[start] if worsening else None)


def record(root, git_sha, measurements, **metadata):
    directory = Path(root) / ".telemetry"
    directory.mkdir(exist_ok=True)
    rows, version = {}, git_sha or metadata["rules_version"]
    history = [past for past in reversed(pulse_payload(root)["history"])
               if all(past.get(k) == metadata.get(k) for k in ("arm", "model"))
               and past.get("cohort", "heldout") == metadata.get("cohort", "heldout")]
    readings = {name: (path.relative_to(root), item) for path in sorted((directory / "inputs").glob("*.json"))
                for name, item in json.loads(path.read_text()).items()}
    readings.update({name: (version, item) for name, item in measurements.items()})
    for name in SPEC["metrics"]:
        source, item = readings.get(name, (version, None))
        item = item if isinstance(item, dict) else dict(value=item)
        value = item.get("value")
        if type(value) not in (int, float) or not math.isfinite(value):
            rows[name] = dict(MISSING, culprits=[])
            continue
        samples = {version: value}
        for past in history:
            previous = past["metrics"].get(name, {}).get("value")
            if previous is not None:
                samples.setdefault(past.get("git_sha") or past.get("rules_version"), previous)
        rows[name] = dict(value=value, culprits=item.get("culprits") or [f"{source}#{name}"],
                          **deviation(name, dict(reversed(samples.items()))))
    latest = dict(git_sha=git_sha, metrics=rows, **metadata)
    line = json.dumps(latest, ensure_ascii=False, allow_nan=False) + "\n"
    (Path(root) / "metrics").mkdir(exist_ok=True)
    with (Path(root) / "metrics/pulse_history.jsonl").open("a") as stream:
        stream.write(line)
    (directory / "deviation_latest.json").write_text(line)
    return latest


def format_agent_pulse(latest):
    metrics = {k: latest.get("metrics", {}).get(k, MISSING) for k in SPEC["metrics"]}
    statuses = [row["status"] for row in metrics.values()]
    lines = [f"GREEN {statuses.count('GREEN')} MISSING {statuses.count('MISSING')}"]
    if "busy_409_pct" in latest:
        lines.append(f"busy_409={latest['busy_409_pct']}% requests={latest['desk_turns']}")
    if latest.get("gate_failed"):
        lines.append(f"GATE FAILED net={latest['net_loc']} outside={latest['out_of_scope']} frozen={latest['frozen_changes']}")
    for name, row in metrics.items():
        slope = row["slope_5"]
        trend = f"{slope:.4g}" if slope is not None else "n/a"
        line = f"{name} {row['status']} {row['value']} slope_5={trend} eta={row['eta_runs']}"
        if row["status"] not in ("GREEN", "MISSING"):
            line += f" inflection_version={row['inflection_version']} {row['culprits']}"
        lines.append(line)
    return "\n".join(lines)


def print_pulse(root, agent):
    payload = pulse_payload(root)
    latest = payload["latest"]
    payload["culprits"] = {k: v["culprits"] for k, v in latest.get("metrics", {}).items() if v["culprits"]}
    print(format_agent_pulse(latest) if agent else json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    print_pulse(Path.cwd(), "--agent" in sys.argv)
