"""Take a verified encounter through Freestyle's offline renderers as local studies only."""
from pathlib import Path
import argparse
import json
from public_fragment import Kernel, replay_call, canonical, sha256

FORMATS = """你可以任选愿意尝试的载体，也可以全部谢绝。只做原创，不能取用已有角色、歌曲、旋律、图片或真人。只用愿意公开的内容。只有亲历和资料明确记载的才能当事实，其他留作猜测或虚构。不要迎合任务，决定想探索的问题以及表达方式。只返回简短 JSON {reflection:{prior:初始认识,experience:亲历,document:新材料,guess:猜想,action:在这里做什么,question:你的问题},choice:公开的取舍理由,studies:[...]}。每种载体最多一份。每份含 genre,title,logline,notes，都是短中文（genre 用下面的英文），外加该媒介字段。
movie 短片，shots 为5个镜头的数组，各有 composition、voice（单行短中文，最多20字）、scene（waves/grid/orbit/ridge/rays 中选，不能和上一镜相同）、motion（left/right/rise/zoom）、mood（quiet/pulse/bright）、seconds（4到8整数）。这是抽象画面和原声旁白，不会拍摄真人。
music 为原创器乐试作，cover 为一句封面意向，mode 选 major/minor/dorian；sections 是3段，每段含 name、seconds（10到24整数）、bpm（60到150整数）、timbre（bell/pluck/reed 各用一次）。真实音高由本地程序合成。
game 是简短键盘试作。player、entity、hazard 是短中文，mechanic 选 catch/dodge/collect，controls 选 arrows/wasd，visual 选 waves/grid/orbit，goal（3到15）、lives（2到9）、speed（80到200）、tone（220到800）为整数。"""


def request(world, actor):
    from author_fragment import run, story
    run.RUN=world
    origin=story(actor)
    public=[{k:v for k,v in e.items() if k!="own"} for e in origin["experience"]]
    material=run.ask("mind","elsewhere.json",
        "请自主设想该虚构共同世界里的另一个环境。主体 "+actor+" 在那里可以亲眼见到什么？"
        "让她遇到一个有自己打算的智慧主体，自主提出一份可公开的不同来源的材料，有材料出处与盲点。"
        "不要替 "+actor+" 决定应如何想、如何创作或说什么。只返回简短 JSON "
        "{place,conditions,who,source,public_document,limit,choice_available}。不取现实信息。",
        dict(world=origin["world"],actors=origin["participants"],events=public),effort="low")
    (world/"works"/actor).mkdir(parents=True,exist_ok=True)
    materials=dict(actor=actor, self=origin["self"], prior=origin["experience"][-2:], encounter=material)
    return run.ask(actor,f"works/{actor}/studies.json",FORMATS,materials,effort="low")


def preview(world,actor,folder):
    from s6_media import validate, write_json, digest
    from pangye_media_gen import render_local_work
    source=json.loads((world/"works"/actor/"studies.json").read_bytes())
    k=Kernel(world/actor,None,exclusive=True)
    with k.body.writer:
        for call in k.events.responses("desk"):
            raw=k.body.blob_get(call["response"],"desk")
            if sha256(raw)!=call["response"]:
                raise ValueError("response changed")
            if json.loads(raw.decode().strip().removeprefix('```json').removesuffix('```'))==source:
                break
        else:
            raise ValueError("unverified media choices")
        if not replay_call(k,call["call_id"])["derived_ok"]:
            raise ValueError("cannot replay")
        encounter=call["trigger"]["reasons"][0]["materials"]["encounter"]
        anchor=sha256(canonical(encounter))
    # Use the encounter as a deterministic rendering seed only. No studio seal or acceptance report.
    for item in source["studies"]:
        genre=item["genre"]
        spec=dict(item,author_id=actor,work_id=f"{actor}_{genre}_{anchor[:12]}",env_version="v0001",env_event=anchor)
        validate(spec)
        root=folder/genre
        (root/"evidence").mkdir(parents=True)
        write_json(root/"study.json",spec)
        entry,preview,stats,tool=render_local_work(spec,root)
        record=dict(draft=True,call=call["call_id"],response=call["response"],encounter_sha256=anchor,
                    entry=entry,sha256=digest(root/entry),preview=preview,metrics=stats,renderer=tool)
        write_json(root/"readback.json",record)
        print(genre,item["title"],entry,record["sha256"],flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("world",type=Path)
    parser.add_argument("actor",choices=["A","B"])
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--codex-subscription",action="store_true")
    mode.add_argument("--preview",type=Path)
    a=parser.parse_args()
    if a.preview:
        preview(a.world,a.actor,a.preview)
    else:
        print(request(a.world,a.actor)["choice"])
