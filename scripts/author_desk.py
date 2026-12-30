"""Local paper for the first #6 author. Serve only the materials shared by this run."""
from http.server import ThreadingHTTPServer
import json
import re
import threading
import time

from author_run import RUN, read
from experience_desk import Paper, Subscription, PAPER, ROOT, Desk, Kernel, hashlib, relationship

STEPS = ("seed.json","first-view.json","question.json","observations.json","revision.json","fragment.html")
HOST = ROOT / "scripts"


def runtime(seed):
    """The same transition function used to obtain the author's measurements."""
    return """<script>
    (function() {
      const start=INITIAL;
      const step=(state,action)=>{STEP_CODE};
      let state=structuredClone(start);
      function run(action){
        const result=step(state,action);
        state=result.state;
        if (action) parent.postMessage({type:'curtain-touch',view:result.view,op:action.op},'*');
        return structuredClone(result.view);
      }
      window.curtain=run;
      const style=document.createElement('style');
      document.head.append(style);
      addEventListener('message',e=>{
        if(e.source!==parent || e.data?.kind!=='curtain-view')return;
        if(e.data.display==='curves') style.textContent='.meter b,#base,.caption{visibility:hidden!important}';
        if(e.data.display==='numbers') style.textContent='';
        const el=document.querySelector('.meter b');
        parent.postMessage({type:'curtain-confirm',key:e.data.key,numbersVisible:!!el&&getComputedStyle(el).visibility!=='hidden'},'*');
      });
      addEventListener('click',()=>setTimeout(()=>{
        const fields=['hand','beat','prompt','detail'];
        const pin=document.querySelector('.board.pin'), pushed=document.querySelector('.board.hit');
        parent.postMessage({type:'curtain-view', held:pin?.textContent, pushed:pushed?.textContent, visible:fields.map(id=>document.getElementById(id)?.textContent).join(' '),
          values:Array.from(document.querySelectorAll('.meter b')).filter(el=>getComputedStyle(el).visibility!=='hidden').map(el=>el.innerText)},'*');
      },0),true);
      window.resetCurtain=()=>{state=structuredClone(start);return run(null)};
      addEventListener('keydown',e=>{if(e.key==='Escape')parent.postMessage({type:'curtain-leave'},'*')});
    })();
    </script>""".replace('INITIAL',json.dumps(seed['initial'])).replace('STEP_CODE',seed['step_js'])


def artifact():
    src = (RUN / "fragment.html").read_text()
    injection = runtime(read("seed.json"))
    return re.sub(r'(?i)(<head[^>]*>)', lambda match: match[0]+injection, src, count=1) if re.search(
        r'(?i)<head[ >]',src) else injection + src


class Handler(Paper):
    def do_GET(self):
        route = self.path.partition('?')[0]
        if route == '/fragment.html':
            return self.send(artifact().encode(), "text/html; charset=utf-8")
        if route == '/experience/state':
            return self.send({"target":self.server.studio.target})
        if route == '/experience/bridge.js':
            return self.send((HOST/'author_bridge.js').read_bytes(), "application/javascript")
        super().do_GET()

    def end_headers(self):
        if self.path.partition('?')[0] == "/fragment.html":
            self.send_header('Content-Security-Policy', "sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'")
        super().end_headers()


def sources():
    files = {"/material/"+n:RUN/n for n in STEPS[:-1]}
    files["/"] = HOST/"author_entry.html"
    for name in ["author-paper.js","author-paper.css","pangye-design.js","assets/paper/cotton-tile-512.png"]:
        files['/'+name] = PAPER/name
    return files


class CurtainDesk:
    def __init__(self, directory, trial):
        self.trial = trial
        self.target = dict(author_id=read("seed.json")["author_id"], id="curtain-01",
                           work_id="liangzhi-curtain", work_version=1, name="隔一针 · 两指的木帘",
                           manifest_sha256=hashlib.sha256((RUN/"fragment.html").read_bytes()).hexdigest())
        self.k = Kernel(directory, Subscription("gpt-6.3-astra","medium"))
        if not self.k.body.exists("rules/HEAD"):
            self.k.init()
        self.desk = Desk(self.k)
        self.desk.bind_workspace("liangzhi-desk")
        self.jobs, self.lock = {}, threading.Lock()

    def post(self, path, data):
        key = data["event_id"]
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,72}", key):
            raise ValueError("invalid event id")
        if path == "/experience/result":
            return self.jobs.get(key, {"status":"missing"})
        if path == "/experience/applied":
            job=self.jobs[key]
            if job["status"]!="done" or job["plan"]["display"] != data["display"]:
                raise ValueError("没有匹配的操作")
            receipt=dict(call=job["call"], target=self.target, trigger=job["exitId"], event_id=key,
                         display=data["display"], before=data["before"], numbersVisible=data["numbersVisible"])
            with self.desk.lock:
                self.k.events.append("paper_applied",receipt,"desk")
            return receipt
        if path != "/experience/ask" or data["target"] != self.target or not data.get("user","").strip():
            raise ValueError("材料版本不匹配")
        if key not in self.jobs:
            self.jobs[key] = dict(status="listening")
            threading.Thread(target=self.think, args=(key,data), daemon=True).start()
        return self.jobs[key]

    def think(self,key,data):
        start=time.monotonic()
        try:
            target=dict(self.target, stage="play", artifact_ref="fragment.html", visible=data["visible"])
            user=data["user"]
            if data.get("picture"):
                user=[dict(type="text",text=user),dict(type="image_url",image_url={"url":data["picture"]})]
            event=None
            if data.get("observe"):
                raw=data["observe"]
                event=dict(self.target, name="interactions", kind="playback_session", stage="play",
                           artifact_ref="fragment.html", source="freestyle-paper",
                           input_source="synthetic-test" if self.trial else "local",
                           action=raw["action"],event_id=raw["event_id"],elapsed_ms=raw["elapsed_ms"],
                           touches=raw["touches"][-6:])
            focus=relationship.listen(Subscription("gpt-6-luna","low"),user,target,event,images=True)
            self.jobs[key]=dict(status="thinking",quick=focus["listener"]["text"],seconds=round(time.monotonic()-start,1))
            with self.lock:
                request=dict(op="turn",projectId="proj-default",sessionId="curtain",requestId=key,
                             mindId=self.desk.mind_id,version=self.desk.state("proj-default")["version"],
                             anchored=False,format=FORMAT)
                result=relationship.experience_turn(self.desk, request, focus)
            plan=json.loads(result["content"].strip().removeprefix("```json").removesuffix("```"))
            if plan["display"] not in ("keep","curves","numbers","compare"):
                raise ValueError("未知呈现")
            self.jobs[key]=dict(self.jobs[key],status="done",plan=plan,call=result["manifest"]["callId"],
                                exitId=event and event["event_id"],decision=result["decision"])
        except Exception as exc:
            print("turn error", type(exc).__name__,str(exc)[:100],flush=True)
            self.jobs[key]=dict(self.jobs[key],status="error",error="这次没有拿到可执行的回应，作品保持原状。")


FORMAT="""用户正体验作者两指的《隔一针》。你是生生。两指按住木帘的一片，另一指从遮挡下轻推，用户凭夹子两拍松紧分辨距离。只依据本轮原话和实际可见或获准的观察，自主判断需要核对什么、如何分析、什么只是猜想。不知道的不能说已看见。用户想改变参与方式时尽量直接选择已有能力，不承诺尚未执行的动作。
在 text 字段内给一个 JSON 字符串，内部对象为 {"reply":"直接对用户的简短回应","question":"你的问题","method":"分析方法及依据，区分推测和事实","display":"keep"}。display 可由你选择 keep 保持当前，curves 隐藏数字只留两拍曲线，numbers 恢复数字，compare 在作品旁展开作者实测两次手势。用户主动纠正时在 continuity 记录依据和下一次决定。"""


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1",4181),Handler) as server:
        server.origin="http://127.0.0.1:4181"
        server.files=sources()
        server.studio=CurtainDesk(RUN/"interaction",False)
        server.trial=CurtainDesk(RUN/"walkthrough",True)
        print(server.origin+"/",flush=True)
        server.serve_forever()
