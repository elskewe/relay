from __future__ import annotations

import threading
import subprocess
import tempfile
import time
import unittest
import json
import os
import urllib.parse
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import app
from local_mcp import ServerConfig
from relay_harness import Change, CommandProposal, Harness, Iteration, SavedMCPServer, Session


class PageElements(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.details: list[dict[str, str | None]] = []
        self.prompt_details: dict[str, str | None] | None = None
        self.inputs: dict[str, dict[str, str | None]] = {}
        self.round_summary = ""
        self.in_round_summary = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "details":
            self.details.append(attributes)
        elif tag == "textarea" and attributes.get("id") == "prompt" and self.details:
            self.prompt_details = self.details[-1]
        elif tag == "input":
            element_id = attributes.get("id")
            if element_id:
                self.inputs[element_id] = attributes
        elif tag == "p" and attributes.get("id") == "round-summary":
            self.in_round_summary = True

    def handle_data(self, data: str) -> None:
        if self.in_round_summary:
            self.round_summary += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "details" and self.details:
            self.details.pop()
        elif tag == "p":
            self.in_round_summary = False


class SessionPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/session?id=test"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def page_for(self, session: Session) -> str:
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]):
            with urllib.request.urlopen(self.url) as response:
                return response.read().decode("utf-8")

    def round_summary_for(self, session: Session) -> str:
        elements = PageElements()
        elements.feed(self.page_for(session))
        return elements.round_summary

    def test_new_session_uses_current_folder_instead_of_latest_or_app_folder(self) -> None:
        session = Session(id="test", repo='C:\\Projects\\current & "quoted"')
        session_page = self.page_for(session)
        self.assertIn('href="/?session=test">New session</a>', session_page)
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "recent_repositories", return_value=["C:\\Projects\\latest"]):
            with urllib.request.urlopen(self.url.replace("/session?id=test", "/?session=test")) as response:
                page = response.read().decode()
        elements = PageElements()
        elements.feed(page)
        for field in ("repo", "review-repo"):
            self.assertEqual(elements.inputs[field]["value"], session.repo)
        self.assertIn("C:\\Projects\\latest", page)
        self.assertIn('value="C:\\Projects\\current &amp; &quot;quoted&quot;"', page)

    def test_index_defaults_to_latest_folder_or_startup_directory(self) -> None:
        for history, expected in (([], app.DEFAULT_REPO), (["C:\\Recent", "C:\\Older"], "C:\\Recent")):
            with self.subTest(history=history), \
                 patch.object(app.HARNESS, "recent_repositories", return_value=history):
                with urllib.request.urlopen(self.url.replace("/session?id=test", "/")) as response:
                    page = response.read().decode()
                elements = PageElements()
                elements.feed(page)
                self.assertEqual(elements.inputs["repo"]["value"], expected)
                self.assertEqual(elements.inputs["review-repo"]["value"], expected)

    def test_follow_up_is_summarized_and_preview_collapsed(self) -> None:
        session = Session(
            id="test", repo="repo",
            prompt="unique file contents",
            iterations=[Iteration(
                number=1, response="",
                request_results=[{"type": "file", "path": "hello.txt", "content": "unique file contents"}],
            )],
        )
        page = self.page_for(session)
        self.assertIn("Copy the follow-up into the same chatbot conversation", page)
        self.assertIn("<code>hello.txt</code> included in the follow-up", page)
        elements = PageElements()
        elements.feed(page)
        self.assertIsNotNone(elements.prompt_details)
        assert elements.prompt_details is not None
        self.assertNotIn("open", elements.prompt_details)
        self.assertEqual(page.count("unique file contents"), 1)

    def test_review_session_displays_findings_and_mcp(self) -> None:
        session = Session(
            id="test", repo="repo", review_base="abc123", review_target="def456",
            iterations=[Iteration(number=1, response="Finding: <problem>",
                                  actions=[{"action": "complete", "summary": "Done"}])],
        )
        page = self.page_for(session)
        self.assertIn("Finding: &lt;problem&gt;", page)
        self.assertIn("abc123", page)
        self.assertIn("def456", page)
        self.assertIn("Local MCP servers", page)
        self.assertIn("could not determine checkout state", page)
        self.assertIn("Approved commands use the current checkout", page)

    def test_start_review_form_creates_working_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp, "repo")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "file.txt").write_text("first\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "first"], check=True)
            base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                  check=True, capture_output=True, text=True).stdout.strip()
            (repo / "file.txt").write_text("second\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-qam", "second"], check=True)
            target = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                    check=True, capture_output=True, text=True).stdout.strip()
            harness = Harness(Path(temp, "state"))
            start_url = self.url.replace("/session?id=test", "/start-review")
            body = urllib.parse.urlencode({"repo": str(repo), "base": base, "target": target}).encode()
            with patch.object(app, "HARNESS", harness):
                with urllib.request.urlopen(start_url, body) as response:
                    page = response.read().decode()
                self.assertIn("Includes the commit diff", page)
                self.assertIn("+second", page)
                session = next(iter(harness.sessions.values()))
                self.assertIn("Checkout HEAD matches the target", page)
                with patch("relay_harness.LocalMCP") as client:
                    client.return_value.tools.return_value = []
                    connect_body = urllib.parse.urlencode({
                        "session": session.id, "name": "test", "command": "server.exe",
                        "args": "[]", "preset": "custom",
                    }).encode()
                    with urllib.request.urlopen(self.url.replace("/session?id=test", "/mcp-connect"), connect_body) as response:
                        connected_page = response.read().decode()
                    self.assertIn("test: connected", connected_page)
                    harness.close()
                action = json.dumps({"action": "complete", "summary": "Review complete"})
                body = urllib.parse.urlencode({"session": session.id, "response": "A finding\n```json\n" + action + "\n```"}).encode()
                with urllib.request.urlopen(self.url.replace("/session?id=test", "/response"), body) as response:
                    page = response.read().decode()
                self.assertIn("A finding", page)
                self.assertEqual(Harness(harness.state_dir).load(session.id).review_target, target)

    def test_new_sessions_use_profile_storage_not_legacy_temp(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            legacy = root / "temp" / "relay-harness"
            legacy.mkdir(parents=True)
            (legacy / "old.json").write_text("leave intact")
            profile = root / "state"
            with patch.dict(os.environ, {"LOCALAPPDATA": str(profile), "XDG_STATE_HOME": str(profile),
                                         "TEMP": str(legacy.parent), "TMPDIR": str(legacy.parent)}):
                os.environ.pop("RELAY_STATE_DIR", None)
                harness = Harness(app.session_directory())
                repo = root / "repo"
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                session = harness.start(str(repo), "Persist session")
                directory = profile / "Relay" / "sessions" if os.name == "nt" else profile / "relay"
                self.assertEqual(Harness(directory).load(session.id).task, "Persist session")
                self.assertEqual((legacy / "old.json").read_text(), "leave intact")
                self.assertFalse((directory / "old.json").exists())
                os.environ["RELAY_STATE_DIR"] = str(root / "custom")
                self.assertEqual(app.session_directory(), root / "custom")

    def test_pending_changes_are_prioritized(self) -> None:
        session = Session(
            id="test", repo="repo", prompt="Awaiting approval",
            iterations=[Iteration(number=1, response="")],
            pending_changes=[Change(id="change", path="hello.txt", type="replace", preview="diff")],
        )
        page = self.page_for(session)
        self.assertIn("Review and approve the pending changes and commands", page)
        self.assertIn("Approve and apply all changes", page)
        self.assertIn('name="reviewed" value="change"', page)

    def test_completion_without_follow_up_has_no_copy_button(self) -> None:
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response="", actions=[{"action": "complete", "summary": "Done"}])],
        )
        page = self.page_for(session)
        self.assertIn("No follow-up is needed", page)
        self.assertIn("Chatbot marked the task complete: Done", page)
        self.assertNotIn('id="copy-prompt"', page)

    def test_ignored_file_requires_a_fresh_approval_for_each_request(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp, "repo")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / ".gitignore").write_text("private*\n")
            (repo / "private1").write_text("first-file-contents")
            (repo / "private2").write_text("other-file-contents")
            harness = Harness(Path(temp, "state"))
            session = harness.start(str(repo), "Inspect configuration")
            action = '{"action":"request_files","paths":["private1","private2"]}'
            first, second = harness.process_response(session, action)
            def approve(request_id: str) -> str:
                body = urllib.parse.urlencode({"session": session.id, "request": request_id}).encode()
                with urllib.request.urlopen(self.url.replace("/session?id=test", "/share-file"), body) as response:
                    return response.read().decode()
            with patch.object(app, "HARNESS", harness):
                with urllib.request.urlopen(self.url.replace("id=test", "id=" + session.id)) as response:
                    page = response.read().decode()
                self.assertIn(f'name="request" value="{first["id"]}"', page)
                self.assertNotIn("first-file-contents", page)
                approved_page = approve(first["id"])
                self.assertIn("first-file-contents", approved_page)
                self.assertNotIn("other-file-contents", approved_page)
                with self.assertRaises(urllib.error.HTTPError) as replay:
                    approve(first["id"])
                self.assertEqual(replay.exception.code, 400)
                harness.process_response(session, action)
                self.assertNotIn("first-file-contents", session.prompt)
                with self.assertRaises(urllib.error.HTTPError) as stale:
                    approve(second["id"])
                self.assertEqual(stale.exception.code, 400)

    def test_running_and_finished_command_states(self) -> None:
        command = CommandProposal(
            id="cmd", command=["tests"], cwd=".", status="running",
            started_at=time.time() - 3, iteration_number=1,
        )
        session = Session(
            id="test", repo="repo", prompt="running",
            iterations=[Iteration(number=1, response="")], pending_commands=[command],
        )
        page = self.page_for(session)
        self.assertIn("A command is running", page)
        self.assertNotIn('<details id="command-history"', page)
        self.assertIn("Running (", page)
        self.assertIn("Output will appear when the command finishes", page)
        elements = PageElements()
        elements.feed(page)
        self.assertIn("disabled", elements.inputs["process-response"])
        with patch.object(app.HARNESS, "load", return_value=session):
            with urllib.request.urlopen(self.url.replace("/session?", "/command-status?")) as response:
                status = json.load(response)
        self.assertEqual(status["commands"][0]["status"], "running")
        self.assertIn("1 running", status["round_summary"])
        command.status = "executed"
        command.result = {"exit_code": 2, "duration_seconds": 3.2, "stdout": "", "stderr": "test failure"}
        page = self.page_for(session)
        self.assertIn("Failed (exit code 2, 3.2s)", page)
        self.assertIn("test failure", page)

    def test_round_groups_and_current_summary(self) -> None:
        result = {"exit_code": 0, "duration_seconds": 1, "stdout": "", "stderr": ""}
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response=""), Iteration(number=2, response="")],
            pending_commands=[
                CommandProposal(id="old", command="old test", cwd=".", iteration_number=1),
                CommandProposal(id="unknown", command="legacy test", cwd="."),
                CommandProposal(id="done", command="done test", cwd=".", iteration_number=2,
                                status="executed", result=result),
                CommandProposal(id="waiting", command="new test", cwd=".", iteration_number=2),
            ],
        )
        page = self.page_for(session)
        self.assertLess(page.index("Current round (2)"), page.index("Round 1 (previous)"))
        self.assertLess(page.index("done test"), page.index("Round 1 (previous)"))
        self.assertLess(page.index("Round 1 (previous)"), page.index("old test"))
        self.assertLess(page.index("Earlier commands (round unknown)"), page.index("legacy test"))
        elements = PageElements()
        elements.feed(page)
        self.assertIn("2 total", elements.round_summary)
        self.assertIn("1 succeeded", elements.round_summary)
        self.assertIn("1 awaiting approval", elements.round_summary)

        session.pending_commands[-1].status = "executed"
        session.pending_commands[-1].result = {**result, "exit_code": 1, "started": True}
        summary = self.round_summary_for(session)
        self.assertIn("2 total", summary)
        self.assertIn("1 succeeded", summary)
        self.assertIn("1 failed", summary)
        session.pending_commands[-1].result = {**result, "exit_code": -1, "started": False}
        summary = self.round_summary_for(session)
        self.assertIn("2 total", summary)
        self.assertIn("1 succeeded", summary)
        self.assertIn("1 could not start", summary)
        session.pending_commands[-1].status = "interrupted"
        self.assertIn("1 outcome unknown", self.round_summary_for(session))

    def test_previous_commands_collapse_when_no_longer_actionable(self) -> None:
        result = {"exit_code": 0, "duration_seconds": 1, "stdout": "old output", "stderr": ""}
        old = CommandProposal(id="old", command="old test", cwd=".", iteration_number=1,
                              status="executed", result=result)
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response=""), Iteration(number=2, response="")],
            pending_commands=[
                old,
                CommandProposal(id="legacy", command="legacy test", cwd=".",
                                status="executed", result=result),
                CommandProposal(id="current", command="current test", cwd=".", iteration_number=2),
            ],
        )
        page = self.page_for(session)
        before, history = page.split('<details id="command-history">', 1)
        history, _ = history.split("</details>", 1)
        self.assertIn('data-command-id="current"', before)
        self.assertIn("<summary>Previous commands (2)</summary>", history)
        self.assertIn("Round 1 (previous)", history)
        self.assertIn("Earlier commands (round unknown)", history)
        self.assertIn("old output", history)

        for status in ("pending", "running", "interrupted"):
            with self.subTest(status=status):
                old.status = status
                page = self.page_for(session)
                self.assertIn('<details id="command-history" open>', page)
                if status == "interrupted":
                    self.assertIn('value="Approve and retry"', page)

    def test_reused_command_belongs_to_current_round(self) -> None:
        session = Session(
            id="test", repo="repo", iterations=[Iteration(number=4, response="")],
            approved_commands=[{"command": "tests", "cwd": "."}],
        )
        request = urllib.request.Request(
            self.url.replace("/session?id=test", "/reuse"),
            data=urllib.parse.urlencode({"session": "test", "command_index": "0"}).encode(),
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "save"):
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 200)
        self.assertEqual(session.pending_commands[0].iteration_number, 4)

    def test_mcp_approval_previews_arguments_and_warns_about_side_effects(self) -> None:
        session = Session(
            id="test", repo="repo", iterations=[Iteration(number=1, response="")],
            mcp_servers=[ServerConfig(name="matlab", command="server.exe", args=[], status="connected")],
            pending_commands=[CommandProposal(
                id="tool", command="MCP matlab/evaluate_matlab_code", cwd=".", iteration_number=1,
                mcp_server="matlab", mcp_tool="evaluate_matlab_code",
                mcp_arguments={"code": "<unsafe>"},
            )],
        )
        page = self.page_for(session)
        self.assertIn("Approve tool call", page)
        self.assertIn("&lt;unsafe&gt;", page)
        self.assertIn("cannot preview or roll back tool side effects", page)
        self.assertIn("matlab: connected", page)
        self.assertIn("Approve server startup and connect", page)
        command = session.pending_commands[0]
        command.status = "executed"
        command.result = {"exit_code": 0, "duration_seconds": 1, "mcp_result": {
            "isError": False, "content": [{"type": "text", "text": "<result>"}],
        }}
        page = self.page_for(session)
        self.assertIn("MCP completed (no tool error reported)", page)
        self.assertIn("&lt;result&gt;", page)
        command.result["mcp_result"]["outcomeUnknown"] = True
        self.assertIn("Not all command outcomes are known.", self.page_for(session))

    def test_cross_origin_server_startup_is_blocked(self) -> None:
        request = urllib.request.Request(
            self.url.replace("/session?id=test", "/mcp-connect"),
            data=b"session=test", headers={"Origin": "https://untrusted.example"},
        )
        with patch.object(app.HARNESS, "connect_mcp") as connect:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request)
            self.assertEqual(caught.exception.code, 403)
            connect.assert_not_called()

    def test_saved_server_can_be_started_in_one_click(self) -> None:
        session = Session(id="test", repo="repo")
        saved = SavedMCPServer("matlab", "server.exe", [], 600, "matlab")
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[saved]):
            with urllib.request.urlopen(self.url) as response:
                page = response.read().decode()
        self.assertIn('action="/mcp-start-saved"', page)
        self.assertIn("Start matlab", page)
        self.assertIn("Browse...", page)
        request = urllib.request.Request(
            self.url.replace("/session?id=test", "/mcp-start-saved"),
            data=urllib.parse.urlencode({"session": "test", "server": "matlab"}).encode(),
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[saved]), \
             patch.object(app.HARNESS, "start_saved_mcp") as start:
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 200)
            start.assert_called_once_with(session, "matlab")

    def test_setup_passes_extra_matlab_arguments(self) -> None:
        session = Session(id="test", repo="repo")
        request = urllib.request.Request(
            self.url.replace("/session?id=test", "/mcp-connect"),
            data=urllib.parse.urlencode({
                "session": "test", "name": "matlab", "command": "server.exe", "preset": "matlab",
                "args": "['--matlab-root=C:\\Program Files\\MATLAB']", "timeout": "30",
            }).encode(),
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]), \
             patch.object(app.HARNESS, "connect_mcp") as connect:
            with urllib.request.urlopen(request) as response:
                page = response.read().decode()
            connect.assert_called_once_with(
                session, "matlab", "server.exe", ["--matlab-root=C:\\Program Files\\MATLAB"],
                30, "matlab", save_for_reuse=True,
            )
        self.assertNotIn('name="option_matlab_root"', page)


if __name__ == "__main__":
    unittest.main()
