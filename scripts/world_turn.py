"""Run a public intervention and compare it to an untouched branch. No actor shares a body."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shared_encounter as runtime
from shared_encounter import canonical, sha256, step

PROMPT = """你是当前环境中的一个主体。只根据自己的材料、对方实际表态和此刻的选择独立行动。不要替别人回应。只返回 JSON 对象，action 必须是 options 中一个原样字符串；said 是你愿意让对方和读者看到的话。why 是简短公开依据。private_update 是只留给下一次自己的简短记忆。question 是这次经历让你接下来想亲自探索的问题，可改变旧看法。不要输出推理过程。合计不超过 280 字。"""


def keep(name, data):
    path = runtime.RUN / name
    path.parent.mkdir(exist_ok=True, parents=True)
    if path.exists():
        if runtime.load(name) != data:
            raise ValueError("branch inputs changed: "+name)
    else:
        runtime.save(name, data)
    return data


def apply(seed, state, actor, action, folder, said=""):
    peer = "A" if actor=="B" else "B"
    options = step(seed,state,actor)["options"]
    if action not in options:
        raise ValueError((action,options))
    result = step(seed,state,actor,action)
    after = result["state"]
    return keep(folder+"/event.json", dict(actor=actor,action=action,said=said,
        parent=sha256(canonical(state)),before=state,options=options,after=after,outcome=result["consequence"],
        peer=peer,peer_before=step(seed,state,peer)["options"],peer_after=step(seed,after,peer)["options"]))


def choose(seed, state, actor, folder, previous, memories, branch=""):
    options=step(seed,state,actor)["options"]
    if len(set(options))<2:
        raise ValueError("no independent choice: " + folder)
    public={a:dict(name=seed[a]["name"],public=seed[a]["public"]) for a in ("A","B")}
    facts=dict(actor=actor,world=seed["world"],object=seed["object"],people=public,
               private=seed[actor]["private"],your_previous=memories,actual_history=[
                   {k:e[k] for k in ("actor","action","said","outcome")} for e in previous],
               state=state,options=options)
    keep(folder+"/input.json",facts)
    choice=runtime.ask(branch+actor,folder+"/choice.json",PROMPT,facts)
    event=apply(seed,state,actor,choice["action"],folder,choice["said"])
    print(folder,actor,event["action"],event["outcome"],flush=True)
    return event,choice


def run(seed, intervention=None):
    a,ca=choose(seed,seed["initial"],"A","opening",[],[])
    state=a["after"]
    options=step(seed,state,"U")["options"]
    key="seating-"+sha256(canonical(state))[:12]
    keep("public-choice.json", dict(parent=sha256(canonical(state)), item=dict(
        id=key,title=seed["object"],description=seed["A"]["name"]+" · "+a["said"],status="needs_you",
        question=dict(kind="world",options=options))))
    if intervention is None:
        print("participant options",options,flush=True)
        for option in options:
            x=step(seed,state,"U",option)
            print(option, x["consequence"], step(seed,x["state"],"B")["options"],flush=True)
        return
    u=apply(seed,state,"U",intervention,"participant")
    if set(u["peer_before"])==set(u["peer_after"]):
        raise ValueError("participant did not change available actions")
    with ThreadPoolExecutor(2) as executor:
        baseline=executor.submit(choose,seed,state,"B","control/first",[a],[],"control/")
        b,cb=choose(seed,u["after"],"B","reply",[a,u],[])
        c,cc=choose(seed,b["after"],"A","revision",[a,u,b],[ca])
        baseline.result()
    other=dict(seed,**seed["variant"])
    changed, update=choose(other,other["initial"],"B","second-world",[a,u,b,c],[cb])
    choose(other,changed["after"],"A","second-reply",[a,u,b,c,changed],[ca,cc])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-subscription",action="store_true", required=True)
    parser.add_argument("--world",type=Path,required=True)
    parser.add_argument("--receipt",type=Path)
    parser.add_argument("--public-observation",help="Only fictional material cleared for both actors")
    args=parser.parse_args()
    runtime.RUN=args.world.resolve()
    if not (runtime.RUN/"world.json").is_file():
        if not args.public_observation:
            parser.error("new worlds require an approved public observation")
        runtime.RUN.mkdir(parents=True,exist_ok=True)
        runtime.ask("mind","world.json",runtime.SEED+"""
补充可执行约定。A 和 B 都具有发展为作者的能力。另有现实中的参与者 U，U 只可以在两种以上公共条件中选择，不能决定任何人的反应。step_js 同样支持 actor='U'，options 返回可实际执行的动作。A 先行动一次后，U 的选择会实质改变 B 的可选行动，B 仍有至少两种选择，B 的行动也应改变 A 的机会。允许 U 不行动。不让 U 的菜单成为评分题。另给一个由你设想的条件显著不同的环境 variant={world,initial}，沿用人物记忆和同一份规则仍能独立做出多个决定。程序可用简单有限状态，动作名称要口语、可直接操作，不要形式参数。不要引入浏览器、HTML 或其他文件。总计尽量短，避免大段背景。下面只有一条可公开的虚构观察。你不必照着写邮局、信件或寻找亲人，请自行决定它在什么新环境里值得重新检验。""",
                    {"public_observation":args.public_observation})
    choice=None
    if args.receipt:
        receipt=json.loads(args.receipt.read_bytes())
        if receipt["target"]!="seating-"+receipt["parent"][:12] or receipt["parent"]!=sha256(canonical(runtime.load("opening/event.json")["after"])):
            raise ValueError("wrong initial state")
        choice=receipt["answer"]
    run(runtime.load("world.json"),choice)
