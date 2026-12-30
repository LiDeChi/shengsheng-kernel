"""Local host IO for the kernel's author commissions. No actor state is kept here."""
import argparse
import json
import os
from pathlib import Path
import threading

from bridges.research import collect, discover, receipts, world_record
from shengsheng.body import canonical, sha256
from bridges.codex import CodexModel, MAIN_MODEL
from shengsheng.kernel import Kernel

ADVISOR = "gpt-6.2-sol"
# One local pipeline at a time. Kernel.lock remains available to the desk during network IO.
_pipeline = threading.Lock()


def open_body(folder):
    return Kernel(folder, CodexModel(MAIN_MODEL), evolve=True, exclusive=True)


def is_isolated(k, aid):
    return bool(receipts(k, aid, "studio_isolated"))


def _record(k, event):
    data = event["data"]
    record = k.body.read_json(f"calls/requests/{data['call_id']}.json", "desk")
    if not record or sha256(canonical(record)) != data["receipt"]:
        raise ValueError("changed request receipt")
    return record


def _world(k, aid, event, kind, channel="feedback"):
    path = event["data"]["path"]
    row = world_record(k, event)
    if (not path.startswith(f"world/{channel}/") or row.get("project") != "proj-default"
            or row.get("author_id") != aid or row.get("kind") != kind
            or _record(k, event) != dict(kind="world_signal", path=path, request=Path(path).stem)):
        raise ValueError("changed local receipt")
    return row


def _isolated_start(k, aid, events):
    first = next((e for e in events if e["type"] != "rule_change"), None)
    if not first or first["data"].get("kind") != "studio_isolated":
        raise ValueError("new isolated studio required")
    _world(k, aid, first, "studio_isolated")
    return first["seq"]


def _author_file(k, aid, events, name):
    path = f"data/authors/{aid}/{name}.json"
    event, = (e for e in events if e["origin"] == "self" and e["data"].get("author_id") == aid
              and path in e["data"].get("paths", []))
    call = event["data"]["source"]
    before = events[:event["seq"]-1]
    fact, = (e for e in before if e["type"] == "facts" and e["data"].get("path") == path)
    response, = (e for e in before if e["type"] == "model_response" and e["data"].get("call_id") == call)
    raw = k.body.read(path, "desk")
    item = json.loads(raw)
    if (not call or item.get("call") != call or response["seq"] >= fact["seq"]
            or response["origin"] != "self" or fact["origin"] != "self"
            or _record(k, fact) != dict(kind="facts", source=call, path=path, request=sha256(raw))):
        raise ValueError("changed author file")
    return event, item


def _local_plan(k, aid, events):
    start = _isolated_start(k, aid, events)
    event, plan = _author_file(k, aid, events, "research")
    if (event["type"] != "research_planned" or event["seq"] <= start or plan.get("feedback")
            or any(e["type"] == "world_signal" and e["data"]["kind"] in ("web_search", "web_page") for e in events)
            or not all(isinstance(plan.get(key), str) and plan[key].strip() for key in ("topic", "question", "task"))):
        raise ValueError("invalid local inquiry")
    return event["seq"], plan


def _local_card(k, aid, events, path):
    planned, plan = _local_plan(k, aid, events)
    receipt, = (e for e in events if e["type"] == "world_signal" and e["data"]["kind"] == "agent_result")
    if receipt["data"]["path"] != path:
        raise ValueError("wrong local delegate")
    row = _world(k, aid, receipt, "agent_result", "search")
    request, = (e for e in events[planned:receipt["seq"]-1] if e["type"] == "model_request"
                and e["data"]["call_id"] == row.get("request_id"))
    record = _record(k, request)
    payload = k.body.blob_get(record["request"], "desk")
    if (request["origin"] != "env" or record.get("role") != "delegate" or record["model"] != row.get("model")
            or record.get("inquiry") != plan["call"] or sha256(payload) != record["request"]
            or json.loads(payload)["messages"][-1] != dict(role="user", content=plan["task"])
            or row.get("inquiry") != plan["call"] or row.get("task") != plan["task"] or "url" in row or "status" in row
            or not isinstance(row.get("result"), str) or not row["result"].strip()):
        raise ValueError("wrong local assignment")
    return dict(kind="agent_result", source=path, title="同行意见（未经外部核实）", quote=row["result"])


def local_author_card(k, aid, events):
    """Validate the original opt-in before using its single source for any version."""
    event, env = _author_file(k, aid, events, "env/v0001")
    decision = event["data"]["decision"]
    if (event["type"] != "local_author" or not decision or decision.get("kind") != "local_author"
            or env.get("decision") != decision or env.get("author_id") != aid or env.get("version") != "v0001"):
        raise ValueError("invalid local author")
    card = _local_card(k, aid, events[:event["seq"]-1], decision["delegate"])
    if env.get("pinned_artifacts") != [card]:
        raise ValueError("wrong local materials")
    return card


def _history(k, aid):
    if not k.events.verify("desk"):
        raise ValueError("invalid event chain")
    if k.body.exists("desk/author.json"):
        k._finish_author()
    return k.author_history(aid)


def _local_mode(k, aid, history):
    if not history or history[0][1]["type"] != "local_author":
        return False
    events = k.events.read("desk")
    card = local_author_card(k, aid, events)
    if len(history) > 1:
        _, current = _author_file(k, aid, events, "env/"+history[-1][0])
        if current.get("pinned_artifacts") != [card]:
            raise ValueError("changed local materials")
    return True


def is_local_author(k, aid):
    with k.lock:
        if not k.events.verify("desk"):
            raise ValueError("invalid event chain")
        return _local_mode(k, aid, k.author_history(aid))


def create_local_author(k, aid, topic=None):
    """Explicit opt-in for a new isolated author. Stop before the first work."""
    root = f"data/authors/{aid}/"
    with _pipeline:
        with k.lock:
            history = _history(k, aid)
            if history:
                if len(history) != 1 or not _local_mode(k, aid, history):
                    raise ValueError("new local author required")
                return history[0]
            _isolated_start(k, aid, k.events.read("desk"))
            if set(k.body.glob(root+"**/*")) - {root+"research.json"}:
                raise ValueError("new author required")
        if not k.body.exists(root+"research.json"):
            k.commission("search", aid, topic=topic, local_author=True)
        with k.lock:
            events = k.events.read("desk")
            _, plan = _local_plan(k, aid, events)
            if topic is not None and topic != plan["topic"]:
                raise ValueError("different topic")
            existing = next((e["data"]["path"] for e in events if e["type"] == "world_signal"
                             and e["data"]["kind"] == "agent_result"), None)
        path = existing or delegate(k, aid, plan)
        with k.lock:
            _local_card(k, aid, k.events.read("desk"), path)
        event = k.commission("create", aid, delegate=path, local_author=True)
        if not is_local_author(k, aid):
            raise ValueError("missing local author")
        return "v0001", event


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
        response = k._infer(prompt, None, {"kind":"commission"},
                            {"role":"delegate", "model":model.name, "inquiry":research["call"], "files":{}}, model=model)
    try:
        answer = json.loads(response["text"])
    except ValueError as exc:
        raise RuntimeError("Codex delegate returned no structured response") from exc
    if not isinstance(answer, dict) or answer.get("status") != "ok" or not isinstance(answer.get("result"), str) or not answer["result"].strip():
        raise RuntimeError("Codex delegate refused or returned no result")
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


def _produce(k, aid, version, event, *, local_author=False):
    from s6_media import validate
    path = f"data/authors/{aid}/specs/{version}.json"
    if not k.body.exists(path):
        return k.commission("produce", aid, env_event=event["hash"], validate=validate, local_author=local_author)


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
                events = k.events.verified("desk")
                if events is None:
                    raise ValueError("invalid event chain")
                committed_spec(k, spec, events)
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


def _revision(k, aid, feedback, history, *, local_author=False):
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
    accepted = {path for path, r in receipts(k, aid, "work_accepted")
                if r["work_id"] == item["work_id"] and r["manifest_sha256"] == item["manifest_sha256"]
                and r.get("env_version", current) == current and r.get("env_event", anchor["hash"]) == anchor["hash"]}
    if not accepted:
        raise ValueError("annotation does not target an accepted work")
    with k.lock:
        specs = k.body.read_json(f"data/authors/{aid}/specs/{current}.json", "desk", [])
        prior = [s for s in specs if s["work_id"] == item["work_id"]]
        if len(prior) != 1 or prior[0]["author_id"] != aid or prior[0]["env_event"] != anchor["hash"]:
            raise ValueError("missing prior commission")
        events = k.events.read("desk")
        seq = committed_spec(k, prior[0], events)
        for e in events[seq:]:
            if (e["type"] == "feedback_held" and e["data"]["author_id"] == aid
                    and e["data"]["decision"]["source"] == feedback):
                return current, e
        if local_author:
            note, = (e for e in events[seq:] if e["type"] == "world_signal" and e["data"]["path"] == feedback)
            _world(k, aid, note, "annotation")
            bound = next((e for e in reversed(events[seq:note["seq"]-1])
                          if e["type"] == "world_signal" and e["data"]["path"] in accepted), None)
            row = _world(k, aid, bound, "work_accepted") if bound else {}
            if row.get("env_version") != current or row.get("env_event") != anchor["hash"]:
                raise ValueError("unbound local annotation")
    version = f"v{int(current[1:])+1:04d}"
    if local_author:
        return version, k.commission("feedback", aid, feedback=feedback, local_author=True)
    _, pages = _research(k, aid, feedback=feedback, version=version)
    return version, k.commission("feedback", aid, feedback=feedback, sources=pages)


def advance(k, aid, out: Path, feedback: str | None = None, *, local_only=False):
    from src.works_promo import promote_s6
    with _pipeline:
        with k.lock:
            history = _history(k, aid)
            local = _local_mode(k, aid, history)
            if local_only and not local:
                raise ValueError("verified local author required")
        if len(history) < 2 and feedback:
            raise ValueError("no completed environment")
        if len(history) < 2 and not local:
            commission(k, aid, None)
            version = k.author_history(aid)[-1][0]
        else:
            if len(history) == 1:
                version, event = "v0002", k.commission("evolve", aid, local_author=True)
            else:
                version, event = _revision(k, aid, feedback, history, local_author=local) if feedback else history[-1]
            if event["type"] == "feedback_held":
                return []
            _produce(k, aid, version, event, local_author=local)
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
            history = _history(k, aid)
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
    parser.add_argument("--local-author", action="store_true", help="create an isolated author without web research and stop at v0001")
    args = parser.parse_args()
    if args.local_author and (not args.isolated or args.feedback is not None):
        parser.error("--local-author requires --isolated and cannot take --feedback")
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
    if args.local_author:
        if not plan and not (args.topic or "").strip():
            parser.error("--local-author needs --topic or an existing inquiry")
        bundles = args.out/"bundles"/aid
        if bundles.parent.is_symlink() or bundles.is_symlink() or (bundles.exists() and
                (not bundles.is_dir() or any(bundles.iterdir()))):
            parser.error("an empty author bundle directory is required")
        create_local_author(k, aid, args.topic)
        bundles.mkdir(parents=True, exist_ok=True)
        print(bundles)
        return
    if not history and not plan:
        if not args.topic or args.feedback:
            parser.error("a new author needs --topic")
        k.commission("search", aid, topic=args.topic)
    local = bool(history and history[0][1]["type"] == "local_author" or not history and plan and plan.get("queries") == [])
    for path in advance(k, aid, args.out, args.feedback, local_only=local):
        print(path)


if __name__=="__main__":
    main()
