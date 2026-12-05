from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import app
from relay_harness import RelayError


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

    def test_index_wires_picker_to_repository_field(self) -> None:
        with urllib.request.urlopen(self.url + "/") as response:
            page = response.read().decode("utf-8")
        self.assertIn('id="repo"', page)
        self.assertIn('id="browse" type="button"', page)
        self.assertIn('fetch("/pick-directory"', page)
        self.assertIn("if (result.path) repo.value = result.path;", page)


if __name__ == "__main__":
    unittest.main()
