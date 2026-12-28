"""Local host IO for the kernel's author commissions. No actor state is kept here."""
import argparse
import json
import os
from pathlib import Path
import sys
import threading

from bridges.research import collect, discover, receipts
from shengsheng.codex import CodexModel, CodexRefused
from shengsheng.kernel import Kernel
from shengsheng.paper import MAIN_MODEL

SIBLINGS = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(SIBLINGS/"freestyle/work"), str(SIBLINGS/"social-operation")]
ADVISOR = "gpt-6.2-sol"
# One local pipeline at a time. Kernel.lock remains available to the desk during network IO.
_pipeline = threading.Lock()


def open_body(folder):
    return Kernel(folder, CodexModel(MAIN_MODEL), evolve=True, exclusive=True)


def is_isolated(k, aid):
    return bool(receipts(k, aid, "studio_isolated"))


def delegate(k, aid, research):
    for path, row in receipts(k, aid, "agent_result"):
        if row["inquiry"] == research["call"]:
            if row["task"] != research["task"] or row.get("project") != "proj-default":
                raise ValueError("assignment mismatch")
            return path
    task = research["task"]
    model = CodexModel(ADVISOR)
    prompt = [{"role": "system", "content": '你是独立只读顾问。只处理这一个子问题，不查询文件或网络。返回 JSON 对象，成功为 {"status":"ok","result":"简短分析与证据局限"}，无法完成为 {"status":"refused"}。'},
              {"role": "user", "content": task}]
    with k.lock:
        response = k._infer(prompt, None, {"inquiry":research["call"]}, "delegate", model=model)
    try:
        answer = json.loads(response["text"])
    except ValueError as exc:
        raise CodexRefused("Codex delegate returned no structured response") from exc
    if not isinstance(answer, dict) or answer.get("status") != "ok" or not isinstance(answer.get("result"), str) or not answer["result"].strip():
        raise CodexRefused("Codex delegate refused or returned no result")
    return k.observe("search", dict(kind="agent_result", author_id=aid, inquiry=research["call"], task=task,
                                   model=model.name, request_id=response["steps"][0]["id"],
                                   result=answer["result"], prompt_tokens=response["prompt_tokens"],
                                   completion_tokens=response["completion_tokens"]))["data"]["path"]


def _research(k, aid, topic=None, feedback=None, version=None):
    root = f"data/authors/{aid}/"
    suffix = f"/{version}.json" if feedback else ".json"
    inquiry, selection = (root+name+suffix for name in ("research", "selection"))
    if not k.body.exists(inquiry):
        k.commission("search", aid, topic=topic, feedback=feedback)
    plan = k.body.read_json(inquiry, "desk")
    if plan.get("feedback") != feedback or topic and plan["topic"] != topic:
        raise ValueError("different topic or pending annotation for this author")
    if not k.body.exists(selection):
        k.commission("select", aid, searches=discover(k, aid, plan), feedback=feedback)
    return plan, collect(k, aid, plan, selection, 1 if feedback else 4)


def _produce(k, aid, version, event):
    from s6_media import validate
    path = f"data/authors/{aid}/specs/{version}.json"
    if not k.body.exists(path):
        return k.commission("produce", aid, env_event=event["hash"], validate=validate)


def commission(k, aid, topic):
    history = k.author_history(aid)
    if len(history) < 2:
        plan, pages = _research(k, aid, topic)
        if not history:
            result = delegate(k, aid, plan) if plan.get("task") else None
            k.commission("create", aid, sources=pages[:3], delegate=result)
        k.commission("evolve", aid, sources=pages[3:])
        history = k.author_history(aid)
    return _produce(k, aid, *history[-1])


def build(k, aid, bundles, version=None):
    from s6_media import build_bundle, committed_spec, validate
    from src.works_promo import load_accepted_bundle
    version = version or k.author_history(aid)[-1][0]
    accepted = {r["work_id"]: r for _, r in receipts(k, aid, "work_accepted")}
    targets = []
    for spec in k.body.read_json(f"data/authors/{aid}/specs/{version}.json", "desk"):
        validate(spec)
        target = bundles/spec["work_id"]
        if target.is_symlink() or bundles.is_symlink() or spec["author_id"]!=aid or spec["env_version"]!=version:
            raise ValueError("wrong work directory")
        if not target.exists():
            if spec["work_id"] in accepted:
                raise ValueError("missing accepted bundle")
            build_bundle(spec, target, kernel=k)
        else:
            with k.lock:
                if not k.events.verify("desk"):
                    raise ValueError("invalid event chain")
                committed_spec(k, spec, k.events.read("desk"))
        ctx = load_accepted_bundle(target)
        if not all(ctx["manifest"].get("musical_mode" if name=="mode" else name)==value for name,value in spec.items()):
            raise ValueError("manifest does not match commission")
        if old := accepted.get(spec["work_id"]):
            if old["manifest_sha256"] != ctx["manifest_sha256"]:
                raise ValueError("accepted bundle changed")
        else:
            k.observe("feedback", dict(kind="work_accepted", author_id=aid, work_id=spec["work_id"],
                                       env_version=version, env_event=spec["env_event"],
                                       manifest_sha256=ctx["manifest_sha256"], metrics=ctx["report"]["metrics"]))
        targets.append(target)
    return targets


def _revision(k, aid, feedback, history):
    from s6_media import committed_spec
    item = dict(receipts(k, aid, "annotation")).get(feedback)
    if not item:
        raise ValueError("annotation does not target current author")
    for version, event in history:
        if (event["data"].get("decision") or {}).get("source") == feedback:
            return version, event
    current, anchor = history[-1]
    if item.get("env_version") != current or item.get("env_event") != anchor["hash"]:
        raise ValueError("annotation does not target current environment")
    if item.get("input_source") == "playwright" and not is_isolated(k, aid):
        raise ValueError("automated input requires an isolated body")
    if not any(r["work_id"]==item["work_id"] and r["manifest_sha256"]==item["manifest_sha256"] and
               r.get("env_version", current)==current and r.get("env_event", anchor["hash"])==anchor["hash"]
               for _, r in receipts(k, aid, "work_accepted")):
        raise ValueError("annotation does not target an accepted work")
    with k.lock:
        specs = k.body.read_json(f"data/authors/{aid}/specs/{current}.json", "desk", [])
        prior = [s for s in specs if s["work_id"] == item["work_id"]]
        if len(prior) != 1 or prior[0]["author_id"] != aid or prior[0]["env_event"] != anchor["hash"]:
            raise ValueError("missing prior commission")
        committed_spec(k, prior[0], k.events.read("desk"))
    version = f"v{int(current[1:])+1:04d}"
    _, pages = _research(k, aid, feedback=feedback, version=version)
    return version, k.commission("feedback", aid, feedback=feedback, sources=pages)


def advance(k, aid, out: Path, feedback: str | None = None):
    from src.works_promo import promote_s6
    with _pipeline:
        with k.lock:
            if not k.events.verify("desk"):
                raise ValueError("invalid event chain")
            if k.body.exists("desk/author.json"):
                k._finish_author()
            history = k.author_history(aid)
        if len(history) < 2:
            if feedback:
                raise ValueError("no completed environment")
            commission(k, aid, None)
            version = k.author_history(aid)[-1][0]
        else:
            version, event = _revision(k, aid, feedback, history) if feedback else history[-1]
            _produce(k, aid, version, event)
        return [promote_s6(k, target, out/"drafts", local_only=True)
                for target in build(k, aid, out/"bundles"/aid, version)]


def continue_work(k, aid, out, run, progress):
    """Finish exactly one requested medium. Each committed step survives a restart."""
    from s6_media import committed_spec, require
    from src.works_promo import promote_s6
    index = run["index"]
    genre = run["genres"][index]
    parent = run["items"][-1]["envVersion"] if index else run["envVersion"]
    work_id = run["items"][-1]["workId"] if index else run.get("parentWorkId")
    version = f"v{int(parent[1:])+1:04d}"
    root = f"data/authors/{aid}/"
    plan_path = f"{root}plans/{version}.json"
    with _pipeline:
        with k.lock:
            require(os.getenv("ENABLE_BILLABLE_GCP_API", "false") == "false", "non-billable only")
            require(k.events.verify("desk"), "invalid event chain")
            if k.body.exists("desk/author.json"):
                k._finish_author()
            history = k.author_history(aid)
            head, event = history[-1]
            require(head in (parent, version), "stale batch")
            previous, anchor = history[-1 if head == parent else -2]
            require(previous == parent, "missing parent")
            slate = k.body.read_json(f"{root}specs/{parent}.json", "desk")
            prior, = (s for s in slate if work_id is None or s["work_id"] == work_id)
            require(prior["author_id"] == aid and prior["env_version"] == parent
                    and prior["env_event"] == anchor["hash"], "wrong parent")
            committed_spec(k, prior, k.events.read("desk"))
            binding = dict(batch=run["id"], index=index, genre=genre, work_id=prior["work_id"])
            if head == version:
                decision = event["data"]["decision"] or {}
                require(decision.get("kind") == "continuation" and decision["anchor"] == anchor["hash"]
                        and all(decision.get(key) == value for key, value in binding.items()), "different commission")
        if head == parent:
            if not k.body.exists(plan_path):
                progress("plan")
                k.commission("plan", aid, **binding)
            with k.lock:
                plan = k.body.read_json(plan_path, "desk")
                require(plan["anchor"] == anchor["hash"] and plan["version"] == version
                        and all(plan.get(key) == value for key, value in binding.items()), "different plan")
            progress("delegate")
            result = delegate(k, aid, plan)
            progress("evolve")
            event = k.commission("evolve", aid, delegate=result, **binding)
        if not k.body.exists(f"{root}specs/{version}.json"):
            progress("produce")
            _produce(k, aid, version, event)
        with k.lock:
            spec, = k.body.read_json(f"{root}specs/{version}.json", "desk")
            require(spec["genre"] == genre and spec["env_event"] == event["hash"], "wrong work")
        progress("build")
        target, = build(k, aid, out/"bundles"/aid, version)
        progress("draft")
        promote_s6(k, target, out/"drafts", local_only=True)
        receipt, = (r for _, r in receipts(k, aid, "draft_readback") if r["work_id"] == spec["work_id"]
                    and r.get("project") == "proj-default" and r.get("env_event") == event["hash"])
        return dict(genre=genre, workId=spec["work_id"], envVersion=version, envEvent=event["hash"],
                    manifestSha256=receipt["manifest_sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--topic")
    parser.add_argument("--feedback")
    parser.add_argument("--isolated", action="store_true", help="opt in to automated input on a new test body")
    args = parser.parse_args()
    os.environ["ENABLE_BILLABLE_GCP_API"] = "false"
    k = open_body(args.body)
    aid = args.author
    history = k.author_history(aid)
    if not k.body.exists("meta/guard.json"):
        k.init()
        if args.isolated:
            k.observe("feedback", dict(kind="studio_isolated", author_id=aid))
    if args.isolated and not is_isolated(k, aid):
        parser.error("an existing production body cannot be relabelled")
    plan = k.body.read_json(f"data/authors/{aid}/research.json", "desk")
    if plan and args.topic and plan["topic"] != args.topic:
        parser.error("this author already has a direction")
    if not history and not plan:
        if not args.topic or args.feedback:
            parser.error("a new author needs --topic")
        k.commission("search", aid, topic=args.topic)
    for path in advance(k, aid, args.out, args.feedback):
        print(path)


if __name__=="__main__":
    main()
