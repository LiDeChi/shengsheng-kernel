# Pulse inputs are metric maps, with numeric or {value, culprits} entries.
import json, math, statistics, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "metrics/spec.json").read_text())
MISSING = dict(status="MISSING", value=None, culprits=[], headroom_pct=None, slope_5=None, eta_runs=None, inflection_version=None)


def _finite(item):
    v = item.get("value") if isinstance(item, dict) else item
    return v if type(v) in (int, float) and math.isfinite(v) else None


def pulse_payload(root):
    history = [json.loads(line) for line in p.read_text().splitlines()] if (p := Path(root) / "metrics/pulse_history.jsonl").exists() else []
    return dict(spec=SPEC, latest=history[-1] if history else {}, history=history)


def deviation(name, samples):
    policy, rule, values = SPEC["trend_policy"], SPEC["metrics"][name], list(samples.values())
    sign, window = (1 if rule["dir"] == "low" else -1), values[-policy["window_runs"]:]
    slope = statistics.linear_regression(range(len(window)), window).slope if len(window) > 1 else 0
    gap, start = sign * (rule["red"] - values[-1]), len(values) - 1
    margin, eta = 100 * gap / (rule["red"] or 1), max(0, gap / (sign * slope)) if sign * slope > 0 else None
    while start and sign * (values[start] - values[start - 1]) > 0: start -= 1
    worsening = len(values) - 1 - start >= policy["min_monotonic_steps"]
    status = "RED_BREACH" if gap < 0 else "TREND_DRIFT" if worsening and eta is not None and eta <= policy["eta_warn_runs"] else (
        "NEAR_LIMIT" if margin <= 20 and not (rule["green"] == rule["red"] and gap >= 0) else "GREEN")
    return dict(status=status, headroom_pct=margin, slope_5=slope, eta_runs=eta, inflection_version=list(samples)[start] if worsening else None)


def record(root, git_sha, measurements, **metadata):
    root, rows, version = Path(root), {}, git_sha or metadata["rules_version"]
    (telemetry := root / ".telemetry").mkdir(exist_ok=True)
    history = [p for p in reversed(pulse_payload(root)["history"])
               if all(p.get(k) == metadata.get(k) for k in ("arm", "model")) and p.get("cohort", "heldout") == metadata.get("cohort", "heldout")]
    readings = {k: (p.relative_to(root), v) for p in sorted((telemetry / "inputs").glob("*.json")) for k, v in json.loads(p.read_text()).items()}
    readings.update({k: (version, v) for k, v in measurements.items()})
    for name in SPEC["metrics"]:
        source, item = readings.get(name, (version, None))
        if (value := _finite(item)) is None:
            rows[name] = dict(MISSING, culprits=[])
            continue
        samples = {version: value}
        for past in history:
            if (prev := _finite(past["metrics"].get(name))) is not None: samples.setdefault(past.get("git_sha") or past.get("rules_version"), prev)
        culprits = item.get("culprits") if isinstance(item, dict) else None
        rows[name] = dict(value=value, culprits=culprits or [f"{source}#{name}"], **deviation(name, dict(reversed(samples.items()))))
    latest = dict(git_sha=git_sha, metrics=rows, **metadata)
    line = json.dumps(latest, ensure_ascii=False, allow_nan=False) + "\n"
    (root / "metrics").mkdir(exist_ok=True)
    with (root / "metrics/pulse_history.jsonl").open("a") as stream: stream.write(line)
    (telemetry / "deviation_latest.json").write_text(line)
    return latest


def format_agent_pulse(latest):
    metrics = {k: latest.get("metrics", {}).get(k, MISSING) for k in SPEC["metrics"]}
    statuses = [row["status"] for row in metrics.values()]
    lines = [f"GREEN {statuses.count('GREEN')} MISSING {statuses.count('MISSING')}"]
    if "busy_409_pct" in latest: lines.append(f"busy_409={latest['busy_409_pct']}% requests={latest['desk_turns']}")
    if latest.get("gate_failed"): lines.append(f"GATE FAILED net={latest['net_loc']} outside={latest['out_of_scope']} frozen={latest['frozen_changes']}")
    for name, row in metrics.items():
        trend = "n/a" if row["slope_5"] is None else f"{row['slope_5']:.4g}"
        tail = f" inflection_version={row['inflection_version']} {row['culprits']}" if row["status"] not in ("GREEN", "MISSING") else ""
        lines.append(f"{name} {row['status']} {row['value']} slope_5={trend} eta={row['eta_runs']}{tail}")
    return "\n".join(lines)


def print_pulse(root, agent):
    payload = pulse_payload(root)
    latest = payload["latest"]
    payload["culprits"] = {k: v["culprits"] for k, v in latest.get("metrics", {}).items() if v["culprits"]}
    print(format_agent_pulse(latest) if agent else json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__": print_pulse(Path.cwd(), "--agent" in sys.argv)
