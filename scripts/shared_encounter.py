"""A bounded, subscription-only, fictional encounter using separate #6 bodies."""
import argparse
import json
from pathlib import Path
import quickjs

from experience_desk import ROOT, Subscription, Kernel, codex_prompt
from shengsheng.body import DESIGNER, canonical, sha256
from shengsheng.replay import replay_call

RUN = ROOT / ".telemetry/native-desk/world"
SEED = """你是生生总心智。请独立设想一个原创的虚构共同世界，里面有一位作者 A、另一位拥有自己生活和选择权的主体 B，以及他们牵挂的其他关系。只考虑有类人或高智力动物层次能动性的主体。每人要能理解别人、计划、持有相互冲突的长期目标、协商或拒绝，承担后果并将所学迁移到创作。不要用感官限制、物理谜题、职业标签或换名字代表差异。物种、环境、共享对象和创作方向均由你独立设想。起点设定不能冒充真实经历。两人处于持续关系中，知道的信息不完全相同。不要替双方写下一步选择、结局或作品。不要使用现实人物、已有角色、敏感内容或外部资源。
请只在 text 中给出 JSON 对象。字段 title, world, object（共享对象名称）, A 和 B（各为 {name,public,private}，private 含各自内在冲突、知识、自己掌握的信息和初始判断）, initial（共享状态）。还需要 step_js 字段：一段简短 JavaScript 函数体，参数 state, actor（'A' 或 'B'）, action（字符串或 null）。动作 null 时返回 {state,options,consequence:''}，options 是该主体此时能执行的若干有意义的动作字符串。指定其中一项时返回 {state:新状态,options:新可选动作,consequence:实际可核对的结果}。选择要真的改变对象、承诺或对方可用的机会，给对方实质选择，不设唯一解。代码仅执行世界规则，不判断动机、好恶、信任值或台词。初始与后续都有可行行动，避免写死轮次和剧情。此对象的状态是双方可见的，禁止私有信息进入 state。不要联网、文件、Date、随机数。控制在 2200 汉字内。"""


class Voice(Subscription):
    def _command(self, cwd, names=None, dialogue=False):
        cmd, options, timeout = super()._command(cwd, names, dialogue)
        return cmd, options, 300 if names is not None else timeout

    def complete(self, messages, tools=None):
        return self.infer(codex_prompt(messages, None))


def load(name):
    return json.loads((RUN/name).read_bytes())


def save(name, obj):
    with (RUN/name).open("x") as file:
        json.dump(obj,file,ensure_ascii=False,indent=2)


def ask(actor, name, prompt, data, *, effort="medium"):
    if (RUN/name).exists():
        return load(name)
    k=Kernel(RUN/actor,Voice("gpt-6.3-astra",effort))
    if not k.body.exists("rules/HEAD"):
        k.init()
        identity = ("你是生生，自主设想世界及主体的起点。" if actor=="mind" else
                    "你在这个世界中独立选择。只凭你已获知的信息行动。自己的推测与他人的实际行动要分清。")
        k.body.write("data/identity.md",identity.encode(),DESIGNER)
        k.body.write("data/assemble.js",b'return ["identity","trigger"];',DESIGNER)
    ref=k.wake([dict(kind="commission",actor=actor,text=prompt,materials=data)])
    if not ref:
        raise RuntimeError(k.events.read("desk")[-1]["data"])
    if not replay_call(k,ref)["derived_ok"]:
        raise ValueError("replay failed")
    answer=json.loads(k.body.read(f"outbox/{ref}.txt","desk").decode().strip().removeprefix("```json").removesuffix("```"))
    save(name,answer)
    print(actor,ref,name,flush=True)
    return answer


def step(seed, state, actor, action=None):
    ctx=quickjs.Context()
    ctx.set_memory_limit(16*1024*1024)
    ctx.set_time_limit(.2)
    ctx.set("args",ctx.parse_json(json.dumps([state,actor,action])))
    return json.loads(ctx.eval("JSON.stringify((function(state,actor,action){"+seed['step_js']+"\n})(...args))"))


def exchange(seed):
    state=seed["initial"]
    public={who:dict(name=seed[who]["name"],public=seed[who]["public"]) for who in ("A","B")}
    shared=[]
    memories={"A":[], "B":[]}
    for n,actor in enumerate(("A","B","A"),1):
        other="B" if actor=="A" else "A"
        before=step(seed,state,actor)["options"]
        peer_before=step(seed,state,other)["options"]
        prompt="""你是这个环境中的独立主体。根据自己的目标、关系和掌握的信息，选择一个真实可执行的行动。你不必赞同对方，不揣定对方未表达的私有动机。不要替对方编排回应或假装已成功。比较至少两种选择及代价，自己作决定。指出你对对方的判断有什么依据、什么可能错。你可以提出承诺、还价、拒绝、等待或改变方案，但 action 必须逐字从 options 选一个，实际后果由环境执行。
text 只输出 JSON {action,said,why,alternative,belief,next,creation}。said 是愿让对方听见的一句话，why 是简短可公开的取舍依据。belief 和 next 是自己的待验证判断和下一步。若你是作者，creation 记录这次经历对你准备怎样创作有何影响，想法尚未实现要说清；否则留空。每项简洁，整体不超过 500 字。"""
        data=dict(actor=actor,world=seed["world"],object=seed["object"],participants=public,
                  private=seed[actor]["private"],your_previous=memories[actor],
                  actual_history=shared,state=state,options=before)
        choice=ask(actor,f"choice-{n}.json",prompt,data)
        if choice["action"] not in before:
            raise ValueError((choice["action"],before))
        result=step(seed,state,actor,choice["action"])
        event=dict(version=n,actor=actor,by=public[actor]["name"],action=choice["action"],
                   said=choice["said"],before=state,after=result["state"],outcome=result["consequence"])
        peer_after=step(seed,result["state"],other)["options"]
        evidence=dict(event,peer=other,peer_before=peer_before,peer_after=peer_after,
                      choice_hash=sha256(canonical(choice)))
        path=f"event-{n}.json"
        if (RUN/path).exists():
            if load(path)!=evidence:
                raise ValueError("replayed world diverged")
        else:
            save(path,evidence)
        shared.append(event)
        memories[actor].append(choice)
        state=result["state"]
        print(n,actor,choice["action"],result["consequence"],flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--codex-subscription",required=True,action="store_true")
    parser.add_argument("phase",choices=["seed","exchange"])
    args=parser.parse_args()
    RUN.mkdir(exist_ok=True,parents=True)
    seed=ask("mind","world.json",SEED,{})
    print(seed["title"],seed["object"],flush=True)
    if args.phase=="exchange":
        exchange(seed)
