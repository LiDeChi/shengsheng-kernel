"""Continue a local fictional encounter. Only public choices cross between bodies."""
from pathlib import Path
import argparse
import shared_encounter as run

def choose(key, other, prior):
    invitations=run.load("invitations.json")
    person=invitations[key]
    peer={k:invitations[other][k] for k in ("name","public","experience")}
    path=f"works/{key}"
    (run.RUN/path).mkdir(parents=True,exist_ok=True)
    result=run.ask(key,path+"/choice.json",
        "你是受邀的主体。请根据自己的经历、现场和对方真实行动（如果有），决定下一步，保留拒绝的自由。"
        "你可以使用空地，做一件会改变别人能做什么的事。哪些是观察、哪些是推测分开说。"
        "如果想开展受邀的创作，决定自己想追问的问题和想给人亲手试或听见的东西。只回 JSON "
        "{action:实际行动,said:公开的话,change:留给对方的实际变化,question,accept:布尔,decision:创作取舍}。不要代替对方回应，全部为可公开的原创内容。",
        dict(person=person,invitation=key,peer=peer,place=invitations["event"],observed=prior),effort="low")
    print(key,result,flush=True)
    return result


def exchange():
    first=choose("game","music",None)
    second=choose("music","game",first)
    return run.ask("game","works/game/revision.json",
        "你收到对方自己的行动和留言。决定现在是否改变做法、是否创作，理由由你自己判断。请返回简短的公开 JSON {action,reason,question,accept:布尔,decision}。",
        dict(self=run.load("invitations.json")["game"],first=first,peer=second),effort="low")


def frames():
    idea=run.load("works/B/studies.json")
    film=next(item for item in idea["studies"] if item["genre"]=="movie")
    return run.ask("B","works/B/frames.json",
        "岑果，你的短片本机第一次渲染用了默认几何动点。分镜想画的形状与数量没有落实。请自己为每镜选择实际位置、数量和运动。"
        "保留现有旁白与时长。既有抽象背景不变。只返回 JSON {decision:公开说明,shots:[{marks:[...]}]}。"
        "每镜 marks 可空，最多32个，每个是 {shape,from:[中心x,中心y,宽,高],to:[同样四个数],start,end}。"
        "用比例，中心 -1 到2，宽高0到2，start和end为镜内起止时间比例0至1，结束后形状消失。"
        "shape 为 rect 空心矩形、dot 实心椭圆、line 从左上到右下的线段、arc 下弧。用简洁的数值。也可回 {decline:原因}。",
        dict(author=run.load("world.json")["B"]["name"],film=film),effort="low")


def create(actor):
    invite=run.load("invitations.json")
    context=dict(self=invite[actor],place=invite["event"],meeting=[run.load(f"works/{who}/choice.json") for who in ("game","music")])
    if actor=="game":
        context["review"]=run.load("works/game/revision.json")
    if not context.get("review",context["meeting"][1])["accept"]:
        return None
    brief=("你独立决定是否把自己的问题做成一件完整原创作品。可拒绝，返回 {decline:原因}。"
           "只能用原创内容，不许引用已有角色、歌曲、曲调、影视、游戏或录音。只交 JSON。"
           "公开说明要短，区分发生过的事和猜测，不公开私人信息。")
    if actor=="music":
        brief+=("""请为自己的独立器乐作品写一份给本地程序合成器演奏的原创乐谱。返回 {title,question,material,decision,seconds,notes}。
seconds 是20到60的总秒数。notes 是数值数组的数组，每个音符 [音色编号,开始秒,持续秒,MIDI音高,力度,左右位置]。音色编号 0 气流笛、1 木管、2 敲木、3 拨弦。开始与持续可用小数，音高 35–92，力度 0.05–1，位置 -1到1，最多60个音符，可重叠，可留白。所有音符由你选择。""")
    else:
        brief+=("""请独立发明一个可以反复玩的原创小游戏，返回 {title,question,material,decision,html}。游戏有自己的规则、目标、有后果的多步操作，能成功、失败或改变策略。给人自己探索的机会。不要只是两个文字按钮、单次问答或纯旁白。使用精美简洁的原创图像，有形状的 SVG 或 Canvas 舞台，可点击或触摸实物，不依赖键盘。能关掉声音，仅操作后允许本地合成短音效，不能依赖外部素材。自己决定玩法与内容。html 含完整内联样式与JS，小屏宽320到900，高约400至550，避免布局溢出，透明纸面，文字/笔画用 var(--ink,currentColor)，强调色少量，兼容深浅，所有互动在本页。不得联网、下载、弹窗、外链、读取父窗、读取存储、使用外部库或传出数据。每次操作后调用 window.LightnessWidget.saveState(你的进度对象)，初始化 await window.LightnessWidget.loadState(null) 恢复，提供暂停、继续、重新开始。使用内联脚本；避免反引号和转义错误。尽量在4000字内完成。""")
    return run.ask(actor,f"works/{actor}/original.json",brief,context,effort="low")


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codex-subscription",required=True,action="store_true")
    ap.add_argument("world",type=Path)
    ap.add_argument("action",choices=("exchange","frames","music","game"))
    args=ap.parse_args()
    run.RUN=args.world.resolve()
    method={"exchange":exchange, "frames":frames}.get(args.action)
    result=method() if method else create(args.action)
    if result:
        print(result.get("decision",result.get("decline")))
