"""An author receives only public events and their own memories. No generation is published."""
from pathlib import Path
import argparse
import shared_encounter as run

BRIEF = """你是材料里指定的作者。只根据你自己的经历与自己的问题决定是否、怎样创作。没有开发者替你预设的答案、角色、寓意或结局。想表达什么由你决定。请用原创的小型互动作品让读者亲自探索其中一件之前不容易看见的事。要能动手作选择、看到同一对象因此改变、比较另一个选择；去掉解释性旁白也能体会。要有能实际操作的过程，不是卡片、纯文字问答或排版演示。保留分歧和不确定性。不要写现实私人信息或没有发生的经历。
若你愿意创作，只返回 JSON 对象 {title,question,material,decision,html}。question 是你的问题，material 是你愿意公开的真实起点，decision 是此版本你的选择。每项简短。html 是你完整创作的单文件 HTML，含内联 CSS 和 JS，放进已有原生书案组件。若决定不创作直接返回 {decline:简短原因}。
载体条件：中文界面，纸面。透明或温暖纸白底、炭墨，极少石青或朱色。用有构图的原创图画、手绘 SVG 或 Canvas 作为主体，局部缓慢变化，不能只有文本。视觉聚焦，第一眼看到要碰哪个实物。不得取用网络、库、外部资源、已有角色、歌曲、录音或图片。不得上传、跳转、弹窗、访问父窗口或存储。宽度 320–900，高 420–620，随容器变化，触控和鼠标都可用。无需额外标题栏、菜单、输入框或开发说明。主操作用真实可点元素。提供暂停/继续及从头再来按钮。每次选择和暂停后用 await window.LightnessWidget.saveState({deskResult:{value:操作次数},...你的进度}) 保存，初始化 await window.LightnessWidget.loadState(null) 恢复，自动播放的部分别把手动暂停冲掉。用内联 script，避免反引号嵌套和 JSON 转义错误。只实现一个核心互动。保持完整和精练，HTML 共 2600 字符以内，不要附加教程或设计说明。"""

def story(actor):
    seed=run.load("world.json")
    log=[]
    for turn in ("opening","participant","reply","revision","second-world","second-reply"):
        e=run.load(turn+"/event.json")
        row={key:e[key] for key in ("actor","action","said","outcome")}
        if e["actor"]==actor:
            row["own"]=run.load(turn+"/choice.json")
        log.append(row)
    return dict(actor=actor,self=seed[actor],world=seed["world"],later=seed["variant"]["world"],
                participants={a:seed[a]["name"] for a in "AB"},experience=log)


def commission(actor, name, brief, **materials):
    keep=run.RUN/"works"/actor
    keep.mkdir(parents=True,exist_ok=True)
    entry=run.ask(actor,f"works/{actor}/{name}.json",brief,dict(story(actor),**materials),effort="low")
    if "decline" in entry:
        print(entry["decline"],flush=True)
        return
    print(entry["title"],entry["question"],entry["decision"],flush=True)


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codex-subscription",action="store_true",required=True)
    ap.add_argument("--world",type=Path,required=True)
    ap.add_argument("--actor",choices=["A","B"],required=True)
    args=ap.parse_args()
    run.RUN=args.world.resolve()
    commission(args.actor,"first",BRIEF)
