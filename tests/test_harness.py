from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from _git_test_support import isolate_git_from_user_config

from local_mcp import ServerConfig
from relay_harness import (
    FILE_MAX_CONTENT_LENGTH, LISTING_MAX_ENTRIES, CommandProposal, Harness, Iteration, RelayError,
    ReviewCheckoutRequired, extract_actions, file_request_result,
    safe_repo_path, tool_summary,
)


def setUpModule() -> None:
    isolate_git_from_user_config()


class HarnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "hello.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-m", "initial", "-q"], check=True)
        self.harness = Harness(Path(self.temp.name) / "state")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_repository_history_persists_and_moves_reused_folders_to_front(self) -> None:
        other = self.root / "other repo"
        subprocess.run(["git", "clone", "-q", "--local", str(self.root), str(other)], check=True)
        commit = subprocess.run(
            ["git", "-C", str(other), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(self.harness.recent_repositories(), [])
        first = self.harness.start(str(self.root), "First")
        second = self.harness.start_review(str(other), commit, commit)
        self.assertEqual(second.repo, str(other.resolve()))
        restarted = Harness(self.harness.state_dir)
        self.assertEqual(restarted.recent_repositories(), [second.repo, first.repo])
        restarted.start(str(self.root / "."), "Again")
        self.assertEqual(Harness(self.harness.state_dir).recent_repositories(), [first.repo, second.repo])

    def test_invalid_repository_does_not_change_history(self) -> None:
        session = self.harness.start(str(self.root), "First")
        with self.assertRaises(RelayError):
            self.harness.start(str(self.root / "missing"), "Invalid")
        self.assertEqual(self.harness.recent_repositories(), [session.repo])

    def test_folder_outside_git_raises_relay_error_with_git_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                ["git", "-C", folder, "rev-parse", "--is-inside-work-tree"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertNotEqual(result.returncode, 0)
            diagnostic = result.stderr.strip()
            self.assertTrue(diagnostic)
            for start, args in (
                (self.harness.start, ("Task",)),
                (self.harness.start_review, ("abcd", "efab")),
            ):
                with self.subTest(start=start.__name__):
                    with self.assertRaises(RelayError) as error:
                        start(folder, *args)
                    message = str(error.exception)
                    self.assertNotEqual(message, diagnostic)
                    self.assertIn(diagnostic, message)

    def test_repository_check_preserves_unrecognized_git_diagnostic(self) -> None:
        diagnostic = "An unrecognized Git diagnostic"
        result = subprocess.CompletedProcess([], 128, stdout="", stderr=diagnostic)
        with patch("relay_harness.subprocess.run", return_value=result):
            with self.assertRaises(RelayError) as error:
                self.harness.start(str(self.root), "Task")
        message = str(error.exception)
        self.assertNotEqual(message, diagnostic)
        self.assertIn(diagnostic, message)

    def test_malformed_repository_history_is_reported(self) -> None:
        history = self.harness.state_dir / "repository-history.json"
        for content in ('{', '{}', '["valid", 42]'):
            with self.subTest(content=content):
                history.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(RelayError, "repository history"):
                    self.harness.recent_repositories()

    def test_extract_actions_from_fence(self) -> None:
        actions = extract_actions('Analysis\n```json\n{"action":"request_files","paths":["hello.txt"]}\n```')
        self.assertEqual(actions[0]["action"], "request_files")

    def test_tool_summary_does_not_stop_at_abbreviations(self) -> None:
        self.assertEqual(
            tool_summary("E.g. Simulink models can be edited, i.e. blocks are added. Details follow."),
            "E.g. Simulink models can be edited, i.e. blocks are added.",
        )
        self.assertEqual(
            tool_summary("Runs sims, logs signals etc. and saves results! More text."),
            "Runs sims, logs signals etc. and saves results!",
        )

    def test_task_prompt_does_not_name_the_application(self) -> None:
        session = self.harness.start(str(self.root), "Fix the bug")
        self.assertNotIn("relay", session.prompt.casefold())

    def test_mcp_catalog_does_not_name_the_application(self) -> None:
        config = ServerConfig(name="test", command="test", args=[], status="connected")
        self.assertNotIn("relay", self.harness.mcp_catalog(config).casefold())

    def test_initial_structure_summarizes_all_files_and_nested_folders(self) -> None:
        files = [f"src/deep/nested/file_{index:04}.py" for index in range(2100)]
        files += ["src/config.JSON", "src/LICENSE", "tests/test_main.py", "README.md"]
        session = self.harness.start(str(self.root), "Fix the bug")
        git_files = subprocess.CompletedProcess([], 0, stdout="\0".join(files))
        with patch("relay_harness.run_git", return_value=git_files):
            session.prompt = self.harness.build_prompt(session)
        self.harness.save(session)
        structure = session.prompt.split("```text\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(structure.splitlines(), [
            "src/",
            "src/deep/",
            "src/deep/nested/ (2100 files: .py: 2100; 0 subfolders)",
            "src/config.JSON",
            "src/LICENSE",
            "tests/",
            "tests/test_main.py",
            "README.md",
        ])
        self.assertNotIn(files[0], session.prompt)
        self.assertLess(len(structure), 500)
        self.assertIn("request_listing", session.prompt)
        self.assertEqual(Harness(self.harness.state_dir).load(session.id).prompt, session.prompt)

    def test_initial_structure_preserves_small_and_empty_repositories(self) -> None:
        for files, dirs, expected in (
            (["hello.txt"], [], "hello.txt"),
            ([], [], "(empty repository)"),
        ):
            with self.subTest(files=files):
                with patch("relay_harness.discover_repository", return_value=(files, dirs)):
                    session = self.harness.start(str(self.root), "Fix the bug")
                self.assertIn(f"```text\n{expected}\n```", session.prompt)
                self.assertNotIn("Repository structure truncated", session.prompt)

    def test_initial_structure_reports_entry_limit_truncation(self) -> None:
        files = [f"file_{index:03}.txt" for index in range(100)]
        files += ["aaa/small.py", "zzz/one.py", "zzz/nested/two.py"]
        dirs = ["aaa/", "zzz/", "zzz/nested/"]
        with patch("relay_harness.discover_repository", return_value=(files, dirs)):
            session = self.harness.start(str(self.root), "Fix the bug")
        structure = session.prompt.split("```text\n", 1)[1].split("\n```", 1)[0]
        lines = structure.splitlines()
        self.assertEqual(len(lines), 100)
        self.assertEqual(lines[:2], [
            "zzz/ (2 files: .py: 2; 1 subfolders)",
            "aaa/ (1 files: .py: 1; 0 subfolders)",
        ])
        self.assertEqual(lines[2:], files[:98])
        self.assertNotIn("file_099.txt", session.prompt)
        self.assertIn("showing 100 of 102 top-level entries", session.prompt)

    def test_commit_review_reads_the_checked_out_worktree_and_rejects_mutations(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        base = git("rev-parse", "HEAD")
        (self.root / "hello.txt").write_text("target content\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "new.txt").write_text("target file\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "target")
        target = git("rev-parse", "HEAD")
        (self.root / "hello.txt").write_text("worktree content\n", encoding="utf-8")
        (self.root / "src" / "new.txt").unlink()
        (self.root / "local-only.txt").write_text("untracked review context\n", encoding="utf-8")
        (self.root / "staged-local.txt").write_text("staged review context\n", encoding="utf-8")
        git("add", "staged-local.txt")
        session = self.harness.start_review(str(self.root), base[:8], target[:8])
        self.assertIn("search_files", session.prompt)
        self.assertIn("-hello", session.prompt)
        self.assertIn("+target content", session.prompt)
        self.assertIn("local-only.txt", session.prompt)
        self.assertNotIn("worktree content", session.prompt)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual(reloaded.review_target, target)
        self.assertEqual(reloaded.review_local_changes, [
            "Modified: hello.txt",
            "Added: local-only.txt",
            "Deleted: src/new.txt",
            "Added: staged-local.txt",
        ])
        self.assertEqual(reloaded.prompt, session.prompt)
        results = self.harness.process_response(reloaded, json.dumps([
            {"action": "request_files", "paths": ["hello.txt", "src/new.txt", "../outside", "missing"]},
            {"action": "request_listing", "path": "src"},
            {"action": "search_files", "query": "worktree content"},
            {"action": "replace_file", "path": "hello.txt", "content": "changed"},
        ]))
        self.assertEqual([item["type"] for item in results],
                         ["file", "error", "error", "error", "listing", "search", "error"])
        self.assertEqual(results[0]["content"], "worktree content\n")
        self.assertEqual(results[4]["content"], "(empty)")
        self.assertIn("hello.txt:1: worktree content", results[5]["content"])
        self.assertIn("Search results", reloaded.prompt)
        self.assertFalse(reloaded.pending_changes)
        self.assertFalse(reloaded.pending_commands)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "worktree content\n")
        self.assertIn("worktree content", Harness(self.harness.state_dir).load(session.id).prompt)

    def test_review_requires_confirmation_and_preserves_safe_local_changes(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        base = git("rev-parse", "HEAD")
        (self.root / "target.txt").write_text("target\n", encoding="utf-8")
        git("add", "target.txt")
        git("commit", "-qm", "target")
        target = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        (self.root / "hello.txt").write_text("local change\n", encoding="utf-8")

        with self.assertRaises(ReviewCheckoutRequired) as required:
            self.harness.start_review(str(self.root), base, target)
        self.assertEqual(required.exception.target, target)
        self.assertEqual(git("rev-parse", "HEAD"), base)

        session = self.harness.start_review(str(self.root), base, target, checkout_confirmed=True)

        self.assertEqual(git("rev-parse", "HEAD"), target)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "local change\n")
        self.assertEqual(session.review_local_changes, ["Modified: hello.txt"])

    def test_review_checkout_leaves_conflicting_local_changes_untouched(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        base = git("rev-parse", "HEAD")
        (self.root / "hello.txt").write_text("target change\n", encoding="utf-8")
        git("commit", "-qam", "target")
        target = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        (self.root / "hello.txt").write_text("local change\n", encoding="utf-8")
        with self.assertRaises(ReviewCheckoutRequired):
            self.harness.start_review(str(self.root), base, target)

        with self.assertRaises(RelayError):
            self.harness.start_review(str(self.root), base, target, checkout_confirmed=True)

        self.assertEqual(git("rev-parse", "HEAD"), base)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "local change\n")

    def test_review_checkout_preserves_ignored_file_tracked_by_target(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        private = self.root / "private.txt"
        (self.root / ".gitignore").write_text("private.txt\n", encoding="utf-8")
        git("add", ".gitignore")
        git("commit", "-qm", "ignore private file")
        base = git("rev-parse", "HEAD")
        private.write_bytes(b"tracked")
        git("add", "-f", "private.txt")
        git("commit", "-qm", "track private file")
        target = git("rev-parse", "HEAD")
        git("checkout", "-q", "--detach", base)
        private.write_bytes(b"local only")

        with self.assertRaisesRegex(RelayError, "private.txt"):
            self.harness.start_review(str(self.root), base, target, checkout_confirmed=True)
        self.assertEqual(git("rev-parse", "HEAD"), base)
        self.assertEqual(private.read_bytes(), b"local only")

    def test_review_approved_command_uses_checkout_and_reports_state(self) -> None:
        target = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        session = self.harness.start_review(str(self.root), target, target)
        (self.root / "hello.txt").write_text("newer commit\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "commit", "-qam", "newer"], check=True)
        (self.root / "hello.txt").write_text("working copy\n", encoding="utf-8")
        command = [sys.executable, "-c", "from pathlib import Path; print(Path('hello.txt').read_text())"]
        self.harness.process_response(session, json.dumps({"action": "run_command", "command": command, "cwd": "."}))
        proposal = session.pending_commands[0]
        self.assertEqual(proposal.status, "pending")
        result = self.harness.execute_command(session, proposal.id)
        self.assertIn("working copy", result["stdout"])
        self.assertIn("changes are present", result["review_checkout"])
        self.assertIn("differs from target", result["review_checkout"])
        self.assertIn(result["review_checkout"], session.prompt)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual(reloaded.pending_commands[0].result["review_checkout"], result["review_checkout"])

    def test_existing_review_sessions_receive_updated_instructions(self) -> None:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True,
            ).stdout.strip()
        base = git("rev-parse", "HEAD")
        (self.root / "hello.txt").write_text("reviewed change\n", encoding="utf-8")
        git("commit", "-qam", "review change")
        target = git("rev-parse", "HEAD")
        session = self.harness.start_review(str(self.root), base, target)
        (self.root / "local-note.txt").write_text("local context\n", encoding="utf-8")
        state_path = self.harness.session_path(session.id)
        data = json.loads(state_path.read_text(encoding="utf-8"))
        data.pop("review_local_changes")
        data["prompt"] = "old instructions"
        state_path.write_text(json.dumps(data), encoding="utf-8")
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertIn("run_command", reloaded.prompt)
        self.assertIn("local-note.txt", reloaded.prompt)
        self.harness.process_response(reloaded, '{"action":"request_files","paths":["hello.txt"]}')
        self.assertIn("Review update:", reloaded.prompt)
        self.assertIn("read the current working tree", reloaded.prompt)
        self.assertIn("Do not propose file edits", reloaded.prompt)

    def test_review_mcp_discovery_and_approved_call(self) -> None:
        target = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        session = self.harness.start_review(str(self.root), target, target)
        tool = {"name": "inspect", "description": "Inspect checkout",
                "inputSchema": {"type": "object"}}
        calls: list[tuple[str, dict[str, object]]] = []

        class FakeTransport:
            def __init__(self, *_: object) -> None:
                pass

            def tools(self) -> list[dict[str, object]]:
                return [tool]

            def call(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
                calls.append((name, arguments))
                return {"content": [{"type": "text", "text": "observed"}]}

            def close(self) -> None:
                pass

        with patch("relay_harness.LocalMCP", FakeTransport):
            self.harness.connect_mcp(session, "test", sys.executable, [])
        self.assertIn("inspect", session.prompt)
        self.assertIn("call_mcp_tool", session.prompt)
        with patch("relay_harness.validate_arguments") as validate:
            self.harness.process_response(session, json.dumps({
                "action": "request_mcp_tools", "server": "test", "tools": ["inspect"],
            }))
            self.assertIn("inputSchema", session.prompt)
            self.harness.process_response(session, json.dumps({
                "action": "call_mcp_tool", "server": "test", "tool": "inspect", "arguments": {},
            }))
            proposal = session.pending_commands[0]
            self.assertEqual(proposal.status, "pending")
            self.assertEqual(calls, [])
            result = self.harness.execute_command(session, proposal.id)
            validate.assert_called()
        self.assertEqual(calls, [("inspect", {})])
        self.assertIn("review_checkout", result)
        self.assertIn("observed", session.prompt)
        self.assertIn(result["review_checkout"], session.prompt)
        self.harness.close()

    def test_commit_review_rejects_invalid_ids_and_non_text_files(self) -> None:
        for value in ("", "HEAD", "--help", "deadbeef"):
            with self.subTest(value=value), self.assertRaises(RelayError):
                self.harness.start_review(str(self.root), value, value)
        (self.root / "binary").write_bytes(b"binary\0data")
        subprocess.run(["git", "-C", str(self.root), "add", "binary"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "binary"], check=True)
        head = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        session = self.harness.start_review(str(self.root), head, head)
        result = self.harness.process_response(session, '{"action":"request_files","paths":["binary"]}')
        self.assertEqual(result[0]["type"], "error")
        self.assertIn("binary file", result[0]["message"])

    def test_branch_review_uses_newest_common_ancestor(self) -> None:
        base_branch = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        base = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subprocess.run(["git", "-C", str(self.root), "branch", "feature"], check=True)
        (self.root / "base.txt").write_text("base change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "base change"], check=True)
        base_tip = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subprocess.run(["git", "-C", str(self.root), "checkout", "-q", "feature"], check=True)
        (self.root / "feature.txt").write_text("feature change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "feature change"], check=True)
        feature_tip = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        session = self.harness.start_review(str(self.root), base_branch, "feature")

        self.assertEqual(session.review_base, base)
        self.assertEqual(session.review_target, feature_tip)
        self.assertIn("+feature change", session.review_diff)
        self.assertNotIn("+base change", session.review_diff)
        self.assertNotEqual(base_tip, base)

    def test_commit_review_uses_newest_common_ancestor(self) -> None:
        initial = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        (self.root / "base.txt").write_text("base change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "base change"], check=True)
        base_tip = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subprocess.run(["git", "-C", str(self.root), "checkout", "-q", "-b", "feature", initial], check=True)
        (self.root / "feature.txt").write_text("feature change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "feature change"], check=True)
        feature_tip = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

        session = self.harness.start_review(str(self.root), base_tip, feature_tip, checkout_confirmed=True)

        self.assertEqual(session.review_base, initial)
        self.assertNotIn("-base change", session.review_diff)
        self.assertIn("+feature change", session.review_diff)

    def test_hex_like_branch_name_is_resolved_as_a_branch(self) -> None:
        subprocess.run(["git", "-C", str(self.root), "branch", "deadbeef"], check=True)

        session = self.harness.start_review(str(self.root), "deadbeef", "deadbeef")

        head = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(session.review_base, head)
        self.assertEqual(session.review_target, head)

    def test_commit_review_rejects_oversized_diff(self) -> None:
        base = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        (self.root / "hello.txt").write_text("long change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "hello.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "change"], check=True)
        target = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        with patch("relay_harness.REVIEW_MAX_DIFF_BYTES", 10), self.assertRaisesRegex(RelayError, "exceeds"):
            self.harness.start_review(str(self.root), base, target, checkout_confirmed=True)

    def test_extract_consecutive_action_objects_from_fence(self) -> None:
        first = {"action": "apply_diff", "path": "hello.txt", "diff": 'line with } and "quotes"\n'}
        second = {"action": "request_listing", "path": "."}
        response = f"Analysis\n```json\n{json.dumps(first)}\n{json.dumps(second)}\n```"
        self.assertEqual(extract_actions(response), [first, second])
        self.assertEqual(extract_actions(f"```json\n{json.dumps([first, second])}\n```"), [first, second])

    def test_consecutive_actions_still_require_approval(self) -> None:
        session = self.harness.start(str(self.root), "Propose actions")
        change = {"action": "replace_file", "path": "hello.txt", "content": "changed"}
        command = {"action": "run_command", "command": "echo proposed", "cwd": "."}
        response = f"```json\n{json.dumps(change)}\n{json.dumps(command)}\n```"

        messages = self.harness.process_response(session, response)

        self.assertEqual([message["type"] for message in messages], ["change", "command"])
        self.assertEqual(len(session.pending_changes), 1)
        self.assertEqual(len(session.pending_commands), 1)
        self.assertEqual(session.pending_commands[0].status, "pending")
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")

    def test_invalid_action_batch_is_rejected_with_parse_error(self) -> None:
        session = self.harness.start(str(self.root), "Process response")
        first = '{"action":"replace_file","path":"new.txt","content":"new"}'
        for response in (
            f'```json\n{first}\n{{"action":\n```',
            f'```json\n{first}\n```\n```json\n{{"action":\n```',
            f'```json\n{first}\n[{{"action":"complete"}}]\n```',
            f'```json\n{first}',
        ):
            with self.subTest(response=response):
                messages = self.harness.process_response(session, response)
                self.assertEqual(messages[0]["type"], "error")
                self.assertNotEqual(messages[0]["message"], "No valid actions found. Reply with actions in a JSON code block.")
                self.assertIn(messages[0]["message"], session.prompt)
                self.assertEqual(session.iterations[-1].actions, [])
                self.assertFalse(session.pending_changes)
                self.assertFalse((self.root / "new.txt").exists())

        self.assertIn("line 2, column", self.harness.process_response(
            session, f'```json\n{first}\n{{"action":\n```'
        )[0]["message"])

    def test_non_object_rejects_entire_action_array(self) -> None:
        session = self.harness.start(str(self.root), "Process response")
        batch = [{"action": "request_files", "paths": ["hello.txt"]}, 42]
        for payload in (batch, {"actions": batch}):
            messages = self.harness.process_response(session, json.dumps(payload))
            self.assertEqual(messages[0]["type"], "error")
            self.assertIn("Action 2", messages[0]["message"])
            self.assertFalse(session.iterations[-1].actions)
            self.assertFalse(session.iterations[-1].request_results)

    def test_prompt_provides_usable_action_examples(self) -> None:
        session = self.harness.start(str(self.root), "Inspect actions")
        examples_by_action = {}
        for match in re.finditer(r"\{", session.prompt):
            try:
                example, _ = json.JSONDecoder().raw_decode(session.prompt, match.start())
            except json.JSONDecodeError:
                continue
            if isinstance(example, dict) and isinstance(example.get("action"), str):
                examples_by_action[example["action"]] = example
        required_fields = {
            "request_files": {"paths": list},
            "request_listing": {"path": str},
            "search_files": {"query": str},
            "replace_file": {"path": str, "content": str},
            "apply_diff": {"path": str, "diff": str},
            "delete_file": {"path": str},
            "move_file": {"path": str, "destination": str},
            "run_command": {"command": list},
            "complete": {"summary": str},
        }
        for action, fields in required_fields.items():
            with self.subTest(action=action):
                self.assertIn(action, examples_by_action)
                for field, expected_type in fields.items():
                    self.assertIn(field, examples_by_action[action])
                    self.assertIsInstance(examples_by_action[action][field], expected_type)
        range_example = examples_by_action["replace_file"]
        self.assertIsInstance(range_example["start_line"], int)
        self.assertIsInstance(range_example["end_line"], int)
        self.assertNotIn("old_content", range_example)
        self.assertEqual(range_example["content"], "new line\n")
        self.assertNotIn("request_mcp_tools", examples_by_action)
        self.assertNotIn("call_mcp_tool", examples_by_action)

    def test_action_handlers_preserve_results_before_an_error(self) -> None:
        session = self.harness.start(str(self.root), "Request MCP schemas")
        with patch.object(
            self.harness,
            "mcp_tool",
            side_effect=[{"name": "first"}, RelayError("Unknown tool on test: missing")],
        ):
            messages = self.harness.process_response(
                session,
                json.dumps({
                    "action": "request_mcp_tools",
                    "server": "test",
                    "tools": ["first", "missing"],
                }),
            )

        self.assertEqual([message["type"] for message in messages], ["mcp_schema", "error"])
        self.assertEqual(len(session.iterations[-1].request_results), 1)

    def test_search_files_filters_by_directory_and_glob(self) -> None:
        source = self.root / "src"
        source.mkdir()
        (source / "module.py").write_text('value = "Needle"\nneedle = 3\n', encoding="utf-8")
        (source / "notes.txt").write_text("needle\n", encoding="utf-8")
        session = self.harness.start(str(self.root), "Find a symbol")

        messages = self.harness.process_response(
            session,
            json.dumps({
                "action": "search_files",
                "query": "NEEDLE",
                "path": "src",
                "glob": "*.py",
            }),
        )

        self.assertEqual(messages[0]["type"], "search")
        self.assertIn("src/module.py:1:", messages[0]["content"])
        self.assertIn("src/module.py:2:", messages[0]["content"])
        self.assertNotIn("notes.txt", messages[0]["content"])
        self.assertIn("Search results for 'NEEDLE' in src", session.prompt)

    def test_search_files_skips_non_utf8_files(self) -> None:
        (self.root / "binary.txt").write_bytes(b"\xff")
        session = self.harness.start(str(self.root), "Find a symbol")

        messages = self.harness.process_response(
            session,
            json.dumps({"action": "search_files", "query": "needle"}),
        )

        self.assertEqual(messages[0]["type"], "search")
        self.assertIn("binary.txt: File is not UTF-8 text: binary.txt", messages[0]["content"])

    def test_search_files_searches_beyond_many_candidate_files(self) -> None:
        files = [f"z/file_{index:04}.txt" for index in range(2100)] + ["z/zz_late.txt"]
        (self.root / "z").mkdir()
        (self.root / "z" / "zz_late.txt").write_text("needle\n", encoding="utf-8")
        session = self.harness.start(str(self.root), "Find a symbol")
        git_files = subprocess.CompletedProcess([], 0, stdout="\0".join(files))
        with patch("relay_harness.run_git", return_value=git_files):
            messages = self.harness.process_response(
                session, json.dumps({"action": "search_files", "query": "needle", "path": "z"}),
            )
        self.assertIn("z/zz_late.txt:1: needle", messages[0]["content"])
        self.assertNotIn("Search was truncated", messages[0]["content"])

    def test_search_files_caps_matches_and_rejects_repo_escape(self) -> None:
        (self.root / "hello.txt").write_text("needle\n" * 60, encoding="utf-8")
        session = self.harness.start(str(self.root), "Search with limits")
        messages = self.harness.process_response(
            session,
            json.dumps({"action": "search_files", "query": "needle"}),
        )
        content = messages[0]["content"]
        self.assertEqual(sum("hello.txt:" in line for line in content.splitlines()), 50)
        self.assertIn("Search was truncated", content)

        messages = self.harness.process_response(
            session,
            json.dumps({"action": "search_files", "query": "needle", "path": "../"}),
        )
        self.assertEqual(messages[0]["type"], "error")
        self.assertIn("Path escapes the repository", messages[0]["message"])

    def test_path_validation_rejects_escape(self) -> None:
        with self.assertRaises(RelayError):
            safe_repo_path(self.root, "../outside.txt")

    def test_file_protection_applies_to_requests_edits_and_pending_changes(self) -> None:
        session = self.harness.start(str(self.root), "Review settings")
        (self.root / ".gitignore").write_text("private.txt\n")
        (self.root / "private.txt").write_text("only-visible-if-approved")
        for path in (".git/config", "private.txt"):
            for action in ({"action": "replace_file", "content": "changed"},
                           {"action": "apply_diff", "diff": "unused"}):
                result = self.harness.process_response(session, json.dumps({**action, "path": path}))
                self.assertEqual(result[0]["type"], "error")
        result = self.harness.process_response(session, json.dumps(
            {"action": "request_files", "paths": [".git/config", "private.txt", "hello.txt"]}))
        self.assertEqual([r["type"] for r in result], ["error", "withheld", "file"])
        self.assertNotIn("relay", session.prompt.casefold())
        self.assertNotIn("only-visible-if-approved", self.harness.session_path(session.id).read_text())
        self.harness.process_response(session, '{"action":"replace_file","path":"new.txt","content":"new"}')
        (self.root / ".gitignore").write_text("new.txt\n")
        with self.assertRaisesRegex(RelayError, "ignored"):
            self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertFalse((self.root / "new.txt").exists())

    def test_listing_includes_files_beyond_discovery_limit(self) -> None:
        files = [f"a/file_{index:04}.txt" for index in range(2100)] + ["z/late.txt"]
        (self.root / "z").mkdir()
        session = self.harness.start(str(self.root), "Inspect files")
        git_files = subprocess.CompletedProcess([], 0, stdout="\0".join(files))
        with patch("relay_harness.run_git", return_value=git_files), \
                patch("relay_harness.os.path.lexists", return_value=True):
            self.harness.process_response(session, '{"action":"request_listing","path":"z"}')
        self.assertIn("### Requested listing: z\n```\nlate.txt\n```", session.prompt)

    def test_recursive_listing_includes_nested_files(self) -> None:
        files = ["src/b.py", "src/a/deep/x.py", "src/a.py", "src/a/y.py", "other/z.py"]
        (self.root / "src").mkdir()
        session = self.harness.start(str(self.root), "Inspect files")
        git_files = subprocess.CompletedProcess([], 0, stdout="\0".join(files))
        with patch("relay_harness.run_git", return_value=git_files), \
                patch("relay_harness.os.path.lexists", return_value=True):
            messages = self.harness.process_response(
                session, '{"action":"request_listing","path":"src","recursive":true}'
            )
            invalid = self.harness.process_response(
                session, '{"action":"request_listing","path":"src","recursive":"yes"}'
            )
        self.assertEqual(messages[0]["content"], "a/deep/x.py\na/y.py\na.py\nb.py")
        self.assertEqual(invalid[0]["type"], "error")

    def test_recursive_listing_is_truncated(self) -> None:
        files = [f"a/file_{index:04}.txt" for index in range(LISTING_MAX_ENTRIES + 5)]
        session = self.harness.start(str(self.root), "Inspect files")
        git_files = subprocess.CompletedProcess([], 0, stdout="\0".join(files))
        with patch("relay_harness.run_git", return_value=git_files), \
                patch("relay_harness.os.path.lexists", return_value=True):
            messages = self.harness.process_response(session, '{"action":"request_listing","recursive":true}')
        lines = messages[0]["content"].splitlines()
        self.assertEqual(len(lines), LISTING_MAX_ENTRIES + 1)
        self.assertIn("5 more entries omitted", lines[-1])

    def test_requested_files_and_listings_are_in_persisted_prompt(self) -> None:
        content = "A" * (FILE_MAX_CONTENT_LENGTH // 2) + "\n```\nend\n"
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

    def test_file_requests_cap_content_and_persist_truncation_notice(self) -> None:
        session = self.harness.start(str(self.root), "Read a long file")
        complete_lines = FILE_MAX_CONTENT_LENGTH // 2 - 1
        prefix = "\u00e4\n" * complete_lines
        for size in (FILE_MAX_CONTENT_LENGTH - 1, FILE_MAX_CONTENT_LENGTH, FILE_MAX_CONTENT_LENGTH + 1):
            with self.subTest(size=size):
                content = prefix + "end"[:size - len(prefix)]
                (self.root / "hello.txt").write_text(content, encoding="utf-8")
                result = self.harness.process_response(
                    session, '{"action":"request_files","paths":["hello.txt"]}',
                )[0]
                self.assertEqual(result["content"], content if size <= FILE_MAX_CONTENT_LENGTH else prefix)
                self.assertEqual("notice" in result, size > FILE_MAX_CONTENT_LENGTH)
        self.assertIn("Output truncated", result["notice"])
        self.assertIn(f"Lines 1-{complete_lines} of {complete_lines + 1}.", result["notice"])
        self.assertNotIn("partial", result["notice"])
        self.assertNotIn(content, session.prompt)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual(reloaded.prompt, session.prompt)
        self.assertEqual(reloaded.iterations[-1].request_results[0], result)

    def test_file_requests_preserve_line_endings_when_truncating(self) -> None:
        for ending in ("\n", "\r\n", "\r"):
            with self.subTest(ending=repr(ending)):
                first = "x" * (FILE_MAX_CONTENT_LENGTH - 1 - len(ending)) + ending
                result = file_request_result("hello.txt", first + "last")
                self.assertEqual(result["content"], first)
                self.assertIn("Lines 1-1 of 2.", result["notice"])

    def test_large_file_requests_truncate_output_and_support_later_ranges(self) -> None:
        line = "x" * (FILE_MAX_CONTENT_LENGTH - 1) + "\n"
        line_count = 2_000_000 // len(line) + 1
        last_line = line_count + 1
        (self.root / "hello.txt").write_text(line * line_count + "last\n", encoding="utf-8")
        session = self.harness.start(str(self.root), "Read a large file")
        results = self.harness.process_response(session, json.dumps([
            {"action": "request_files", "paths": ["hello.txt"]},
            {"action": "request_files", "paths": ["hello.txt"], "start_line": last_line, "end_line": last_line},
        ]))
        self.assertEqual(results[0]["content"], line)
        self.assertIn("Output truncated", results[0]["notice"])
        self.assertEqual(results[1]["content"], "last\n")
        self.assertEqual(results[1]["notice"], f"Lines {last_line}-{last_line} of {last_line}.")

    def test_file_request_ranges_are_inclusive_and_can_read_past_the_cap(self) -> None:
        content = "first\n" + "x\n" * 10_000 + "penultimate\nlast"
        (self.root / "hello.txt").write_text(content, encoding="utf-8")
        session = self.harness.start(str(self.root), "Read specific lines")
        for bounds, expected, notice in (
            ({"start_line": 10_002, "end_line": 10_002}, "penultimate\n", "Lines 10002-10002 of 10003."),
            ({"start_line": 10_002}, "penultimate\nlast", "Lines 10002-10003 of 10003."),
            ({"start_line": 10_003, "end_line": 20_000}, "last", "Lines 10003-10003 of 10003."),
            ({"end_line": 1}, "first\n", "Lines 1-1 of 10003."),
        ):
            with self.subTest(bounds=bounds):
                result = self.harness.process_response(session, json.dumps({
                    "action": "request_files", "paths": ["hello.txt"], **bounds,
                }))[0]
                self.assertEqual(result["content"], expected)
                self.assertEqual(result["notice"], notice)
                self.assertIn(notice, session.prompt)
        result = self.harness.process_response(session, json.dumps({
            "action": "request_files", "paths": ["hello.txt"], "start_line": 2, "end_line": 10_003,
        }))[0]
        self.assertEqual(len(result["content"]), FILE_MAX_CONTENT_LENGTH)
        self.assertIn("Output truncated", result["notice"])

    def test_file_request_ranges_reject_invalid_bounds_and_handle_empty_files(self) -> None:
        session = self.harness.start(str(self.root), "Validate ranges")
        for bounds in (
            {"start_line": 0}, {"start_line": -1}, {"start_line": True},
            {"start_line": "1"}, {"start_line": 1.5}, {"start_line": None},
            {"end_line": False}, {"end_line": 0}, {"end_line": "2"}, {"end_line": None},
            {"start_line": 2, "end_line": 1}, {"start_line": 2},
        ):
            with self.subTest(bounds=bounds):
                result = self.harness.process_response(session, json.dumps({
                    "action": "request_files", "paths": ["hello.txt"], **bounds,
                }))[0]
                self.assertEqual(result["type"], "error")
                self.assertIn(result["message"], session.prompt)
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        result = self.harness.process_response(session, json.dumps({
            "action": "request_files", "paths": ["empty.txt"], "end_line": 1,
        }))[0]
        self.assertEqual(result["content"], "")
        self.assertEqual(result["notice"], "Lines 0-0 of 0.")

    def test_ignored_file_approval_preserves_ranges_and_caps_after_reload(self) -> None:
        (self.root / ".gitignore").write_text("private.txt\n", encoding="utf-8")
        content = "not requested\n" + "x" * 2_000_001 + "\nlast\n"
        (self.root / "private.txt").write_text(content, encoding="utf-8")
        session = self.harness.start(str(self.root), "Request ignored context")
        result = self.harness.process_response(session, json.dumps({
            "action": "request_files", "paths": ["private.txt"], "start_line": 2, "end_line": 2,
        }))[0]
        self.assertEqual(result["type"], "withheld")
        self.assertNotIn("not requested", self.harness.session_path(session.id).read_text(encoding="utf-8"))
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.harness.share_ignored_file(reloaded, result["id"])
        shared = reloaded.iterations[-1].request_results[0]
        self.assertEqual(shared["content"], "x" * FILE_MAX_CONTENT_LENGTH)
        self.assertIn("Lines 2-2 of 3.", shared["notice"])
        self.assertIn("first requested line exceeds the limit and is partial", shared["notice"])
        self.assertIn("Output truncated", reloaded.prompt)
        self.assertNotIn("not requested", reloaded.prompt)
        self.assertNotIn("\nlast\n", reloaded.prompt)

    def test_review_file_requests_apply_ranges_and_caps_to_working_tree(self) -> None:
        (self.root / "hello.txt").write_text("first\n" + "x" * 2_000_001 + "\nlast\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "commit", "-qam", "long file"], check=True)
        target = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        session = self.harness.start_review(str(self.root), target, target)
        (self.root / "hello.txt").write_text(
            "checkout first\n" + "y" * 2_000_001 + "\ncheckout last\n", encoding="utf-8",
        )
        results = self.harness.process_response(session, json.dumps([
            {"action": "request_files", "paths": ["hello.txt"]},
            {"action": "request_files", "paths": ["hello.txt"], "start_line": 3, "end_line": 3},
            {"action": "request_files", "paths": ["hello.txt"], "start_line": False},
        ]))
        self.assertEqual(results[0]["content"], "checkout first\n")
        self.assertIn("Lines 1-1 of 3.", results[0]["notice"])
        self.assertIn("Output truncated", results[0]["notice"])
        self.assertEqual(results[1]["content"], "checkout last\n")
        self.assertEqual(results[1]["notice"], "Lines 3-3 of 3.")
        self.assertEqual(results[2]["type"], "error")
        self.assertIn("checkout first", session.prompt)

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

    def test_only_matching_session_files_are_loaded(self) -> None:
        session = self.harness.start(str(self.root), "Keep state private")
        restarted = Harness(self.harness.state_dir)
        with self.assertRaisesRegex(RelayError, "Invalid session ID"):
            restarted.load("../other")
        path = self.harness.session_path(session.id)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["id"] = "../other"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(RelayError, "does not match"):
            restarted.load(session.id)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions only")
    def test_session_storage_rejects_shared_directories(self) -> None:
        session = self.harness.start(str(self.root), "Keep state private")
        self.assertEqual(self.harness.state_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.harness.session_path(session.id).stat().st_mode & 0o777, 0o600)
        shared = self.root / "shared"
        shared.mkdir()
        shared.chmod(0o755)
        with self.assertRaisesRegex(RelayError, "private directory"):
            Harness(shared)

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
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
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

    def test_running_command_is_visible_and_cannot_run_twice(self) -> None:
        session = self.harness.start(str(self.root), "Run tests")
        self.harness.process_response(
            session, '{"action":"run_command","command":["test-command"],"cwd":"."}'
        )
        command = session.pending_commands[0]
        started = threading.Event()
        finish = threading.Event()

        def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            started.set()
            if not finish.wait(5):
                raise TimeoutError("Test did not release command")
            return subprocess.CompletedProcess(["test-command"], 1, stdout="tests ran", stderr="failed")

        with patch("relay_harness.subprocess.run", side_effect=fake_run) as runner:
            worker = threading.Thread(target=self.harness.execute_command, args=(session, command.id))
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(command.status, "running")
                self.assertIn("still running", session.prompt)
                self.assertEqual(
                    json.loads(self.harness.session_path(session.id).read_text(encoding="utf-8"))
                    ["pending_commands"][0]["status"], "running",
                )
                with self.assertRaises(RelayError):
                    self.harness.execute_command(session, command.id)
                with self.assertRaises(RelayError):
                    self.harness.process_response(session, '{"action":"complete"}')
            finally:
                finish.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(command.status, "executed")
        self.assertEqual(command.result["exit_code"], 1)
        self.assertIn("tests ran", session.prompt)
        self.assertIn("failed", session.prompt)

    def test_command_prompt_counts_omitted_characters_per_stream(self) -> None:
        session = self.harness.start(str(self.root), "Run tests")
        result = {"exit_code": 0, "duration_seconds": 1, "stdout": "abc" + "x" * 8000, "stderr": "y" * 8000}
        session.iterations.append(Iteration(
            number=1, response="", events=[{
                "type": "command", "command": ["test-command"], "cwd": ".", "result": result,
            }],
        ))
        prompt = self.harness.build_prompt(session)
        self.assertIn("STDOUT:\n[Omitted 3 characters from the start.]", prompt)
        self.assertNotIn("abc", prompt)
        self.assertIn("STDERR:\n```text\n" + "y" * 8000, prompt)
        self.assertEqual(prompt.count("Omitted"), 1)

    def test_dismiss_command_persists_without_erasing_recorded_result(self) -> None:
        result = {"exit_code": 0, "duration_seconds": 1, "stdout": "tests passed", "stderr": ""}
        session = self.harness.start(str(self.root), "Run tests")
        session.iterations.append(Iteration(
            number=1, response="", events=[{
                "type": "command", "command": ["test-command"], "cwd": ".", "result": result,
            }],
        ))
        command = CommandProposal(
            id="command", command=["test-command"], cwd=".", status="executed", result=result,
            iteration_number=1,
        )
        session.pending_commands.append(command)
        session.prompt = self.harness.build_prompt(session)
        self.harness.save(session)

        self.harness.dismiss_command(session, command.id)

        self.assertNotIn(command, session.pending_commands)
        self.assertIn("tests passed", session.prompt)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual(reloaded.pending_commands, [])
        self.assertIn("tests passed", reloaded.prompt)

    def test_unresolved_command_cannot_be_dismissed(self) -> None:
        for status in ("running", "interrupted"):
            with self.subTest(status=status):
                session = self.harness.start(str(self.root), "Run tests")
                command = CommandProposal(id="command", command=["test-command"], cwd=".", status=status)
                session.pending_commands.append(command)
                with self.assertRaisesRegex(RelayError, "outcome-unknown command cannot be dismissed"):
                    self.harness.dismiss_command(session, command.id)
                self.assertIn(command, session.pending_commands)

    def test_restart_reports_unknown_outcome_for_running_command(self) -> None:
        session = self.harness.start(str(self.root), "Run tests")
        self.harness.process_response(
            session, '{"action":"run_command","command":["test-command"],"cwd":"."}'
        )
        session.pending_commands[0].status = "running"
        self.harness.save(session)
        reloaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual(reloaded.pending_commands[0].status, "interrupted")
        self.assertIn("outcome is unknown", reloaded.prompt)
        self.assertIn("may still be running", reloaded.prompt)
        self.assertNotIn("relay", reloaded.prompt.casefold())

    def test_command_start_error_is_recorded_as_failure(self) -> None:
        session = self.harness.start(str(self.root), "Run tests")
        self.harness.process_response(
            session, '{"action":"run_command","command":["test-command"],"cwd":"."}'
        )
        command = session.pending_commands[0]
        with patch("relay_harness.subprocess.run", side_effect=ValueError("Invalid argument")):
            result = self.harness.execute_command(session, command.id)
        self.assertEqual(command.status, "executed")
        self.assertEqual(result["exit_code"], -1)
        self.assertIs(result["started"], False)
        self.assertIn("Invalid argument", session.prompt)

    def test_command_rounds_persist_and_legacy_round_is_unknown(self) -> None:
        session = self.harness.start(str(self.root), "Run tests")
        for command in ("first", "second"):
            self.harness.process_response(
                session, json.dumps({"action": "run_command", "command": [command]})
            )
        self.assertEqual([item.iteration_number for item in session.pending_commands], [1, 2])
        path = self.harness.session_path(session.id)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["pending_commands"][0].pop("iteration_number")
        path.write_text(json.dumps(data), encoding="utf-8")
        loaded = Harness(self.harness.state_dir).load(session.id)
        self.assertEqual([item.iteration_number for item in loaded.pending_commands], [None, 2])

    def test_replace_apply_and_rollback(self) -> None:
        session = self.harness.start(str(self.root), "Edit hello")
        messages = self.harness.process_response(
            session,
            '```json\n{"action":"replace_file","path":"hello.txt","content":"goodbye\\n"}\n```',
        )
        self.assertEqual(messages[0]["type"], "change")
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "goodbye\n")
        self.harness.rollback(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")

    def test_replace_file_line_range_preserves_other_lines_and_line_endings(self) -> None:
        for newline in (b"\n", b"\r\n", b"\r"):
            with self.subTest(newline=newline):
                target = self.root / "hello.txt"
                original = newline.join((b"first", b"old", b"last"))
                target.write_bytes(original)
                session = self.harness.start(str(self.root), "Edit one line")
                messages = self.harness.process_response(session, json.dumps({
                    "action": "replace_file", "path": "hello.txt", "start_line": 2, "end_line": 2,
                    "content": "new\nextra\n",
                }))
                self.assertEqual(messages[0]["type"], "change", messages)
                self.assertEqual(target.read_bytes(), original)
                self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
                self.assertEqual(target.read_bytes(), newline.join((b"first", b"new", b"extra", b"last")))
                self.harness.rollback(session)
                self.assertEqual(target.read_bytes(), original)

    def test_replace_file_line_range_supports_deletion_and_no_final_newline(self) -> None:
        target = self.root / "hello.txt"
        target.write_bytes(b"first\nmiddle\nlast")
        session = self.harness.start(str(self.root), "Remove last line")
        messages = self.harness.process_response(session, json.dumps({
            "action": "replace_file", "path": "hello.txt", "start_line": 2, "end_line": 3,
            "content": "",
        }))
        self.assertEqual(messages[0]["type"], "change", messages)
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertEqual(target.read_bytes(), b"first\n")

    def test_replace_file_line_range_rejects_invalid_input(self) -> None:
        session = self.harness.start(str(self.root), "Edit one line")
        original = (self.root / "hello.txt").read_bytes()
        valid = {
            "action": "replace_file", "path": "hello.txt", "start_line": 1, "end_line": 1,
            "content": "changed\n",
        }
        cases = (
            {"start_line": 2, "end_line": 2},
            {"start_line": 2, "end_line": 1},
            {"start_line": True},
            {"end_line": None},
            {"path": "missing.txt"},
        )
        for override in cases:
            with self.subTest(override=override):
                messages = self.harness.process_response(session, json.dumps({**valid, **override}))
                self.assertEqual(messages[0]["type"], "error", messages)
                self.assertFalse(session.pending_changes)
        for missing in ("start_line", "end_line"):
            with self.subTest(missing=missing):
                action = {key: value for key, value in valid.items() if key != missing}
                messages = self.harness.process_response(session, json.dumps(action))
                self.assertEqual(messages[0]["type"], "error", messages)
                self.assertFalse(session.pending_changes)
        self.assertEqual((self.root / "hello.txt").read_bytes(), original)

    def test_replace_file_line_range_rejects_stale_preview(self) -> None:
        target = self.root / "hello.txt"
        session = self.harness.start(str(self.root), "Edit one line")
        messages = self.harness.process_response(session, json.dumps({
            "action": "replace_file", "path": "hello.txt", "start_line": 1, "end_line": 1,
            "content": "changed\n",
        }))
        self.assertEqual(messages[0]["type"], "change", messages)
        target.write_bytes(b"edited after preview\n")
        with self.assertRaisesRegex(RelayError, "Outdated"):
            self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertEqual(target.read_bytes(), b"edited after preview\n")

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
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "patched\n")

    def test_diff_preserves_line_endings_independently_of_git_config(self) -> None:
        diff = (
            "--- a/hello.txt\n+++ b/hello.txt\n"
            "@@ -1,3 +1,3 @@\n first\n-hello\n+patched\n last\n"
        )
        for newline, autocrlf in ((b"\n", "true"), (b"\r\n", "false")):
            with self.subTest(newline=newline, autocrlf=autocrlf):
                target = self.root / "hello.txt"
                target.write_bytes(newline.join((b"first", b"hello", b"last", b"")))
                session = self.harness.start(str(self.root), "Patch hello")
                with patch.dict(os.environ, {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "core.autocrlf",
                    "GIT_CONFIG_VALUE_0": autocrlf,
                }):
                    messages = self.harness.process_response(
                        session, json.dumps({"action": "apply_diff", "path": "hello.txt", "diff": diff})
                    )
                self.assertEqual(messages[0]["type"], "change", messages)
                self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
                self.assertEqual(target.read_bytes(), newline.join((b"first", b"patched", b"last", b"")))

    def test_diff_can_explicitly_change_line_endings(self) -> None:
        target = self.root / "hello.txt"
        target.write_bytes(b"hello\r\n")
        session = self.harness.start(str(self.root), "Change line ending")
        diff = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-hello\r\n+patched\n"
        messages = self.harness.process_response(
            session, json.dumps({"action": "apply_diff", "path": "hello.txt", "diff": diff})
        )
        self.assertEqual(messages[0]["type"], "change", messages)
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertEqual(target.read_bytes(), b"patched\n")

    def test_diff_rejects_mismatched_context(self) -> None:
        session = self.harness.start(str(self.root), "Patch hello")
        diff = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-wrong\n+patched\n"
        messages = self.harness.process_response(
            session, json.dumps({"action": "apply_diff", "path": "hello.txt", "diff": diff})
        )
        self.assertEqual(messages[0]["type"], "error")
        self.assertIn("patch does not apply", messages[0]["message"])
        self.assertFalse(session.pending_changes)

    def test_stale_batch_or_file_does_not_apply_any_changes(self) -> None:
        session = self.harness.start(str(self.root), "Edit two files")
        for path in ("other.txt", "hello.txt"):
            self.harness.process_response(session, json.dumps({"action": "replace_file", "path": path, "content": "new"}))
        ids = [change.id for change in session.pending_changes]
        with self.assertRaisesRegex(RelayError, "Reload"):
            self.harness.apply_pending_changes(session, ids[:1])
        (self.root / "hello.txt").write_text("edited in IDE")
        with self.assertRaisesRegex(RelayError, "Outdated"):
            self.harness.apply_pending_changes(session, ids)
        self.assertFalse((self.root / "other.txt").exists())
        self.assertEqual((self.root / "hello.txt").read_text(), "edited in IDE")
        self.harness.discard_changes(session, ids)
        self.assertFalse(Harness(self.harness.state_dir).load(session.id).pending_changes)

    def test_diff_cannot_propose_additional_or_different_targets(self) -> None:
        session = self.harness.start(str(self.root), "Edit one file")
        hello = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-hello\n+updated\n"
        other = "--- /dev/null\n+++ b/other.txt\n@@ -0,0 +1 @@\n+new\n"
        for diff in (other, hello + other):
            messages = self.harness.process_response(session, json.dumps(
                {"action": "apply_diff", "path": "hello.txt", "diff": diff}))
            self.assertEqual(messages[0]["type"], "error")
        self.assertFalse(session.pending_changes)
        self.assertFalse((self.root / "other.txt").exists())

    def test_later_write_failure_preserves_completed_change_on_restart(self) -> None:
        session = self.harness.start(str(self.root), "Edit two files")
        for path in ("hello.txt", "sub/file"):
            self.harness.process_response(session, json.dumps({"action": "replace_file", "path": path, "content": "new"}))
        (self.root / "sub").write_text("not a directory")
        with self.assertRaises(OSError):
            self.harness.apply_pending_changes(session, [change.id for change in session.pending_changes])
        restarted = Harness(self.harness.state_dir)
        reloaded = restarted.load(session.id)
        self.assertEqual(reloaded.modified_files, ["hello.txt"])
        self.assertEqual([change.path for change in reloaded.pending_changes], ["sub/file"])
        restarted.rollback(reloaded)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")

    def test_delete_file_apply_and_rollback(self) -> None:
        session = self.harness.start(str(self.root), "Delete hello")
        messages = self.harness.process_response(
            session, '{"action":"delete_file","path":"hello.txt"}'
        )
        self.assertEqual(messages[0]["type"], "change")
        self.assertEqual(session.pending_changes[0].type, "delete")
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertFalse((self.root / "hello.txt").exists())
        self.harness.rollback(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")

    def test_delete_missing_file_is_rejected(self) -> None:
        session = self.harness.start(str(self.root), "Delete missing")
        messages = self.harness.process_response(
            session, '{"action":"delete_file","path":"missing.txt"}'
        )
        self.assertEqual(messages[0]["type"], "error")
        self.assertFalse(session.pending_changes)

    def test_move_file_apply_and_rollback(self) -> None:
        session = self.harness.start(str(self.root), "Move hello")
        messages = self.harness.process_response(
            session, '{"action":"move_file","path":"hello.txt","destination":"renamed.txt"}'
        )
        self.assertEqual(messages[0]["type"], "change")
        self.assertEqual(session.pending_changes[0].type, "move")
        self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
        self.assertFalse((self.root / "hello.txt").exists())
        self.assertEqual((self.root / "renamed.txt").read_text(encoding="utf-8"), "hello\n")
        self.harness.rollback(session)
        self.assertEqual((self.root / "hello.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertFalse((self.root / "renamed.txt").exists())

    def test_replacement_and_move_cannot_share_destination(self) -> None:
        move = {"action": "move_file", "path": "hello.txt", "destination": "renamed.txt"}
        replace = {"action": "replace_file", "path": "renamed.txt", "content": "new"}
        for actions in ([move, replace], [replace, move]):
            session = self.harness.start(str(self.root), "Conflicting changes")
            messages = self.harness.process_response(session, json.dumps(actions))
            self.assertEqual([item["type"] for item in messages], ["change", "error"])
            self.assertEqual(len(session.pending_changes), 1)

    def test_move_rejects_existing_destination_and_self(self) -> None:
        (self.root / "other.txt").write_text("other\n")
        session = self.harness.start(str(self.root), "Move")
        messages = self.harness.process_response(
            session, '{"action":"move_file","path":"hello.txt","destination":"other.txt"}'
        )
        self.assertEqual(messages[0]["type"], "error")
        messages = self.harness.process_response(
            session, '{"action":"move_file","path":"hello.txt","destination":"hello.txt"}'
        )
        self.assertEqual(messages[0]["type"], "error")
        self.assertFalse(session.pending_changes)

    def test_binary_file_operations_apply_and_rollback(self) -> None:
        for action in ("delete_file", "move_file"):
            for content in (b"\xff\x00binary", b"text\x00binary"):
                with self.subTest(action=action, content=content):
                    source = self.root / "binary.dat"
                    destination = self.root / "moved.dat"
                    source.write_bytes(content)
                    subprocess.run(["git", "-C", str(self.root), "add", "binary.dat"], check=True)
                    subprocess.run(
                        ["git", "-C", str(self.root), "commit", "-qm", "add binary fixture"],
                        check=True,
                    )
                    session = self.harness.start(str(self.root), "Operate on binary file")
                    proposal = {"action": action, "path": "binary.dat"}
                    if action == "move_file":
                        proposal["destination"] = "moved.dat"

                    messages = self.harness.process_response(session, json.dumps(proposal))

                    self.assertEqual(messages[0]["type"], "change")
                    self.assertIn("Binary file", session.pending_changes[0].preview)
                    self.assertEqual(source.read_bytes(), content)
                    self.harness.apply_pending_changes(session, [session.pending_changes[0].id])
                    self.assertFalse(source.exists())
                    if action == "move_file":
                        self.assertEqual(destination.read_bytes(), content)
                    self.harness.rollback(session)
                    self.assertEqual(source.read_bytes(), content)
                    self.assertFalse(destination.exists())
                    source.unlink()


if __name__ == "__main__":
    unittest.main()
