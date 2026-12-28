"""Run the original LongMemEval-S answerer and judge using a local non-Carbon subscription."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import json
import os
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.mem_health import DIGEST, evaluate, load


def evaluate_all(data, work, out, jobs, model):
    rows = load(data, None)
    if len(rows) != 102:
        raise ValueError("incomplete dataset")
    os.environ.pop("SHENGSHENG_JUDGE_MODEL", None)
    os.environ["ENABLE_BILLABLE_GCP_API"] = "false"
    work.mkdir(exist_ok=True, parents=True)
    out.parent.mkdir(exist_ok=True, parents=True)
    results = []
    def one(key):
        split, row = rows[key]
        _, metrics = evaluate(work / key, split, row, model)
        return dict(question_id=key, split=split, **metrics)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(one, key): key for key in rows}
        for f in as_completed(futures):
            try:
                item = f.result()
            except Exception as exc:
                item = dict(question_id=futures[f], error=type(exc).__name__)
            results.append(item)
            passed = sum(r.get("passed", 0) for r in results)
            bad = sum(bool(r.get("error") or r.get("judge_invalid")) for r in results)
            report = dict(dataset_sha256=DIGEST, model=model, completed=len(results), passed=passed,
                          invalid=bad, status="PASS" if len(results)==102 and not bad and passed>=96 else "FAIL",
                          samples=sorted(results, key=lambda r:r["question_id"]))
            out.write_text(json.dumps(report, indent=2)+"\n")
            print(len(results), passed, bad, flush=True)
            if len(results)>=jobs and bad==len(results):
                for future in futures:
                    future.cancel()
                raise RuntimeError("no valid provider responses")
    return report["status"] == "PASS"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path(".telemetry/longmemeval_s_cleaned.json"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--model", choices=["gemini-4-neon-low","codex:gpt-6.2-sol","codex:gpt-6.3-astra"], default="gemini-4-neon-low")
    args=parser.parse_args()
    os.environ["ENABLE_BILLABLE_GCP_API"]="false"
    bridge=None
    if args.model=="gemini-4-neon-low":
        from scripts.agy_openai_bridge import start_bridge
        bridge=start_bridge(args.model,max_parallel=args.jobs)
        os.environ.update(SHENGSHENG_BASE_URL=f"http://127.0.0.1:{bridge.server_port}/v1",
                          SHENGSHENG_API_KEY="local")
    try:
        return evaluate_all(args.data,Path(".telemetry")/f"s6-memory-{time.time_ns()}",args.out,args.jobs,args.model)
    finally:
        if bridge:
            bridge.shutdown()
            bridge.server_close()


if __name__=="__main__":
    raise SystemExit(0 if main() else 1)
