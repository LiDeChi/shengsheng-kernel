"""Exercise a fresh body via a real paired Freestyle page. Never point this at a user's body."""
import argparse
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

import httpx
from playwright.sync_api import Error as BrowserError, sync_playwright, expect

from shengsheng.assembler import ledger_totals
from shengsheng.desk import make_server, write_link
from shengsheng.kernel import Kernel
from shengsheng.replay import replay_all
from . import perception
from .story import (HERE, PROJECT, SURFACE, WORLD, Listener, ReadingDesk,
                    install_world, world_job, write_json)


@contextmanager
def paired(k, work):
    with tempfile.TemporaryDirectory() as tmp, make_server(k) as server:
        scratch = Path(tmp)
        link = scratch/"link.json"
        write_link(link, server.server_port, server.token)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = dict(PATH=os.environ["PATH"], HOME=tmp, NESP_DESK="0", BECOMING_LINK_FILE=str(link),
                   BECOMING_DESK="1", LIGHTNESS_DISABLE_AUTO_UPDATE="1")
        with subprocess.Popen([sys.executable, "-B", str(work/"pangye-server.py"), "--host", "127.0.0.1",
                               "--port", "0", "--data-dir", str(scratch/"data"), "--ready-json",
                               "--no-open-browser", "--dev-work", str(work)], cwd=tmp, env=env,
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                url = "http://127.0.0.1:" + str(json.loads(proc.stdout.readline())["port"])
                with httpx.Client(base_url=url, trust_env=False) as client:
                    owner = client.get("/api/v1/local-workspace", headers={"X-Pangye-Workspace":"1"}).raise_for_status()
                    client.headers.update({"Origin":url, "Referer":url+"/", "Sec-Fetch-Site":"same-origin",
                                           "X-Pangye-Becoming":owner.json()["instanceId"]})
                    def send(op, **extra):
                        return client.post("/api/v1/becoming/desk", json=dict(op=op, projectId=PROJECT, **extra)).raise_for_status()
                    state = send("state", cursor=0).json()
                    assert not state["share"] and state["mindStatus"]["stageSignals"]
                    turn = send("turn", version=state["version"], mindId=state["mindId"], sessionId="reading",
                                requestId="open", user="读陈隅的阿根廷危机稿，附两份原文摘记。",
                                free=False, anchored=False, sources={}, desk=[], surfaceTools=SURFACE)
                    assert any(row.startswith("data: ") and json.loads(row[6:])["type"] == "done"
                               for row in turn.text.splitlines()), turn.text[:300]
                    yield url, send
            finally:
                proc.terminate()
                server.shutdown()


def read(page, k, output):
    stage = page.locator(".paper-native.env-stage")
    frame = stage.frame_locator("iframe")
    panel = page.locator(".paper-native.agent-steps")
    events = []

    def click(*ids):
        def ack(response):
            if not response.url.endswith("/api/v1/becoming/desk") or response.request.method != "POST":
                return False
            payload = response.request.post_data_json
            rows = payload.get("stage",{}).get("objects",[])
            return response.ok and any(o.get("object_id")==ids[-1] and o.get("triggers") for o in rows)
        with page.expect_response(ack, timeout=16000) as result:
            for key in ids:
                frame.locator(f'[data-object-id="{key}"]').click()
        assert result.value.ok, result.value.status
        packet = result.value.request.post_data_json["stage"]
        assert all(not set(o).intersection(("name","state","memory","program")) for o in packet["objects"])
        events.append({"clicked":ids, "at":packet["at"], "status":result.value.status})

    expect(stage).to_have_count(1, timeout=20000)
    expect(frame.locator("h2")).to_contain_text("251")
    click("source_a","source_b")
    forecast = perception.inspect(k)["prediction"]
    assert forecast and not perception.inspect(k)["pending"] and len(k.model.log) == 1
    stage.locator('[data-paper-act="favorite"]').click()
    page.wait_for_function("() => LightnessHarness.liveState().favorites.some(x => x.object_id==='source_b' && x.linked)")
    for _ in range(3):
        click("source_a","source_b")
        if perception.inspect(k).get("pending") or perception.inspect(k).get("issued"):
            break
    expect(panel).to_be_visible(timeout=18000)
    expect(panel.locator(".paper-line")).to_have_count(3)
    panel.locator("button").first.click()
    expect(panel.locator(".paper-detail").first).to_contain_text("250")
    page.wait_for_function("() => LightnessHarness.liveState()?.mindStatus?.interpreter?.samples > 0")
    observed = page.evaluate("() => LightnessHarness.liveState().mindStatus.interpreter")
    assert observed["windowSeconds"] == 120 and observed["distribution"]["触发互动"] > 0
    page.mouse.move(5,5)
    page.screenshot(path=output/"compare.png", full_page=True)
    click("checking")
    expect(panel).not_to_be_visible(timeout=45000)
    assert perception.inspect(k)["history"][-1]["result"] == "checking"
    # Check recovery across a page reload; this reuses the real persistent cursor.
    page.reload()
    expect(frame.locator("h2")).to_contain_text("251", timeout=15000)
    page.wait_for_function("() => window.LightnessHarness?.liveState?.()?.favorites?.length===1")
    before = len(k.model.log)
    for _ in range(3):
        click("source_a","source_b")
    quiet = perception.inspect(k)
    assert quiet["prediction"]["prior"]=="checking" and quiet["pending"] is None
    assert len(k.model.log)==before and not panel.is_visible()
    click("help")
    expect(page.locator(".paper-native.agent-steps:visible")).to_have_count(1, timeout=15000)
    click("keep")
    report = perception.inspect(k)
    assert report["history"][-1]["action"]["channel"] == "help"
    assert report["history"][-1]["result"] == "keep"
    frame.locator("h2").click()  # end focus and dwell before the author starts
    page.mouse.move(5,5)
    revision = page.evaluate("() => LightnessPaper.stage('chenyu').snapshot().hash")
    return dict(origin="playwright_simulation", windows=events, forecast=forecast, observed=observed,
                corrected_prior=quiet["prediction"]["prior"], correction_silenced=True,
                outcomes=[dict(outcome=h["result"], channel=h["action"]["channel"], id=h["action"]["id"])
                          for h in report["history"] if h["action"]], revision=revision,
                comprehension=None, real_reader=None)


def revise(k, evidence, output):
    # Pass observations only. Do not send the reading log or model's guesses as a reader's testimony.
    summary = {key:evidence[key] for key in ("origin","outcomes","corrected_prior","comprehension")}
    reviews = (HERE/"evaluation/reviews.json").read_text()
    with k.lock:
        k._evolve(dict(writes={WORLD+"feedback.json":json.dumps(summary,ensure_ascii=False),
                               WORLD+"reviews.json":reviews}), "designer")
    article = world_job(k, "article", "article 结合四席意见、经历和标明为模拟的交互修订初稿。保留一位作者，不虚构用户证言。",
                        ["sources.json","history.jsonl","draft.md","feedback.json","reviews.json"])
    assert article.strip()!=k.body.read(WORLD+"draft.md","editor").decode().strip()
    (output/"article.md").write_text(article)
    transfer = world_job(k, "transfer", "transfer 从同一场危机里选一笔新账，以陈隅的视角独立成篇，检验上一次改正的错误是否重现。",
                         ["sources.json","history.jsonl","expectations.json","article.md","feedback.json"])
    assert transfer.strip()!=article.strip()
    (output/"transfer.md").write_text(transfer)
    # Never apply an old verdict to a newly generated manuscript.
    review = (HERE/"evaluation/second_reviews.json").read_text()
    if sha256(article.encode()).hexdigest() != json.loads(review)["article_sha256"]:
        return "article.md", article
    with k.lock:
        k._evolve({"writes":{WORLD+"second_reviews.json":review}}, "designer")
    final = world_job(k, "final", "final 对照复审意见，复核推演条件。由陈隅决定取舍，交回可独立阅读的定稿。",
                      ["sources.json","history.jsonl","article.md","second_reviews.json"])
    (output/"final.md").write_text(final)
    return "final.md", final


def run(output, work, writer):
    output.mkdir(parents=True, exist_ok=False)
    driver = ReadingDesk(writer, output)
    k = driver.k = Kernel(output/"body", driver, evolve=True)
    k.init()
    perception.install(k, retract=True)
    install_world(k)
    k.listener_model = Listener()
    world_job(k, "draft", "draft 取本次调查的第一版稿件。", ["sources.json","history.jsonl"])
    errors = []
    with paired(k, work) as (url,send), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or shutil.which("chromium"))
        page = browser.new_page(viewport={"width":1440,"height":1080}, locale="zh-CN")
        page.on("pageerror", lambda exc:errors.append(str(exc)))
        page.set_default_timeout(15000)
        try:
            page.goto(url)
            page.wait_for_function("() => window.LightnessHarness?.liveState?.()?.mindStatus && window.PangyeAgents?.ready")
            evidence = read(page,k,output)
            evidence["review"] = perception.review(k)["channels"]
            write_json(output/"feedback.json", evidence)
            # No chat between the original request and the end of the interaction.
            assert len([e for e in k.events.read("audit") if e["type"]=="user_message"])==1
            displayed, article = revise(k,evidence,output)
            evidence["displayed"] = displayed
            with k.lock:
                k.enqueue(dict(project=PROJECT,kind="manuscript_ready",revision=evidence["revision"],
                               proofread=displayed=="final.md"))
            frame = page.frame_locator(".paper-native.env-stage iframe")
            expect(frame.locator("small").first).to_contain_text("修订稿", timeout=18000)
            title, *paragraphs = re.split(r"\n\s*\n", article.strip())
            expect(frame.locator("h2")).to_have_text(title.removeprefix("# "))
            body = [re.sub(r"\[([^\]]+)\]\(https://[^)]+\)", r"\1", s) for s in paragraphs]
            expect(frame.locator("p:not([aria-live])")).to_have_text(body)
            page.screenshot(path=output/"article.png", full_page=True)
            state = send("state",cursor=0).json()
            assert not state["share"] and not state["lastShared"] and len(state["favorites"])==1
            for event in k.events.read("audit"):
                if event["type"] in ("queued","desk_signal","wake"):
                    assert "dwellMs" not in json.dumps(event["data"])
            assert len(state["outbox"])==5 and not errors, (driver.log,errors)
            assert state["outbox"] == send("state",cursor=0).json()["outbox"]
            evidence.update(writer=writer,actions=driver.log,linked=state["favorites"][0]["linked"],
                            listener_requests=1,shared=False,errors=errors)
        except Exception as exc:
            print(type(exc).__name__, str(exc), driver.log, errors, flush=True)
            # A stalled renderer can also fail to take a screenshot. Preserve the first exception.
            with suppress(BrowserError, OSError):
                page.screenshot(path=output/"failure.png", full_page=True, timeout=4000)
            raise
        finally:
            browser.close()
    rows = k.body.ledger_rows()
    evidence["sandbox_failures"] = sum(bool(row.get("failed")) for row in rows if row["op"]=="sandbox")
    costs = ledger_totals(rows, lambda row:row["op"])
    restored = {}
    replay = replay_all(Kernel(output/"body", driver), restored)
    assert not replay["failed"] and replay["log_chain_ok"], replay
    for name in {"article.md","transfer.md",displayed}:
        assert restored[WORLD+name] == (output/name).read_bytes()
    evidence.update(replay=replay,costs=costs)
    write_json(output/"result.json",evidence)
    print(output, replay, evidence["outcomes"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,required=True,help="new directory only")
    parser.add_argument("--freestyle",type=Path,default=HERE.parents[2]/"freestyle")
    parser.add_argument("--writer",choices=["archive","exchange","openai"],default="archive")
    args=parser.parse_args()
    run(args.output.resolve(), args.freestyle.resolve()/"work",args.writer)
