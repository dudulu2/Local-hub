"""Real Edge regression for timeline interaction, rotation, and warm playback.

Only synthetic media in a temporary library is used. Timings are observations on
this machine, not claims about arbitrary high-bitrate or damaged user files.
Run --baseline on 2.4.1 to print the held-drag regression before applying fixes.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import launcher
import media_probe
from playwright.sync_api import sync_playwright
from smoke_browser import find_edge
from smoke_stability_browser import serve


def make_sample(exe, path, size="320x180", ts=False):
    command = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "24", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-g", "30", "-c:a", "aac", "-b:a", "64k"]
    command += ["-f", "mpegts"] if ts else ["-movflags", "+faststart"]
    subprocess.run(command + [str(path)], check=True, timeout=30,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def snapshot(page):
    return page.locator("#videoPlayer").evaluate("""v => ({
        time:v.currentTime,duration:v.duration,paused:v.paused,seeking:v.seeking,
        ready:v.readyState,source:v.currentSrc,rate:v.playbackRate,
        muted:v.muted,volume:v.volume,width:v.videoWidth,height:v.videoHeight,
        seekable:Array.from({length:v.seekable.length},(_,i)=>[v.seekable.start(i),v.seekable.end(i)])
    })""")


def wait_seek(page, target, paused, timeout=10000):
    page.wait_for_function("""({target,paused}) => {
        const v=document.querySelector('#videoPlayer');
        return !v.seeking && v.readyState>=2 && v.paused===paused &&
          Math.abs(v.currentTime-target)<1;
    }""", arg={"target":target,"paused":paused}, timeout=timeout)


def pause(page):
    if not snapshot(page)["paused"]:
        page.locator("#playBtn").click()
    page.wait_for_function("document.querySelector('#videoPlayer').paused")


def play(page):
    if snapshot(page)["paused"]:
        page.locator("#playBtn").click()
    page.wait_for_function("!document.querySelector('#videoPlayer').paused")


def open_video(page, name, metrics, label=None):
    start = time.perf_counter()
    page.locator(f'.card[data-id="{name}"] .card-title').click()
    page.wait_for_function("""() => {
      const v=document.querySelector('#videoPlayer');
      return v.videoWidth>0 && v.readyState>=2 && v.currentTime>0.15 && !v.seeking;
    }""", timeout=30000)
    elapsed = round((time.perf_counter()-start)*1000,1)
    metrics.append({"case":label or f"open {name}","ms":elapsed})
    return snapshot(page)


def close_video(page):
    if page.evaluate("!!document.fullscreenElement"):
        page.evaluate("document.exitFullscreen()")
        page.wait_for_function("!document.fullscreenElement")
    page.locator("#closeViewer").click()
    page.locator("#viewer").wait_for(state="hidden")


def drag_seek(page, fraction, metrics, label, *, outside=False, baseline=False):
    before = snapshot(page)
    bar = page.locator("#seekBar")
    box = bar.bounding_box()
    assert box and box["width"]>40,box
    # Leave space for the native thumb at the ends of the range.
    x = box["x"] + 8 + (box["width"]-16)*fraction
    y = box["y"] + box["height"]/2
    page.evaluate("""() => {
        window.__seekEvents=0;
        if (!window.__countSeek) {
          window.__countSeek=()=>window.__seekEvents++;
          document.querySelector('#videoPlayer').addEventListener('seeking',window.__countSeek);
        }
    }""")
    page.mouse.move(box["x"]+box["width"]*.25,y)
    page.mouse.down()
    page.mouse.move(x,y,steps=8)
    first = float(bar.input_value())
    assert abs(first/1000-fraction)<.006,{"requested":fraction,"actual":first/1000}
    # More than two normal timeupdate intervals: playback must not move the thumb.
    page.wait_for_timeout(800)
    held = float(bar.input_value())
    seeks_while_held = page.evaluate("window.__seekEvents")
    if outside:
        page.mouse.move(x,y-55,steps=3)
    start = time.perf_counter()
    page.mouse.up()
    target = before["duration"]*first/1000
    if baseline:
        page.wait_for_timeout(300)
        result={"case":label,"heldStart":first,"heldAfter800ms":held,
            "seeksWhileHeld":seeks_while_held,"target":round(target,3),
            "actual":snapshot(page)}
        print("BASELINE "+json.dumps(result,ensure_ascii=True),flush=True)
        return
    assert abs(first-held)<=4,{"case":label,"before":first,"after":held}
    assert seeks_while_held==0,{"case":label,"seeksWhileHeld":seeks_while_held}
    wait_seek(page,target,before["paused"])
    events = page.evaluate("window.__seekEvents")
    assert events==1,{"case":label,"seekEvents":events,"state":snapshot(page)}
    metrics.append({"case":label,"ms":round((time.perf_counter()-start)*1000,1),
                    "target":round(target,3),"actual":round(snapshot(page)["time"],3)})


def click_seek(page, fraction, metrics, label):
    bar=page.locator("#seekBar")
    box=bar.bounding_box()
    before=snapshot(page)
    assert box
    start=time.perf_counter()
    page.mouse.click(box["x"]+8+(box["width"]-16)*fraction,box["y"]+box["height"]/2)
    value=float(bar.input_value())/1000
    assert abs(value-fraction)<.006,{"requested":fraction,"actual":value}
    target=before["duration"]*fraction
    wait_seek(page,target,before["paused"])
    metrics.append({"case":label,"ms":round((time.perf_counter()-start)*1000,1),
                    "target":round(target,3),"actual":round(snapshot(page)["time"],3)})
    return target



def rapid_seek_checks(page, metrics):
    pause(page)
    bar=page.locator("#seekBar")
    box=bar.bounding_box()
    assert box
    start=time.perf_counter()
    for fraction in (.88,.14,.61):
        page.mouse.click(box["x"]+8+(box["width"]-16)*fraction,box["y"]+box["height"]/2)
    assert abs(float(bar.input_value())/1000-.61)<.006,bar.input_value()
    target=snapshot(page)["duration"]*.61
    wait_seek(page,target,True)
    page.wait_for_timeout(350)
    after=snapshot(page)
    assert abs(after["time"]-target)<.2,after
    metrics.append({"case":"rapid repeated seeks retain latest target",
                    "ms":round((time.perf_counter()-start)*1000,1),"target":round(target,3)})


def source_switch_during_drag(page, metrics):
    pause(page)
    bar=page.locator("#seekBar")
    box=bar.bounding_box()
    assert box
    page.mouse.move(box["x"]+box["width"]*.65,box["y"]+box["height"]/2)
    page.mouse.down()
    page.mouse.move(box["x"]+box["width"]*.83,box["y"]+box["height"]/2,steps=4)
    page.wait_for_timeout(150)
    page.keyboard.press("Escape")
    page.locator("#viewer").wait_for(state="hidden")
    # Keep the old pointer pressed while replacing the source. A late release
    # from that drag must not seek the new file to the old preview position.
    page.locator('.card[data-id="portrait.mp4"] .card-title').evaluate("node=>node.click()")
    page.wait_for_function("document.querySelector('#videoPlayer').videoHeight===320 && document.querySelector('#videoPlayer').readyState>=2")
    page.mouse.up()
    page.wait_for_timeout(300)
    after=snapshot(page)
    assert "/media/portrait.mp4" in after["source"] and after["time"]<3,after
    assert not after["paused"],after
    assert_fit(page,0)
    metrics.append({"case":"source switch discards an unfinished drag","passed":True})



def interrupted_drag_checks(page, metrics):
    pause(page)
    bar=page.locator("#seekBar")
    for interruption in ("pointercancel","lostpointercapture"):
        before=snapshot(page)
        box=bar.bounding_box()
        assert box
        bar.evaluate("bar=>bar.addEventListener('pointerdown',e=>window.__testPointerId=e.pointerId,{once:true})")
        page.evaluate("window.__seekEvents=0")
        page.mouse.move(box["x"]+box["width"]*.55,box["y"]+box["height"]/2)
        page.mouse.down()
        page.mouse.move(box["x"]+box["width"]*.81,box["y"]+box["height"]/2,steps=4)
        page.wait_for_timeout(80)
        if interruption=="pointercancel":
            bar.evaluate("bar=>bar.dispatchEvent(new PointerEvent('pointercancel',{pointerId:window.__testPointerId,pointerType:'mouse',bubbles:true}))")
        else:
            # Releasing real pointer capture causes the browser to deliver the
            # lostpointercapture event on the next pointer move.
            bar.evaluate("bar=>bar.releasePointerCapture(window.__testPointerId)")
            page.mouse.move(box["x"]+box["width"]*.81,box["y"]-35,steps=2)
        page.mouse.up()
        page.wait_for_timeout(120)
        after=snapshot(page)
        assert abs(before["time"]-after["time"])<.05,{"interruption":interruption,"before":before,"after":after}
        assert page.evaluate("window.__seekEvents")==0,interruption
        assert after["paused"],after
        drag_seek(page,.31 if interruption=="pointercancel" else .19,metrics,
                  f"seek works after {interruption}",outside=True)
        metrics.append({"case":f"{interruption} discards pending drag without seeking","passed":True})


def warm_ts_in_fresh_context(browser, url, metrics, errors):
    context=browser.new_context(viewport={"width":1280,"height":900},base_url=url)
    try:
        page=context.new_page()
        page.on("pageerror",lambda error:errors.append(str(error)))
        original_probe_requests=[]
        def delayed_probe(route):
            original_probe_requests.append(route.request.url)
            # This route should never be reached for a ready compatibility
            # cache in a fresh frontend session. Make accidental probing slow.
            time.sleep(2)
            route.abort("timedout")
        page.route("**/api/media/probe?*",delayed_probe)
        page.goto(url)
        page.locator('.card[data-id="sample.ts"] .card-title').wait_for(timeout=20000)
        opened=open_video(page,"sample.ts",metrics,"TS cached fresh frontend first decoded frame")
        assert "/api/compat/file" in opened["source"],opened
        assert not original_probe_requests,original_probe_requests
        assert_fit(page,0)
        metrics.append({"case":"cached TS opens with original probe route delayed","originalProbeRequests":0})
        close_video(page)
    finally:
        context.close()



def cached_manual_race_checks(browser, url, metrics, errors):
    # Each ordering needs a fresh frontend: its in-memory probe cache would
    # otherwise make the manual click synchronous and hide this race.
    for cache_delay,probe_delay,expected_starts in ((400,1200,0),(1200,400,1)):
        context=browser.new_context(viewport={"width":1280,"height":900},base_url=url)
        try:
            page=context.new_page()
            page.on("pageerror",lambda error:errors.append(str(error)))
            page.goto(url)
            page.locator('.card[data-id="sample.ts"] .card-title').wait_for(timeout=20000)
            page.evaluate("""({cacheDelay,probeDelay}) => {
                const originalFetch=window.fetch.bind(window);
                const video=document.querySelector('#videoPlayer');
                window.__race={starts:[],sources:[],cacheSettled:false,probeSettled:false,manualAttempted:false};
                new MutationObserver(records=>{
                    for(const record of records) window.__race.sources.push({old:record.oldValue,src:video.getAttribute('src')});
                }).observe(video,{attributes:true,attributeFilter:['src'],attributeOldValue:true});
                window.fetch=async (input,init)=>{
                    const url=typeof input==='string'?input:String(input.url);
                    if(url.includes('/api/compat/start')) window.__race.starts.push(JSON.parse(init.body));
                    const result=await originalFetch(input,init);
                    if(url.includes('/api/compat/cached')) {
                        await new Promise(resolve=>setTimeout(resolve,cacheDelay));
                        window.__race.cacheSettled=true;
                    }
                    if(url.includes('/api/media/probe')) {
                        await new Promise(resolve=>setTimeout(resolve,probeDelay));
                        window.__race.probeSettled=true;
                    }
                    return result;
                };
                document.querySelector('.card[data-id="sample.ts"] .card-title').click();
                setTimeout(()=>{
                    window.__race.manualAttempted=true;
                    document.querySelector('#compatBtn').click();
                },100);
            }""",{"cacheDelay":cache_delay,"probeDelay":probe_delay})
            page.wait_for_function("window.__race.cacheSettled && window.__race.probeSettled",timeout=10000)
            page.wait_for_function("document.querySelector('#videoPlayer').currentSrc.includes('/api/compat/file') && document.querySelector('#videoPlayer').readyState>=2",timeout=10000)
            page.wait_for_timeout(200)
            race=page.evaluate("window.__race")
            assert race["manualAttempted"],race
            assert all(start["mode"]=="remux" for start in race["starts"]),race
            assert len(race["starts"])==expected_starts,race
            assert len([change for change in race["sources"] if change["src"]])==1,race
            assert page.locator("#compatBtn").is_enabled(),race
            assert "\u5c01\u88c5" in page.locator("#playMode").inner_text(),race
            metrics.append({"case":"cache/manual race ownership", "cacheDelayMs":cache_delay,
                            "probeDelayMs":probe_delay,"compatStarts":expected_starts,"sourceLoads":1})
            close_video(page)
        finally:
            context.close()


def assert_fit(page, rotation):
    page.wait_for_function("(r)=>document.querySelector('#viewerStage').dataset.rotation===String(r)",arg=rotation)
    page.wait_for_timeout(80)
    g=page.evaluate("""() => {
      const stage=document.querySelector('#viewerStage'),v=document.querySelector('#videoPlayer');
      const s=stage.getBoundingClientRect(),b=v.getBoundingClientRect(),style=getComputedStyle(v);
      const d=document.querySelector('#viewer').getBoundingClientRect();
      return {stage:{x:s.x,y:s.y,w:s.width,h:s.height},
        video:{x:b.x,y:b.y,w:b.width,h:b.height},fit:style.objectFit,
        rotation:stage.dataset.rotation,dialogCenter:d.x+d.width/2,
        screenCenter:innerWidth/2,fullscreen:!!document.fullscreenElement};
    }""")
    s,b=g["stage"],g["video"]
    assert s["w"]>50 and s["h"]>50,g
    assert abs(b["x"]+b["w"]/2-(s["x"]+s["w"]/2))<=2,g
    assert abs(b["y"]+b["h"]/2-(s["y"]+s["h"]/2))<=2,g
    assert b["w"]<=s["w"]+2 and b["h"]<=s["h"]+2,g
    assert g["fit"]=="contain",g
    if not g["fullscreen"]:
        assert abs(g["dialogCenter"]-g["screenCenter"])<=2,g



def assert_control_fit(page):
    result=page.evaluate("""() => {
      const box=el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,h:r.height};};
      const shell=box(document.querySelector('#playerShell'));
      return {shell,controls:['playBtn','seekBar','compatBtn','systemPlayerBtn','rotateBtn','resetRotationBtn','fullscreenBtn']
        .map(id=>({id,...box(document.getElementById(id))}))};
    }""")
    shell=result["shell"]
    for control in result["controls"]:
        assert control["w"]>0 and control["h"]>0,result
        assert control["x"]>=shell["x"]-2,result
        assert control["x"]+control["w"]<=shell["x"]+shell["w"]+2,result
        assert control["y"]>=shell["y"]-2,result
        assert control["y"]+control["h"]<=shell["y"]+shell["h"]+2,result


def rotation_checks(page, metrics, screenshot_dir=None):
    pause(page)
    page.locator("#speedSelect").select_option("1.25")
    page.locator("#volumeBar").evaluate("bar=>{bar.value=0.35;bar.dispatchEvent(new Event('input',{bubbles:true}));}")
    page.locator("#muteBtn").click()
    before=snapshot(page)
    page.locator("#rotateBtn").focus()
    page.keyboard.press("Space")
    assert_fit(page,90)
    after=snapshot(page)
    assert after["paused"] and abs(after["time"]-before["time"])<.05,after
    page.locator("#resetRotationBtn").focus()
    page.keyboard.press("Space")
    assert_fit(page,0)
    after=snapshot(page)
    assert after["paused"] and abs(after["time"]-before["time"])<.05,after
    metrics.append({"case":"focused rotation and reset buttons activate with Space without toggling playback","passed":True})
    for angle in (90,180,270,0):
        page.locator("#rotateBtn").click()
        assert_fit(page,angle)
        if screenshot_dir and angle==90:
            page.screenshot(path=str(screenshot_dir/"native-rotation-90.png"))
        after=snapshot(page)
        for key in ("source","paused","rate","muted","volume"):
            assert before[key]==after[key],{"key":key,"before":before,"after":after}
        assert abs(before["time"]-after["time"])<.05,(before,after)
    page.locator("#rotateBtn").click()
    page.locator("#resetRotationBtn").click()
    assert_fit(page,0)
    page.locator("#rotateBtn").click()
    page.locator("#fullscreenBtn").click()
    page.wait_for_function("document.fullscreenElement?.id==='playerShell'")
    assert page.locator("#rotateBtn").is_visible()
    assert page.locator("#seekBar").is_visible()
    assert_control_fit(page)
    assert_fit(page,90)
    if screenshot_dir:
        page.screenshot(path=str(screenshot_dir/"native-fullscreen-90.png"))
    page.locator("#rotateBtn").click()
    assert_fit(page,180)
    drag_seek(page,.4,metrics,"fullscreen paused drag",outside=True)
    page.locator("#fullscreenBtn").click()
    page.wait_for_function("!document.fullscreenElement")
    assert_fit(page,180)
    for width in (768,390):
        page.set_viewport_size({"width":width,"height":900})
        assert_fit(page,180)
        assert page.locator("#rotateBtn").is_visible()
        assert page.locator("#seekBar").is_visible()
        assert_control_fit(page)
        page.locator("#rotateBtn").click()
        assert_fit(page,270)
        page.locator("#resetRotationBtn").click()
        assert_fit(page,0)
        if screenshot_dir and width==390:
            page.locator("#rotateBtn").click()
            assert_fit(page,90)
            page.screenshot(path=str(screenshot_dir/"native-mobile-90.png"))
            page.locator("#resetRotationBtn").click()
        page.locator("#rotateBtn").click()
        page.locator("#rotateBtn").click()
    page.set_viewport_size({"width":1280,"height":900})
    page.locator("#resetRotationBtn").click()
    assert_fit(page,0)
    page.locator("#speedSelect").select_option("1")
    play(page)
    playing_before=snapshot(page)
    for angle in (90,180,270,0):
        page.locator("#rotateBtn").click()
        assert_fit(page,angle)
        playing_after=snapshot(page)
        assert not playing_after["paused"],playing_after
        assert playing_after["source"]==playing_before["source"],playing_after
    assert snapshot(page)["time"]>playing_before["time"],snapshot(page)
    pause(page)
    metrics.append({"case":"rotation 0/90/180/270, reset, fullscreen, responsive, state preservation","passed":True})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--baseline",action="store_true")
    parser.add_argument("--screenshot-dir",type=Path,help="Optional screenshots and metrics.json output directory")
    args=parser.parse_args()
    if args.screenshot_dir:
        args.screenshot_dir.mkdir(parents=True,exist_ok=True)
    edge=find_edge()
    exe=media_probe.ffmpeg_exe()
    assert edge and exe
    metrics=[]
    errors=[]
    with tempfile.TemporaryDirectory(prefix="localhub-playback242-",ignore_cleanup_errors=True) as tmp:
        root=Path(tmp)
        make_sample(exe,root/"native.mp4")
        make_sample(exe,root/"portrait.mp4",size="180x320")
        make_sample(exe,root/"sample.ts",ts=True)
        httpd,_=launcher.create_http_server(root,preferred_port=0)
        url=serve(httpd)
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=str(edge),headless=True,
                    args=["--autoplay-policy=no-user-gesture-required","--disable-extensions","--no-proxy-server"])
                try:
                    context=browser.new_context(viewport={"width":1280,"height":900},base_url=url)
                    page=context.new_page()
                    page.on("pageerror",lambda error:errors.append(str(error)))
                    page.goto(url)
                    page.locator('.card[data-id="native.mp4"] .card-title').wait_for(timeout=20000)
                    native=open_video(page,"native.mp4",metrics,"native cold first decoded frame")
                    assert "/api/compat/file" not in native["source"],native
                    if args.baseline:
                        drag_seek(page,.72,metrics,"playing held drag",outside=True,baseline=True)
                        print("BASELINE "+json.dumps({"compatButtonVisible":page.locator("#compatBtn").is_visible(),
                            "state":snapshot(page)},ensure_ascii=True),flush=True)
                        close_video(page)
                        print("BASELINE metrics "+json.dumps(metrics),flush=True)
                        return
                    assert page.locator("#compatBtn").is_visible()
                    drag_seek(page,.72,metrics,"native playing drag outside",outside=True)
                    pause(page)
                    drag_seek(page,.22,metrics,"native paused drag")
                    interrupted_drag_checks(page,metrics)
                    before=snapshot(page)
                    page.locator("#seekBar").focus()
                    page.keyboard.press("ArrowRight")
                    wait_seek(page,before["time"]+5,True)
                    page.keyboard.press("ArrowLeft")
                    wait_seek(page,before["time"],True)
                    page.keyboard.press("End")
                    wait_seek(page,before["duration"]-.05,True)
                    page.keyboard.press("Home")
                    wait_seek(page,0,True)
                    metrics.append({"case":"keyboard arrows, Home and End seek while paused","passed":True})
                    click_seek(page,.82,metrics,"native paused click forward")
                    click_seek(page,.12,metrics,"native paused click backward")
                    rapid_seek_checks(page,metrics)
                    rotation_checks(page,metrics,args.screenshot_dir)
                    page.locator("#rotateBtn").click()
                    assert_fit(page,90)
                    page.locator("#compatBtn").click()
                    page.wait_for_function("document.querySelector('#videoPlayer').currentSrc.includes('/api/compat/file') && document.querySelector('#videoPlayer').readyState>=2",timeout=30000)
                    assert_fit(page,90)
                    metrics.append({"case":"same-item native to compatibility source preserves rotation","passed":True})
                    close_video(page)
                    warm=open_video(page,"native.mp4",metrics,"native warm reopen first decoded frame")
                    assert_fit(page,0)
                    source_switch_during_drag(page,metrics)
                    close_video(page)
                    opened=open_video(page,"sample.ts",metrics,"TS cold remux first decoded frame")
                    assert "/api/compat/file" in opened["source"],opened
                    assert "封装" in page.locator("#playMode").inner_text()
                    drag_seek(page,.68,metrics,"TS remux playing drag",outside=True)
                    pause(page)
                    drag_seek(page,.18,metrics,"TS remux paused drag")
                    rotation_checks(page,metrics)
                    close_video(page)
                    warm_ts_in_fresh_context(browser,url,metrics,errors)
                    cached_manual_race_checks(browser,url,metrics,errors)
                    open_video(page,"portrait.mp4",metrics,"portrait first decoded frame")
                    assert_fit(page,0)
                    rotation_checks(page,metrics)
                    close_video(page)
                    assert not errors,errors
                    if args.screenshot_dir:
                        report={"sample":{"durationSeconds":24,"fps":15,"landscape":"320x180","portrait":"180x320","video":"H.264","audio":"AAC"},"metrics":metrics,"pageErrors":errors}
                        (args.screenshot_dir/"metrics.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
                        print("Playback screenshots and report: "+str(args.screenshot_dir.resolve()),flush=True)
                    print("PLAYBACK_242_METRICS "+json.dumps(metrics,ensure_ascii=True),flush=True)
                    print("playback 2.4.2 Edge regression passed",flush=True)
                    context.close()
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__=="__main__":
    main()
