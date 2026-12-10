from __future__ import annotations

import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, call, patch

from _app_test_support import app
from relay_harness import RelayError, Session

HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None
if HAS_PLAYWRIGHT:
    from playwright.sync_api import expect, sync_playwright


class FolderPickerTests(unittest.TestCase):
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

    def post_picker(self, path: str) -> dict[str, str]:
        request = urllib.request.Request(
            self.url + "/pick-directory",
            data=json.dumps({"path": path}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    def test_native_dialog_uses_initial_directory_and_cleans_up(self) -> None:
        try:
            import tkinter.filedialog
        except ImportError:
            self.skipTest("tkinter is not installed")
        root = MagicMock()
        with patch("tkinter.Tk", return_value=root), \
             patch("tkinter.filedialog.askdirectory", return_value="C:\\selected") as dialog, \
             patch.object(app.os.path, "isdir", return_value=True):
            self.assertEqual(app.pick_directory("C:\\start"), "C:\\selected")
        dialog.assert_called_once_with(
            parent=root, title="Select repository folder", initialdir="C:\\start"
        )
        root.destroy.assert_called_once()

    def test_selection_and_cancel_return_paths(self) -> None:
        selected = "C:\\Projects\\my repo"
        with patch.object(app, "pick_directory", side_effect=[selected, ""]) as picker:
            self.assertEqual(self.post_picker("C:\\Projects"), {"path": selected})
            self.assertEqual(self.post_picker(selected), {"path": ""})
            self.assertEqual(picker.call_count, 2)

    def test_picker_failure_is_reported(self) -> None:
        with patch.object(app, "pick_directory", side_effect=RelayError("No desktop")):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.post_picker("")
        self.assertEqual(json.load(caught.exception), {"error": "No desktop"})

    def test_form_submission_cannot_open_picker(self) -> None:
        request = urllib.request.Request(
            self.url + "/pick-directory",
            data=b"path=anything",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with patch.object(app, "pick_directory") as picker:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request)
            self.assertEqual(caught.exception.code, 400)
            picker.assert_not_called()

    def test_executable_picker_returns_selection_and_cancel(self) -> None:
        request = urllib.request.Request(
            self.url + "/pick-executable", data=json.dumps({"path": "C:\\tools"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with patch.object(app, "pick_executable", side_effect=["C:\\tools\\server.exe", ""]) as picker:
            with urllib.request.urlopen(request) as response:
                self.assertEqual(json.load(response)["path"], "C:\\tools\\server.exe")
            with urllib.request.urlopen(request) as response:
                self.assertEqual(json.load(response)["path"], "")
            self.assertEqual(picker.call_count, 2)

    @unittest.skipUnless(HAS_PLAYWRIGHT, "Install requirements-test.txt for browser tests")
    def test_recent_folders_update_both_forms_and_picker_start_path(self) -> None:
        recent = "C:\\Projects\\recent & quoted"
        older = "C:\\Projects\\older"
        current = "C:\\Projects\\current"
        session = Session(id="test", repo=current)
        with patch.object(app.HARNESS, "recent_repositories", return_value=[recent, older]), \
             patch.object(app.HARNESS, "load", return_value=session), \
             patch.object(app.HARNESS, "saved_mcp_servers", return_value=[]), \
             patch.object(app, "pick_directory", return_value="") as picker:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    page.goto(self.url + "/session?id=test")
                    page.get_by_role("link", name="New session", exact=True).click()
                    repo = page.get_by_label("Repository path", exact=True)
                    review_repo = page.get_by_label("Project folder for review")
                    expect(repo).to_have_value(current)
                    expect(review_repo).to_have_value(current)
                    page.get_by_label("Recent folders", exact=True).select_option(recent)
                    expect(repo).to_have_value(recent)
                    page.get_by_role("button", name="Browse...", exact=True).click()
                    expect(page.get_by_role("button", name="Browse...", exact=True)).to_be_enabled()
                    picker.assert_called_once_with(recent)
                    expect(repo).to_have_value(recent)
                    page.get_by_label("Recent folders for review").select_option(older)
                    expect(review_repo).to_have_value(older)
                    repo.fill("C:\\Manual")
                    expect(repo).to_have_value("C:\\Manual")
                    page.reload()
                    expect(repo).to_have_value(current)
                    page.goto(self.url + "/")
                    expect(repo).to_have_value(recent)
                finally:
                    browser.close()

    @unittest.skipUnless(HAS_PLAYWRIGHT, "Install requirements-test.txt for browser tests")
    def test_index_wires_picker_to_repository_field(self) -> None:
        initial = "C:\\Projects"
        selected = "C:\\Projects\\my repo"
        with patch.object(app, "pick_directory", side_effect=[selected, ""]) as picker:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    page.goto(self.url + "/")
                    repo = page.get_by_label("Repository path")
                    browse = page.get_by_role("button", name="Browse...")
                    repo.fill(initial)
                    browse.click()
                    expect(repo).to_have_value(selected)
                    browse.click()
                    expect(browse).to_be_enabled()
                    expect(repo).to_have_value(selected)
                    picker.assert_has_calls([call(initial), call(selected)])
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
