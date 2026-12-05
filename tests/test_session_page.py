from __future__ import annotations

import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import app
from relay_harness import Change, Iteration, Session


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
        with patch.object(app.HARNESS, "load", return_value=session):
            with urllib.request.urlopen(self.url) as response:
                return response.read().decode("utf-8")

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
        self.assertIn("<details>\n    <summary>Preview follow-up message</summary>", page)
        self.assertEqual(page.count("unique file contents"), 1)

    def test_pending_changes_are_prioritized(self) -> None:
        session = Session(
            id="test", repo="repo", prompt="Awaiting approval",
            iterations=[Iteration(number=1, response="")],
            pending_changes=[Change(id="change", path="hello.txt", type="replace", preview="diff")],
        )
        page = self.page_for(session)
        self.assertIn("Review and approve the pending changes and commands", page)
        self.assertIn("Approve and apply all changes", page)

    def test_completion_without_follow_up_has_no_copy_button(self) -> None:
        session = Session(
            id="test", repo="repo",
            iterations=[Iteration(number=1, response="", actions=[{"action": "complete", "summary": "Done"}])],
        )
        page = self.page_for(session)
        self.assertIn("No follow-up is needed", page)
        self.assertIn("Chatbot marked the task complete: Done", page)
        self.assertNotIn('id="copy-prompt"', page)


if __name__ == "__main__":
    unittest.main()
