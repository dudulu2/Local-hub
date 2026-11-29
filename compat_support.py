from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import media_probe

# Auto compatibility is intentionally conservative. Sequentially rewriting a
# multi-gigabyte or long legacy video can saturate the same disk that the browser
# is reading from and make the tab look frozen. Users can still open these files
# in their Windows-associated player (PotPlayer, VLC, etc.).
CACHE_MAX_BYTES = 8_000_000_000
CACHE_MAX_AGE = 30 * 24 * 3600
CACHE_VERSION = "2"
LARGE_TS_BYTES = 1_500_000_000
LARGE_TS_DURATION = 3600.0
LARGE_LEGACY_BYTES = 1_000_000_000
LARGE_LEGACY_DURATION = 3600.0
LARGE_TRANSCODE_BYTES = 1_500_000_000
LARGE_TRANSCODE_DURATION = 3600.0
LEGACY_TIMELINE_EXTS = {".avi", ".mpg", ".mpeg", ".ts"}


def cleanup_root(root: Path) -> None:
    """Keep completed conversions; remove interrupted jobs and bound disk use."""
    folder = root / ".localhub" / "compat"
    if not folder.is_dir():
        return
    now = time.time()
    completed = []
    for path in folder.glob("*.mp4"):
        try:
            if path.name.endswith(".part.mp4"):
                path.unlink(missing_ok=True)
                continue
            stat = path.stat()
            try:
                used_at = max(stat.st_mtime, path.with_suffix(".json").stat().st_mtime)
            except OSError:
                used_at = stat.st_mtime
            if now - used_at > CACHE_MAX_AGE:
                path.unlink(missing_ok=True)
                path.with_suffix(".json").unlink(missing_ok=True)
            else:
                completed.append((used_at, stat.st_size, path))
        except OSError:
            pass
    total = sum(size for _, size, _ in completed)
    for _, size, path in sorted(completed):
        if total <= CACHE_MAX_BYTES:
            break
        try:
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)
            total -= size
        except OSError:
            pass


def _terminate_process(process: subprocess.Popen | None) -> None:
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=1.0)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


@dataclass
class CompatJob:
    job_id: str
    source: Path
    output: Path
    mode: str
    duration: float | None = None
    status: str = "queued"
    progress: float = 0.0
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    cancelled: bool = False
    force: bool = False
    blocked: bool = False
    process: subprocess.Popen | None = field(default=None, repr=False, compare=False)

    def public(self) -> dict:
        return {
            "id": self.job_id,
            "status": self.status,
            "progress": round(max(0.0, min(100.0, self.progress)), 1),
            "mode": self.mode,
            "error": self.error,
            "blocked": self.blocked,
            "duration": self.duration,
            "url": f"/api/compat/file?id={urllib.parse.quote(self.job_id)}" if self.status == "ready" else None,
        }


class CompatManager:
    def __init__(self, root: Path):
        self.root = root
        self.folder = root / ".localhub" / "compat"
        self.lock = threading.RLock()
        self.jobs: dict[str, CompatJob] = {}
        # At most one compatibility job per LocalHub instance. This is both a
        # CPU and an I/O safety limit.
        self.worker = threading.BoundedSemaphore(1)

    def _job_id(self, source: Path, mode: str = "transcode") -> str:
        stat = source.stat()
        raw = f"{CACHE_VERSION}|{source}|{stat.st_size}|{stat.st_mtime_ns}|{mode}".encode("utf-8", "surrogatepass")
        return hashlib.sha256(raw).hexdigest()[:24]

    @staticmethod
    def _auto_block_reason(source: Path, probe: dict, mode: str) -> str:
        try:
            size = int(source.stat().st_size)
        except OSError:
            size = int(probe.get("size") or 0)
        duration = float(probe.get("duration") or 0.0)
        ext = source.suffix.lower()

        if not probe.get("ok"):
            return "媒体信息无法可靠读取，LocalHub 不会自动启动未知长度的兼容任务；请优先使用系统播放器。"
        if mode == "transcode" and duration <= 0:
            return "媒体时长未知，自动转码已暂停，请手动确认或使用系统播放器。"
        if mode == "transcode" and ext == ".ts" and (size >= LARGE_TS_BYTES or duration >= LARGE_TS_DURATION):
            return "大型 TS 默认不自动兼容处理，避免长时间占用磁盘并卡住网页；请优先使用系统播放器。"
        if mode == "transcode" and ext in LEGACY_TIMELINE_EXTS and (size >= LARGE_LEGACY_BYTES or duration >= LARGE_LEGACY_DURATION):
            return "这个传统格式视频较大或较长，需要重建时间轴并转码；LocalHub 已阻止自动处理，请优先使用系统播放器。"
        if mode == "transcode" and (size >= LARGE_TRANSCODE_BYTES or duration >= LARGE_TRANSCODE_DURATION):
            return "这个视频需要整段重建时间轴/转码且文件较大，LocalHub 已阻止自动转码以保护播放性能；请优先使用系统播放器。"
        return ""

    def cached(self, source: Path, requested_mode: str | None = None) -> dict | None:
        """Return only a completed, identity-matched output; never probe or convert.

        A remux job can have fallen back to transcoding, so prefer the actual
        transcode result even when its original cache key was for remuxing.
        """
        candidates = []
        with self.lock:
            for mode in ("transcode", "remux"):
                job_id = self._job_id(source, mode)
                job = self.jobs.get(job_id)
                if job and job.status in {"queued", "working"}:
                    continue
                output = self.folder / f"{job_id}.mp4"
                if not job or job.status != "ready":
                    try:
                        info = json.loads(output.with_suffix(".json").read_text("utf-8"))
                        if not isinstance(info, dict) or info.get("mode") not in {"remux", "transcode"}:
                            continue
                        if not output.is_file() or output.stat().st_size <= 1024:
                            continue
                    except (OSError, UnicodeError, ValueError):
                        continue
                    duration = info.get("duration")
                    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
                        duration = None
                    job = CompatJob(
                        job_id=job_id, source=source, output=output,
                        mode=info["mode"], duration=duration,
                        status="ready", progress=100.0, finished_at=time.time(),
                    )
                    self.jobs[job_id] = job
                try:
                    if not job.output.is_file() or job.output.stat().st_size <= 1024:
                        continue
                except OSError:
                    continue
                if requested_mode == "transcode" and job.mode != "transcode":
                    continue
                candidates.append(job)
            if not candidates:
                return None
            job = min(candidates, key=lambda item: item.mode != "transcode")
            try:
                # Touch the descriptor, not the immutable MP4: stable media
                # validators let browser range caches survive repeated opens.
                os.utime(job.output.with_suffix(".json"), None)
            except OSError:
                pass
            return job.public()

    def start(self, source: Path, requested_mode: str | None = None, *, force: bool = False) -> dict:
        # Reopening a completed conversion must not wait behind preview probes,
        # or even require FFmpeg to be available in this session.
        cached = self.cached(source, requested_mode)
        if cached:
            return cached
        probe = media_probe.probe_media(source)
        mode = requested_mode if requested_mode in {"remux", "transcode"} else probe.get("compatMode", "transcode")
        if mode not in {"remux", "transcode"}:
            mode = "transcode"
        # Only H.264 is a guaranteed video stream-copy candidate here.
        # TS may have timestamp anomalies: validate the resulting MP4 before use.
        if mode == "remux" and (probe.get("videoCodec") != "h264" or source.suffix.lower() in {".avi", ".mpg", ".mpeg"}):
            mode = "transcode"
        job_id = self._job_id(source, mode)
        self.folder.mkdir(parents=True, exist_ok=True)
        output = self.folder / f"{job_id}.mp4"

        with self.lock:
            existing = self.jobs.get(job_id)
            if existing and (existing.status in {"queued", "working"} or (existing.status == "ready" and existing.output.is_file())):
                return existing.public()

            job = CompatJob(job_id=job_id, source=source, output=output, mode=mode, duration=probe.get("duration"), force=force)
            self.jobs[job_id] = job
            blocked = "" if force else self._auto_block_reason(source, probe, mode)
            if blocked:
                # Use the normal error state so the existing browser poller stops
                # immediately instead of spinning forever on a new status value.
                job.status = "error"
                job.error = blocked
                job.blocked = True
                job.finished_at = time.time()
                return job.public()

        threading.Thread(target=self._run, args=(job, probe), name=f"LocalHubCompat-{job_id[:6]}", daemon=True).start()
        return job.public()

    def status(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return job.public() if job else None

    def output_for(self, job_id: str) -> Path | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status != "ready" or not job.output.exists():
                return None
            return job.output

    def cancel_source(self, source: Path) -> bool:
        try:
            wanted = source.resolve()
        except OSError:
            wanted = source
        processes: list[subprocess.Popen | None] = []
        found = False
        with self.lock:
            for job in self.jobs.values():
                try:
                    same = job.source.resolve() == wanted
                except OSError:
                    same = job.source == source
                if not same or job.status not in {"queued", "working"}:
                    continue
                found = True
                job.cancelled = True
                job.status = "error"
                job.error = "兼容任务已取消"
                job.finished_at = time.time()
                processes.append(job.process)
        for process in processes:
            _terminate_process(process)
        return found

    def _run(self, job: CompatJob, probe: dict) -> None:
        with self.worker:
            if job.cancelled:
                return
            job.status = "working"
            part = job.output.with_suffix(".part.mp4")
            try:
                part.unlink(missing_ok=True)
                job.output.unlink(missing_ok=True)
                job.output.with_suffix(".json").unlink(missing_ok=True)
            except OSError:
                pass

            ok = self._execute(job, probe, part, job.mode)
            if ok and job.mode == "remux" and not job.cancelled:
                # A successful mux alone does not guarantee a usable timeline.
                result = media_probe.probe_media(part, timeout=8.0, wait_timeout=2.0)
                expected = float(probe.get("duration") or 0)
                actual = float(result.get("duration") or 0)
                severe = any(any(word in reason for word in ("DTS", "无效时间戳", "跳变", "损坏")) for reason in result.get("riskReasons", []))
                if not result.get("ok") or actual <= 0 or severe or (expected > 0 and abs(actual-expected)>max(5, expected*0.1)):
                    ok = False
                    job.error = "兼容封装后的时间轴验证失败"
                else:
                    job.duration = actual
            if not ok and not job.cancelled and job.mode == "remux":
                job.mode = "transcode"
                job.progress = 0.0
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                # A failed remux of a large source must not silently escalate to
                # a multi-hour transcode.
                block = "" if job.force else self._auto_block_reason(job.source, probe, "transcode")
                if block:
                    job.error = block
                    job.blocked = True
                else:
                    job.error = ""
                    ok = self._execute(job, probe, part, "transcode")

            if job.cancelled:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
                return

            if ok:
                try:
                    os.replace(part, job.output)
                    # Atomic publication of the cache descriptor; old/partial files
                    # without one are not trusted as completed conversions.
                    info = job.output.with_suffix(".json")
                    try:
                        temp_info = info.with_suffix(".tmp")
                        temp_info.write_text(json.dumps({"mode": job.mode, "duration": job.duration}), "utf-8")
                        os.replace(temp_info, info)
                    except OSError:
                        pass
                    job.status = "ready"
                    job.error = ""
                    job.progress = 100.0
                    job.finished_at = time.time()
                except OSError as exc:
                    job.status = "error"
                    job.error = f"兼容文件保存失败：{exc}"
            else:
                job.status = "error"
                if not job.error:
                    job.error = "FFmpeg 无法生成浏览器兼容版本"
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass

    def _execute(self, job: CompatJob, probe: dict, output: Path, mode: str) -> bool:
        exe = media_probe.ffmpeg_exe()
        if not exe:
            job.error = "FFmpeg 不可用"
            return False
        if job.cancelled:
            return False

        command = [
            exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            # Generate missing presentation timestamps and drop corrupt packets
            # before they can poison the MP4 timeline. Desktop players repair a
            # lot of this implicitly; Chromium's media pipeline is less tolerant.
            "-fflags", "+genpts+discardcorrupt",
            "-i", str(job.source),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-map_metadata", "0", "-map_metadata:s:v:0", "0:s:v:0",
        ]
        if mode == "remux":
            command += ["-c:v", "copy"]
            if str(probe.get("audioCodec", "")).lower() == "aac":
                command += ["-c:a", "copy"]
            else:
                command += ["-c:a", "aac", "-b:a", "160k"]
        else:
            # Keep compatibility conversion deliberately below 'use the whole
            # PC' territory. Two x264 threads are enough for a background task
            # and greatly reduce the chance of starving the browser process.
            command += [
                "-filter_threads", "1",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p", "-threads", "2",
                "-c:a", "aac", "-b:a", "160k",
            ]
            # Bound random-access decoding work. The x264 default GOP is 250
            # frames (about ten seconds at 25 fps); generated compatibility files
            # instead provide a keyframe at least every two media seconds.
            fps = float(probe.get("fps") or 30.0)
            if not math.isfinite(fps) or not 0.5 <= fps <= 240:
                fps = 30.0
            command += [
                "-g", str(max(1, int(round(fps * 2)))),
                "-force_key_frames", "expr:gte(t,n_forced*2)",
            ]
            if str(probe.get("audioCodec", "none")).lower() not in {"", "none", "unknown"}:
                command += ["-af", "aresample=async=1:first_pts=0"]
            # Preserve legitimate variable frame rate while writing a fresh,
            # monotonic output timeline.
            command += ["-fps_mode", "vfr"]
        command += [
            "-avoid_negative_ts", "make_zero",
            "-max_muxing_queue_size", "2048",
            "-movflags", "+faststart+use_metadata_tags",
            "-progress", "pipe:1", "-nostats", str(output),
        ]

        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1)
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
            )

        try:
            process = subprocess.Popen(command, **kwargs)
            job.process = process
        except OSError as exc:
            job.error = str(exc)
            return False

        duration = float(job.duration or 0.0)
        stderr_chunks: list[str] = []

        def drain_stderr() -> None:
            if process.stderr is None:
                return
            try:
                for line in process.stderr:
                    if len(stderr_chunks) < 20:
                        stderr_chunks.append(line.strip())
            except Exception:
                pass

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()

        try:
            if process.stdout is not None:
                for line in process.stdout:
                    if job.cancelled:
                        _terminate_process(process)
                        break
                    key, sep, value = line.strip().partition("=")
                    if not sep:
                        continue
                    if key in {"out_time_ms", "out_time_us"} and duration > 0:
                        try:
                            micros = float(value)
                            job.progress = min(99.0, max(job.progress, micros / 1_000_000.0 / duration * 100.0))
                        except ValueError:
                            pass
                    elif key == "progress" and value == "end":
                        job.progress = 99.5
            code = process.wait()
            stderr_thread.join(timeout=0.4)
        except Exception as exc:
            _terminate_process(process)
            if not job.cancelled:
                job.error = str(exc)
            return False
        finally:
            job.process = None

        if job.cancelled:
            return False
        if code != 0:
            message = " · ".join(x for x in stderr_chunks[-4:] if x)
            job.error = message[-500:] if message else f"FFmpeg 返回 {code}"
            return False
        return output.exists() and output.stat().st_size > 1024


def install(server_module) -> None:
    original_make_handler = server_module.make_handler

    def make_handler(store):
        BaseHandler = original_make_handler(store)
        manager = CompatManager(store.root)

        class CompatHandler(BaseHandler):
            def do_HEAD(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/compat/file":
                    query = urllib.parse.parse_qs(parsed.query)
                    output = manager.output_for(query.get("id", [""])[0])
                    if not output:
                        self.send_error(404)
                        return
                    return self._serve_media(output, head_only=True)
                return super().do_HEAD()

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/api/compat/start":
                    try:
                        payload = self._read_json()
                        media = store.resolve_media(str(payload.get("path", "")))
                        result = manager.start(
                            media,
                            str(payload.get("mode", "")) or None,
                            force=payload.get("force") is True,
                        )
                        return self._send_json({"ok": True, "job": result})
                    except (ValueError, FileNotFoundError) as exc:
                        return self._send_json({"ok": False, "error": str(exc)}, 400)
                if parsed.path == "/api/compat/cancel":
                    try:
                        payload = self._read_json()
                        media = store.resolve_media(str(payload.get("path", "")))
                        return self._send_json({"ok": True, "cancelled": manager.cancel_source(media)})
                    except (ValueError, FileNotFoundError) as exc:
                        return self._send_json({"ok": False, "error": str(exc)}, 400)
                if parsed.path == "/api/compat/open-system":
                    try:
                        payload = self._read_json()
                        media = store.resolve_media(str(payload.get("path", "")))
                        if os.name != "nt":
                            raise ValueError("仅 Windows 支持调用系统播放器")
                        os.startfile(media)  # type: ignore[attr-defined]
                        return self._send_json({"ok": True})
                    except (ValueError, FileNotFoundError, OSError) as exc:
                        return self._send_json({"ok": False, "error": str(exc)}, 400)
                return super().do_POST()

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/health":
                    return self._send_json({"ok": True, "service": "LocalHub"})
                if parsed.path == "/api/compat/cached":
                    try:
                        media = store.resolve_media(query.get("path", [""])[0])
                    except (ValueError, FileNotFoundError):
                        self.send_error(404)
                        return
                    return self._send_json({"ok": True, "job": manager.cached(media)})
                if parsed.path == "/api/media/probe":
                    relative = query.get("path", [""])[0]
                    try:
                        media = store.resolve_media(relative)
                    except (ValueError, FileNotFoundError):
                        self.send_error(404)
                        return
                    probe = media_probe.probe_media(media)
                    blocked_reason = manager._auto_block_reason(media, probe, str(probe.get("compatMode", "transcode")))
                    probe["autoCompatBlocked"] = bool(blocked_reason)
                    probe["systemPreferred"] = bool(blocked_reason)
                    probe["autoCompatBlockReason"] = blocked_reason
                    return self._send_json({"ok": True, "probe": probe})
                if parsed.path == "/api/compat/status":
                    job_id = query.get("id", [""])[0]
                    result = manager.status(job_id)
                    if not result:
                        self.send_error(404)
                        return
                    return self._send_json({"ok": True, "job": result})
                if parsed.path == "/api/compat/file":
                    job_id = query.get("id", [""])[0]
                    output = manager.output_for(job_id)
                    if not output:
                        self.send_error(404)
                        return
                    return self._serve_media(output)
                return super().do_GET()

        return CompatHandler

    server_module.make_handler = make_handler
