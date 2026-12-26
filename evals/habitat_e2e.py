"""Run the 35-step paired browser regression as one Inspect sample and one MLflow run.

python evals/habitat_e2e.py --run-dir .telemetry/habitat-run
Requires the sibling Freestyle checkout, Chromium and the same model environment as Desk.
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
        with mlflow.start_run(run_name="paired-habitat"):
            mlflow.log_params(dict(model=os.environ["SHENGSHENG_MODEL"],
                                   listener=os.environ["SHENGSHENG_LISTENER_MODEL"]))
            log = run / "paired.log"
            with log.open("w") as output:
                child = await asyncio.create_subprocess_exec(
                    sys.executable, str(test), "--kernel", str(ROOT), "--run-dir", str(run),
                    stdout=output, stderr=asyncio.subprocess.STDOUT)
                try:
                    code = await child.wait()
                finally:
                    if child.returncode is None:
                        child.terminate()
                        await child.wait()
            mlflow.log_artifact(str(log))
            if code:
                raise RuntimeError(f"Live paired regression failed. See {log}")
            metrics = json.loads((run / "gates.json").read_text())
            mlflow.log_metrics(metrics)
            state.output = ModelOutput.from_content(model=str(state.model), content=json.dumps(metrics))
        return state
    return solve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--freestyle", type=Path, default=ROOT.parent / "freestyle")
    parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    run = args.run_dir.resolve()
    run.mkdir(exist_ok=True, parents=True)
    mlflow.set_tracking_uri(f"sqlite:///{run}/mlflow.db")
    sample = Sample(id="habitat", input="G3–G8", metadata=dict(directory=str(run), freestyle=str(args.freestyle.resolve())))
    model = get_model("openai/" + os.environ["SHENGSHENG_MODEL"], api_key=os.environ["SHENGSHENG_API_KEY"],
                      base_url=os.getenv("SHENGSHENG_BASE_URL"))
    logs = eval(Task(dataset=[sample], solver=paired(), fail_on_error=True), model=model,
                max_samples=1, log_dir=str(run / "inspect"))
    if not logs or any(log.status != "success" for log in logs):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
