from __future__ import annotations

import http.client
import threading
import time
import unittest
import urllib.parse
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from _app_test_support import PageElements, app, submit_form
from local_mcp import ServerConfig
from relay_harness import Change, CommandProposal, Iteration, SavedMCPServer, Session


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

    def submit_form(self, page: str, action: str) -> str:
        return submit_form(self.url, page, action)

    def round_summary_for(self, session: Session) -> str:
        elements = PageElements()
        elements.feed(self.page_for(session))
        return elements.round_summary

    def test_new_session_uses_current_folder_instead_of_latest_or_app_folder(self) -> None:
        session = Session(id="test", repo='C:\\Projects\\current & "quoted"')
        session_page = self.page_for(session)
        elements = PageElements()
        elements.feed(session_page)
        new_session_path = next(
            link["href"] for link in elements.links
            if link["href"] is not None
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "recent_repositories", return_value=["C:\\Projects\\latest"]):
            with urllib.request.urlopen(
                urllib.parse.urljoin(self.url, new_session_path)
            ) as response:
                page = response.read().decode()
        elements = PageElements()
        elements.feed(page)
        for field in ("repo", "review-repo"):
            self.assertEqual(elements.inputs[field]["value"], session.repo)
        self.assertIn("C:\\Projects\\latest", page)

    def test_index_defaults_to_latest_folder_or_startup_directory(self) -> None:
        for history, expected in (([], str(Path.cwd())), (["C:\\Recent", "C:\\Older"], "C:\\Recent")):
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
        elements = PageElements()
        elements.feed(page)
        self.assertIsNotNone(elements.prompt_details)
        assert elements.prompt_details is not None
        self.assertNotIn("open", elements.prompt_details)
        self.assertIn("hello.txt", page)
        self.assertEqual(page.count("unique file contents"), 1)

    def test_review_session_displays_findings_and_mcp(self) -> None:
        session = Session(
            id="test", repo="repo", review_base="abc123", review_target="def456",
            iterations=[Iteration(number=1, response="Finding: <problem>",
                                  actions=[{"action": "complete", "summary": "Done"}])],
        )
        with patch.object(app, "review_checkout_status", return_value="Checkout is aligned."):
            page = self.page_for(session)
        elements = PageElements()
        elements.feed(page)
        self.assertTrue(any("Finding: <problem>" in text for text in elements.pre_texts))
        self.assertIn("abc123", page)
        self.assertIn("def456", page)
        self.assertIn("Local MCP servers", page)
        self.assertIn("Checkout is aligned.", page)

    def test_file_summary_displays_partial_content_notice(self) -> None:
        notice = "Lines 100-200 of 900. Output truncated to fit the character limit."
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response="", request_results=[{
                "type": "file", "path": "long.txt", "content": "partial", "notice": notice,
            }])],
        )
        self.assertIn(notice, self.page_for(session))

    def test_pending_changes_are_prioritized(self) -> None:
        session = Session(
            id="test", repo="repo", prompt="Awaiting approval",
            iterations=[Iteration(number=1, response="")],
            pending_changes=[Change(id="change", path="hello.txt", type="replace", preview="diff")],
        )
        applied: list[tuple[str, list[str]]] = []
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]), \
             patch.object(
                 app.HARNESS, "apply_pending_changes",
                 side_effect=lambda target, ids: applied.append((target.id, list(ids))),
             ):
            page = self.page_for(session)
            self.submit_form(page, "/apply")
        self.assertIn("Review and approve the pending changes and commands", page)
        self.assertEqual(applied, [("test", ["change"])])

    def test_completion_without_follow_up_has_no_copy_button(self) -> None:
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response="", actions=[{"action": "complete", "summary": "Done"}])],
        )
        page = self.page_for(session)
        self.assertIn("No follow-up is needed", page)
        self.assertIn("Chatbot marked the task complete: Done", page)
        elements = PageElements()
        elements.feed(page)
        self.assertNotIn("copy-prompt", [button.get("id") for button in elements.buttons])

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
        self.assertIn("Working directory: ", page)
        self.assertIn("Running (", page)
        self.assertIn("Output will appear when the command finishes", page)
        elements = PageElements()
        elements.feed(page)
        self.assertNotIn(
            "command-history", [item.get("id") for item in elements.details]
        )
        self.assertIn("disabled", elements.inputs["process-response"])
        command.status = "executed"
        command.result = {"exit_code": 2, "duration_seconds": 3.2, "stdout": "", "stderr": "test failure"}
        page = self.page_for(session)
        self.assertIn("Failed (exit code 2, 3.2s)", page)
        self.assertIn("test failure", page)

    def test_command_can_be_dismissed(self) -> None:
        command = CommandProposal(
            id="cmd", command=["tests"], cwd=".", status="executed",
            result={"exit_code": 0, "duration_seconds": 1, "stdout": "passed", "stderr": ""},
            iteration_number=1,
        )
        session = Session(
            id="test", repo="repo", prompt="completed",
            iterations=[Iteration(number=1, response="")], pending_commands=[command],
        )
        page = self.page_for(session)
        self.assertIn('action="/command-dismiss"', page)
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]), \
             patch.object(app.HARNESS, "save"):
            updated_page = self.submit_form(page, "/command-dismiss")
        self.assertNotIn(command, session.pending_commands)
        self.assertNotIn('data-command-id="cmd"', updated_page)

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

    def test_round_approval_button_targets_pending_commands_only(self) -> None:
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response=""), Iteration(number=2, response="")],
            pending_commands=[
                CommandProposal(id="old", command="old test", cwd=".", iteration_number=1),
                CommandProposal(id="first", command="first test", cwd=".", iteration_number=2),
                CommandProposal(id="done", command="done test", cwd=".", iteration_number=2,
                                status="executed", result={
                                    "exit_code": 0, "duration_seconds": 1, "stdout": "", "stderr": "",
                                }),
                CommandProposal(id="second", command="second test", cwd=".", iteration_number=2,
                                status="interrupted"),
            ],
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]):
            page = self.page_for(session)
            self.assertIn("Approve and execute all pending commands in this round (1)", page)
            self.assertIn("Approve and retry", page)
        elements = PageElements()
        elements.feed(page)
        round_forms = [form for form in elements.forms if "round" in form.fields]
        self.assertEqual([form.fields["round"] for form in round_forms], ["2", "1"])
        self.assertEqual(sum(form.action == "/execute" for form in elements.forms), 5)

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
        elements = PageElements()
        elements.feed(page)
        history = next(
            item for item in elements.details if item.get("id") == "command-history"
        )
        self.assertNotIn("open", history)
        self.assertIn("current", [
            section.get("data-command-id") for section in elements.sections
        ])
        self.assertIn("Previous commands (2)", page)
        self.assertIn("Round 1 (previous)", page)
        self.assertIn("Earlier commands (round unknown)", page)
        self.assertIn("old output", page)

        for status in ("pending", "running", "interrupted"):
            with self.subTest(status=status):
                old.status = status
                page = self.page_for(session)
                elements = PageElements()
                elements.feed(page)
                history = next(
                    item for item in elements.details if item.get("id") == "command-history"
                )
                self.assertIn("open", history)
                if status == "interrupted":
                    self.assertIn("Approve and retry", elements.submit_values)

    def test_reused_command_belongs_to_current_round(self) -> None:
        session = Session(
            id="test", repo="repo", iterations=[Iteration(number=4, response="")],
            approved_commands=[{"command": "tests", "cwd": "."}],
        )
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "save"):
            page = self.page_for(session)
            updated_page = self.submit_form(page, "/reuse")
        self.assertIn("tests", updated_page)
        self.assertIn("Awaiting approval", updated_page)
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
        elements = PageElements()
        elements.feed(page)
        self.assertTrue(any("<unsafe>" in text for text in elements.pre_texts))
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
        elements = PageElements()
        elements.feed(page)
        self.assertTrue(any("<result>" in text for text in elements.pre_texts))
        command.result["mcp_result"]["outcomeUnknown"] = True
        self.assertIn("Not all command outcomes are known.", self.page_for(session))

    def test_only_local_host_headers_are_accepted(self) -> None:
        port = self.server.server_port
        local = f"127.0.0.1:{port}"
        foreign = f"untrusted.example:{port}"
        for method, hosts, expected in (
            ("GET", [local], 200),
            ("GET", [f"localhost:{port}"], 200),
            ("GET", [foreign], 403),
            ("POST", [foreign], 403),
            ("GET", ["127.0.0.1:0"], 403),
            ("GET", [], 403),
            ("GET", [local, foreign], 403),
        ):
            with self.subTest(method=method, hosts=hosts):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.putrequest(method, "/", skip_host=True)
                    for host in hosts:
                        connection.putheader("Host", host)
                    if method == "POST":
                        connection.putheader("Origin", f"http://{foreign}")
                    connection.endheaders()
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    response.read()
                finally:
                    connection.close()

    def test_cross_origin_state_changing_requests_are_blocked(self) -> None:
        paths = (
            "/pick-directory", "/pick-executable", "/start", "/start-review", "/response",
            "/share-file", "/apply", "/discard",
            "/rollback", "/execute", "/command-dismiss", "/reuse", "/mcp-connect", "/mcp-reconnect",
            "/mcp-disconnect", "/mcp-remove", "/mcp-start-saved", "/mcp-forget",
        )
        for path in paths:
            for headers in (
                {"Origin": "https://untrusted.example"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                with self.subTest(path=path, headers=headers):
                    request = urllib.request.Request(
                        self.url.replace("/session?id=test", path),
                        data=b"",
                        headers=headers,
                    )
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        urllib.request.urlopen(request)
                    self.assertEqual(caught.exception.code, 403)

    def test_saved_server_can_be_started_in_one_click(self) -> None:
        session = Session(id="test", repo="repo")
        saved = SavedMCPServer("matlab", "server.exe", [], 600, "matlab")
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[saved]):
            with urllib.request.urlopen(self.url) as response:
                page = response.read().decode()
        self.assertIn("Start matlab", page)
        self.assertIn("Browse...", page)
        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[saved]), \
             patch.object(app.HARNESS, "start_saved_mcp") as start:
            started: list[tuple[str, str]] = []
            start.side_effect = lambda target, name: started.append((target.id, name))
            self.submit_form(page, "/mcp-start-saved")
        self.assertEqual(started, [("test", "matlab")])

    def test_setup_passes_extra_matlab_arguments(self) -> None:
        session = Session(id="test", repo="repo")
        connected: list[tuple[Session, str, str, list[str], int, str, bool]] = []

        def capture_connection(
            target: Session, name: str, command: str, arguments: list[str],
            timeout: int = 600, preset: str = "custom", save_for_reuse: bool = False,
        ) -> None:
            connected.append((target, name, command, arguments, timeout, preset, save_for_reuse))

        with patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]), \
             patch.object(app.HARNESS, "connect_mcp", side_effect=capture_connection):
            page = self.page_for(session)
            updated_page = submit_form(
                self.url, page, "/mcp-connect",
                {
                    "name": "matlab",
                    "command": "server.exe",
                    "preset": "matlab",
                    "args": "['--matlab-root=C:\\Program Files\\MATLAB']",
                    "timeout": "30",
                },
            )
        self.assertIn("Local MCP servers", updated_page)
        self.assertEqual(
            connected,
            [(session, "matlab", "server.exe", ["--matlab-root=C:\\Program Files\\MATLAB"],
              30, "matlab", True)],
        )


if __name__ == "__main__":
    unittest.main()
