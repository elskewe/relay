from __future__ import annotations

import json
import subprocess
import sys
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

    def test_requested_files_and_listings_are_in_persisted_prompt(self) -> None:
        content = "A" * 13000 + "\n```\nend\n"
        (self.root / "hello.txt").write_text(content, encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "module.py").write_text("value = 1\n", encoding="utf-8")
        session = self.harness.start(str(self.root), "Inspect files")
        response = json.dumps({"actions": [
            {"action": "request_files", "paths": ["hello.txt", "missing.txt"]},
            {"action": "request_listing", "path": "src"},
            {"action": "request_listing", "path": "."},
        ]})
        self.harness.process_response(session, response)
        self.assertIn(content, session.prompt)
        self.assertIn("module.py", session.prompt)
        self.assertIn("### Requested listing: .\n```\nsrc/", session.prompt)
        self.assertIn("File does not exist: missing.txt", session.prompt)
        self.assertIn("````\n" + content + "\n````", session.prompt)

        (self.root / "hello.txt").write_text("changed later\n", encoding="utf-8")
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertIn(content, reloaded.prompt)
        self.assertIn(content, self.harness.build_prompt(reloaded))

    def test_existing_session_recovers_requested_files_on_load(self) -> None:
        session = self.harness.start(str(self.root), "Inspect files")
        self.harness.process_response(
            session, '{"action":"request_files","paths":["hello.txt"]}'
        )
        state_path = self.harness.session_path(session.id)
        data = json.loads(state_path.read_text(encoding="utf-8"))
        for iteration in data["iterations"]:
            iteration.pop("request_results", None)
        data["prompt"] = "old prompt"
        state_path.write_text(json.dumps(data), encoding="utf-8")

        recovered = Harness(self.harness.state_dir).load(session.id)
        self.assertIn("hello\n", recovered.prompt)
        self.assertIn("current repository state", recovered.prompt)
        self.assertIn("request_results", json.loads(state_path.read_text(encoding="utf-8"))["iterations"][0])

    def test_follow_up_only_contains_new_results(self) -> None:
        session = self.harness.start(str(self.root), "A distinctive task")
        self.assertIn("A distinctive task", session.prompt)
        self.harness.process_response(
            session, '{"action":"request_files","paths":["hello.txt"]}'
        )
        self.assertIn("hello\n", session.prompt)
        self.assertNotIn("A distinctive task", session.prompt)
        self.assertNotIn("## Repository structure", session.prompt)
        self.assertNotIn('"action":"request_files"', session.prompt)

        response = json.dumps({"action": "run_command", "command": [
            sys.executable, "-c", "print('first test result')"
        ], "cwd": "."})
        self.harness.process_response(session, response)
        self.assertNotIn("hello\n", session.prompt)
        self.assertIn("awaiting approval", session.prompt)
        self.harness.execute_command(session, session.pending_commands[-1].id)
        self.assertIn("first test result", session.prompt)
        self.assertNotIn("awaiting approval", session.prompt)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertIn("first test result", reloaded.prompt)

        self.harness.process_response(session, '{"action":"request_listing","path":"."}')
        self.assertNotIn("first test result", session.prompt)
        self.assertIn("Requested listing", session.prompt)

    def test_change_status_and_invalid_response_are_reported(self) -> None:
        session = self.harness.start(str(self.root), "Edit file")
        self.harness.process_response(
            session, '{"action":"replace_file","path":"hello.txt","content":"new"}'
        )
        self.assertIn("awaiting approval", session.prompt)
        self.harness.apply_pending_changes(session)
        self.assertIn("Approved changes applied: hello.txt", session.prompt)
        self.assertNotIn("awaiting approval", session.prompt)
        self.harness.rollback(session)
        self.assertIn("Changes rolled back: hello.txt", session.prompt)
        self.harness.process_response(session, "No actions here")
        self.assertIn("No valid actions found", session.prompt)
        self.assertNotIn("Approved changes applied", session.prompt)

    def test_completion_without_new_results_has_no_follow_up(self) -> None:
        session = self.harness.start(str(self.root), "Do work")
        self.harness.process_response(
            session, '{"action":"complete","summary":"Done"}'
        )
        self.assertEqual(session.prompt, "")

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
