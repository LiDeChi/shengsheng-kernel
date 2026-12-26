"""Paired, offline Desk probe. Run from the repository root with python -m."""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from tiktoken import get_encoding

from examples.chenyu import perception as p
from shengsheng.desk import Desk
from shengsheng.kernel import DEFAULTS, Kernel
from shengsheng.models import count_prompt
from shengsheng.replay import replay_all

CASES = Path(__file__).with_name("cases.json")
DIGEST = "745b0deb180ebb85b42fe8d7465e525da02ad55c23ceb8b1b30364adfd6c6109"


class Probe:
    """Only a real wake can issue a proposal. No access to the case or its label."""

    name = "offline-perception-probe"

    def __init__(self, kernel):
        self.kernel = kernel
        self.last = None
        self.error = None

    def complete(self, messages, tools=None):
        try:
            decision = p.decide(self.kernel)
        except Exception as error:
            self.error = error
            raise
        action = decision["action"]
        self.last = dict(action=action, proposal=decision.get("id") if action == "compare" else None)
        return dict(text=action, tool_calls=[], prompt_tokens=count_prompt(messages, tools),
                    completion_tokens=len(get_encoding("o200k_base").encode_ordinary(action)))


def signal(desk, stage, window, at):
    items = [dict(object_id=target, kind="item", visits=1, dwellMs=40, triggers=1,
                  lastAction="click") for target in window]
    summary = dict(name="component", kind="stage", type="summary", id=stage, hash="v1-12345678",
                   time=1, at=at, taps=len(items), seeks=0, hits=0, lit=0, total=0, objects=items)
    with desk.lock:
        desk.signal(dict(mindId=desk.mind_id, version=1, projectId="proj-default", stage=summary))


def costs(rows, boundaries):
    # Separate evaluator reads from the actual work, including reads inside decide().
    totals = {}
    start = 0
    for phase, end in boundaries:
        cost = totals.setdefault(phase, Counter(read=0, read_bytes=0, write=0, write_bytes=0,
                                               append=0, append_bytes=0, sandbox=0, model=0,
                                               prompt_tokens=0, completion_tokens=0))
        for row in rows[start:end]:
            op = row["op"]
            if row.get("failed"):
                raise RuntimeError(f"Failed {op} at {row['ts']} during {phase}")
            cost[op] += 1
            if op in ("read", "write", "append"):
                cost[op + "_bytes"] += row["bytes"]
            if op == "model":
                cost["prompt_tokens"] += row["prompt_tokens"]
                cost["completion_tokens"] += row["completion_tokens"]
        start = end
    return totals


def trial(root, schedule, learn):
    now = 1_700_000_000
    trace, boundaries = [], []
    for stage, restart, windows in schedule:
        if not trace or restart:
            kernel = Kernel(root, None, clock=lambda: now, evolve=True)
            kernel.model = Probe(kernel)
            if not trace:
                kernel.init()
                p.install(kernel, learn=learn, retract=True)
            desk = Desk(kernel)
            boundaries.append(("restart" if trace else "setup", kernel.body.ledger_seq))
        sequence = []
        for window in windows:
            now += 1
            at = now * 1000
            kernel.model.last = None
            signal(desk, stage, window, at)
            call = kernel.tick()
            if kernel.model.error:
                raise RuntimeError(f"Probe failed at {stage}, {at}") from kernel.model.error
            decision = kernel.model.last
            if bool(call) != bool(decision):
                raise RuntimeError(f"Incomplete wake at {at}")
            boundaries.append(("behavior", kernel.body.ledger_seq))
            history = [dict(proposal=(item.get("action") or {}).get("id"), result=item["result"])
                       for item in p.inspect(kernel)["history"] if item["at"] == at]
            boundaries.append(("observer", kernel.body.ledger_seq))
            sequence.append(dict(at=at, targets=window, call=call, history=history,
                                 **(decision or dict(action=None, proposal=None))))
        trace.append(sequence)
    errors = [event["type"] for event in kernel.events.read("evaluation")
              if event["type"] in ("model_error", "fuse_tripped")]
    if errors:
        raise RuntimeError(f"Invalid trial: {errors}")
    boundaries.append(("observer", kernel.body.ledger_seq))
    replay = replay_all(kernel)
    boundaries.append(("replay", kernel.body.ledger_seq))
    bill = costs(kernel.body.ledger_rows(), boundaries)
    if replay["calls"] != bill["behavior"]["model"] or replay["failed"] or not replay["log_chain_ok"]:
        raise RuntimeError(f"Replay failed: {replay}")
    return trace, bill, replay


def score(cases, trace):
    """Join labels after the run. Retain raw windows so each count can be checked."""
    results, corrected = [], set()
    outcomes, unmatched = Counter(), Counter()
    for case, windows in zip(cases, trace, strict=True):
        stage = case["stage"]
        quiet = case["want"] == "quiet"
        retry = quiet and stage in corrected
        proposals = {}
        timely, requested = False, None
        for row in windows:
            targets = row["targets"]
            compare = row["action"] == "compare"
            if "help" in targets:
                requested = compare
            # A button in the script cannot confirm an offer made on this same click.
            for entry in row["history"]:
                key, result = entry["proposal"], entry["result"]
                if key in proposals and proposals[key] is None:
                    proposals[key] = result
                    outcomes[result] += 1
                    if result in ("undo", "checking"):
                        corrected.add(stage)
            for target in ("keep", "undo"):
                if target in targets and target not in proposals.values():
                    unmatched[target] += 1
            if compare:
                key = row["proposal"]
                if not key or key in proposals:
                    raise ValueError(f"Invalid proposal id {key!r}")
                proposals[key] = None
                if not {"keep", "undo", "checking", "continue"}.intersection(targets):
                    timely = True
        results.append(dict(id=case["id"], stage=stage, restart=case.get("restart", False),
                            want=case["want"], proposals=proposals, help_answered=requested,
                            interruption=quiet and bool(proposals), after_correction=retry,
                            missed=not quiet and not timely, windows=windows))

    def ids(predicate):
        return [row["id"] for row in results if predicate(row)]

    metrics = dict(
        quiet_cases=sum(row["want"] == "quiet" for row in results),
        compare_cases=sum(row["want"] == "compare" for row in results),
        proposals=sum(len(row["proposals"]) for row in results),
        interruptions=ids(lambda row: row["interruption"]),
        correction_trials=ids(lambda row: row["after_correction"]),
        repeated_errors=ids(lambda row: row["after_correction"] and row["interruption"]),
        explicit_help=ids(lambda row: row["help_answered"] is not None),
        help_answered=ids(lambda row: row["help_answered"]),
        missed=ids(lambda row: row["missed"]),
        keep=outcomes["keep"], undo=outcomes["undo"], outcomes=outcomes,
        unmatched_buttons=unmatched,
    )
    return metrics, results


def evaluate():
    raw = CASES.read_bytes()
    if sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Frozen case set changed")
    cases = json.loads(raw)
    schedule = [(c["stage"], c.get("restart", False), c["windows"]) for c in cases]
    report = dict(cases_sha256=DIGEST, cases=len(cases), windows=sum(len(c[2]) for c in schedule),
                  model=Probe.name, budget=DEFAULTS["guard"]["budget"], retract=True,
                  human=dict(explanation=None, transfer=None, retention=None), arms={})
    with TemporaryDirectory() as directory:
        for name, learn in (("frozen", False), ("evolve", True)):
            trace, bill, replay = trial(Path(directory) / name, schedule, learn)
            metrics, results = score(cases, trace)
            report["arms"][name] = dict(learn=learn, behavior=metrics, costs=bill, replay=replay,
                                        cases=results)
    return report


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
