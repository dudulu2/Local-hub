from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import hashlib
import re
import statistics
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import compat_support
import media_probe


def make_video(exe: str, path: Path, codec: str, fmt_args: list[str] | None = None, size: str = "320x180", duration: float = 3) -> None:
    command = [
        exe, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=12",
        "-t", str(duration), "-an", "-c:v", codec,
    ]
    if codec == "libx264":
        command += ["-pix_fmt", "yuv420p"]
    if fmt_args:
        command += fmt_args
    command += ["-y", str(path)]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=25, check=False)
    assert result.returncode == 0 and path.exists(), result.stderr.decode("utf-8", "replace")


def wait_job(manager: compat_support.CompatManager, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = manager.status(job_id)
        assert row is not None
        if row["status"] in {"ready", "error"}:
            return row
        time.sleep(0.1)
    raise AssertionError("compat job timeout")


def main() -> None:
    exe = media_probe.ffmpeg_exe()
    assert exe and Path(exe).exists(), "ffmpeg missing"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        native = root / "native.mp4"
        legacy = root / "legacy.mpg"
        mov = root / "indexed.mov"
        portrait = root / "portrait.mov"
        make_video(exe, native, "libx264")
        make_video(exe, legacy, "mpeg2video", duration=7)
        make_video(exe, mov, "libx264")
        make_video(exe, portrait, "libx264", size="180x320")
        ts = root / "avc.ts"
        legacy_ts = root / "mpeg2.ts"
        # Include AAC and an actual TS muxer, not a renamed MP4.
        command = [exe,"-hide_banner","-loglevel","error","-nostdin","-y",
                   "-f","lavfi","-i","testsrc2=size=320x180:rate=25",
                   "-f","lavfi","-i","sine=frequency=440:sample_rate=48000",
                   "-t","4","-c:v","libx264","-pix_fmt","yuv420p","-c:a","aac","-f","mpegts",str(ts)]
        subprocess.run(command,check=True,timeout=30)
        make_video(exe,legacy_ts,"mpeg2video",["-f","mpegts"])
        assert media_probe.probe_media(ts)["compatMode"] == "remux"
        assert media_probe.probe_media(legacy_ts)["compatMode"] == "transcode"

        p_native = media_probe.probe_media(native)
        p_legacy = media_probe.probe_media(legacy)
        p_mov = media_probe.probe_media(mov)
        p_portrait = media_probe.probe_media(portrait)
        assert p_native["ok"] and p_native["videoCodec"] == "h264", p_native
        assert p_native["strategy"] == "native", p_native
        assert p_legacy["strategy"] == "compat" and p_legacy["compatMode"] == "transcode", p_legacy
        assert p_mov["compatMode"] == "remux", p_mov
        assert p_portrait["displayWidth"] == 180 and p_portrait["displayHeight"] == 320, p_portrait

        manager = compat_support.CompatManager(root)
        first = manager.start(legacy)
        result = wait_job(manager, first["id"])
        assert result["status"] == "ready", result
        out = manager.output_for(first["id"])
        assert out and out.exists() and out.stat().st_size > 1024
        converted = media_probe.probe_media(out)
        assert converted["videoCodec"] == "h264", converted
        # Inspect real decoded keyframes, not just the encoder command arguments.
        frames = subprocess.run(
            [exe, "-hide_banner", "-nostdin", "-skip_frame", "nokey",
             "-i", str(out), "-an", "-vf", "showinfo", "-f", "null", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, errors="replace", timeout=20, check=True,
        )
        keyframes = [float(value) for value in re.findall(r"pts_time:([-0-9.]+)", frames.stderr)]
        assert len(keyframes) >= 4, keyframes
        assert max(b-a for a,b in zip(keyframes,keyframes[1:])) <= 2.1, keyframes
        assert float(converted["duration"]) - keyframes[-1] <= 2.1, keyframes
        print("Transcode keyframe times:", keyframes)

        second = manager.start(mov, "remux")
        result2 = wait_job(manager, second["id"])
        assert result2["status"] == "ready" and result2["mode"] == "remux", result2

        portrait_job = manager.start(portrait, "remux")
        portrait_result = wait_job(manager, portrait_job["id"])
        assert portrait_result["status"] == "ready" and portrait_result["mode"] == "remux", portrait_result
        portrait_out = manager.output_for(portrait_job["id"])
        assert portrait_out and portrait_out.exists()
        portrait_probe = media_probe.probe_media(portrait_out)
        assert portrait_probe["displayWidth"] == 180 and portrait_probe["displayHeight"] == 320, portrait_probe

        original = hashlib.sha256(ts.read_bytes()).digest()
        result_ts = wait_job(manager,manager.start(ts)["id"])
        assert result_ts["status"] == "ready" and result_ts["mode"] == "remux", result_ts
        ts_output = manager.output_for(result_ts["id"])
        assert ts_output and media_probe.probe_media(ts_output)["videoCodec"] == "h264"
        assert media_probe.probe_media(ts_output)["audioCodec"] == "aac"
        assert hashlib.sha256(ts.read_bytes()).digest() == original
        compat_support.cleanup_root(root)
        restarted = compat_support.CompatManager(root)
        media_probe.clear_probe_cache()
        with patch.object(media_probe, "probe_media", side_effect=AssertionError("cache hit probed original")):
            cached = restarted.start(ts)
        assert cached["status"] == "ready" and cached["mode"] == "remux", cached
        assert cached["duration"] and abs(cached["duration"] - 4) < .5, cached
        timings = []
        for _ in range(5):
            media_probe.clear_probe_cache()
            restarted = compat_support.CompatManager(root)
            started = time.perf_counter()
            assert restarted.start(ts)["status"] == "ready"
            timings.append((time.perf_counter()-started)*1000)
        print("Completed compatibility cache lookup ms:", [round(x,2) for x in timings],
              "median", round(statistics.median(timings),2))
        # Force uses the same real transcoding path, but only with explicit opt-in.
        with patch.object(compat_support,"LARGE_LEGACY_BYTES",1), patch.object(compat_support,"LARGE_TS_BYTES",1):
            blocked = manager.start(legacy_ts)
            assert blocked["status"] == "error" and blocked["blocked"], blocked
            forced = wait_job(manager,manager.start(legacy_ts,force=True)["id"])
            assert forced["status"] == "ready" and forced["mode"] == "transcode", forced
        print("TS H.264/AAC remux, MPEG-2 transcode, manual force, persistent cache: passed")

    print("compatibility playback smoke test passed")


if __name__ == "__main__":
    main()
