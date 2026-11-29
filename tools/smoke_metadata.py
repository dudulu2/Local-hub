from __future__ import annotations

import sys
import json
from concurrent.futures import ThreadPoolExecutor
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server
import smart_mode
import rating_support


def main() -> None:
    rating_support.install(server, smart_mode)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        media = root / "demo.mp4"
        media.write_bytes(b"0" * 2048)
        store = server.MediaStore(root)

        store.set_tags(["demo.mp4"], ["人物"], mode="replace")
        store.set_tags(["demo.mp4"], ["室内"], mode="add")
        assert store.tags_for("demo.mp4") == ["人物", "室内"], store.tags_for("demo.mp4")

        store.set_rating("demo.mp4", 4)
        rows = store.scan()
        assert rows[0]["rating"] == 4, rows[0]

        moved = store.rename("demo.mp4", "renamed")
        assert moved["new"] == "renamed.mp4", moved
        assert store.tags_for("renamed.mp4") == ["人物", "室内"]
        assert store.rating_for("renamed.mp4") == 4

        store.set_tags(["renamed.mp4"], ["人物"], mode="remove")
        assert store.tags_for("renamed.mp4") == ["室内"]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            (root / name).write_bytes(name.encode() * 100)
        store = server.MediaStore(root)
        imported = store.update_user_state({"action":"import","favorites":["a.mp4","missing.mp4"],"progress":{"a.mp4":{"time":8,"duration":60,"updated":100}}})
        assert imported["favorites"] == ["a.mp4"], imported
        assert imported["unmatched"] == ["missing.mp4"], imported
        assert imported["progress"]["a.mp4"]["at"] == 100
        assert store.update_user_state({"action":"favorite","path":"a.mp4","value":False})["favorite"] is False
        # A stale legacy browser cannot re-add a favorite that was removed.
        assert not store.update_user_state({"action":"import","favorites":["a.mp4"]})["favorites"]
        def add(path):
            return store.update_user_state({"action":"favorite","path":path,"value":True})
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(add, ("a.mp4","b.mp4")))
        store.update_user_state({"action":"progress","path":"a.mp4","value":{"time":15,"duration":60,"at":200}})
        store.update_user_state({"action":"progress","path":"a.mp4","value":{"time":5,"duration":60,"at":150}})
        store.set_tags(["a.mp4"],["test"])
        store.set_rating("a.mp4",4)
        assert set(server.MediaStore(root).user_state()["favorites"]) == {"a.mp4","b.mp4"}
        assert store.user_state()["progress"]["a.mp4"]["time"] == 15
        (root / "folder").mkdir()
        store.move(["a.mp4"],"folder")
        assert "folder/a.mp4" in store.user_state()["favorites"]
        assert store.user_state()["progress"]["folder/a.mp4"]["time"] == 15
        assert store.rating_for("folder/a.mp4") == 4
        (root / "folder" / "a.mp4").rename(root / "external.mp4")
        store.scan()
        if (root / "external.mp4").stat().st_ino:
            assert "external.mp4" in store.user_state()["favorites"]
            assert store.tags_for("external.mp4") == ["test"]
        # Metadata backup is a previous valid snapshot, never an empty rewrite.
        add("c.mp4")
        backup = store.metadata_path.with_suffix(".bak.json")
        assert backup.exists()
        expected = json.loads(backup.read_text("utf-8"))
        store.metadata_path.write_text("{bad", "utf-8")
        recovered = server.MediaStore(root)
        assert recovered._metadata == expected
        recovered.update_user_state({"action":"favorite","path":"c.mp4","value":True})
        assert json.loads(recovered.metadata_path.read_text("utf-8"))["items"]["c.mp4"]["favorite"]
        print("favorite/progress migration, concurrent updates, move, restart, backup: passed")

    print("metadata UX smoke test passed")


if __name__ == "__main__":
    main()
