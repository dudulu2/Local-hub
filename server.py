#!/usr/bin/env python3
"""LocalHub - zero-dependency local media gallery and organizer.

Run this file from the folder that contains your media, or pass --root PATH.
The server binds to 127.0.0.1 by default. Media never leaves the computer.
"""
from __future__ import annotations

import argparse
import json
import math
import hashlib
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from email.utils import formatdate
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_FILES = {
    "/": APP_DIR / "index.html",
    "/index.html": APP_DIR / "index.html",
    "/styles.css": APP_DIR / "styles.css",
    "/app.js": APP_DIR / "app.js",
}
VIDEO_EXTS = {".mp4", ".webm", ".m4v", ".mov", ".mkv", ".avi", ".ogv", ".mpeg", ".mpg", ".ts"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".svg"}
IGNORED_DIRS = {".git", ".localhub", "__pycache__", "node_modules", ".idea", ".vscode"}
RANGE_RE = re.compile(r"bytes=([0-9]*)-([0-9]*)$", re.IGNORECASE)
INVALID_WINDOWS_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
MAX_BODY = 256 * 1024


class MediaStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.data_dir = self.root / ".localhub"
        self.metadata_path = self.data_dir / "metadata.json"
        self.lock = threading.RLock()
        self._metadata = self._load_metadata()

    def _load_metadata(self) -> dict:
        # Never silently replace a damaged metadata file with an empty library.
        backup = self.metadata_path.with_suffix(".bak.json")
        for path in (self.metadata_path, backup):
            try:
                raw = json.loads(path.read_text("utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("items"), dict) and all(isinstance(v,dict) for v in raw["items"].values()):
                    return raw
            except (OSError, UnicodeError, json.JSONDecodeError):
                pass
        if self.metadata_path.exists() or backup.exists():
            raise ValueError("LocalHub metadata is damaged; preserve metadata.json and its backup before recovery.")
        return {"version": 1, "items": {}}

    def _save_metadata(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp = self.metadata_path.with_suffix(".tmp")
        backup = self.metadata_path.with_suffix(".bak.json")
        backup_temp = backup.with_suffix(".tmp")
        try:
            previous = self.metadata_path.read_bytes()
            parsed = json.loads(previous)
            if isinstance(parsed, dict) and isinstance(parsed.get("items"), dict):
                backup_temp.write_bytes(previous)
                os.replace(backup_temp, backup)
        except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
            pass
        temp.write_text(json.dumps(self._metadata, ensure_ascii=False, indent=2, allow_nan=False), "utf-8")
        os.replace(temp, self.metadata_path)

    @staticmethod
    def _file_identity(stat) -> str:
        # Windows NTFS and POSIX file identities survive same-volume renames.
        if not stat.st_ino:
            return ""
        return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"

    @staticmethod
    def _clean_progress(value) -> dict:
        if not isinstance(value, dict):
            raise ValueError("Invalid progress")
        try:
            t, d, at = (float(value.get(k, value.get("updated", 0) if k == "at" else 0)) for k in ("time", "duration", "at"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid progress") from exc
        if not all(math.isfinite(n) for n in (t, d, at)) or d <= 0 or t < 0 or at < 0:
            raise ValueError("Invalid progress")
        return {"time": min(t, d), "duration": d, "at": min(at, time.time()*1000)}

    def user_state(self) -> dict:
        with self.lock:
            items = self._metadata["items"]
            return {
                "ok": True,
                "library": hashlib.sha256(os.path.normcase(str(self.root)).encode("utf-8")).hexdigest(),
                "favorites": [rel for rel, entry in items.items() if entry.get("favorite") is True],
                "progress": {rel: entry["progress"] for rel, entry in items.items() if isinstance(entry.get("progress"), dict)},
            }

    def update_user_state(self, payload: dict) -> dict:
        action = payload.get("action")
        with self.lock:
            items = self._metadata["items"]
            changes = {}
            missing = []
            def entry_for(rel):
                if not isinstance(rel, str):
                    raise ValueError("Invalid media path")
                path = self.resolve_media(rel)
                canonical = path.relative_to(self.root).as_posix()
                if canonical != rel or any(part.startswith(".") for part in Path(canonical).parts):
                    raise ValueError("Invalid media path")
                entry = dict(changes.get(rel, items.get(rel, {})))
                entry["fileIdentity"] = self._file_identity(path.stat())
                return entry

            if action == "import":
                favorites = payload.get("favorites", [])
                progress = payload.get("progress", {})
                if not isinstance(favorites, list) or not isinstance(progress, dict):
                    raise ValueError("Invalid legacy state")
                # Merge only existing media. Explicit false is a tombstone: an
                # old browser must never resurrect a favorite removed after migration.
                favorite_ids = set(x for x in favorites if isinstance(x, str))
                for rel in dict.fromkeys([*(x for x in favorites if isinstance(x, str)), *progress]):
                    try:
                        entry = entry_for(rel)
                    except (ValueError, OSError):
                        missing.append(rel)
                        continue
                    if rel in favorite_ids:
                        entry.setdefault("favorite", True)
                    if rel in progress:
                        try:
                            old = self._clean_progress(progress[rel])
                            if "progress" not in entry:
                                entry["progress"] = old
                        except ValueError:
                            pass
                    changes[rel] = entry
            elif action in {"favorite", "progress"}:
                rel = payload.get("path")
                entry = entry_for(rel)
                if action == "favorite":
                    value = payload.get("value")
                    if not isinstance(value, bool):
                        raise ValueError("Invalid favorite")
                    entry["favorite"] = value
                else:
                    value = self._clean_progress(payload.get("value"))
                    if value["at"] >= (entry.get("progress") or {}).get("at", 0):
                        entry["progress"] = value
                changes[rel] = entry
            else:
                raise ValueError("Unknown user state action")

            before = {rel: items.get(rel) for rel in changes}
            if any(items.get(rel) != entry for rel, entry in changes.items()):
                items.update(changes)
                try:
                    self._save_metadata()
                except Exception:
                    for rel, entry in before.items():
                        if entry is None:
                            items.pop(rel, None)
                        else:
                            items[rel] = entry
                    raise
            if action == "import":
                return {**self.user_state(), "unmatched": missing}
            return {"ok": True, "path": rel, "favorite": changes[rel].get("favorite", False),
                    "progress": changes[rel].get("progress")}

    def _reconcile_user_paths(self, identities: dict[str, list[str]], existing: set[str]) -> None:
        # Only a unique identity match may move a missing record. Keep unmatched
        # records instead of discarding favorites on a temporary missing drive.
        with self.lock:
            items = self._metadata["items"]
            mapping = {}
            for rel, entry in list(items.items()):
                if rel in existing or not entry.get("fileIdentity"):
                    continue
                matches = identities.get(entry["fileIdentity"], [])
                if len(matches) == 1 and matches[0] not in items and not (self.root / rel).exists():
                    try:
                        if self._file_identity((self.root / matches[0]).stat()) == entry["fileIdentity"]:
                            mapping[rel] = matches[0]
                    except OSError:
                        pass
            if mapping:
                self._move_metadata(mapping)

    @staticmethod
    def _clean_tags(tags) -> list[str]:
        if not isinstance(tags, list):
            raise ValueError("tags 必须是数组")
        result: list[str] = []
        seen: set[str] = set()
        for tag in tags:
            text = str(tag).strip()
            if not text:
                continue
            if len(text) > 32:
                raise ValueError("单个标签不能超过 32 个字符")
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            result.append(text)
            if len(result) > 40:
                raise ValueError("单个媒体最多 40 个标签")
        return result

    def tags_for(self, rel: str) -> list[str]:
        with self.lock:
            meta = self._metadata["items"].get(rel, {})
            tags = meta.get("tags", [])
            return list(tags) if isinstance(tags, list) else []

    def set_tags(self, paths: list[str], tags: list[str], mode: str = "replace") -> None:
        clean = self._clean_tags(tags)
        if mode not in {"replace", "add", "remove"}:
            raise ValueError("未知标签操作")
        with self.lock:
            for rel in paths:
                self.resolve_media(rel)
                entry = dict(self._metadata["items"].get(rel, {}))
                existing = self._clean_tags(entry.get("tags", []))
                if mode == "replace":
                    merged = clean
                elif mode == "add":
                    merged = self._clean_tags(existing + clean)
                else:
                    remove = {tag.casefold() for tag in clean}
                    merged = [tag for tag in existing if tag.casefold() not in remove]
                if merged:
                    entry["tags"] = merged
                    self._metadata["items"][rel] = entry
                else:
                    entry.pop("tags", None)
                    if entry:
                        self._metadata["items"][rel] = entry
                    else:
                        self._metadata["items"].pop(rel, None)
            self._save_metadata()

    def _move_metadata(self, mapping: dict[str, str]) -> None:
        changed = False
        items = self._metadata["items"]
        for old, new in mapping.items():
            if old == new:
                continue
            if old in items:
                items[new] = items.pop(old)
                changed = True
        if changed:
            self._save_metadata()

    def resolve_media(self, rel: str) -> Path:
        text = str(rel).replace("\\", "/").lstrip("/")
        candidate = (self.root / text).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("路径超出媒体库") from exc
        if not candidate.is_file():
            raise FileNotFoundError(text)
        ext = candidate.suffix.lower()
        if ext not in VIDEO_EXTS and ext not in IMAGE_EXTS:
            raise ValueError("不是可管理的媒体文件")
        return candidate

    def resolve_folder(self, folder: str, create: bool = False) -> Path:
        text = str(folder or "").replace("\\", "/").strip("/")
        candidate = (self.root / text).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("目标文件夹超出媒体库") from exc
        if candidate == self.data_dir or self.data_dir in candidate.parents:
            raise ValueError("不能移动到 LocalHub 数据目录")
        if create:
            candidate.mkdir(parents=True, exist_ok=True)
        if not candidate.exists() or not candidate.is_dir():
            raise FileNotFoundError(f"目标文件夹不存在：{text or '根目录'}")
        return candidate

    @staticmethod
    def validate_stem(stem: str) -> str:
        value = str(stem).strip()
        if not value:
            raise ValueError("文件名不能为空")
        if value.endswith(".") or value.endswith(" "):
            raise ValueError("文件名不能以点或空格结尾")
        if any(ord(ch) < 32 or ch in INVALID_WINDOWS_CHARS for ch in value):
            raise ValueError('文件名不能包含 <>:"/\\|?* 等字符')
        if value.split(".", 1)[0].upper() in WINDOWS_RESERVED:
            raise ValueError("该文件名为 Windows 保留名称")
        if len(value) > 180:
            raise ValueError("文件名过长")
        return value

    def rename(self, rel: str, stem: str) -> dict:
        with self.lock:
            source = self.resolve_media(rel)
            clean_stem = self.validate_stem(stem)
            target = source.with_name(clean_stem + source.suffix)
            if target == source:
                return {"old": rel, "new": rel}
            if target.exists():
                raise FileExistsError(f"已存在同名文件：{target.name}")
            source.rename(target)
            new_rel = target.relative_to(self.root).as_posix()
            self._move_metadata({rel: new_rel})
            return {"old": rel, "new": new_rel}

    def move(self, paths: list[str], folder: str, create: bool = False) -> list[dict]:
        with self.lock:
            target_dir = self.resolve_folder(folder, create=create)
            sources: list[tuple[str, Path, Path]] = []
            seen_targets: set[Path] = set()
            for rel in paths:
                source = self.resolve_media(rel)
                target = target_dir / source.name
                if target.resolve() == source.resolve():
                    sources.append((rel, source, target))
                    continue
                if target.exists() or target in seen_targets:
                    raise FileExistsError(f"目标位置已存在同名文件：{target.name}")
                seen_targets.add(target)
                sources.append((rel, source, target))

            moved: list[dict] = []
            mapping: dict[str, str] = {}
            for rel, source, target in sources:
                if source.resolve() != target.resolve():
                    source.rename(target)
                new_rel = target.relative_to(self.root).as_posix()
                moved.append({"old": rel, "new": new_rel})
                mapping[rel] = new_rel
            self._move_metadata(mapping)
            return moved

    def scan(self) -> list[dict]:
        items: list[dict] = []
        identities: dict[str, list[str]] = {}
        with self.lock:
            metadata_items = dict(self._metadata.get("items", {}))
        for current, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
            current_path = Path(current)
            for filename in files:
                absolute = current_path / filename
                try:
                    relative = absolute.relative_to(self.root)
                except ValueError:
                    continue
                if any(part.startswith(".") for part in relative.parts):
                    continue
                ext = absolute.suffix.lower()
                media_type = "video" if ext in VIDEO_EXTS else "image" if ext in IMAGE_EXTS else None
                if not media_type:
                    continue
                try:
                    stat = absolute.stat()
                except OSError:
                    continue
                rel_text = relative.as_posix()
                identity = self._file_identity(stat)
                if identity:
                    identities.setdefault(identity, []).append(rel_text)
                folder = relative.parent.as_posix() if relative.parent != Path(".") else ""
                tags = metadata_items.get(rel_text, {}).get("tags", [])
                items.append({
                    "id": rel_text,
                    "name": absolute.name,
                    "stem": absolute.stem,
                    "path": rel_text,
                    "folder": folder,
                    "type": media_type,
                    "ext": ext.lstrip("."),
                    "size": stat.st_size,
                    "modified": int(stat.st_mtime * 1000),
                    "tags": tags if isinstance(tags, list) else [],
                    "url": "/media/" + urllib.parse.quote(rel_text, safe="/"),
                })
        self._reconcile_user_paths(identities, {item["id"] for item in items})
        # Re-read tags after any successful external rename reconciliation.
        with self.lock:
            for item in items:
                tags = self._metadata["items"].get(item["id"], {}).get("tags", [])
                item["tags"] = tags if isinstance(tags, list) else []
        items.sort(key=lambda item: item["name"].casefold())
        return items


def pick_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError("No free local port found")


def make_handler(store: MediaStore):
    cache = {"items": [], "at": 0.0}
    cache_lock = threading.Lock()

    def invalidate_cache() -> None:
        with cache_lock:
            cache["items"] = []
            cache["at"] = 0.0

    class LocalHubHandler(BaseHTTPRequestHandler):
        server_version = "LocalHub/1.1"

        def log_message(self, fmt: str, *args) -> None:
            if getattr(self.server, "quiet", False):
                return
            sys.stdout.write("[LocalHub] %s - %s\n" % (self.address_string(), fmt % args))

        def _headers(self, status: int, content_type: str, length: int | None = None, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if not extra or "Cache-Control" not in extra:
                self.send_header("Cache-Control", "no-cache" if content_type.startswith(("application/json","text/html","text/css","text/javascript","application/javascript")) else "public, max-age=3600")
            self.send_header("X-Content-Type-Options", "nosniff")
            if length is not None:
                self.send_header("Content-Length", str(length))
            if extra:
                for key, value in extra.items():
                    self.send_header(key, str(value))
            self.end_headers()

        def _json(self, payload: dict, status: int = HTTPStatus.OK):
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._headers(status, "application/json; charset=utf-8", len(raw))
            self.wfile.write(raw)

        def _error_json(self, status: int, message: str):
            self._json({"ok": False, "error": message}, status)

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("无效请求长度") from exc
            if length <= 0 or length > MAX_BODY:
                raise ValueError("请求内容为空或过大")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("无效 JSON") from exc
            if not isinstance(data, dict):
                raise ValueError("请求必须是对象")
            return data

        def _serve_static(self, file_path: Path):
            if not file_path.exists():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            raw = file_path.read_bytes()
            content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
            if file_path.suffix in {".html", ".css", ".js"}:
                content_type += "; charset=utf-8"
            self._headers(HTTPStatus.OK, content_type, len(raw))
            self.wfile.write(raw)

        def _serve_media(self, file_path: Path, head_only: bool = False):
            # Take size, validators and bytes from the same open file. Replacing
            # a file between stat() and open() must not splice two media versions.
            try:
                source = file_path.open("rb")
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            with source:
                stat = os.fstat(source.fileno())
                total = stat.st_size
                content_type = {".ts":"video/mp2t",".mp4":"video/mp4",".m4v":"video/mp4"}.get(file_path.suffix.lower()) or mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                etag = f'"{stat.st_dev:x}-{stat.st_ino:x}-{total:x}-{stat.st_mtime_ns:x}"'
                modified = formatdate(stat.st_mtime, usegmt=True)
                extra = {
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                    "Last-Modified": modified,
                    # Browser caching remains available, but a changed original
                    # must be revalidated instead of reused for another hour.
                    "Cache-Control": "private, no-cache",
                }
                tags = [tag.strip().removeprefix("W/") for tag in self.headers.get("If-None-Match", "").split(",")]
                if "*" in tags or etag in tags:
                    self._headers(HTTPStatus.NOT_MODIFIED, content_type, extra=extra)
                    return

                # Range only applies to GET. Unsupported units/multiple ranges
                # can safely fall back to the complete representation (RFC 9110).
                range_header = "" if head_only else self.headers.get("Range", "").strip()
                if_range = self.headers.get("If-Range", "").strip()
                # Last-Modified has only second precision and external editors can
                # change a local file twice in that second. Treat date validators
                # as weak; only our precise entity tag can authorize recombination.
                if if_range and if_range != etag:
                    range_header = ""
                if range_header and (not range_header.lower().startswith("bytes=") or "," in range_header):
                    range_header = ""
                start, end = 0, total - 1
                status = HTTPStatus.OK
                if range_header:
                    match = RANGE_RE.fullmatch(range_header)
                    try:
                        if not match or not any(match.groups()):
                            raise ValueError("invalid range")
                        start_text, end_text = match.groups()
                        if start_text:
                            start = int(start_text)
                            end = int(end_text) if end_text else total - 1
                        else:
                            suffix = int(end_text)
                            if suffix <= 0:
                                raise ValueError("empty suffix")
                            start = max(0, total - suffix)
                        if start >= total or start > end:
                            raise ValueError("unsatisfiable range")
                    except ValueError:
                        extra["Content-Range"] = f"bytes */{total}"
                        self._headers(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, content_type, 0, extra)
                        return
                    end = min(end, total - 1)
                    status = HTTPStatus.PARTIAL_CONTENT
                    extra["Content-Range"] = f"bytes {start}-{end}/{total}"

                length = max(0, end - start + 1)
                self._headers(status, content_type, length, extra)
                if head_only:
                    return
                try:
                    source.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    # Seeking commonly cancels an earlier in-flight range.
                    pass

        def do_HEAD(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path.startswith("/media/"):
                try:
                    media = store.resolve_media(urllib.parse.unquote(parsed.path[len("/media/"):]))
                except (ValueError, FileNotFoundError):
                    media = None
                if media:
                    self._serve_media(media, head_only=True)
                    return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/user-state":
                self._json(store.user_state())
                return

            if path == "/api/media":
                query = urllib.parse.parse_qs(parsed.query)
                force = query.get("rescan", ["0"])[0] == "1"
                with cache_lock:
                    now = time.time()
                    if force or not cache["items"] or now - cache["at"] > 3:
                        cache["items"] = store.scan()
                        cache["at"] = now
                    items = list(cache["items"])
                tag_counts: dict[str, int] = {}
                for item in items:
                    for tag in item.get("tags", []):
                        tag_counts[tag] = tag_counts.get(tag, 0) + 1
                self._json({
                    "root": str(store.root),
                    "items": items,
                    "count": len(items),
                    "videos": sum(1 for item in items if item["type"] == "video"),
                    "images": sum(1 for item in items if item["type"] == "image"),
                    "tags": [{"name": name, "count": count} for name, count in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0].casefold()))],
                })
                return

            if path.startswith("/media/"):
                try:
                    media = store.resolve_media(urllib.parse.unquote(path[len("/media/"):]))
                except (ValueError, FileNotFoundError):
                    media = None
                if media:
                    self._serve_media(media)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
                return

            static = STATIC_FILES.get(path)
            if static:
                self._serve_static(static)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/user-state":
                try:
                    self._json(store.update_user_state(self._read_json()))
                except FileNotFoundError as exc:
                    self._error_json(HTTPStatus.NOT_FOUND, str(exc))
                except (ValueError, OSError) as exc:
                    self._error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            if parsed.path != "/api/manage":
                self._error_json(HTTPStatus.NOT_FOUND, "接口不存在")
                return
            try:
                data = self._read_json()
                action = str(data.get("action", ""))

                if action == "set_tags":
                    paths = data.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("请选择至少一个媒体")
                    store.set_tags([str(p) for p in paths], data.get("tags", []), str(data.get("mode", "replace")))
                    invalidate_cache()
                    self._json({"ok": True})
                    return

                if action == "rename":
                    result = store.rename(str(data.get("path", "")), str(data.get("stem", "")))
                    invalidate_cache()
                    self._json({"ok": True, "moved": [result]})
                    return

                if action == "move":
                    paths = data.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("请选择至少一个媒体")
                    results = store.move(
                        [str(p) for p in paths],
                        str(data.get("folder", "")),
                        create=bool(data.get("create", False)),
                    )
                    invalidate_cache()
                    self._json({"ok": True, "moved": results})
                    return

                self._error_json(HTTPStatus.BAD_REQUEST, "未知管理操作")
            except FileExistsError as exc:
                self._error_json(HTTPStatus.CONFLICT, str(exc))
            except FileNotFoundError as exc:
                self._error_json(HTTPStatus.NOT_FOUND, str(exc))
            except (ValueError, OSError) as exc:
                self._error_json(HTTPStatus.BAD_REQUEST, str(exc))

    return LocalHubHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="LocalHub local media gallery")
    parser.add_argument("--root", type=Path, default=APP_DIR, help="Media root folder (default: project folder)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Preferred port (default: 8787)")
    parser.add_argument("--no-open", action="store_true", help="Do not open the browser automatically")
    parser.add_argument("--quiet", action="store_true", help="Reduce request logs")
    args = parser.parse_args()

    root = args.root.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        print(f"[LocalHub] Media folder does not exist: {root}", file=sys.stderr)
        return 2

    store = MediaStore(root)
    port = pick_port(args.host, args.port)
    server = ThreadingHTTPServer((args.host, port), make_handler(store))
    server.daemon_threads = True
    server.quiet = args.quiet
    url = f"http://{args.host}:{port}/"

    print("=" * 58)
    print(" LocalHub - Local Media Gallery")
    print(f" Media folder : {root}")
    print(f" Open         : {url}")
    print(" Organizer    : tags / rename / move enabled")
    print(" Privacy      : local only; media is not uploaded")
    print(" Stop         : Ctrl+C")
    print("=" * 58)

    if not args.no_open:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n[LocalHub] Stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
