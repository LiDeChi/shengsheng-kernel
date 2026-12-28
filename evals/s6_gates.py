"""Independent assertions over kernel receipts, workshop measurements, local drafts and A/B branches."""
import ast
from functools import cache
from hashlib import sha256
import itertools
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PAPER, SOCIAL = ROOT.parent / "freestyle", ROOT.parent / "social-operation"
sys.path[:0] = [str(ROOT), str(PAPER / "work"), str(SOCIAL)]
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all
from scripts.check_gates import FROZEN, loc
from scripts.verify_archive import verify_archive

BASES = {ROOT: "ae806d2763cf62e8fedf3195b3284e5f228cabfd",
         PAPER: "e45986f949cd37947cc7885d32faeeae42f38a16",
         SOCIAL: "569820f36eaaedb3856ef1eeda4e0d18bbcc585d"}
PLATFORMS = set("weixin xiaohongshu zhihu bilibili x postmill local_mirror".split())
TYPES = {"game", "movie", "music"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False)+"\n")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def preflight():
    refs = {}
    for repo, base in BASES.items():
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        require(git(repo, "branch", "--show-current").strip() == b"wip/s6-synergy", repo.name+" wrong branch")
        require(git(repo, "merge-base", base, head).decode().strip()==base, "wrong ancestry")
        refs[repo.name] = dict(base=base, head=head)
    frozen = {name:digest(ROOT/name) for name in FROZEN}
    require(frozen == FROZEN, "frozen hash mismatch")
    runtime = "work/pangye_runtime.py"
    delta = len(git(PAPER,"diff",BASES[PAPER],"--",runtime))
    require(not delta and git(PAPER,"show",BASES[PAPER]+":"+runtime)==(PAPER/runtime).read_bytes(), "runtime modified")
    verify_archive(seal=True)
    for name in FROZEN:
        (ROOT/name).chmod(0o444)
    count = sum(loc(p.read_text()) for p in (ROOT/"shengsheng").rglob("*.py"))
    require(count <= 1750 and (ROOT/"shengsheng/pulse.py").is_file(), "kernel size")
    adapter = (SOCIAL/"src/mind_kernel.py").read_text()
    tree = ast.parse(adapter)
    imports = {n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)}
    require(len(adapter.splitlines())<150 and {"shengsheng.kernel","shengsheng.replay"}<=imports,"duplicate mind")
    for path in (SOCIAL/"src").glob("*.py"):
        code = path.read_text()
        require(not re.search(r'class EventLog\b|def (?:replay_all|replay_call|_append_event)\b|backfill\s*=\s*True|engine\s*=\s*["\x27]heuristic',code), "duplicate loop or forbidden engine "+path.name)
    timeline = "work/ui/04-bot-timeline.js"
    require((PAPER/timeline).read_bytes()==git(PAPER,"show",BASES[PAPER]+":"+timeline), "layout slices changed")
    return dict(repos=refs,sha256=frozen,runtime_diff_bytes=delta,kernel_loc=count,
                adapter_lines=len(adapter.splitlines()),timeline_identical=True)


def replay(body):
    with tempfile.TemporaryDirectory() as tmp:
        k = Kernel(shutil.copytree(body,Path(tmp)/"body"),None)
        restored = {}
        result = replay_all(k,restored)
        events = k.events.read("desk")
        require(result["calls"] and not result["failed"] and result["log_chain_ok"], "invalid offline replay")
        calls = {p.stem: read(p) for p in (body/"calls").glob("*.json")}
        for call in calls.values():
            require(call["model"].startswith("gpt-") and call["driver_input"] and call["steps"] and
                    call["prompt_tokens"]>0 and call["completion_tokens"]>0 and not call["assembly_fault"], "not a measured model call")
        for e in events:
            d = e["data"]
            if "paths" in d and "source" in d:
                require(d["source"] in calls and all(p in restored for p in d["paths"]), "unbound author decision")
            if e["type"]=="world_signal":
                require(e["origin"]=="env" and d["path"] in restored and read(body/d["path"])["kind"]==d["kind"],"lost signal")
        require(not any(e["type"]=="model_error" for e in events),"model error in evidence")
        return dict(**result, events=len(events), head=events[-1]["hash"], replay_ok_pct=100.0)


def signals(body):
    for line in (body/"log/events.jsonl").read_bytes().splitlines():
        e = json.loads(line)
        if e["type"]=="world_signal":
            yield read(body/e["data"]["path"])


def sources(body, authors):
    summary, signatures, names = {}, [], set()
    for aid in authors:
        base = body/"data/authors"/aid
        names.add(read(base/"profile.json")["pen_name"])
        env = read(base/"env/v0001.json")
        cards = env["pinned_artifacts"]
        hits = 0
        choice = read(base/"selection.json")["pages"]
        for card in cards:
            row = read(body/card["source"])
            search = read(body/next(x["source"] for x in choice if x["title"]==row["title"]))
            require(row["query_sha256"]==search["sha256"] and row["status"]==search["status"]==200 and
                    row["url"].startswith("https://en.wikipedia.org/wiki/") and row["fetched_at"] and
                    re.fullmatch("[0-9a-f]{64}",row["sha256"]) and card["sha256"]==row["sha256"] and
                    row["url"]==card["url"] and any(h["title"]==row["title"] for h in search["hits"]), "page not in search")
            hits += bool(card["quote"].strip()) and card["quote"] in row["excerpt"]
        require(len({c["url"] for c in cards})>=3 and hits/len(cards)>=.8,"not enough grounded facts")
        ev2=read(base/"env/v0002.json")
        require(len(ev2["pinned_artifacts"])>len(cards) and ev2["rules"]!=env["rules"] and
                (base/"env/diffs/v0001-v0002.json").is_file(), "no new signal")
        signatures.append({(key,x["name"].strip().casefold()) for key in ("zones","instruments") for x in env[key]})
        summary[aid]=dict(pages=len(cards),matched=hits,ratio=hits/len(cards),v2_pages=len(ev2["pinned_artifacts"]))
    a,b=signatures
    score=len(a&b)/len(a|b)
    require(len(names)==2 and score<.25, "authors insufficiently distinct")
    return dict(authors=summary,jaccard=score)


@cache
def history():
    common = Path(git(SOCIAL,"rev-parse","--path-format=absolute","--git-common-dir").decode().strip()).parent
    paths=set()
    for repo in (SOCIAL,common):
        pipeline=repo/"works_pipeline"
        for root in [pipeline/"game_src",pipeline/"assets",*pipeline.glob("bundles/last_lamp_*")]:
            paths.update(f for f in root.rglob("*") if f.is_file() and not f.is_symlink())
    require(paths,"no historical files")
    return {digest(p) for p in paths}, [lines(p) for p in paths if p.suffix.lower() in TEXT]


TEXT={".html",".js",".css",".py",".vtt",".srt",".md",".txt",".svg",".json"}


def lines(p):
    return {line.strip() for line in p.read_text(errors="replace").splitlines() if line.strip()}


def originality(root):
    old, texts=history()
    similarity=0
    files=[p for p in root.rglob("*") if p.is_file()]
    for path in files:
        require(digest(path) not in old,"historical file reused "+path.name)
        if path.suffix.lower() in TEXT:
            new=lines(path)
            similarity=max(similarity,max((len(new&other)/max(1,len(new|other)) for other in texts),default=0))
    require(similarity<=.15,"historical text overlap")
    return dict(historical_hashes=len(old),files=len(files),sha256_intersection=0,max_line_jaccard=similarity)


def workshop(body, aid, root):
    from src.works_promo import load_accepted_bundle
    specs=read(body/"data/authors"/aid/"specs/v0002.json")
    require(len(specs)==3 and {s["genre"] for s in specs}==TYPES,"incomplete slate")
    result={}
    for spec in specs:
        target=root/spec["work_id"]
        require(read(target/"work_spec.json")==spec,"stale commission")
        ctx=load_accepted_bundle(target)
        m=ctx["report"]["metrics"]
        genre=spec["genre"]
        if genre=="game":
            require(m["duration_s"]>=15 and m["fps"]>=30 and m["transitions"]>=3 and m["pixel_changes"]>=3 and m["audio_peak"]>0 and not m["errors"],"game probe")
        if genre=="movie":
            require(m["duration_s"]>=15 and m["width"]>=1280 and m["height"]>=720 and m["cuts"]>=4 and
                    m["subtitles"]>=4 and min(m["voice_rms"],m["bed_rms"])>0 and -30<=m["lufs"]<=-10,"movie probe")
        if genre=="music":
            require(m["duration_s"]>=30 and all(len(m[k])>=3 and all(max(x,y)/min(x,y)>=1.12 for x,y in itertools.combinations(m[k],2))
                    for k in ("centroid_hz","rms")) and read(target/"notes.json")["env_event"]==spec["env_event"], "music probe")
        result[genre]=dict(work_id=spec["work_id"],metrics=m,manifest_sha256=digest(target/"work_manifest.json"),**originality(target))
    return result


def drafts(kernel, bundles, dest):
    from src.works_promo import promote_s6
    reports={}
    for target in sorted(bundles.glob("*/work_manifest.json")):
        manifest=read(target)
        folder=dest/manifest["work_id"]
        if not folder.exists():
            folder=promote_s6(kernel,target.parent,dest)
        from src.works_promo import load_accepted_bundle, local_mirror_verify
        accepted=load_accepted_bundle(target.parent)
        require(accepted["manifest_sha256"]==digest(target),"changed bundle")
        delivery=read(folder/"delivery_report.json")
        summary=read(folder/"readback_summary.json")
        pm=read(folder/"promo_manifest.json")
        require(pm["source"]["manifest_sha256"]==accepted["manifest_sha256"],"draft source changed")
        require(local_mirror_verify(folder,pm)["state"]=="LOCAL_MIRROR_VERIFIED","mirror mismatch")
        require(summary["delivery_report_sha256"]==digest(folder/"delivery_report.json") and
                summary["promo_manifest_sha256"]==digest(folder/"promo_manifest.json"),"unbound readback")
        require(all(r["mode"]=="draft" and r["public_publish"] is False for r in (delivery,summary,pm)) and
                not delivery["delivered"] and summary["metrics_status"]=="AWAITING_CREATOR_CSV" and
                set(summary["platforms"])==PLATFORMS and summary["platforms"]["local_mirror"]=="LOCAL_MIRROR_VERIFIED"
                and not summary["mismatched"],"unsafe or partial drafts")
        for path,info in pm["files"].items():
            require(digest(folder/path)==info["sha256"],"changed mirror file")
        require(any(d.get("readback_summary")==summary for d in signals(kernel.body.root)),"readback not on chain")
        reports[manifest["genre"]]=summary
    require(reports.keys()==TYPES,"missing promo")
    return reports


def replay_decisions(parent, branch, author):
    """Run both decision passes again against the pre-intervention state, using captured replies."""
    home=branch/"data/authors"/author
    env=read(home/"env/v0003.json")
    work,=read(home/"specs/v0003.json")
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)/"body"
        shutil.copytree(parent,root)
        k=Kernel(root,None,evolve=True)
        feedback=env["decision"]["source"]
        for rel in (feedback,read(branch/feedback)["interaction_path"]):
            require(rel.startswith("world/feedback/") and digest(branch/rel)==Path(rel).stem,"unbound playback input")
            k.body.write(rel,(branch/rel).read_bytes(),"desk")
        for phase, call, inputs in (("feedback",env["call"],dict(feedback=feedback)),
                                    ("next",work["call"],dict(env_event=work["env_event"]))):
            record=read(branch/"calls"/(call+".json"))
            req=dict(phase=phase,author_id=author,inputs=inputs)
            script="data/habitat/author.js"
            prompt=k._local(script,req)["prompt"]
            require(prompt==record["trigger"]["reasons"][0]["text"],"decision context changed")
            reply=read(branch/"blobs"/record["response"])
            projected=k._local(script,dict(req,answer=reply,call=call))
            for path,text in projected["writes"].items():
                require(text.encode()==(branch/path).read_bytes(),"changed offline projection "+path)
                k.body.write(path,text.encode(),"mind")
            if phase=="feedback":
                require(projected["decision"]==env["decision"],"inconsistent expectation")
    return dict(calls=2,match_pct=100.0)


def audit_evidence(out):
    red=re.compile(rb'(?:/(?:Users|home|tmp|private/tmp|(?:private/)?var/folders)/|(?:sk-|ghp_|AIzaSy|pm_live_)[\w-]{16,}|-----BEGIN [^\n]*PRIVATE KEY)')
    files=0
    for path in out.rglob("*"):
        require(not path.is_symlink(),"link in evidence")
        if not path.is_file():
            continue
        files+=1
        if path.suffix not in (".png",".jpg",".mp4",".wav",".idx"):
            require(not red.search(path.read_bytes()),"private content in "+str(path.relative_to(out)))
    return dict(files=files,private_hits=0)


def render_comparison(table, target):
    from html import escape
    from playwright.sync_api import sync_playwright
    rows=[]
    for index,line in enumerate(table):
        if index==1:
            continue
        tag="th" if index==0 else "td"
        cells="".join(f"<{tag}>"+escape(x.strip())+f"</{tag}>" for x in line.strip("|").split("|"))
        rows.append("<tr>"+cells+"</tr>")
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,channel="chrome")
        page=browser.new_page(viewport={"width":1510,"height":502},device_scale_factor=2)
        page.set_content("""<!doctype html><html lang="zh"><meta charset="utf-8"><style>
          body{background:#faf8f2;color:#1c302e;font:16px system-ui;padding:44px}
          table{width:100%;border-collapse:collapse}th,td{padding:15px 10px;border-bottom:1px solid #d7dad2;text-align:left}
          tr:nth-child(odd){background:#edf2ec}th{background:#24413d;color:white}
          h1{font:600 30px system-ui}p{color:#4b625f}</style>
          <h1>同一份草稿快照，两种观看经历</h1>
          <p>游戏和短片记录来自 Chromium 实际操作。各组六行 CSV 仅用于隔离实验，主线仍在等待真实平台数据。</p>
          <table>"""+"".join(rows)+"</table></html>")
        page.screenshot(path=target,full_page=True)
        browser.close()
