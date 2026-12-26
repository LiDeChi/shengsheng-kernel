"""Protocol-only Model pair for evals/habitat_e2e.py --scripted.

The models consume only assembled messages and emit normal tool calls. The
two reference documents are local HTTPS fixtures, not live internet results.
"""
import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from tiktoken import get_encoding

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shengsheng.desk import make_server, write_link
from shengsheng.kernel import Kernel
from shengsheng.models import count_prompt

DOCUMENTS = {
    "json-base": ("https://www.rfc-editor.org/rfc/rfc8259.txt",
                  "Local fixture | RFC 8259, section 2\nA JSON text is a serialized value.\n"),
    "json-python": ("https://docs.python.org/3/library/json.html",
                    "Local fixture | Python json\njson.loads decodes a JSON string into a Python object.\n"),
}
ORIGINS = {url: slug for slug, (url, _) in DOCUMENTS.items()}


class LocalDocuments(httpx.AsyncBaseTransport):
    """Route only these checked world URLs to an isolated TLS listener."""

    def __init__(self, port, ca):
        self.port = port
        self.context = ssl.create_default_context(cafile=ca)

    async def __aenter__(self):
        self.net = httpx.AsyncHTTPTransport(verify=self.context, trust_env=False)
        await self.net.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self.net.__aexit__(*args)

    async def handle_async_request(self, request):
        host = request.headers["host"]
        url = request.url.copy_with(host=host)
        if request.method != "GET" or str(url) not in ORIGINS:
            raise ValueError("Unregistered test document")
        # The production fetcher already checked DNS and pinned a public IP.
        # Test routing changes only the socket destination. Verify the fixture's
        # localhost certificate and retain the original Host for path matching.
        request.url = url.copy_with(host="127.0.0.1", port=self.port)
        request.extensions["sni_hostname"] = "localhost"
        return await self.net.handle_async_request(request)


@contextmanager
def documents(log, listener):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = "https://" + self.headers["Host"] + self.path
            if url not in ORIGINS:
                return self.send_error(404)
            slug = ORIGINS[url]
            data = DOCUMENTS[slug][1].encode()

            def mark(phase):
                with log.open("a") as out:
                    print(json.dumps(dict(url=url, slug=slug, phase=phase, ts=time.time())), file=out)

            mark("start")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if slug == "json-base":
                # Exercise real concurrent turns while the response is outstanding.
                if not listener.batch.wait(3):
                    # Send the first line while slower CI machines finish the batch.
                    # Bound both reads below the client's normal five-second timeout.
                    prefix, data = data.split(b"\n", 1)
                    self.wfile.write(prefix + b"\n")
                    listener.batch.wait(3)
                time.sleep(.5)
            mark("end")
            self.wfile.write(data)

    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        cert, key = Path(tmp) / "cert.pem", Path(tmp) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", key, "-out", cert], check=True, stderr=subprocess.PIPE)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield LocalDocuments(server.server_port, str(cert))
        finally:
            server.shutdown()


def reply(messages, tools, text, *actions):
    calls = [dict(id=f"call_{i}", name=name, args=args) for i, (name, args) in enumerate(actions)]
    content = text + (json.dumps(calls, ensure_ascii=False, separators=(",", ":")) if calls else "")
    return dict(text=text, tool_calls=calls, prompt_tokens=count_prompt(messages, tools),
                completion_tokens=len(get_encoding("o200k_base").encode_ordinary(content)))


class Listener:
    name = "scripted-listener"

    def __init__(self):
        self.batch = threading.Event()
        self.lock = threading.Lock()
        self.seen = set()

    def complete(self, messages, tools=None):
        question = messages[-1]["content"]
        number = re.search(r"(\d+) 加 1", question)
        if number:
            with self.lock:
                self.seen.add(int(number[1]))
                if len(self.seen) == 12:
                    self.batch.set()
            return reply(messages, tools, str(int(number[1]) + 1))
        if "这里" in question:
            for m in messages[:-1]:
                try:
                    data = json.loads(m["content"])
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("recent"):
                    recent = data["recent"]
                    target = recent[-1].get("target")
                    values = [e.get("value") for e in recent if e.get("target") == target]
                    same = len(values) > 1 and len(set(values)) == 1
                    detail = "，重试后参数没有变化" if same else ""
                    return reply(messages, tools, f"{target} 最近的值是 {values}{detail}。")
            return reply(messages, tools, "没有可用的操作记录。")
        return reply(messages, tools, "已交给后台。", ("upward_signal", {"request": question}))


def section(messages, name, default):
    for msg in messages:
        label, _, data = msg["content"].partition("\n")
        if label == name:
            return json.loads(data)
    return default


def work(stage, title, html, objects=()):
    return "stage_work", dict(stageId=stage, title=title, html=html, objects=list(objects),
                              permanence="ephemeral")


def fetch(slug):
    return "world_fetch", dict(slug=slug, url=DOCUMENTS[slug][0])


def companion(obj):
    return (f"""<button id="{obj['object_id']}" onclick="LightnessStage.touchObject("""
            f"""'{obj['object_id']}','{obj['kind']}','click',120)">{obj['name']}</button>""")


class Mind:
    name = "scripted-mind"

    def __init__(self, ready):
        self.ready = ready

    def complete(self, messages, tools=None):
        reasons = section(messages, "请求", [])
        task = " ".join(r.get("request", "") for r in reasons if isinstance(r, dict))
        actions = []
        if "mixer" in task:
            objects = [dict(object_id=key, name=key, kind="character" if key == "fox" else "item",
                            appearance=key) for key in ("fox", "bell", "pen", "leaf", "book")]
            actions.append(("evolve_resident", dict(resident_id="json-course", kind="thread", title="JSON 主线",
                          anchor=dict(slot="top", order=1), pinnedMorphLevel="L1",
                          html='<output data-stage-state="lesson"></output>', state=dict(lesson="JSON 基础"))))
            actions.append(work("mixer", "实验 A", "".join(map(companion, objects)), objects))
        elif "json-base" in task:
            # The browser records the actual reply before it can start the batch.
            # Synchronize before opening the measured HTTPS interval.
            deadline = time.monotonic() + 30
            while not self.ready.exists():
                if time.monotonic() > deadline:
                    raise TimeoutError("Missing browser-ready barrier")
                time.sleep(.05)
            actions += [fetch("json-base"), work("lab", "缩进练习", """
                <input id="indent" type="range" min="0" max="8"
                  oninput="LightnessStage.emit('tune',{scene:'json',target:'indent',value:+this.value})">
                <button onclick="LightnessStage.emit('retry_loop',{scene:'json',target:'indent',
                  value:+document.getElementById('indent').value})">重试</button>""")]
        elif "json-python" in task:
            actions.append(fetch("json-python"))
            for row in section(messages, "常驻", []):
                if row["resident_id"] == "json-course" or row["kind"] == "character":
                    actions.append(("evolve_resident", dict(resident_id=row["resident_id"],
                                    state=dict(lesson="Python json.loads"), unread_note="新增 JSON 解码示例")))
        elif "sky" in task:
            objects = [dict(object_id=o["object_id"], kind=o["type"], name=o["name"], appearance=o["appearance"])
                       for o in section(messages, "收藏与笔记", {}).get("favorites", [])]
            actions.append(work("sky", "观星 B", "<p>一起找星星</p>" + "".join(map(companion, objects)), objects))
        elif any(r.get("stage") == "lab" for r in reasons):
            # Always try again. The real delivery policy must suppress the second proposal.
            actions.append(work("hint", "缩进提示", "<details><summary>提示</summary>试试两个空格。</details>"))
        return reply(messages, tools, "已处理。" if actions else "收到。", *actions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--body", type=Path, required=True)
    parser.add_argument("--link", type=Path, required=True)
    args = parser.parse_args()
    # The production fetcher resolves public origins even with local TLS routing.
    # Query A and AAAA on separate sockets in glibc so a lost parallel reply
    # cannot consume five seconds of the real eight-second document deadline.
    os.environ.setdefault("RES_OPTIONS", "single-request-reopen timeout:1 attempts:2")
    os.environ["SHENGSHENG_WORLD_HOSTS"] = ",".join(httpx.URL(url).host for url in ORIGINS)
    kernel = Kernel(args.body, Mind(args.body.parent / "browser-ready"), evolve=True)
    kernel.listener_model = Listener()
    with documents(args.body.parent / "world.jsonl", kernel.listener_model) as transport:
        kernel.transport = transport
        with make_server(kernel) as server:
            write_link(args.link, server.server_port, server.token)
            print(f"desk on 127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
