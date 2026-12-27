import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shengsheng.pulse import ROOT, SPEC, record
from scripts.verify_archive import verify_archive

FROZEN = {
    "shengsheng/contracts.py": "46ead34c935e5c58262706d330a0aa77261b574cadfab91db13e9b15ce7d07e1",
    "metrics/spec.json": "9b5de319542ee922192d35bb4915177dc165693ba4c1643ccecaece9e34d2729",
}
SCOPES = {
    # kernel.py and rules.py are limited to controlled write mediation.
    "W1-A": (120, "shengsheng/body.py shengsheng/events.py shengsheng/kernel.py shengsheng/rules.py tests/test_origin_ledger.py"),
    "W1-B": (160, "pyproject.toml shengsheng/sandbox.py shengsheng/assembler.py shengsheng/replay.py tests/test_sandbox_replay.py"),
    "W1-E": (340, ""),
    "W1-F": (180, "shengsheng/pulse.py scripts/check_gates.py tests/test_pulse.py"),
    "W2-C": (160, "shengsheng/kernel.py shengsheng/rules.py shengsheng/desk.py shengsheng/__main__.py tests/test_forward_veto.py shengsheng/pulse.py tests/test_kernel.py"),
    # The composer and packed HTML are limited to removing legacy pairing references.
    "W2-D": (None, "work/pangye-desk-harness.js work/pangye-ai.js work/pangye-server.py work/pangye-pulse.js qa/ui_coherence.mjs work/ui/02-composer.js outputs/pangye.html"),
}
HINTS = r"register|listener|wake|index|pain|throw|rollback|schema"


def git(*args):
    return subprocess.check_output(["git", *args]).decode()


def loc(source):
    return sum(bool(line.strip()) and not line.lstrip().startswith(("#", "//")) for line in source.splitlines())


def violations(sources, code_paths, prompts):
    def matches(paths, pattern):
        return [f"{p}:{n}" for p in sorted(paths) for n, line in enumerate(sources[p].splitlines(), 1)
                if re.search(pattern, line, re.I)]
    mocks = matches(code_paths, r"unittest\.mock|from\s+unittest\s+import\s+mock")
    hints = matches(prompts, HINTS)
    for node in ast.parse(sources.get("shengsheng/kernel.py", "")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "DEFAULT_IDENTITY":
            prompt = ast.literal_eval(node.value)
            if len(prompt) > SPEC["metrics"]["agent.hint_violations"]["max_sys_prompt_chars"] or re.search(HINTS, prompt, re.I):
                hints.append(f"shengsheng/kernel.py:{node.lineno}")
    return mocks, hints


def scan(ticket, base, head, eval_loc=None, rework_rounds=0):
    verify_archive()
    limits = SPEC["metrics"]["agent.kernel_loc"]
    cap, scope = SCOPES[ticket]
    allowed = set(scope.split())
    changed = set(git("diff", "--no-renames", "--name-only", "-z", base, head).split("\0")[:-1])
    before, files = (set(git("ls-tree", "-rz", "--name-only", ref).split("\0")[:-1]) for ref in (base, head))
    python = {p for p in files if p.endswith(".py") and not p.endswith("/verify.py")}
    kernel = {p for p in python if p.startswith("shengsheng/")}
    tests = {p for p in python if p.startswith("tests/")} - {"tests/test_codex.py"}
    prompts = {p for p in files if Path(p).name == "instruction.md"}
    sources = {p: git("show", f"{head}:{p}") for p in files & (allowed | kernel | tests | prompts | FROZEN.keys())}
    frozen = [p for p, digest in FROZEN.items() if hashlib.sha256((ROOT / p).read_bytes()).hexdigest() != digest
              or ticket != "W2-D" and hashlib.sha256(sources.get(p, "").encode()).hexdigest() != digest]
    delta = {p: loc(sources.get(p, "")) - (loc(git("show", f"{base}:{p}")) if p in before else 0)
             for p in changed & allowed}
    net = eval_loc if ticket == "W1-E" else sum(delta.values())
    total = sum(loc(sources[p]) for p in kernel) if ticket != "W2-D" else None
    fixture = "tests/test_desk.py"
    if ticket == "W1-A" and fixture in changed & before:
        original = git("show", f"{base}:{fixture}")
        call = 'self.kernel.body.write_json("desk/state.json", legacy, "test")'
        if original.count(call) == 3 and sources.get(fixture) == original.replace(call, call[:-1] + ', origin="env")'):
            allowed.add(fixture)
    outside = sorted(p for p in changed - allowed if not (ticket == "W1-E" and p.startswith("evals/")))
    if ticket == "W2-C" and "tests/test_kernel.py" in changed:
        def other_tests(source, names):
            lines = source.splitlines(keepends=True)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.FunctionDef) and node.name in names:
                    lines[node.lineno - 1:node.end_lineno] = [""] * (node.end_lineno - node.lineno + 1)
            return "".join(lines)
        old = {"test_watchdog_rolls_back_a_rule_that_breaks_assembly", "test_probation_ends_after_surviving_wakes"}
        new = {"test_assembly_fault_records_pain_without_rollback", "test_rescue_wake_and_forward_repair_replay"}
        if other_tests(git("show", f"{base}:tests/test_kernel.py"), old) != other_tests(sources["tests/test_kernel.py"], new):
            outside.append("tests/test_kernel.py")

    mocks, hints = violations(sources, kernel | tests, prompts)
    coordinates = [f"{p}:{n:+}" for p, n in delta.items()] + outside + frozen
    readings = {"agent.kernel_loc": dict(value=total, culprits=coordinates), "agent.rework_rounds": rework_rounds,
                "agent.mock_leak_rate": dict(value=len(mocks) / max(1, len(kernel | tests)), culprits=mocks),
                "agent.hint_violations": dict(value=len(hints), culprits=hints)}
    ui_limits = {"work/pangye-pulse.js": 180, "qa/ui_coherence.mjs": 140}
    if cap is None:
        over = any(loc(sources.get(p, "")) > limit for p, limit in ui_limits.items())
    else:
        over = net is None or net > cap or (ticket == "W1-E" and net < 0)
    failed = bool(frozen or outside or over or (total or 0) > limits["red"] or mocks or hints or rework_rounds > 2)
    return record(ROOT, git("rev-parse", head).strip(), readings, ticket=ticket, net_loc=net,
                  out_of_scope=outside, frozen_changes=frozen, over_budget=over, gate_failed=failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ticket", choices=SCOPES, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--eval-loc", type=int)
    parser.add_argument("--rework-rounds", type=int, default=0)
    latest = scan(**vars(parser.parse_args()))
    print(json.dumps(latest, ensure_ascii=False))
    sys.exit(int(latest["gate_failed"]))
