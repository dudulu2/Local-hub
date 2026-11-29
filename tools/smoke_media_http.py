"""Regression tests for byte-range media delivery and instant compatibility reuse."""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import compat_support
import launcher
import media_probe


def request(port, path, method="GET", headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def seed_cache(manager, source, mode, body, *, actual_mode=None, duration=12.5):
    manager.folder.mkdir(parents=True, exist_ok=True)
    job_id = manager._job_id(source, mode)
    output = manager.folder / f"{job_id}.mp4"
    output.write_bytes(body)
    output.with_suffix(".json").write_text(
        json.dumps({"mode": actual_mode or mode, "duration": duration}), "utf-8"
    )
    return output


def main():
    with tempfile.TemporaryDirectory(prefix="localhub-http-", ignore_cleanup_errors=True) as tmp:
        # Windows runners can expose TEMP through an 8.3 alias (RUNNER~1).
        # Production MediaStore resolves the root before constructing cache keys;
        # seed the fixture from that same canonical path, not the temporary alias.
        root = Path(tmp).resolve()
        media = root / "sample.mp4"
        body = bytes(range(256)) * 32
        media.write_bytes(body)
        (root / "empty.mp4").write_bytes(b"")
        source = root / "sample.ts"
        source.write_bytes(b"synthetic source used only for cache identity")
        uncached = root / "uncached.ts"
        uncached.write_bytes(b"no cache")
        manager = compat_support.CompatManager(root)
        remux = seed_cache(manager, source, "remux", body)
        transcode = seed_cache(manager, source, "transcode", body[::-1])
        output_mtime = transcode.stat().st_mtime_ns
        httpd, port = launcher.create_http_server(root, preferred_port=0)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            status, headers, data = request(port, "/media/sample.mp4")
            assert status == 200 and data == body
            assert headers["Content-Length"] == str(len(body))
            assert headers["Accept-Ranges"] == "bytes" and headers["ETag"]
            assert "no-cache" in headers["Cache-Control"]
            etag, modified = headers["ETag"], headers["Last-Modified"]

            for range_value, start, end in [
                ("bytes=0-1", 0, 1), ("bytes=2048-4095", 2048, 4095),
                ("bytes=8000-", 8000, len(body)-1), ("bytes=-31", len(body)-31, len(body)-1),
                ("bytes=-99999", 0, len(body)-1), ("bytes=8180-99999", 8180, len(body)-1),
            ]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"Range": range_value})
                assert status == 206 and data == body[start:end+1], (range_value, status)
                assert headers["Content-Range"] == f"bytes {start}-{end}/{len(body)}"
                assert int(headers["Content-Length"]) == len(data)

            for value in ["bytes=8192-", "bytes=9000-9500", "bytes=100-99", "bytes=-0", "bytes=-", "bytes=bad", "bytes=1--2"]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"Range": value})
                assert status == 416 and data == b"", (value, status, data)
                assert headers["Content-Range"] == f"bytes */{len(body)}"
                assert headers["Content-Length"] == "0"

            for value in ["items=1-3", "bytes=0-1,4-5"]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"Range": value})
                assert status == 200 and data == body and "Content-Range" not in headers

            status, headers, data = request(port, "/media/empty.mp4")
            assert status == 200 and headers["Content-Length"] == "0" and data == b""
            status, headers, data = request(port, "/media/empty.mp4", headers={"Range": "bytes=0-"})
            assert status == 416 and headers["Content-Range"] == "bytes */0" and data == b""

            status, headers, data = request(port, "/media/sample.mp4", "HEAD", {"Range": "bytes=10-20"})
            assert status == 200 and headers["Content-Length"] == str(len(body)) and data == b""
            for validator in [etag]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"Range":"bytes=10-20","If-Range":validator})
                assert status == 206 and data == body[10:21]
            for validator in ['"stale"', "W/" + etag, modified, "Sun, 01 Jan 1990 00:00:00 GMT"]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"Range":"bytes=10-20","If-Range":validator})
                assert status == 200 and data == body
            for validator in [etag, "W/" + etag, "*"]:
                status, headers, data = request(port, "/media/sample.mp4", headers={"If-None-Match":validator})
                assert status == 304 and data == b"" and headers["ETag"] == etag

            # Independent seeks must not share a file offset or block one another.
            def check_slice(offset):
                status, _, data = request(port, "/media/sample.mp4", headers={"Range":f"bytes={offset}-{offset+511}"})
                assert status == 206 and data == body[offset:offset+512]
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(check_slice, range(0, 6000, 300)))

            # Cached lookup and start remain instant even with no FFmpeg/probe slot.
            with patch.object(media_probe, "probe_media", side_effect=AssertionError("unexpected probe")) as probe:
                status, _, data = request(port, "/api/compat/cached?path=sample.ts")
                job = json.loads(data)["job"]
                assert status == 200 and job["status"] == "ready" and job["mode"] == "transcode"
                assert job["duration"] == 12.5
                cached = compat_support.CompatManager(root).start(source)
                assert cached["status"] == "ready" and cached["mode"] == "transcode"
                status, _, data = request(port, "/api/compat/cached?path=uncached.ts")
                assert status == 200 and json.loads(data)["job"] is None
                assert probe.call_count == 0
            assert transcode.stat().st_mtime_ns == output_mtime, "cache hit changed media validator"

            status, headers, data = request(port, job["url"], "HEAD")
            assert status == 200 and headers["Content-Type"] == "video/mp4"
            assert int(headers["Content-Length"]) == len(body) and data == b""
            compat_etag = headers["ETag"]
            status, headers, data = request(port, job["url"], headers={"Range":"bytes=300-899"})
            assert status == 206 and data == body[::-1][300:900]
            request(port, "/api/compat/cached?path=sample.ts")
            status, headers, data = request(port, job["url"], "HEAD")
            assert headers["ETag"] == compat_etag

            # Explicit transcode never reuses a plain remux; legacy mode-only
            # descriptors stay usable and a changed original never hits old cache.
            transcode.unlink()
            transcode.with_suffix(".json").unlink()
            restarted = compat_support.CompatManager(root)
            assert restarted.cached(source, "transcode") is None
            remux.with_suffix(".json").write_text('{"mode":"remux"}', "utf-8")
            legacy = compat_support.CompatManager(root).cached(source)
            assert legacy["mode"] == "remux" and legacy["duration"] is None
            source.write_bytes(source.read_bytes() + b"changed")
            assert compat_support.CompatManager(root).cached(source) is None
            status, _, data = request(port, "/api/compat/cached?path=sample.ts")
            assert json.loads(data)["job"] is None

            old_stat = media.stat()
            media.write_bytes(b"changed bytes")
            os.utime(media, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
            status, headers, data = request(port, "/media/sample.mp4", headers={"Range":"bytes=0-1","If-Range":etag})
            assert status == 200 and data == b"changed bytes" and headers["ETag"] != etag
            status, _, _ = request(port, "/api/compat/cached?path=../escape.ts")
            assert status == 404
        finally:
            httpd.shutdown()
            thread.join(timeout=2)
            httpd.server_close()
    print("media HTTP ranges, validators, concurrent seeks, compatibility HEAD/cache: passed")


if __name__ == "__main__":
    main()
