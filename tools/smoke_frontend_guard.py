from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
version = (ROOT / "VERSION").read_text("utf-8").strip()
html = (ROOT / "smart_index.html").read_text("utf-8")
features = (ROOT / "v23_features.js").read_text("utf-8")
player_fix = (ROOT / "v23_player_fix.js").read_text("utf-8")
smart = (ROOT / "smart_ui.js").read_text("utf-8")

marker = "2.3.2 observer guard"
assert marker in html, "frontend observer guard missing"
for name in ("ux_enhancements", "v23_features"):
    script = f'<script src="/{name}.js?v={version}"></script>'
    assert script in html
    assert html.index(marker) < html.index(script), "observer guard must run before enhancement observers"
assert "target===document.body" in html
assert "target?.id==='rescanBtn'" in html
assert "attributeFilter:['disabled']" in html

# Keep the body observer guard: broad whole-page scans on time label updates
# used to trigger expensive work and self-triggering rescan repaint loops.
assert "new MutationObserver(repaint).observe(rescan" in features

# The repair layer handles card dragging and the diagnostic deadline only.
# It cannot become a second media-source or timeline controller.
assert "document.documentElement.dataset.interactionFix = '2.4.2-unified-timeline'" in player_fix
assert "window.addEventListener('dragstart'" in player_fix
assert "function cleanDrag(state = armedDrag" in player_fix
assert "dropTargetAt(event.clientX, event.clientY" in player_fix
assert "url.includes('/api/media/probe')" in player_fix
assert "setTimeout(() => controller.abort(), 6500)" in player_fix
assert "video.removeAttribute('src')" not in player_fix
assert "video.src =" not in player_fix
assert "video.currentTime =" not in player_fix
assert "compatBtn.click()" not in player_fix
assert "autoCompat(" not in player_fix
assert "setPointerCapture" in smart and "lostpointercapture" in smart
assert "function seekTo(target)" in smart
# Actual pointer/keyboard behavior and source-switch races are exercised by
# smoke_playback_242.py using real Edge, beyond this ownership guard.

print("frontend interaction guard smoke test passed")
