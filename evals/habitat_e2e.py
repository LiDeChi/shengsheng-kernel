"""Run the 35-window paired browser regression as one Inspect sample and one MLflow run.

python evals/habitat_e2e.py --run-dir .telemetry/habitat-run
Requires the sibling Freestyle checkout and Chromium. The default uses real models.
--scripted runs the same paired checks with deterministic decisions in a fresh body.
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import mlflow
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import solver

ROOT = Path(__file__).resolve().parents[1]


@solver
def paired():
    async def solve(state, generate):
        run = Path(state.metadata["directory"])
        test = Path(state.metadata["freestyle"]) / "qa/paired_desk_e2e.py"
        scripted = state.metadata["scripted"]
        mode = "smoke" if scripted else "live"
        with mlflow.start_run(run_name=f"paired-habitat-{mode}"):
            mlflow.log_params(dict(mode=mode, model=state.metadata["mind"], listener=state.metadata["listener"]))
            log = run / "paired.log"
            with log.open("w") as output:
                child = await asyncio.create_subprocess_exec(
                    sys.executable, str(test), "--kernel", str(ROOT), "--run-dir", str(run),
                    *(["--scripted"] if scripted else []),
                    stdout=output, stderr=asyncio.subprocess.STDOUT)
                try:
                    code = await child.wait()
                finally:
                    if child.returncode is None:
                        child.terminate()
                        await child.wait()
            mlflow.log_artifact(str(log))
            if code:
                raise RuntimeError(f"{mode} paired regression failed. See {log}")
            report = run / ("smoke.json" if scripted else "gates.json")
            metrics = json.loads(report.read_text())
            if metrics["mode"] != mode or metrics["external_model"] != (not scripted):
                raise RuntimeError("Mismatched evidence mode")
            mlflow.log_artifact(str(report))
            mlflow.log_metrics({k: v for k, v in metrics.items() if type(v) in (int, float)})
            state.output = ModelOutput.from_content(model=str(state.model), content=json.dumps(metrics))
        return state
    return solve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freestyle", type=Path, default=ROOT.parent / "freestyle")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--scripted", action="store_true", help="Use scripted decisions with real Desk and Chromium")
    args = parser.parse_args()
    run = args.run_dir.resolve()
    if any((run / p).exists() for p in ("body", "paper", "mode.json", "paired.log")):
        parser.error("Use a fresh paired run directory")
    run.mkdir(exist_ok=True, parents=True)
    mlflow.set_tracking_uri(f"sqlite:///{run}/mlflow.db")
    if args.scripted:
        # Inspect manages the sample only. All inference and receipts belong to Desk.
        mind, listener, model = "scripted-mind", "scripted-listener", get_model("none/none")
    else:
        mind, listener = os.environ["SHENGSHENG_MODEL"], os.environ["SHENGSHENG_LISTENER_MODEL"]
        model = get_model("openai/" + mind, api_key=os.environ["SHENGSHENG_API_KEY"],
                          base_url=os.getenv("SHENGSHENG_BASE_URL"))
    metadata = dict(directory=str(run), freestyle=str(args.freestyle.resolve()), scripted=args.scripted,
                    mind=mind, listener=listener)
    sample = Sample(id="habitat", input="G3–G8", metadata=metadata)
    logs = eval(Task(dataset=[sample], solver=paired(), fail_on_error=True), model=model,
                max_samples=1, log_dir=str(run / "inspect"))
    if not logs or any(log.status != "success" for log in logs):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
