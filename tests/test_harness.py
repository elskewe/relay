from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from relay_harness import Harness, RelayError, extract_actions, safe_repo_path


class HarnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "Test"], check=True)
        (self.root / "hello.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-m", "initial", "-q"], check=True)
        self.harness = Harness(Path(self.temp.name) / "state")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_extract_actions_from_fence(self) -> None:
        actions = extract_actions('Analysis\n```json\n{"action":"request_files","paths":["hello.txt"]}\n```')
        self.assertEqual(actions[0]["action"], "request_files")

    def test_path_validation_rejects_escape(self) -> None:
        with self.assertRaises(RelayError):
            safe_repo_path(self.root, "../outside.txt")

    def test_replace_apply_and_rollback(self) -> None:
        session = self.harness.start(str(self.root), "Edit hello")
        messages = self.harness.process_response(
            session,
            '```json\n{"action":"replace_file","path":"hello.txt","content":"goodbye\\n"}\n```',
        )
        self.assertEqual(messages[0]["type"], "change")
        self.harness.apply_pending_changes(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "goodbye\n")
        self.harness.rollback(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")

    def test_unified_diff_apply(self) -> None:
        session = self.harness.start(str(self.root), "Patch hello")
        diff = (
            "--- a/hello.txt\n"
            "+++ b/hello.txt\n"
            "@@ -1 +1 @@\n"
            "-hello\n"
            "+patched\n"
        )
        self.harness.process_response(
            session,
            '```json\n{"action":"apply_diff","path":"hello.txt","diff":"' + diff.replace("\n", "\\n") + '"}\n```',
        )
        self.harness.apply_pending_changes(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "patched\n")


if __name__ == "__main__":
    unittest.main()
