import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.storage.json_objects import write_text_atomic


class TestWriteTextAtomic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "data.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_writes_utf8_text_without_leaving_tmp(self) -> None:
        write_text_atomic(self.path, '{"이름": "값"}')

        self.assertEqual(self.path.read_text(encoding="utf-8"), '{"이름": "값"}')
        self.assertEqual([p.name for p in self.dir.iterdir()], ["data.json"])

    def test_overwrites_existing_file(self) -> None:
        self.path.write_text("old", encoding="utf-8")

        write_text_atomic(self.path, "new")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "new")

    def test_replace_failure_keeps_original_and_removes_tmp(self) -> None:
        self.path.write_text("old", encoding="utf-8")

        with patch.object(Path, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                write_text_atomic(self.path, "new")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "old")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["data.json"])

    def test_retries_replace_while_target_is_briefly_locked(self) -> None:
        self.path.write_text("old", encoding="utf-8")
        real_replace = Path.replace
        calls: list[int] = []

        def flaky_replace(src: Path, dst: Path) -> Path:
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("locked")
            return real_replace(src, dst)

        with (
            patch.object(Path, "replace", flaky_replace),
            patch("app.storage.json_objects.time.sleep") as sleep,
        ):
            write_text_atomic(self.path, "new")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "new")
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["data.json"])

    def test_persistent_lock_raises_and_keeps_original(self) -> None:
        self.path.write_text("old", encoding="utf-8")

        with (
            patch.object(Path, "replace", side_effect=PermissionError("locked")),
            patch("app.storage.json_objects.time.sleep"),
        ):
            with self.assertRaises(PermissionError):
                write_text_atomic(self.path, "new")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "old")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["data.json"])

    def test_missing_parent_raises_without_creating_it(self) -> None:
        target = self.dir / "missing" / "data.json"

        with self.assertRaises(OSError):
            write_text_atomic(target, "x")

        self.assertFalse(target.parent.exists())


if __name__ == "__main__":
    unittest.main()
