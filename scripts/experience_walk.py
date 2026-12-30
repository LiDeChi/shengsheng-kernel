"""One continuous, synthetic browser walk. Explicit subscription opt-in is required."""
import argparse
import base64
import json
from pathlib import Path
import time
from playwright.sync_api import sync_playwright, expect

ORIGIN = "http://127.0.0.1:4179"
QUESTION = "我退出不是因为不喜欢它，是想先看清它原本的样子。请把这艘船切回原图。顺便告诉我，我附的图上画了什么？"


def walk(page, dest):
    errors, events = [], []
    page.on("pageerror",lambda err: errors.append(str(err)))
    page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(ORIGIN+"/") else route.abort())
    page.goto(ORIGIN+"/?walkthrough=1")
    page.wait_for_function("() => window.LightnessCreationPaper && [...document.images].every(i=>i.naturalWidth)")
    page.evaluate("""() => {
      window.walk=[];
      for (const name of ['lightness:experience','lightness:game-action'])
        addEventListener(name,e=>{const {image,...details}=e.detail; walk.push(details)});
    }""")
    page.wait_for_timeout(1050)
    def shot(name):
        page.screenshot(path=dest/(name+".png"))
        print(name,flush=True)
    shot("01-paper")
    for material in ("original", "motion"):
        page.locator('[data-material="'+material+'"]').click()
        page.wait_for_timeout(950)
    page.locator("#wraith").hover()
    page.wait_for_timeout(800)
    page.locator("#wraith").click()
    game=page.locator("#game").element_handle().content_frame()
    game.wait_for_function("() => window.__lamp?.state.enemies >= 2",timeout=10000)
    expect(page.locator("#paper")).to_be_hidden()
    page.mouse.move(860,340,steps=10)
    page.keyboard.press("f")
    game.wait_for_function("() => __lamp.state.flareCD>0")
    page.wait_for_timeout(450)
    shot("02-play")
    page.keyboard.press("p")
    game.wait_for_function("() => __lamp.state.paused")
    paused=game.evaluate("() => __lamp.state.flareCD")
    page.keyboard.press("Escape")
    expect(page.locator("#wraith")).to_be_focused()
    page.wait_for_timeout(900)
    page.keyboard.press("Enter")
    expect(page.locator("#game")).to_be_visible()
    page.wait_for_timeout(750)
    assert game.evaluate("() => __lamp.state.paused && __lamp.state.flareCD") == paused
    page.keyboard.press("p")
    page.wait_for_timeout(1800)
    page.keyboard.press("Escape")
    expect(page.locator("#game")).to_be_hidden()
    expect(page.locator("#wraith")).to_be_focused()
    page.locator("#support input[type=checkbox]").check()
    page.locator("#question").fill(QUESTION)
    # A synthetic drawing, never a user's screenshot or a file from the workspace.
    png=page.evaluate("""() => {
      const c=document.createElement('canvas'); c.width=400; c.height=220;
      const g=c.getContext('2d');g.fillStyle='white';g.fillRect(0,0,400,220);
      g.fillStyle='#dd342e';g.beginPath();g.arc(86,110,52,0,Math.PI*2);g.fill();
      g.fillStyle='#234ad9';g.fillRect(246,58,104,104);return c.toDataURL().split(',')[1];
    }""")
    page.locator("#image").set_input_files(dict(name="图形.png",mimeType="image/png",buffer=base64.b64decode(png)))
    shot("03-exit")
    start=time.monotonic()
    page.locator("#ask").click()
    page.wait_for_function("""() => {const s=document.querySelector('#reply').textContent;return s && !s.startsWith('等生生')}""",timeout=165000)
    print("first",round(time.monotonic()-start,1),page.locator('#reply').inner_text()[:150],flush=True)
    shot("04-listener")
    page.wait_for_function("() => document.querySelector('#reply details') || document.querySelector('#reply').innerText.includes('没有得到')",timeout=165000)
    if not page.locator('#reply details').count():
        raise RuntimeError(page.locator('#reply').inner_text())
    page.locator('#reply summary').click()
    page.wait_for_timeout(900)
    shot("05-decision")
    events=page.evaluate("window.walk")
    last=events[-1]
    info=page.evaluate("""async key=>(await fetch('/experience/result',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({event_id:key,trial:true})})).json()""",last['event_id'])
    print(json.dumps(info,ensure_ascii=False)[:1000],flush=True)
    assert info["exitId"]==events[-2]["event_id"] and events[-2]["action"]=="exit"
    assert last["user"]==QUESTION and last["id"]==events[-2]["id"]=="wraith"
    assert page.evaluate("LightnessCreationPaper.state().material")=="original"
    page.locator("#wraith").scroll_into_view_if_needed()
    page.wait_for_timeout(1500)
    shot("06-next")
    assert not errors, errors[:3]


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-subscription",action="store_true",required=True)
    args=parser.parse_args()
    dest=Path(__file__).resolve().parents[1]/".telemetry"/("paper-"+time.strftime("%H%M%S"))
    dest.mkdir(parents=True)
    print(dest,flush=True)
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(headless=True,args=["--disable-background-networking","--no-proxy-server"])
        size=dict(width=1360,height=1000)
        context=browser.new_context(viewport=size,record_video_dir=dest,record_video_size=size,service_workers="block")
        page=context.new_page()
        try: walk(page,dest)
        finally:
            context.close()
            browser.close()
