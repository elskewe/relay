from __future__ import annotations

import unittest
from pathlib import Path

from local_mcp import MCPError, server_config


class LocalMCPConfigTests(unittest.TestCase):
    def test_matlab_preset_controls_telemetry_and_working_folder(self) -> None:
        config = server_config(
            "matlab", "server.exe", ["--matlab-root=C:\\MATLAB"],
            30, "matlab", Path("C:\\repo"),
        )
        self.assertIn("--disable-telemetry=true", config.args)
        self.assertIn("--initial-working-folder=C:\\repo", config.args)
        self.assertIn("--matlab-root=C:\\MATLAB", config.args)
        with self.assertRaises(MCPError):
            server_config(
                "matlab", "server.exe", ["--disable-telemetry=false"],
                30, "matlab", Path("C:\\repo"),
            )
        with self.assertRaises(MCPError):
            server_config("bad/name", "server.exe", [], 30, "custom", Path("."))


if __name__ == "__main__":
    unittest.main()
