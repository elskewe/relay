from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from _app_test_support import PageElements, app, submit_form
from _git_test_support import isolate_git_from_user_config

from relay_harness import Harness


def setUpModule() -> None:
    isolate_git_from_user_config()


class AppIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_start_review_confirms_checkout_before_opening_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp, "repo")

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                ).stdout.strip()

            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "file.txt").write_text("first\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "first")
            base = git("rev-parse", "HEAD")
            (repo / "file.txt").write_text("second\n", encoding="utf-8")
            git("commit", "-qam", "second")
            target = git("rev-parse", "HEAD")
            git("checkout", "-q", "--detach", base)
            (repo / "local-only.txt").write_text("local review context\n", encoding="utf-8")
            with patch.object(app, "HARNESS", Harness(Path(temp, "state"))):
                with urllib.request.urlopen(self.url + "/") as response:
                    index = response.read().decode()
                confirmation = submit_form(
                    self.url, index, "/start-review",
                    {"repo": str(repo), "base": base, "target": target},
                )
                self.assertIn("Confirm review checkout", confirmation)
                self.assertEqual(git("rev-parse", "HEAD"), base)
                page = submit_form(self.url, confirmation, "/start-review")
        self.assertIn("-first", page)
        self.assertIn("+second", page)
        self.assertIn("tracked or untracked changes are present", page)
        self.assertIn("Local checkout changes", page)
        self.assertIn("Added: local-only.txt", page)

    def test_ignored_file_requires_a_fresh_approval_for_each_request(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp, "repo")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / ".gitignore").write_text("private*\n", encoding="utf-8")
            (repo / "private1").write_text("first-file-contents", encoding="utf-8")
            (repo / "private2").write_text("other-file-contents", encoding="utf-8")
            harness = Harness(Path(temp, "state"))
            session = harness.start(str(repo), "Inspect configuration")
            _, stale_request = harness.process_response(
                session, '{"action":"request_files","paths":["private1","private2"]}'
            )

            def approve(request_id: str) -> str:
                body = urllib.parse.urlencode(
                    {"session": session.id, "request": request_id}
                ).encode()
                with urllib.request.urlopen(self.url + "/share-file", body) as response:
                    return response.read().decode()

            with patch.object(app, "HARNESS", harness):
                with urllib.request.urlopen(
                    f"{self.url}/session?id={urllib.parse.quote(session.id)}"
                ) as response:
                    page = response.read().decode()
                elements = PageElements()
                elements.feed(page)
                request_id = elements.form("/share-file").fields["request"]
                self.assertNotIn("first-file-contents", page)
                approved_page = submit_form(self.url, page, "/share-file")
                self.assertIn("first-file-contents", approved_page)
                self.assertNotIn("other-file-contents", approved_page)
                with self.assertRaises(urllib.error.HTTPError) as replay:
                    approve(request_id)
                self.assertEqual(replay.exception.code, 400)
                harness.process_response(
                    session, '{"action":"request_files","paths":["private1","private2"]}'
                )
                self.assertNotIn("first-file-contents", session.prompt)
                with self.assertRaises(urllib.error.HTTPError) as stale:
                    approve(stale_request["id"])
                self.assertEqual(stale.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
