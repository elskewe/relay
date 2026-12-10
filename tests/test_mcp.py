from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_mcp import MCPError, server_config
from relay_harness import Harness, RelayError, tool_summary


HAS_MCP = importlib.util.find_spec("mcp") is not None and importlib.util.find_spec("jsonschema") is not None
FIXTURE = Path(__file__).parent / "fixtures" / "mcp_server.py"


class ConfigTests(unittest.TestCase):
    def test_matlab_preset_controls_telemetry_and_working_folder(self) -> None:
        config = server_config("matlab", "server.exe", ["--matlab-root=C:\\MATLAB"], 30, "matlab", Path("C:\\repo"))
        self.assertIn("--disable-telemetry=true", config.args)
        self.assertIn("--initial-working-folder=C:\\repo", config.args)
        self.assertIn("--matlab-root=C:\\MATLAB", config.args)
        with self.assertRaises(MCPError):
            server_config("matlab", "server.exe", ["--disable-telemetry=false"], 30, "matlab", Path("C:\\repo"))
        with self.assertRaises(MCPError):
            server_config("bad/name", "server.exe", [], 30, "custom", Path("."))

    def test_saved_settings_reuse_current_repository_without_automatic_start(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first_repo, second_repo = root / "first", root / "second"
            for repo in (first_repo, second_repo):
                repo.mkdir()
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
            state = root / "state"
            harness = Harness(state)
            first = harness.start(str(first_repo), "First")
            with patch("relay_harness.LocalMCP") as client:
                client.return_value.tools.return_value = []
                harness.connect_mcp(first, "matlab", "server.exe",
                                    ["--extra", "--matlab-root=C:\\MATLAB"], 30, "matlab", save_for_reuse=True)
                self.assertEqual(client.call_count, 1)
                harness.close()
            restarted = Harness(state)
            second = restarted.start(str(second_repo), "Second")
            self.assertEqual(len(restarted.saved_mcp_servers()), 1)
            self.assertEqual(second.mcp_servers, [])
            with patch("relay_harness.LocalMCP") as client:
                client.return_value.tools.return_value = []
                restarted.start_saved_mcp(second, "matlab")
                config = client.call_args.args[0]
                self.assertIn(f"--initial-working-folder={second_repo}", config.args)
                self.assertNotIn(f"--initial-working-folder={first_repo}", config.args)
                self.assertIn("--matlab-root=C:\\MATLAB", config.args)
                self.assertIn("--extra", config.args)
                restarted.close()
            restarted.forget_saved_mcp("matlab")
            self.assertEqual(Harness(state).saved_mcp_servers(), [])
            self.assertEqual(second.mcp_servers[0].name, "matlab")

    def test_existing_matlab_root_option_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            harness = Harness(root / "state")
            (harness.state_dir / "mcp-servers.toml").write_text(
                '[[servers]]\nname = "matlab"\ncommand = "server.exe"\nargs = []\n'
                'timeout = 30\npreset = "matlab"\noptions = { matlab_root = \'C:\\MATLAB\' }\n',
                encoding="utf-8",
            )
            session = harness.start(str(root), "Legacy settings")
            with patch("relay_harness.LocalMCP") as client:
                client.return_value.tools.return_value = []
                harness.start_saved_mcp(session, "matlab")
                self.assertIn("--matlab-root=C:\\MATLAB", client.call_args.args[0].args)
                harness.close()
            saved = harness.saved_mcp_servers()
            harness.save_mcp_servers(saved)
            self.assertIn("--matlab-root=C:\\MATLAB", harness.saved_mcp_servers()[0].args)
            self.assertNotIn("options =", (harness.state_dir / "mcp-servers.toml").read_text())

    def test_duplicate_saved_server_does_not_replace_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            harness = Harness(root / "state")
            first = harness.start(str(root), "First")
            with patch("relay_harness.LocalMCP") as client:
                client.return_value.tools.return_value = []
                harness.connect_mcp(first, "server", "first.exe", [], save_for_reuse=True)
                second = harness.start(str(root), "Second")
                with self.assertRaisesRegex(RelayError, "already exists"):
                    harness.connect_mcp(second, "server", "other.exe", [], save_for_reuse=True)
                self.assertEqual(harness.saved_mcp_servers()[0].command, "first.exe")
                harness.close()

    def test_invalid_saved_toml_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = root / "settings"
            settings.mkdir()
            (settings / "mcp-servers.toml").write_text(
                '[[servers]]\nname = "bad"\ncommand = 42\nargs = []\ntimeout = 30\npreset = "custom"\n',
                encoding="utf-8",
            )
            harness = Harness(root / "state", settings)
            with self.assertRaisesRegex(RelayError, "Could not read saved MCP servers"):
                harness.saved_mcp_servers()

    def test_catalog_abbreviates_descriptions_but_schema_keeps_them(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            harness = Harness(root / "state")
            session = harness.start(str(root), "Catalog")
            details = "Lengthy manual text. " * 50
            tools = [
                {"name": "build", "description": "Build the model.\n\n" + details, "inputSchema": {"type": "object"}},
                {"name": "sim", "description": "x" * 500, "inputSchema": {"type": "object"}},
            ]
            with patch("relay_harness.LocalMCP") as client:
                client.return_value.tools.return_value = tools
                harness.connect_mcp(session, "simulink", "server.exe", [])
                self.assertIn("- `build`: Build the model.\n", session.prompt)
                self.assertIn("- `sim`: " + "x" * 159 + "…\n", session.prompt)
                self.assertNotIn("Lengthy manual text", session.prompt)
                harness.process_response(session, json.dumps({
                    "action": "request_mcp_tools", "server": "simulink", "tools": ["build"],
                }))
                self.assertIn("Lengthy manual text", session.prompt)
                harness.close()

    def test_summary_does_not_stop_at_abbreviations(self) -> None:
        self.assertEqual(
            tool_summary("E.g. Simulink models can be edited, i.e. blocks are added. Details follow."),
            "E.g. Simulink models can be edited, i.e. blocks are added.",
        )
        self.assertEqual(
            tool_summary("Runs sims, logs signals etc. and saves results! More text."),
            "Runs sims, logs signals etc. and saves results!",
        )


@unittest.skipUnless(HAS_MCP, "Install requirements-mcp.txt to run MCP integration tests")
class MCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.harness = Harness(Path(self.temp.name) / "state")
        self.session = self.harness.start(str(self.repo), "Test MCP")
        self.harness.connect_mcp(self.session, "test", sys.executable, [str(FIXTURE)], timeout=5)

    def tearDown(self) -> None:
        self.harness.close()
        self.temp.cleanup()

    def propose(self, tool: str = "increment", value: object = 1) -> None:
        self.harness.process_response(self.session, json.dumps({
            "action": "call_mcp_tool", "server": "test", "tool": tool, "arguments": {"value": value},
        }))

    def test_discovery_schema_approval_and_persistent_connection(self) -> None:
        self.assertEqual(len(self.session.mcp_servers[0].tools), 4)
        self.assertIn("increment", self.session.prompt)
        self.assertNotIn("inputSchema", self.session.prompt)
        self.harness.process_response(self.session, json.dumps({
            "action": "request_mcp_tools", "server": "test", "tools": ["increment"],
        }))
        self.assertIn("inputSchema", self.session.prompt)
        self.assertEqual(len(self.session.pending_commands), 0)

        self.propose()
        proposal = self.session.pending_commands[-1]
        self.assertEqual(proposal.status, "pending")
        self.assertIsNone(proposal.result)
        first = self.harness.execute_command(self.session, proposal.id)
        self.assertEqual(first["mcp_result"]["structuredContent"]["count"], 1)
        self.assertEqual(Path(first["mcp_result"]["structuredContent"]["cwd"]), self.repo)
        self.assertEqual(first["mcp_result"]["structuredContent"]["roots"][0]["uri"], self.repo.as_uri())
        self.assertIn('"count": 1', self.session.prompt)
        self.propose(value=2)
        self.assertNotIn('"count": 1', self.session.prompt)
        second = self.harness.execute_command(self.session, self.session.pending_commands[-1].id)
        self.assertEqual(second["mcp_result"]["structuredContent"]["count"], 2)
        self.assertEqual(second["mcp_result"]["structuredContent"]["pid"], first["mcp_result"]["structuredContent"]["pid"])
        self.assertEqual(self.session.approved_commands, [])
        self.assertEqual(self.session.pending_commands[-1].iteration_number, 3)
        with self.assertRaises(RelayError):
            self.harness.execute_command(self.session, proposal.id)

    def test_invalid_tool_and_arguments_never_execute(self) -> None:
        self.propose("increment", "wrong")
        self.assertIn("Invalid arguments", self.session.prompt)
        self.assertEqual(self.session.pending_commands, [])
        self.propose("not_a_tool")
        self.assertIn("Unknown tool", self.session.prompt)
        self.assertEqual(self.session.pending_commands, [])
        self.propose()
        result = self.harness.execute_command(self.session, self.session.pending_commands[-1].id)
        self.assertEqual(result["mcp_result"]["structuredContent"]["count"], 1)

    def test_saved_server_starts_in_another_repository(self) -> None:
        self.harness.connect_mcp(self.session, "saved", sys.executable, [str(FIXTURE)],
                                 timeout=5, save_for_reuse=True)
        other = Path(self.temp.name) / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        second = self.harness.start(str(other), "Other repository")
        self.assertEqual(second.mcp_servers, [])
        self.harness.start_saved_mcp(second, "saved")
        self.harness.process_response(second, json.dumps({
            "action": "call_mcp_tool", "server": "saved", "tool": "increment", "arguments": {"value": 1},
        }))
        result = self.harness.execute_command(second, second.pending_commands[-1].id)
        self.assertEqual(Path(result["mcp_result"]["structuredContent"]["cwd"]), other)

    def test_tool_error_keeps_connection_but_transport_error_is_unknown(self) -> None:
        self.propose("fail")
        result = self.harness.execute_command(self.session, self.session.pending_commands[-1].id)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(self.session.mcp_servers[0].status, "connected")
        self.propose("crash")
        with self.assertLogs(level="ERROR"):
            result = self.harness.execute_command(self.session, self.session.pending_commands[-1].id)
            self.harness.mcp_connections[(self.session.id, "test")].close()
        self.assertTrue(result["mcp_result"]["outcomeUnknown"])
        self.assertEqual(self.session.mcp_servers[0].status, "disconnected")
        self.assertIn("outcomeUnknown", self.session.prompt)

    def test_timeout_does_not_retry(self) -> None:
        self.harness.disconnect_mcp(self.session, "test")
        self.session.mcp_servers[0].timeout = 1
        self.harness.reconnect_mcp(self.session, "test")
        self.propose("slow")
        connection = self.harness.mcp_connections[(self.session.id, "test")]
        with self.assertLogs(level="ERROR"):
            result = self.harness.execute_command(self.session, self.session.pending_commands[-1].id)
            connection.close()
        self.assertEqual(result["exit_code"], -1)
        self.assertTrue(result["mcp_result"]["outcomeUnknown"])
        self.assertIn("Timed out", connection.failure)

    def test_restart_and_disconnect_require_manual_reconnect(self) -> None:
        self.propose()
        loaded_harness = Harness(self.harness.state_dir)
        loaded = loaded_harness.load(self.session.id)
        self.assertEqual(loaded.mcp_servers[0].status, "disconnected")
        self.assertIn("Reconnect it manually", loaded.prompt)
        with self.assertRaises(RelayError):
            loaded_harness.execute_command(loaded, loaded.pending_commands[-1].id)
        self.harness.disconnect_mcp(self.session, "test")
        self.assertIn("disconnected", self.session.prompt)
        self.assertFalse(self.harness.mcp_connections)
        self.harness.remove_mcp(self.session, "test")
        self.assertEqual(self.session.mcp_servers, [])
        self.assertEqual(json.loads(self.harness.session_path(self.session.id).read_text())["mcp_servers"], [])

    def test_startup_failure_is_explicit_and_can_be_reconnected(self) -> None:
        with self.assertLogs(level="ERROR"), self.assertRaises(RelayError):
            self.harness.connect_mcp(self.session, "missing", str(self.repo / "missing.exe"), [])
        config = self.session.mcp_servers[-1]
        self.assertEqual(config.status, "disconnected")
        self.assertTrue(config.error)
        config.command = sys.executable
        config.args = [str(FIXTURE)]
        self.harness.reconnect_mcp(self.session, "missing")
        self.assertEqual(config.status, "connected")


if __name__ == "__main__":
    unittest.main()
