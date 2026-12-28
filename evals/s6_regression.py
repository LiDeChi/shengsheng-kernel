"""Run original regression suites unmodified. Keep verbose logs outside the evidence tree."""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from evals.s6_gates import BASES, ROOT, PAPER, SOCIAL, FROZEN, read, write, require
from scripts.verify_archive import sample, verify_archive

PY=sys.executable


def invoke(cwd, cmd, log, limit=1800):
    env=dict(os.environ, ENABLE_BILLABLE_GCP_API="false", PYTHONPATH=str(cwd if cwd.name==ROOT.name else ROOT))
    start=time.monotonic()
    log.parent.mkdir(exist_ok=True,parents=True)
    with log.open("wb") as handle:
        try:
            p=subprocess.run(cmd,cwd=cwd,env=env,stdout=handle,stderr=subprocess.STDOUT,timeout=limit)
            code=p.returncode
        except subprocess.TimeoutExpired:
            code=124
    text=log.read_text(errors="replace")
    stats=re.findall(r"(?:\d+ (?:passed|failed|skipped|errors?|subtests passed)|(?:pass|fail|skipped) \d+|Ran \d+ tests?)\b",text)
    print(cwd.name,log.stem,code," ".join(stats[-6:]),flush=True)
    return dict(exit=code,seconds=round(time.monotonic()-start,2),counts=stats[-6:])


def suites(out, log):
    tests={}
    def run(key, repo, *args):
        tests[key]=invoke(repo,args,log/(key+".log"))
        write(out/"checks/tests.json",tests)
    run("kernel",ROOT,PY,"-m","pytest","-q")
    run("social",SOCIAL,PY,"-m","pytest","-q")
    run("design",PAPER,PY,"qa/attention_field_audit.py")
    run("node",PAPER,"node","--test","--test-concurrency=1",*sorted((PAPER/"qa").glob("*.unit.mjs")))
    for path in sorted((PAPER/"qa").glob("*.unit.py")):
        run(path.stem,PAPER,PY,path)
    for key in ("service","studio_app","browser_e2e"):
        run(key,PAPER,PY,"qa/"+key+".py")
    run("matrix",PAPER,"node","qa/node_modules/@playwright/test/cli.js","test","-c","qa/playwright.config.mjs","--workers=1","--reporter=line")
    require(not any(v["exit"] for v in tests.values()),"failed: "+", ".join(k for k,v in tests.items() if v["exit"]))
    return tests


def baseline_pair(folder):
    for source in (ROOT,PAPER):
        target=folder/source.name
        subprocess.run(["git","clone","--quiet","--local","--shared","--no-checkout",source,target],check=True)
        subprocess.run(["git","-C",target,"checkout","--quiet","--detach",BASES[source]],check=True)
    kernel, paper = folder/ROOT.name, folder/PAPER.name
    (paper/"qa/node_modules").symlink_to((PAPER/"qa/node_modules").resolve(),target_is_directory=True)
    subprocess.run([PY,"scripts/verify_archive.py","--seal"],cwd=kernel,check=True)
    for p in FROZEN:
        (kernel/p).chmod(0o444)
    return kernel,paper


def load_test(out,log,baseline):
    name="baseline" if baseline else "regression"
    data={}
    with tempfile.TemporaryDirectory() as directory:
        temp=Path(directory)
        kernel,paper=baseline_pair(temp) if baseline else (ROOT,PAPER)
        def run(key,cwd,*cmd):
            path=log/(key+".log")
            row=data[key]=invoke(cwd,cmd,path,600)
            raw=path.read_text(errors="replace")
            for line in reversed(raw.splitlines()):
                if line.startswith("{"):
                    try:
                        row["measurement"]=json.loads(line)
                        break
                    except ValueError:
                        continue
            if key=="quickjs" and raw.strip().startswith("{"):
                row["measurement"]=json.loads(raw)
            write(out/"checks"/(name+".json"),data)
        run("quickjs",kernel,PY,"scripts/bench_unified.py","--rounds","1000")
        run("growth",kernel,PY,"scripts/check_growth.py")
        run("isolation",kernel,PY,"-m","pytest","-q","tests/test_project_memory.py::Projects::test_nine_flights_and_restart")
        for key,steps in (("baseline",302),("S3",81)):
            run(str(steps),kernel,PY,"scripts/evolve_signals.py","--archive",key,"--contrast","--freestyle",paper)
        snapshot=temp/"initial"
        _,_,_,files=sample(verify_archive(),"S3-initial",None,"proj-default")
        for path,raw in files.items():
            dst=snapshot/path
            dst.parent.mkdir(parents=True,exist_ok=True)
            dst.write_bytes(raw)
        run("lock",paper,PY,"qa/studio_modes.py","--snapshot",snapshot,"--kernel",kernel,"--run",temp/"modes","--case","lock")
        result=temp/"modes/lock/lock.json"
        if result.is_file():
            stats=read(result)
            data["lock"]["measurement"]={key:stats[key] for key in ("ms","loads","lost","rate","geometry","retained")}
            data["lock"].update(coverage=stats["default"]["coverage"],folded=stats["folded"]["coverage"])
        write(out/"checks"/(name+".json"),data)
    if baseline:
        require(all("measurement" in data[k] for k in ("quickjs","lock","81","302")),"incomplete baseline")
        require(not any(row["exit"] for row in data.values()),"baseline failed: "+", ".join(k for k,v in data.items() if v["exit"]))
        return {key:row["exit"] for key,row in data.items()}
    require(all(not row["exit"] for row in data.values()),"failed: "+", ".join(k for k,v in data.items() if v["exit"]))
    bench=data["quickjs"]["measurement"]
    require(bench["rounds"]==bench["versions"]==bench["outbox"]==1000 and max(bench["hot_files_bytes"].values())<=16384,"hot or cold index regression")
    require(all(bench[k]["calls"]==1000 and bench[k]["failures"]==0 and bench[k]["peak_ms"]<=50 for k in ("on_signal","assemble","deliver")),"sandbox tail")
    for n in (302,81):
        row=data[str(n)]["measurement"]
        require(row["status"]=="contrast_ok" and row["samples"]==n and row["replay"]==row["replay_after"],"trajectory mismatch")
        for side in ("first","second"):
            o=row[side]
            require(max(o["scroll_drop_rate"],o["morph_drop_rate"])<.01 and o["focus_drift_px"]==o["iframe_remounts"]==0,"UI trajectory regression")
    lock=data["lock"]
    metrics=lock["measurement"]
    require(lock["coverage"]>=.865 and lock["folded"]>=.905 and metrics["retained"] and max(metrics["ms"])<15 and not metrics["lost"] and not metrics["loads"],"lock or area")
    return data


def regression(stage,out):
    log=ROOT/".telemetry"/("s6-"+stage)
    if stage=="memory":
        report=out/"checks/memory.json"
        result=invoke(ROOT,[PY,"evals/s6_memory.py","--out",report],log/"memory.log",7200)
        metrics=read(report)
        require(not result["exit"] and metrics["status"]=="PASS" and metrics["completed"]==102 and metrics["passed"]>=96 and not metrics["invalid"],"LongMemEval-S below threshold or incomplete")
        return {k:v for k,v in metrics.items() if k!="samples"}
    if stage=="tests":
        return suites(out,log)
    return load_test(out,log,stage=="baseline")
