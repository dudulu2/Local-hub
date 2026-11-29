"""End-to-end regression for the packaged smart UI, with real Edge and FFmpeg."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import launcher
import media_probe
from playwright.sync_api import sync_playwright
from smoke_browser import find_edge
from smoke_compat import make_video


def serve(httpd):
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    assert launcher.wait_health(url, 5)
    return url


def check_state(page, expected):
    def get():
        return page.request.get("/api/user-state").json()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        data = get()
        if set(data["favorites"]) == set(expected):
            return data
        time.sleep(.15)
    raise AssertionError(get())


def check_center(page, portrait):
    result = page.evaluate("""() => {
        const d=document.querySelector('#viewer').getBoundingClientRect();
        const s=document.querySelector('#viewerStage').getBoundingClientRect();
        const v=document.querySelector('#videoPlayer');
        const b=v.getBoundingClientRect(), c=getComputedStyle(v);
        return {dialogCenter:d.x+d.width/2,screenCenter:innerWidth/2,
          stageCenter:s.x+s.width/2,videoCenter:b.x+b.width/2,
          stageY:s.y+s.height/2,videoY:b.y+b.height/2,
          width:v.videoWidth,height:v.videoHeight,fit:c.objectFit,pos:c.objectPosition,
          stageWidth:s.width,stageHeight:s.height};
    }""")
    assert result["width"] > 0 and result["height"] > 0, result
    assert (result["height"] > result["width"]) == portrait, result
    assert abs(result["dialogCenter"]-result["screenCenter"]) <= 2, result
    assert abs(result["stageCenter"]-result["screenCenter"]) <= 2, result
    assert abs(result["videoCenter"]-result["stageCenter"]) <= 2, result
    assert abs(result["videoY"]-result["stageY"]) <= 2, result
    assert result["fit"] == "contain" and result["pos"] == "50% 50%", result


def main():
    edge = find_edge()
    assert edge, "Microsoft Edge is required"
    exe = media_probe.ffmpeg_exe()
    assert exe
    with tempfile.TemporaryDirectory(prefix="localhub-regression-",ignore_cleanup_errors=True) as tmp:
        root = Path(tmp) / "media"
        root.mkdir()
        (root / "target").mkdir()
        make_video(exe,root/"native.mp4","libx264")
        make_video(exe,root/"portrait.mp4","libx264",size="180x320")
        make_video(exe,root/"sample.ts","libx264",["-f","mpegts"])
        make_video(exe,root/"target"/"marker.mp4","libx264")
        httpd, _ = launcher.create_http_server(root, preferred_port=0)
        old_url = serve(httpd)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=str(edge),headless=True,
                    args=["--autoplay-policy=no-user-gesture-required","--disable-extensions","--no-proxy-server"])
                try:
                    context = browser.new_context(viewport={"width":1280,"height":900},base_url=old_url)
                    first = context.new_page()
                    first.add_init_script("""localStorage.setItem('localhub:favorites',JSON.stringify(['portrait.mp4']));
                      localStorage.setItem('localhub:progress',JSON.stringify({'portrait.mp4':{time:0.6,duration:3,at:1}}));""")
                    first.on('pageerror',lambda e: print('PAGE ERROR:', e,flush=True))
                    first.on('response',lambda r: print('HTTP',r.status,r.url,flush=True) if r.status>=400 else None)
                    first.goto(old_url)
                    first.locator('.card[data-id="portrait.mp4"] [data-fav].on').wait_for(timeout=20000)
                    assert check_state(first,["portrait.mp4"])["progress"]["portrait.mp4"]["time"] == 0.6
                    second = context.new_page()
                    second.goto(old_url)
                    second.locator('.card[data-id="sample.ts"] [data-fav]').wait_for(timeout=20000)
                    first.locator('.card[data-id="native.mp4"] [data-fav]').click()
                    check_state(first,["portrait.mp4","native.mp4"])
                    second.locator('.card[data-id="sample.ts"] [data-fav]').click()
                    check_state(second,["portrait.mp4","native.mp4","sample.ts"])
                    print("Edge legacy migration + two-tab favorites: passed",flush=True)

                    # Open real native and remuxed videos. Verify actual decoded frame
                    # dimensions and viewport-centered layout, not merely CSS text.
                    for name,portrait,compat in (("native.mp4",False,False),("portrait.mp4",True,False),("sample.ts",False,True)):
                        first.locator(f'.card[data-id="{name}"] .card-title').click()
                        first.wait_for_function("""() => {
                          const v=document.querySelector('#videoPlayer');
                          return v.videoWidth>0 && v.readyState>=2 && v.currentTime>0.15;
                        }""",timeout=30000)
                        check_center(first,portrait)
                        mode=first.locator("#playMode").inner_text()
                        if compat:
                            assert "封装" in mode,mode
                            assert "/api/compat/file" in first.locator("#videoPlayer").evaluate("(v)=>v.currentSrc")
                        else:
                            assert "原生" in mode,mode
                        first.locator("#closeViewer").click()
                        first.locator("#viewer").wait_for(state="hidden")
                        print(f"Edge decoded {name}: centered, {'remux' if compat else 'native'}",flush=True)

                    moved=first.request.post("/api/manage",data={"action":"move","paths":["sample.ts"],"folder":"target","create":False})
                    assert moved.ok,moved.text()
                    assert moved.json()["ok"],moved.text()
                    check_state(first,["portrait.mp4","native.mp4","target/sample.ts"])
                    context.close()
                    httpd.shutdown();httpd.server_close()

                    # Reuse the installed handler stack with a fresh MediaStore and
                    # a new origin. No old localStorage is seeded at the new port.
                    httpd,_=launcher.create_http_server(root, preferred_port=0)
                    new_url=serve(httpd)
                    assert new_url!=old_url
                    context2=browser.new_context(viewport={"width":1280,"height":900},base_url=new_url)
                    after=context2.new_page()
                    after.goto(new_url)
                    after.locator('[data-route="favorite"]').click()
                    after.locator('.card[data-id="target/sample.ts"] [data-fav].on').wait_for(timeout=20000)
                    assert len(check_state(after,["portrait.mp4","native.mp4","target/sample.ts"])["progress"]) >= 1
                    assert after.evaluate("localStorage.getItem('localhub:favorites')") is None
                    print("Edge restart at a different port, moved favorites + progress: passed",flush=True)
                    context2.close()
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
    print("browser stability regression passed",flush=True)


if __name__ == "__main__":
    main()
