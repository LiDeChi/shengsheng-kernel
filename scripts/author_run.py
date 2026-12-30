"""A single #6 synthetic author experiment. Each participant has its own body."""
import argparse
import hashlib
import json
from pathlib import Path
import quickjs

from experience_desk import Subscription, ROOT
from shengsheng.body import DESIGNER
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_call

RUN = ROOT / ".telemetry/first-author"

BIRTH = """你是生生的总心智。用户希望经由作品发现原本难以看到的关系。现在请从零设想一位与你有实质差别的作者，和它可以反复进入并观察变化的环境。它不是换名的人设。让它拥有有限的感觉能力、能改变事物的行动、与众不同的判断标准及可从其他领域带来的知识。你只决定初始条件，不预写它的问题、发现、题材结论和作品。选择一份在本机无需联网、无需外部资源即可真实运行的微型计算环境。让现象由规则和相互作用生成，不能硬编码观察结论。区分模型假设和真实世界。所有材料均为虚构、原创，使用安全的日常现象，不涉及现实人物、受保护角色、音乐、敏感信息或高风险技术。
只在 text 里返回纯 JSON 对象，字段 author_id（小写英文标识）、name（中文）、why、perception、actions、judgment、knowledge、environment（中文说明）、limits、initial（初态）、step_js（JavaScript 函数体）。step_js 在无网络、无文件的 QuickJS 执行，参数 state 为当前状态、action 为作者输入，返回 {state:新状态,view:作者此刻能观察的内容}，传 null 时只观察初态。不要使用随机数和外部库，给出作者可以操作的明确接口。中文简练，程序可运行，整个回复限制 2500 字以内。"""


def read(name):
    return json.loads((RUN / name).read_text())


def save(name, value):
    path = RUN / name
    path.parent.mkdir(exist_ok=True, parents=True)
    if path.exists():
        raise FileExistsError(path)
    path.write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))


def call(actor, assignment, output, *, html=False):
    if (RUN / output).exists():
        raise FileExistsError(output)
    class Voice(Subscription):
        def _command(self, cwd, names=None, dialogue=False):
            command, options, timeout = super()._command(cwd, names, dialogue)
            return command, options, 360 if names is not None else timeout

        def complete(self, messages, tools=None):
            from shengsheng.codex import codex_prompt
            return self.infer(codex_prompt(messages, None))
    kernel = Kernel(RUN / actor, Voice("gpt-6.3-astra", "medium"))
    if not kernel.body.exists("rules/HEAD"):
        kernel.init()
        identity = "你是生生总心智，负责提出初始作者和环境。" if actor=="mind" else "你是生生设想后独立行动的作者。你的经历从实际观察开始，自己选择问题、方法和表达。"
        kernel.body.write("data/identity.md",identity.encode(),DESIGNER)
        kernel.body.write("data/assemble.js",b'return ["identity", "trigger"];',DESIGNER)
    ref = kernel.wake([dict(kind="commission", actor=actor, text=assignment)])
    if not ref:
        raise RuntimeError(kernel.events.read("desk")[-1]["data"])
    raw = kernel.body.read(f"outbox/{ref}.txt", "desk").decode()
    record = replay_call(kernel, ref)
    if not record["derived_ok"]:
        raise ValueError("unverified source")
    text = raw.strip()
    if text.startswith("```"):
        text = text.partition("\n")[2].removesuffix("```").strip()
    value = text if html else json.loads(text)
    save(output, value)
    print(actor, ref, output, hashlib.sha256(raw.encode()).hexdigest(), flush=True)


def simulate(seed, actions):
    ctx = quickjs.Context()
    ctx.set_memory_limit(16 * 1024 * 1024)
    ctx.set_time_limit(.15)
    ctx.eval("delete globalThis.Date; delete Math.random; function step(state,action){\n" + seed["step_js"] + "\n}")
    state, trace = seed["initial"], []
    for action in [None, *actions]:
        ctx.set("s", ctx.parse_json(json.dumps(state)))
        ctx.set("a", ctx.parse_json(json.dumps(action)))
        result = json.loads(ctx.eval("JSON.stringify(step(s,a))"))
        state = result["state"]
        trace.append(dict(action=action, view=result["view"]))
    return trace


def assignment(prompt, **materials):
    return prompt + "\n下列是实际交接的数据。\n" + json.dumps(materials, ensure_ascii=False, separators=(",", ":"))


def explore():
    seed = read("seed.json")
    identity = {k:v for k,v in seed.items() if k not in ("initial", "step_js", "why")}
    initial = simulate(seed, [])[0]["view"]
    if not (RUN / "first-view.json").exists():
        save("first-view.json", initial)
    if not (RUN / "question.json").exists():
        call("author", assignment(
            "在你的感知和判断条件下，先观察你此刻所在的环境。你想弄清何种关系？自行提出一个值得亲自试的问题，把另一领域的知识用于一次具体预期。"
            "请你自己挑两次可以从此初态执行的不同尝试，各自按 actions 接口给出真实动作数组，每组不超过六步。你之后会收到运行结果，不能预报为已经观察到。"
            "只在 text 返回 JSON {question,observation,connection,prediction,tries:[{why,actions:[...]},{why,actions:[...]}]}。语言简短，禁止伪造经历。",
            author=identity, first_view=initial), "question.json")
    question = read("question.json")
    results = [simulate(seed, item["actions"]) for item in question["tries"]]
    save("observations.json", results)
    print("measured", [len(t)-1 for t in results], flush=True)


def reconsider():
    seed = read("seed.json")
    identity = {k:v for k,v in seed.items() if k not in ("initial", "step_js", "why")}
    call("author", assignment(
        "你是同一位作者。这里有你的第一次判断、你自己安排的尝试和隔离运行给出的实际观察。"
        "对照实际数字或事件与事前预期。什么变了，你保留或修正了什么理解？你愿意让人亲手试什么，为什么？"
        "独立决定如何把它变成一个能操作的关系。不能把程序的假设说成外部事实，也不需要同意总心智。"
        "只在 text 返回 JSON {observed,revision,insight,proposal,interaction,limits}，每项简短中文，必须点明一次实际动作及其前后。",
        author=identity, your_question=read("question.json"), actual_runs=read("observations.json")), "revision.json")


def make():
    seed = read("seed.json")
    identity = {k:v for k,v in seed.items() if k not in ("initial", "step_js", "why")}
    call("author", assignment(
        "你是同一作者。请自己亲手实现刚决定的体验，输出可直接操作的原创中文 HTML 片段。作品和交互取舍由你决定。"
        "制作条件：单文件含内联 CSS 和 JS，普通浏览器 iframe，宽 360 到 1360 像素、高约 700 像素，可自适应。不能联网、加载外部资源、访问宿主、弹窗或持久存储。"
        "本机已经向页面注入两个同步全局函数：window.resetCurtain() 重置并返回第一拍前的 view，window.curtain(action) 执行一次你熟悉的动作并直接返回 view（没有 .view 外层），传 null 仅查看。"
        "请直接使用这两个真实函数，不要定义或模拟它们，不预填结果。每次操作时用户应能辨认眼前发生的变化。提供可以用鼠标或手指操作的入口。"
        "以画面和体验为主，避免提前说出发现。若需要动画，随页面隐藏暂停。只使用原创图形、无音频、不涉及现实人物或已有角色。"
        "只在 text 中给出从 <!doctype html> 到 </html> 的完整源文件，不要 Markdown。建议控制在 7000 字符内。",
        author=identity, your_question=read("question.json"), runs=read("observations.json"),
        your_decision=read("revision.json")), "fragment.html", html=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-subscription", action="store_true", required=True)
    parser.add_argument("phase", choices=["birth", "explore", "reconsider", "make"])
    args = parser.parse_args()
    if args.phase == "birth":
        call("mind", BIRTH, "seed.json")
    elif args.phase == "explore":
        explore()
    elif args.phase == "reconsider":
        reconsider()
    elif args.phase == "make":
        make()
