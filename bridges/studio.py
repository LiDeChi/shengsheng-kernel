"""Local host IO for the kernel's author commissions. No actor state is kept here."""
import argparse
import os
from pathlib import Path
import sys

from bridges.research import collect, discover
from shengsheng.codex import CodexModel
from shengsheng.kernel import Kernel

SIBLINGS=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(SIBLINGS/"freestyle/work"),str(SIBLINGS/"social-operation")]
DRIVER="gpt-6.2-sol"


def open_body(folder):
    return Kernel(folder,CodexModel(DRIVER),evolve=True,exclusive=True)


def commission(k, aid, topic):
    k.commission("search",aid,topic=topic)
    k.commission("select",aid,searches=discover(k,aid))
    pages=collect(k,aid,3)
    k.commission("create",aid,sources=pages)
    change=k.commission("evolve",aid,sources=collect(k,aid,1,pages))
    return k.commission("produce",aid,env_event=change["hash"])


def build(k, aid, bundles):
    from s6_media import build_bundle
    from src.works_promo import load_accepted_bundle
    receipts={e["data"]["path"] for e in k.events.read("desk") if e["type"]=="world_signal" and e["data"]["kind"]=="work_accepted"}
    accepted={k.body.read_json(path,"desk")["manifest_sha256"] for path in receipts}
    for spec in k.body.read_json(f"data/authors/{aid}/specs/v0002.json","desk"):
        target=bundles/spec["work_id"]
        if target.parent!=bundles or "/" in spec["work_id"] or spec["work_id"] in (".","..") or target.is_symlink():
            raise ValueError("unsafe work directory")
        if not target.exists():
            build_bundle(spec,target)
        ctx=load_accepted_bundle(target)
        if not all(ctx["manifest"].get("musical_mode" if name=="mode" else name)==value for name,value in spec.items()):
            raise ValueError("manifest does not match commission")
        if ctx["manifest_sha256"] not in accepted:
            k.observe("feedback",dict(kind="work_accepted",author_id=aid,work_id=spec["work_id"],
                                      manifest_sha256=ctx["manifest_sha256"],metrics=ctx["report"]["metrics"]))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--author",required=True)
    parser.add_argument("--topic",required=True)
    args=parser.parse_args()
    os.environ["ENABLE_BILLABLE_GCP_API"]="false"
    from src.works_promo import promote_s6
    k=open_body(args.body)
    if not k.body.exists("meta/guard.json"):
        k.init()
    commission(k,args.author,args.topic)
    bundles=args.out/"bundles"/args.author
    build(k,args.author,bundles)
    for m in bundles.glob("*/work_manifest.json"):
        promote_s6(k,m.parent,args.out/"drafts")


if __name__=="__main__":
    main()
