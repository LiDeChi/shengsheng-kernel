"""Serve the three isolated worktrees together on loopback. No external publication."""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import asyncio
import subprocess
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shengsheng import relationship
from bridges.listener import listen, experience_turn
from bridges.codex import CodexModel, codex_prompt, parse_turn
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel

REPOS = ROOT.parents[2]
PAPER = REPOS / "freestyle/.worktrees" / ROOT.name / "work"
OPS = REPOS / "social-operation/.worktrees" / ROOT.name
BUNDLE = OPS / "works_pipeline/bundles/last_lamp_game_001"
DIGEST = "e83d09934281121d6755b98eac2c4efa3e1c6227b46ac70a11fc727abe5bfb03"
PROJECT = "proj-default"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bind_work():
    manifest, receipt = read(BUNDLE / "work_manifest.json"), read(BUNDLE / "acceptance_report.json")
    if (hashlib.sha256((BUNDLE / "work_manifest.json").read_bytes()).hexdigest() != DIGEST
            or receipt["manifest_sha256"] != DIGEST or receipt["status"] != "PASS"
            or manifest["work_id"] != receipt["work_id"]):
        raise ValueError("作品版本与验收不符")
    for item in manifest["provenance"]:
        if hashlib.sha256((BUNDLE / item["path"]).read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError(item["path"])
    author = read(OPS / "content/track1_crises/mind/data/mind_state.json")
    credit, = [w for w in author["commissioned_works"] if w["work_id"] == manifest["work_id"]
               and w["mind_id"] == manifest["mind_id"]]
    return dict(author_id=credit["mind_id"], work_id=manifest["work_id"], work_version=manifest["version"],
                manifest_sha256=DIGEST, id="wraith", title=manifest["title"], author=author["pen_name"],
                name="幽灵船", artifact_ref="deliverable/assets/wraith.jpg", stage="play")


class Subscription(CodexModel):
    """Re-use #6 login, ephemeral sessions, output schema and tool restrictions."""
    def __init__(self, model, effort):
        super().__init__(model)
        self.effort, self.picture = effort, None

    def _command(self, cwd, names=None, dialogue=False):
        cmd, options, timeout = super()._command(cwd, names, dialogue)
        if names is not None:
            if "--effort" in cmd:
                cmd[cmd.index("--effort")+1] = self.effort
            else:
                cmd[2:2] = ["--effort", self.effort]
            if self.picture:
                cmd[2:2] = ["--image", self.picture]
        return cmd, options, timeout

    def infer(self, prompt, *, picture=None, dialogue=False):
        # The CLI can spend tens of seconds flushing telemetry after turn.completed.
        # Consume the actual completion and usage event; reap the child separately.
        self.check_login()
        with TemporaryDirectory() as cwd:
            if picture:
                suffix, data = picture
                path = Path(cwd) / ("input" + suffix)
                path.write_bytes(data)
                self.picture = str(path)
            cmd, options, timeout = self._command(cwd, [], dialogue)
            process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True, **options)
            timer = threading.Timer(timeout, process.kill)
            timer.start()
            try:
                process.stdin.write(prompt)
                process.stdin.close()
                lines = []
                for line in process.stdout:
                    lines.append(line)
                    if json.loads(line).get("type") == "turn.completed":
                        return dict(parse_turn("".join(lines), []), driver_input=prompt)
                raise RuntimeError("Codex 未返回完整结果")
            finally:
                def reap():
                    process.wait()
                    timer.cancel()
                threading.Thread(target=reap, daemon=True).start()

    async def run(self, messages, tools=None, **options):
        return await asyncio.to_thread(self.infer, codex_prompt(messages, tools),
                                       dialogue=options.get("dialogue", False))

    def complete(self, messages, tools=None):
        messages = [dict(role="system", content="只知道所给的对象、动作记录和本轮附图。没有实际画面不猜左右、颜色、姿态或方向，缺少证据就明确说看不到。"), *messages]
        if not isinstance(messages[-1]["content"], list):
            return self.infer(codex_prompt(messages, None))
        parts = messages[-1]["content"]
        image, = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
        kind, _, data = image.partition(",")
        if kind not in ("data:image/png;base64", "data:image/jpeg;base64"):
            raise ValueError("仅支持 PNG 或 JPEG")
        text = "\n".join(p["text"] for p in parts if p["type"] == "text")
        prompt = codex_prompt([*messages[:-1], dict(role="user", content=text)], None)
        return self.infer(prompt, picture=(".png" if "png" in kind else ".jpg", base64.b64decode(data, validate=True)))


def observation(target, event, source):
    # Adopt the operations team's field contract, never its sample identity or opinions.
    return {**{k: target[k] for k in ("id", "author_id", "work_id", "work_version", "manifest_sha256",
                                      "stage", "artifact_ref")},
            "name": "interactions", "kind": "playback_session", "action": "exit",
            "event_id": event["event_id"], "elapsed_ms": event["elapsed_ms"],
            "source": "freestyle-paper", "input_source": source}


class Paper(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, data, mime="application/json", status=200):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/experience/state":
            return self.send(self.server.studio.state())
        path = self.server.files.get(route)
        if not path or not path.is_file():
            return self.send({"error": "not found"}, status=404)
        source = path.read_bytes()
        if path.name == "creation-paper.html":
            source = source.replace(b"</head>", b'<script defer src="/experience/bridge.js"></script></head>')
        self.send(source, mimetypes.guess_type(str(path))[0] or "application/octet-stream")

    do_HEAD = do_GET

    def do_POST(self):
        if (self.headers.get("Origin") != self.server.origin or self.headers.get_content_type() != "application/json"):
            return self.send({"error": "仅限本机纸面"}, status=403)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 4000000:
                raise ValueError("请使用小于 3 MB 的图片")
            data = json.loads(self.rfile.read(size))
            self.send((self.server.trial if data.get("trial") else self.server.studio).post(self.path, data))
        except (ValueError, KeyError, TypeError, relationship.RelationshipError) as error:
            self.send({"error": str(error)[:125]}, status=400)


def files():
    selected = {"/": PAPER / "creation-paper.html",
                "/last-lamp/author.jpg": OPS / "runs/evidence/persona_assets/chen_yu/chen_yu_desk_working.jpg"}
    for name in ("creation-paper.html", "creation-paper.js", "creation-paper.css", "creation-game.js", "pangye-design.js"):
        selected["/" + name] = PAPER / name
    selected["/experience/bridge.js"] = ROOT / "scripts/experience_bridge.js"
    selected["/assets/paper/cotton-tile-512.png"] = PAPER / "assets/paper/cotton-tile-512.png"
    selected["/last-lamp/work_manifest.json"] = BUNDLE / "work_manifest.json"
    for item in read(BUNDLE / "work_manifest.json")["provenance"]:
        selected["/last-lamp/" + item["path"]] = BUNDLE / item["path"]
    return selected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=4179)
    parser.add_argument("--state", type=Path, default=ROOT / ".telemetry" / "creation-paper")
    parser.add_argument("--test", action="store_true", help="mark actions synthetic-test")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Paper) as server:
        server.origin = f"http://127.0.0.1:{server.server_port}"
        server.files = files()
        server.studio = Studio(args.state, args.test)
        server.trial = Studio(args.state / "synthetic", True)
        print(server.origin + "/", flush=True)
        server.serve_forever()


class Studio:
    def __init__(self, folder, test):
        self.target = bind_work()
        self.test = test
        self.main = Subscription("gpt-6.3-astra", "medium")
        self.kernel = Kernel(folder / "body", self.main)
        if not self.kernel.body.exists("rules/HEAD"):
            self.kernel.init()
        self.desk = Desk(self.kernel)
        self.desk.bind_workspace("creation-paper")
        self.jobs = {}
        self.lock = threading.Lock()

    def state(self):
        return dict(target=self.target, test=self.test, listener="gpt-6-luna", main=self.main.name)

    def post(self, path, data):
        if path == "/experience/applied":
            job = self.jobs[data["event_id"]]
            if job["status"] == "done":
                receipt = dict(call=job["call"], exitId=job["exitId"], event_id=data["event_id"],
                               material=data["material"], paused=data["paused"], target=self.target)
                with self.desk.lock:
                    self.kernel.events.append("paper_applied", receipt, "desk")
                return receipt
        if path == "/experience/result":
            return self.jobs.get(data["event_id"], {"status":"missing"})
        if path != "/experience/ask" or data.get("allow") is not True:
            raise ValueError("未授权本次提问")
        target = self.target
        for row in (data, data.get("exit") or data):
            if any(row.get(key) != target[key] for key in ("id","author_id","work_id","work_version","manifest_sha256")):
                raise ValueError("作品或角色版本已变，请重新进入")
        key = data["event_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", key) or not 0 < len(data["user"].strip()) <= 1500:
            raise ValueError("请用一句话告诉生生")
        if key not in self.jobs:
            self.jobs[key] = dict(status="listening")
            threading.Thread(target=self.think, args=(key, data), daemon=True).start()
        return self.jobs[key]

    def think(self, key, data):
        started = time.monotonic()
        try:
            user = data["user"]
            target = dict(self.target, stage=data["material"], artifact_ref=data["artifact_ref"])
            event = None
            if data.get("exit"):
                raw = data["exit"]
                if raw["action"] != "exit":
                    raise ValueError("missing exit")
                event = observation(dict(target,stage="play",artifact_ref="deliverable/index.html"), raw,
                                    "synthetic-test" if self.test else "local-replay")
                event["state"] = {k:raw["state"][k] for k in ("mode","wave","score","paused") if k in raw["state"]}
            content = user
            if data.get("picture"):
                content = [dict(type="text", text=user),dict(type="image_url", image_url={"url":data["picture"]})]
            focus = listen(Subscription("gpt-6-luna","low"), content, target, event, images=True)
            elapsed = round(time.monotonic()-started, 1)
            self.jobs[key] = dict(status="thinking", quick=focus["listener"]["text"], seconds=elapsed)
            with self.lock:
                req = dict(op="turn",projectId=PROJECT,sessionId="creation-paper",requestId=key,
                           mindId=self.desk.mind_id,version=self.desk.state(PROJECT)["version"],anchored=False,
                           format=FORMAT)
                result = experience_turn(self.desk, req, focus)
            plan = json.loads(result["content"].strip().removeprefix("```json").removesuffix("```"))
            if plan["material"] not in ("motion","original","scene","keep"):
                raise ValueError("unknown presentation")
            self.jobs[key] = dict(self.jobs[key], status="done", plan=plan, call=result["manifest"]["callId"],
                                  exitId=event and event["event_id"], decision=result["decision"])
        except Exception as exc:
            print("experience failed", type(exc).__name__,str(exc)[:90],flush=True)
            self.jobs[key] = dict(self.jobs[key], status="error", error="这次没有得到可执行的回应，纸面保持原状。")


FORMAT = """这是《最后一盏灯》纸面。你是生生，按用户原话与体验观察，自己选择要查的问题与判断方法，明确观察与猜测，退出时长不能证明喜好。快助手只负责理解指代。
text 字段必须是一个 JSON 字符串，其内部对象为 {"reply":"给用户一两句简短回应","question":"待核对的问题","method":"你选择的分析方式与依据","material":"keep","paused":null}。
material 由你选择，original 显示船的角色原图，motion 显示受光动作慢放，scene 显示实机截图，keep 保持当前纸面。paused 仅表示纸面动作暂停，true 暂停、false 恢复、null 不改。不改变游戏进度，不替作者改作。尚未收到执行回执。"""


if __name__ == "__main__":
    main()
