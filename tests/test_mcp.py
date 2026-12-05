from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from local_mcp import MCPError, server_config
from relay_harness import Harness, RelayError


HAS_MCP = importlib.util.find_spec("mcp") is not None and importlib.util.find_spec("jsonschema") is not None
FIXTURE = Path(__file__).parent / "fixtures" / "mcp_server.py"


class ConfigTests(unittest.TestCase):
    def test_matlab_preset_controls_telemetry_and_session(self) -> None:
        config = server_config("matlab", "server.exe", [], 30, "matlab", Path("C:\\repo"), "C:\\MATLAB")
        self.assertIn("--disable-telemetry=true", config.args)
        self.assertIn("--matlab-session-mode=new", config.args)
        self.assertIn("--initial-working-folder=C:\\repo", config.args)
        self.assertIn("--matlab-root=C:\\MATLAB", config.args)
        with self.assertRaises(MCPError):
            server_config("matlab", "server.exe", ["--disable-telemetry=false"], 30, "matlab", Path("C:\\repo"))
        with self.assertRaises(MCPError):
            server_config("bad/name", "server.exe", [], 30, "custom", Path("."))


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
