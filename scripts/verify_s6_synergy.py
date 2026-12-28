"""Run from a fresh worktree trio. Use --output DIR --stages ... to retain independent stages."""
import argparse
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from bridges.studio import commission, build, open_body
from evals.s6_gates import (ROOT, PAPER, SOCIAL, drafts, preflight, replay_decisions, audit_evidence, render_comparison,
                            read, replay, require, signals, sources, workshop, write)

TOPICS = {"snowfield":"春融前最后一次山地积雪水量测线，巡测员怎样向下游留下一份可信的交班簿？",
          "oysterbed":"退潮窗口里的牡蛎礁修复队，如何在一场风暴后清点幸存的幼贝？"}
STAGES = ["preflight","tests","baseline","regression","memory","G2","G3","G4","G5","G6","G1"]


def cold_start(body, topics):
    require(not body.exists(), "cold start requires a fresh folder")
    k = open_body(body)
    k.init()
    with k.body.writer:
        for aid,topic in topics.items():
            commission(k,aid,topic)
    return sources(body, topics)


def paper(body, bundles, folder, scenario=None):
    args = [sys.executable,"qa/s6_paper.py","--body",body,"--bundles",bundles,"--out",folder,"--kernel",ROOT]
    if scenario:
        args.extend(["--scenario",scenario])
    result = subprocess.run(args,cwd=PAPER,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=360)
    report = read(folder/"report.json")
    require(result.returncode==0 and report["status"]=="PASS" and not report["errors"],
            f"paper {folder.name}: "+str(report.get("failures",[])[:5]))
    if scenario:
        return report["summary"]
    require(len(report["runs"])==4 and len(list(folder.glob("*.png")))>=24, "incomplete theme matrix")
    return {r["name"]:dict(overlap=r["bottom"]["overlap"],gap=r["layout"]["gap"],
                            default=r["default"]["coverage"],folded=r["folded"]["coverage"],
                            split_ms=max(r["split"]["ms"]),lost=r["split"]["lost"],
                            drop=max(r[m]["rate"] for m in ("game","movie","music","scroll")),
                            reloads=sum(r[m]["loads"] for m in ("game","movie","music","split")),
                            drift=max(r[m]["drift"] for m in ("game","movie","music","split"))) for r in report["runs"]}


def production_clean(body, authors):
    require(not any(d["kind"]=="creator_csv" or d.get("scenario")=="counterfactual" for d in signals(body)), "fictional data in main body")
    for aid in authors:
        home=body/"data/authors"/aid
        require(read(home/"expectations.json")["status"]=="observing" and not (home/"env/v0003.json").exists(),
                "draft without real analytics must still be observing")


def fork(out, name, authors):
    from src.analytics import import_csv
    parent=out/"body"
    log=parent/"log/events.jsonl"
    before=log.read_bytes()
    last=next(e for e in map(json.loads,reversed(before.splitlines())) if e["data"].get("kind")=="draft_readback")
    prefix=b"".join(before.splitlines(keepends=True)[:last["seq"]])
    require(last["data"].get("kind")=="draft_readback","fork must follow G5")
    branch=out/"counterfactual_forks"/name
    body=branch/"body"
    metadata=dict(scenario="counterfactual",name=name,parent_head=last["hash"],parent_seq=last["seq"])
    if not body.exists():
        require(prefix==before,"new forks must be taken immediately after G5")
        shutil.copytree(parent,body)
        write(branch/"fork.json",metadata)
    require(metadata==read(branch/"fork.json") and (body/"log/events.jsonl").read_bytes().startswith(prefix),"wrong parent")
    results={}
    for aid in authors:
        stage=branch/"interaction"/aid
        if not (stage/"report.json").exists() or read(stage/"report.json")["status"]!="PASS":
            paper(body,out/"bundles"/aid,stage,name)
        interaction=read(stage/"report.json")["summary"]
        home=body/"data/authors"/aid
        prior=read(home/"specs/v0002.json")
        movie=next(w["work_id"] for w in prior if w["genre"]=="movie")
        require(interaction["author_id"]==aid and interaction["work_id"]==movie,"wrong viewing receipt")
        k=open_body(body)
        fixture=SOCIAL/"tests/fixtures/counterfactual_ab"/(name+".csv")
        cohort=import_csv(k,fixture,author_id=aid,work_id=movie,platform="bilibili")
        require(cohort["scenario"]=="counterfactual" and cohort["sample_size"]==6 and cohort["min_sample_size"]==5
                and cohort["eligible"] and read(body/cohort["interaction_path"])==interaction,"wrong feedback source")
        verdict="expectation_miss" if name=="fork_a" else "expectation_confirmed"
        decisions=[e for e in k.events.read("desk") if e["seq"]>last["seq"] and e["type"]==verdict and e["data"]["author_id"]==aid]
        require(len(decisions)==1 and abs(decisions[0]["data"]["decision"]["mean"]-cohort["value"])<1e-9,"wrong decision")
        pain=body/"sys/pain.jsonl"
        pains=[json.loads(x) for x in pain.read_bytes().splitlines()] if pain.exists() else []
        missed=any(p["kind"]=="expectation_miss" and p["target"]==aid for p in pains)
        require(missed==(name=="fork_a"),"pain does not match evidence")
        v3=read(home/"env/v0003.json")
        require(v3["rules"]!=read(home/"env/v0002.json")["rules"],"rules did not evolve")
        if not (home/"specs/v0003.json").exists():
            k.commission("next",aid,env_event=decisions[0]["hash"])
        spec,=read(home/"specs/v0003.json")
        require(spec["env_event"]==decisions[0]["hash"] and spec["rules"]==v3["rules"],"unbound commission")
        results[aid]=dict(offline=replay_decisions(parent,body,aid),verdict=verdict,mean=cohort["value"],n=cohort["sample_size"],interaction=interaction,
                          rules=v3["rules"],game={key:spec[key] for key in ("mechanic","goal","lives","speed","controls")})
        k.body.writer.close()
        write(branch/(aid+".json"),results[aid])
    require(log.read_bytes()==before,"production mutated")
    return dict(results=results,replay=replay(body))


def compare(out, authors):
    reports={name:fork(out,name,authors) for name in ("fork_a","fork_b")}
    table=["| 作者 | 分支 | 试玩秒数 | 游戏跃迁 | 影片完播率 | 固定 | 夹具均值 | 判定 | 前奏秒数 | 引导步数 | 玩法与目标 |",
           "|---|---|---:|---:|---:|---|---:|---|---:|---:|---|"]
    for aid in authors:
        a,b=(r["results"][aid] for r in reports.values())
        require(a["game"]!=b["game"] and a["rules"]!=b["rules"],"no structural divergence")
        require(any(a["rules"][k]<b["rules"][k] for k in ("intro_seconds","guidance_steps")) or
                a["game"]["goal"]<b["game"]["goal"] or a["game"]["speed"]<b["game"]["speed"] or
                a["game"]["lives"]>b["game"]["lives"],"no targeted easing after early exit")
        for name,row in (("A",a),("B",b)):
            i,r,g=row["interaction"],row["rules"],row["game"]
            table.append(f'| {aid} | {name} | {i["game_seconds"]:.2f} | {i["transitions"]} | {i["movie_fraction"]:.1%} | {i["pinned"]} | {row["mean"]:.1%} | {row["verdict"]} | {r["intro_seconds"]} | {r["guidance_steps"]} | {g["mechanic"]} × {g["goal"]} |')
    (out/"counterfactual_forks/分叉对照.md").write_text("两组均为 Chromium 实际操作。每组六行 CSV 仅为隔离实验夹具。\n\n"+"\n".join(table)+"\n")
    render_comparison(table,out/"counterfactual_forks/comparison.png")
    production_clean(out/"body",authors)
    return reports


def source_stamp():
    digest=hashlib.sha256()
    for repo,folders in ((ROOT,["shengsheng","bridges","evals","scripts","tests"]),(PAPER,["work","qa"]),(SOCIAL,["src","tests","scripts","web/js"])):
        for folder in folders:
            for path in sorted((repo/folder).rglob("*")):
                if not path.is_file() or path.suffix not in {".py",".js",".mjs",".css",".html",".json",".csv"}:
                    continue
                if set(path.parts)&{"node_modules","test-results","__pycache__","playwright-report"}:
                    continue
                digest.update(str(path.relative_to(repo.parent)).encode()+b"\0"+hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def stages(out, names, topics):
    body, bundles = out/"body",out/"bundles"
    out.mkdir(parents=True,exist_ok=True)
    status_path=out/"status.json"
    status=read(status_path) if status_path.exists() else dict(stages={},topics=topics,mode="draft",public_publish=False,billable_gcp_api=False)
    require(topics==status["topics"],"topics changed across runs")
    def run(name):
        if name=="preflight":
            return preflight()
        if name=="G2":
            if not body.exists():
                return cold_start(body,topics)
            return sources(body,topics)
        if name=="G3":
            k=open_body(body)
            results={}
            with k.body.writer:
                for aid in topics:
                    build(k,aid,bundles/aid)
                    results[aid]=workshop(body,aid,bundles/aid)
            return results
        if name=="G4":
            reports={}
            for aid in topics:
                try:
                    reports[aid]=paper(body,bundles/aid,out/"paper"/aid)
                except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
                    print(aid,type(exc).__name__,flush=True)
            require(len(reports)==len(topics),"failed paper probes: "+",".join(set(topics)-reports.keys()))
            return reports
        if name=="G5":
            require(status["stages"].get("G3",{}).get("status")=="PASS","fresh workshop acceptance required")
            production_clean(body,topics)
            k=open_body(body)
            with k.body.writer:
                result={aid:drafts(k,bundles/aid,out/"drafts") for aid in topics}
                head=next(e["hash"] for e in reversed(k.events.read("desk")) if e["data"].get("kind")=="draft_readback")
            return dict(authors=result,parent_head=head)
        if name=="G6":
            require(status["stages"].get("G5",{}).get("status")=="PASS","verified draft readback required")
            reports=compare(out,topics)
            for branch in reports:
                require(read(out/"counterfactual_forks"/branch/"fork.json")["parent_head"]==status["stages"]["G5"]["result"]["parent_head"],"stale G5 parent")
            return reports
        if name=="G1":
            production_clean(body,topics)
            for aid in topics:
                observed=[d for d in signals(body) if d.get("author_id")==aid]
                for kind in ("work_accepted","draft_readback"):
                    require(len({d["work_id"] for d in observed if d["kind"]==kind})==3,"missing work or draft receipt")
                require({"web_search","web_page","human_friction","game","movie","music","annotation"}<={d["kind"] for d in observed},"missing sensory event")
            return dict(**replay(body),privacy=audit_evidence(out))
        from evals.s6_regression import regression
        return regression(name,out)
    for name in names:
        stamp=source_stamp()
        start=time.monotonic()
        print("Running",name,flush=True)
        try:
            result=run(name)
            require(stamp==source_stamp(),"source changed during measurement")
            item=dict(status="PASS",result=result)
        except Exception as exc:
            item=dict(status="FAIL",reason=type(exc).__name__,detail=str(exc).splitlines()[0][:200] if str(exc) else "")
            if any(x in item["detail"] for x in ("/Users/","/tmp/","/var/folders/")): item["detail"]="See local process log"
            print(type(exc).__name__,item["detail"],flush=True)
        item.update(source_sha256=stamp,seconds=round(time.monotonic()-start,3),utc=datetime.now(timezone.utc).isoformat())
        if status_path.exists(): status=read(status_path)
        checks=status["stages"]
        if name=="G5" and item.get("result",{}).get("parent_head")!=checks.get("G5",{}).get("result",{}).get("parent_head"):
            for dependent in ("G1","G6"): checks.pop(dependent,None)
        if name=="G4": checks.pop("G1",None)
        if name=="G3" and checks.get(name,{}).get("result")!=item.get("result"):
            for dependent in ("G1","G4","G5","G6"): checks.pop(dependent,None)
        checks[name]=item
        for prior in checks.values():
            if prior.get("status")=="PASS" and prior.get("source_sha256")!=stamp:
                prior["status"]="STALE"
        status["blocked"]=[s for s in STAGES if status["stages"].get(s,{}).get("status")!="PASS"]
        status["status"]="BLOCKED" if status["blocked"] else "PASS"
        with (out/"trace.jsonl").open("a") as log:
            log.write(json.dumps(dict(name=name,**{k:item[k] for k in ("status","seconds","utc")}))+"\n")
        write(status_path,status)
        print(name,item["status"],flush=True)
    return status


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=ROOT/".telemetry"/f"s6-{time.time_ns()}")
    parser.add_argument("--stages",nargs="+",choices=STAGES,default=STAGES)
    parser.add_argument("--topics",nargs=2,metavar=("FIRST","SECOND"))
    args=parser.parse_args()
    if args.output.resolve()==ROOT or args.output.is_symlink(): parser.error("choose a separate evidence directory")
    os.environ["ENABLE_BILLABLE_GCP_API"]="false"
    os.environ["PYTHONPATH"]=str(ROOT)
    os.environ["PATH"]=str(Path(sys.executable).parent)+os.pathsep+os.environ["PATH"]
    topics=TOPICS if not args.topics else dict(zip(("author_a","author_b"),args.topics,strict=True))
    status=stages(args.output.resolve(),args.stages,topics)
    print(status["status"],status["blocked"])
    return int(any(name in status["blocked"] for name in args.stages))


if __name__=="__main__":
    raise SystemExit(main())
