from __future__ import annotations

import html
import json
import os
import sys
import time
import tomllib
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from local_mcp import PRESETS
from relay_harness import (
    CommandProposal, Harness, RelayError, ReviewCheckoutRequired, Session, review_checkout_status,
)


DEFAULT_REPO = str(Path.cwd())


def session_directory() -> Path:
    if "RELAY_STATE_DIR" in os.environ:
        return Path(os.environ["RELAY_STATE_DIR"]).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Relay" / "sessions"
    xdg_state = Path(os.environ.get("XDG_STATE_HOME", ""))
    return (xdg_state if xdg_state.is_absolute() else Path.home() / ".local" / "state") / "relay"


STATE_DIR = session_directory()
if "RELAY_STATE_DIR" in os.environ:
    MCP_SETTINGS_DIR = STATE_DIR
elif os.name == "nt":
    MCP_SETTINGS_DIR = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Relay"
else:
    MCP_SETTINGS_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "relay"


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def h(value: object) -> str:
    return html.escape(str(value))


def pick_directory(initial_path: str) -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise RelayError("The folder picker requires tkinter; enter the repository path manually.") from exc

    try:
        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            initial_dir = initial_path if os.path.isdir(initial_path) else DEFAULT_REPO
            return filedialog.askdirectory(
                parent=root, title="Select repository folder", initialdir=initial_dir
            )
        finally:
            root.destroy()
    except tk.TclError as exc:
        raise RelayError(f"Could not open the folder picker: {exc}. Enter the path manually.") from exc


def pick_executable(initial_path: str) -> str:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as exc:
        raise RelayError("The file picker requires tkinter; enter the executable path manually.") from exc
    try:
        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            parent = Path(initial_path).parent if initial_path else Path(DEFAULT_REPO)
            return filedialog.askopenfilename(parent=root, title="Select MCP server executable", initialdir=str(parent))
        finally:
            root.destroy()
    except tk.TclError as exc:
        raise RelayError(f"Could not open the file picker: {exc}. Enter the path manually.") from exc


def layout(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{h(title)}</title>
  <style>
    :root {{ color-scheme: light; --border:#d0d7de; --bg:#f6f8fa; --text:#24292f; --accent:#0969da; --danger:#cf222e; --ok:#1a7f37; }}
    * {{ box-sizing:border-box }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:var(--text); background:var(--bg) }}
    main {{ max-width:1500px; margin:0 auto; padding:20px }}
    .grid {{ display:grid; grid-template-columns:minmax(min(260px,100%),360px) minmax(0,1fr); gap:16px }}
    .grid > * {{ min-width:0 }}
    .card {{ background:white; border:1px solid var(--border); border-radius:8px; padding:16px; margin-bottom:16px }}
    input, textarea {{ width:100%; border:1px solid var(--border); border-radius:6px; padding:9px; font:14px ui-monospace,SFMono-Regular,Consolas,monospace }}
    textarea {{ min-height:220px; resize:vertical }}
    input[type=submit], button {{ border:1px solid var(--border); border-radius:6px; background:white; padding:8px 12px; cursor:pointer }}
    input[type=submit].primary, button.primary {{ background:var(--accent); color:white; border-color:var(--accent) }}
    button.danger {{ color:var(--danger); border-color:#ff8182 }}
    .row {{ display:flex; gap:8px; align-items:center; flex-wrap:wrap }}
    .path-row {{ flex-wrap:nowrap }}
    .path-row input {{ flex:1; min-width:0 }}
    pre {{ white-space:pre-wrap; overflow-wrap:anywhere; background:#f6f8fa; border:1px solid var(--border); border-radius:6px; padding:12px; max-height:420px; overflow:auto }}
    .prompt {{ min-height:420px }}
    summary {{ cursor:pointer }}
    .next-step {{ border-left:4px solid var(--accent) }}
    @media (max-width: 760px) {{ .grid {{ grid-template-columns:1fr }} }}
    .error {{ color:var(--danger) }}
    .success {{ color:var(--ok) }}
    code {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace }}
    table {{ border-collapse:collapse; width:100% }} th,td {{ border-bottom:1px solid var(--border); text-align:left; padding:8px }}
  </style>
</head>
<body><main>{body}</main></body>
</html>"""


HARNESS = Harness(STATE_DIR, MCP_SETTINGS_DIR)


def next_step_for(session: Session) -> str:
    if any(command.status == "running" for command in session.pending_commands):
        return "A command is running. Wait for it to finish before sending the follow-up."
    if session.pending_changes or any(command.status in ("pending", "interrupted") for command in session.pending_commands):
        return "Review and approve the pending changes and commands below, then copy the updated follow-up."
    if not session.iterations:
        return "Copy the initial prompt into your chatbot, then paste its response below."
    if not session.prompt:
        return "No follow-up is needed. Review the chatbot's completion message below."
    return "Copy the follow-up into the same chatbot conversation, then paste its response below."


def command_status_text(command: CommandProposal) -> str:
    if command.status == "running":
        elapsed = max(0, int(time.time() - command.started_at)) if command.started_at is not None else 0
        return f"Running ({elapsed}s elapsed). Output will appear when the command finishes."
    if command.status == "interrupted":
        return "Outcome unknown: Relay cannot confirm whether this command is still running."
    if command.status == "executed" and command.result:
        result = command.result
        if "mcp_result" in result:
            if result["mcp_result"].get("outcomeUnknown"):
                return f"MCP outcome unknown ({result['duration_seconds']}s); check the result before retrying."
            outcome = "MCP tool reported an error" if result["mcp_result"].get("isError") else "MCP completed (no tool error reported)"
            return f"{outcome}, {result['duration_seconds']}s."
        if result.get("started") is False:
            return f"Could not start ({result['duration_seconds']}s)."
        if result.get("started") is None and result["exit_code"] == -1:
            return f"Failed or could not start (exit code -1, {result['duration_seconds']}s)."
        outcome = "Succeeded" if result["exit_code"] == 0 else "Failed"
        return f"{outcome} (exit code {result['exit_code']}, {result['duration_seconds']}s)."
    return "Awaiting approval."


def mcp_panel(session: Session) -> str:
    parts = ['<div class="card"><h2>Local MCP servers</h2>']
    parts.append("<p>Only connect trusted local servers. Starting a server runs its executable. "
                 "Tool calls require separate approval and are not sandboxed.</p>")
    for config in session.mcp_servers:
        parts.append(f"<h3>{h(config.name)}: {h(config.status)}</h3>")
        if config.error:
            parts.append(f'<p class="error">{h(config.error)}</p>')
        tool_list = "".join(f"<li>{h(tool['name'])}</li>" for tool in config.tools)
        parts.append(f'<details><summary>Server configuration and tools</summary><pre>'
                     f'{h(config.command)}\n{h(json.dumps(config.args, indent=2))}</pre>'
                     f'<ul>{tool_list}</ul></details>')
        operation = "disconnect" if config.status == "connected" else "reconnect"
        parts.append(f"""
<form method="post" action="/mcp-{operation}">
  <input type="hidden" name="session" value="{e(session.id)}">
  <input type="hidden" name="server" value="{e(config.name)}">
  <button type="submit">{operation.capitalize()} {h(config.name)}</button>
</form>
""")
        if config.status == "disconnected":
            parts.append(f"""
<form method="post" action="/mcp-remove">
  <input type="hidden" name="session" value="{e(session.id)}">
  <input type="hidden" name="server" value="{e(config.name)}">
  <button type="submit">Remove from this session</button>
</form>
""")
    saved_servers = HARNESS.saved_mcp_servers()
    session_names = {config.name for config in session.mcp_servers}
    for saved in saved_servers:
        parts.append(f"<h3>Saved server: {h(saved.name)}</h3>")
        parts.append(f"<details><summary>Saved settings</summary><pre>{h(saved.command)}\n"
                     f"Arguments: {h(saved.args)}\nPreset: {h(saved.preset)}\n"
                     f"Timeout: {h(saved.timeout)}s</pre></details>")
        if saved.name not in session_names:
            parts.append(f"""
<form method="post" action="/mcp-start-saved">
  <input type="hidden" name="session" value="{e(session.id)}">
  <input type="hidden" name="server" value="{e(saved.name)}">
  <button type="submit">Start {h(saved.name)}</button>
</form>
""")
        parts.append(f"""
<form method="post" action="/mcp-forget">
  <input type="hidden" name="session" value="{e(session.id)}">
  <input type="hidden" name="server" value="{e(saved.name)}">
  <button type="submit">Forget saved settings for {h(saved.name)}</button>
</form>
""")
    preset_options = "".join(
        f'<option value="{e(key)}">{h(item["name"])}</option>'
        for key, item in PRESETS.items()
    )
    first = next(iter(PRESETS))
    parts.append(f"""
<details>
  <summary>Set up a local server</summary>
  <form method="post" action="/mcp-connect">
    <input type="hidden" name="session" value="{e(session.id)}">
    <label>Preset
      <select name="preset">{preset_options}</select>
    </label>
    <label>Server name<input name="name" value="{e(first)}" required></label>
    <label for="mcp-executable">Local executable</label>
    <div class="row path-row"><input id="mcp-executable" name="command" required>
      <button type="button" class="pick-mcp-executable">Browse...</button></div>
    <p class="error mcp-picker-error" role="alert"></p>
    <label>Extra arguments (TOML array)<input name="args" value="[]" required></label>
    <label>Tool timeout (seconds)<input type="number" name="timeout" value="600" min="1" max="86400" required></label>
    <p>Review the executable and arguments before connecting. Custom servers may use the network;
       local stdio transport does not restrict their behavior. Settings are saved for reuse across sessions.</p>
    <button type="submit">Approve server startup and connect</button>
  </form>
</details>
</div>
""")
    return "\n".join(parts)


def current_round_summary(session: Session) -> str:
    if not session.iterations:
        return "No commands in the current round."
    round_number = session.iterations[-1].number
    commands = [command for command in session.pending_commands if command.iteration_number == round_number]
    if not commands:
        return "No commands in the current round."

    counts = {"succeeded": 0, "failed": 0, "could not start": 0,
              "outcome unknown": 0, "running": 0, "awaiting approval": 0}
    for command in commands:
        result = command.result
        if command.status == "running":
            counts["running"] += 1
        elif command.status == "pending":
            counts["awaiting approval"] += 1
        elif command.status != "executed" or result is None:
            counts["outcome unknown"] += 1
        elif result.get("mcp_result", {}).get("outcomeUnknown"):
            counts["outcome unknown"] += 1
        elif result.get("started") is False:
            counts["could not start"] += 1
        elif result.get("started") is None and result["exit_code"] == -1:
            counts["outcome unknown"] += 1
        elif result["exit_code"] == 0:
            counts["succeeded"] += 1
        else:
            counts["failed"] += 1

    if counts["awaiting approval"] or counts["running"]:
        headline = "Not all commands have finished."
    elif counts["could not start"]:
        headline = "Not all commands were started."
    elif counts["outcome unknown"]:
        headline = "Not all command outcomes are known."
    else:
        headline = "All commands in this round were executed."
    breakdown = ", ".join(f"{count} {label}" for label, count in counts.items() if count)
    return f"{headline} {len(commands)} total: {breakdown}."


class Handler(BaseHTTPRequestHandler):
    server_version = "RelayHarness/1.0"

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))

    def send_html(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        page = layout("Relay - Local Coding Agent", body)
        data = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.end_headers()

    def send_json(self, value: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def post_values(self) -> dict[str, str]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        return {key: values[0] for key, values in urllib.parse.parse_qs(raw).items()}

    def check_host(self) -> bool:
        # Use the bound address, since the browser can supply matching foreign Host and Origin headers.
        address, port = self.server.server_address
        names = [address]
        if address.startswith("127."):
            names.append("localhost")
        allowed = [f"{name}:{port}" for name in names]
        if port == 80:
            allowed.extend(names)
        hosts = self.headers.get_all("Host", [])
        if len(hosts) == 1 and hosts[0].lower() in allowed:
            return True
        self.send_error(HTTPStatus.FORBIDDEN, "Invalid Host header.")
        return False

    def do_GET(self) -> None:
        if not self.check_host():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self.render_index()
            return
        if parsed.path == "/session":
            sid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            self.render_session(sid)
            return
        if parsed.path == "/command-status":
            sid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                session = HARNESS.load(sid)
                with HARNESS.lock:
                    commands = [
                        {"id": command.id, "status": command.status, "text": command_status_text(command)}
                        for command in session.pending_commands
                    ]
                    summary = current_round_summary(session)
                self.send_json({"commands": commands, "round_summary": summary})
            except RelayError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self.check_host():
            return
        origin = self.headers.get("Origin")
        if (origin is not None and origin != f"http://{self.headers.get('Host')}") or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.send_html('<div class="card error">Cross-origin requests are not allowed.</div>', HTTPStatus.FORBIDDEN)
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/pick-directory", "/pick-executable"):
            self.handle_pick_path(parsed.path == "/pick-executable")
            return
        values = self.post_values()
        try:
            if parsed.path == "/start":
                session = HARNESS.start(values.get("repo", ""), values.get("task", ""))
                self.send_redirect("/session?id=" + session.id)
            elif parsed.path == "/start-review":
                try:
                    session = HARNESS.start_review(
                        values.get("repo", ""),
                        values.get("base", ""),
                        values.get("target", ""),
                        checkout_confirmed=values.get("checkout_confirmed") == "yes",
                    )
                except ReviewCheckoutRequired as checkout:
                    self.render_review_checkout_confirmation(checkout)
                    return
                self.send_redirect("/session?id=" + session.id)
            elif parsed.path == "/response":
                sid = values["session"]
                session = HARNESS.load(sid)
                HARNESS.process_response(session, values.get("response", ""))
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/share-file":
                sid = values["session"]
                HARNESS.share_ignored_file(HARNESS.load(sid), values["request"])
                self.send_redirect("/session?id=" + sid)
            elif parsed.path in ("/apply", "/discard"):
                sid = values["session"]
                session = HARNESS.load(sid)
                reviewed = values.get("reviewed", "").split()
                if parsed.path == "/apply":
                    HARNESS.apply_pending_changes(session, reviewed)
                else:
                    HARNESS.discard_changes(session, reviewed)
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/rollback":
                sid = values["session"]
                session = HARNESS.load(sid)
                HARNESS.rollback(session)
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/execute":
                sid = values["session"]
                proposal_id = values["proposal"]
                session = HARNESS.load(sid)
                HARNESS.execute_command(session, proposal_id)
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/command-dismiss":
                sid = values["session"]
                proposal_id = values["proposal"]
                session = HARNESS.load(sid)
                HARNESS.dismiss_command(session, proposal_id)
                self.send_redirect("/session?id=" + sid)
            elif parsed.path in ("/mcp-connect", "/mcp-reconnect", "/mcp-disconnect", "/mcp-remove", "/mcp-start-saved", "/mcp-forget"):
                sid = values["session"]
                session = HARNESS.load(sid)
                if parsed.path == "/mcp-connect":
                    try:
                        timeout = int(values.get("timeout", "600"))
                    except ValueError as exc:
                        raise RelayError("Tool timeout must be an integer number of seconds.") from exc
                    try:
                        arguments = tomllib.loads("args = " + values.get("args", "[]"))["args"]
                    except (tomllib.TOMLDecodeError, KeyError) as exc:
                        raise RelayError(f"Extra arguments must be a TOML array: {exc}") from exc
                    HARNESS.connect_mcp(session, values["name"], values["command"], arguments,
                                        timeout, values.get("preset", "custom"), save_for_reuse=True)
                elif parsed.path == "/mcp-reconnect":
                    HARNESS.reconnect_mcp(session, values["server"])
                elif parsed.path == "/mcp-disconnect":
                    HARNESS.disconnect_mcp(session, values["server"])
                elif parsed.path == "/mcp-remove":
                    HARNESS.remove_mcp(session, values["server"])
                elif parsed.path == "/mcp-start-saved":
                    HARNESS.start_saved_mcp(session, values["server"])
                else:
                    HARNESS.forget_saved_mcp(values["server"])
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/reuse":
                sid = values["session"]
                command_index = int(values["command_index"])
                session = HARNESS.load(sid)
                if command_index < 0 or command_index >= len(session.approved_commands):
                    raise RelayError("Approved command not found.")
                approved = session.approved_commands[command_index]
                proposal = CommandProposal(
                    id=str(uuid.uuid4()),
                    command=approved["command"],
                    cwd=approved["cwd"],
                    iteration_number=session.iterations[-1].number if session.iterations else None,
                )
                session.pending_commands.append(proposal)
                HARNESS.save(session)
                self.send_redirect("/session?id=" + sid)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except (RelayError, KeyError, json.JSONDecodeError, OSError) as exc:
            back = "/session?id=" + urllib.parse.quote(values["session"]) if "session" in values else "/"
            self.send_html(f'<div class="card error"><h2>Operation failed</h2><pre>{h(exc)}</pre><p><a href="{e(back)}">Back</a></p></div>', HTTPStatus.BAD_REQUEST)

    def handle_pick_path(self, executable: bool = False) -> None:
        if self.headers.get_content_type() != "application/json":
            self.send_json({"error": "Expected a JSON request."}, HTTPStatus.BAD_REQUEST)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 65536:
                raise ValueError("Invalid request length.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("path"), str):
                raise ValueError("Expected a path string.")
            path = pick_executable(payload["path"]) if executable else pick_directory(payload["path"])
        except (ValueError, UnicodeDecodeError, RelayError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self.send_json({"path": path})

    def render_review_checkout_confirmation(self, checkout: ReviewCheckoutRequired) -> None:
        body = f"""
<div class="card">
  <h1>Confirm review checkout</h1>
  <p>Current HEAD <code>{h(checkout.head)}</code> differs from target <code>{h(checkout.target)}</code>.</p>
  <p>Relay will check out the target in detached HEAD state. Git decides whether local changes can be preserved;
     if checkout succeeds, preserved changes are included in requested file context.</p>
  <form method="post" action="/start-review">
    <input type="hidden" name="repo" value="{e(checkout.repo)}">
    <input type="hidden" name="base" value="{e(checkout.base)}">
    <input type="hidden" name="target" value="{e(checkout.target)}">
    <input type="hidden" name="checkout_confirmed" value="yes">
    <input class="primary" type="submit" value="Check out target and start review">
    <a href="/">Cancel</a>
  </form>
</div>
"""
        self.send_html(body)

    def render_index(self) -> None:
        try:
            history = HARNESS.recent_repositories()
            sid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("session", [""])[0]
            repo = history[0] if history else DEFAULT_REPO
            if sid:
                repo = HARNESS.load(sid).repo
        except (RelayError, OSError) as exc:
            self.send_html(f'<div class="card error"><h2>Could not load folders</h2><pre>{h(exc)}</pre></div>',
                           HTTPStatus.BAD_REQUEST)
            return
        history_options = '<option value="">Choose a recent folder...</option>' + "".join(
            f'<option value="{e(folder)}">{h(folder)}</option>' for folder in history
        )
        body = f"""
<div class="card">
  <h1>Relay</h1>
  <p>Local LLM coding-agent harness. No API keys or external services are used.</p>
  <form method="post" action="/start">
    <label for="recent-repo">Recent folders</label>
    <select id="recent-repo" data-repo-input="repo" {"disabled" if not history else ""}>{history_options}</select>
    <br><br>
    <label for="repo">Repository path</label>
    <div class="row path-row">
      <input id="repo" name="repo" value="{e(repo)}" required>
      <button id="browse" type="button">Browse...</button>
    </div>
    <p id="picker-error" class="error" role="alert"></p>
    <br><br>
    <label>Coding task</label>
    <textarea name="task" placeholder="Describe the change, constraints, and expected validation." required></textarea>
    <br><br>
    <input class="primary" type="submit" value="Start session">
  </form>
</div>
<div class="card">
  <h2>Review commits</h2>
  <p>Compare base and target branches or commit IDs like a GitHub pull request. Approved commands and MCP tools may modify files.</p>
  <form method="post" action="/start-review">
    <label for="recent-review-repo">Recent folders for review</label>
    <select id="recent-review-repo" data-repo-input="review-repo" {"disabled" if not history else ""}>{history_options}</select>
    <br><br>
    <label for="review-repo">Project folder for review</label>
    <div class="row path-row">
      <input id="review-repo" name="repo" value="{e(repo)}" required>
      <button id="review-browse" type="button" aria-label="Browse review repository">Browse...</button>
    </div>
    <p id="review-picker-error" class="error" role="alert"></p>
    <label for="base">Base branch or commit ID</label>
    <input id="base" name="base" required>
    <label for="target">Target branch or commit ID</label>
    <input id="target" name="target" required>
    <br><br>
    <input class="primary" type="submit" value="Start review">
  </form>
</div>
<script>
  document.querySelectorAll("select[data-repo-input]").forEach(select => {{
    select.addEventListener("change", () => {{
      if (select.value) document.getElementById(select.dataset.repoInput).value = select.value;
      select.value = "";
    }});
  }});
  function setupPicker(buttonId, inputId, errorId) {{
    const browse = document.getElementById(buttonId);
    const repo = document.getElementById(inputId);
    const pickerError = document.getElementById(errorId);
    browse.addEventListener("click", async () => {{
    browse.disabled = true;
    pickerError.textContent = "";
    try {{
      const response = await fetch("/pick-directory", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ path: repo.value }})
      }});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Folder picker failed.");
      if (result.path) repo.value = result.path;
    }} catch (error) {{
      pickerError.textContent = `Folder picker failed: ${{error.message}}`;
    }} finally {{
      browse.disabled = false;
    }}
    }});
  }}
  setupPicker("browse", "repo", "picker-error");
  setupPicker("review-browse", "review-repo", "review-picker-error");
</script>
"""
        self.send_html(body)

    def render_session(self, sid: str) -> None:
        try:
            session = HARNESS.load(sid)
        except RelayError as exc:
            self.send_html(f'<div class="card error">{h(exc)}<br><a href="/">Start new session</a></div>', HTTPStatus.NOT_FOUND)
            return
        try:
            servers_html = mcp_panel(session)
        except (RelayError, OSError) as exc:
            servers_html = f'<div class="card error"><h2>Local MCP servers</h2><p>{h(exc)}</p></div>'
        checkout_html = ""
        if session.review_target:
            status = review_checkout_status(Path(session.repo), session.review_target)
            checkout_html = (
                '<div class="card"><h2>Review execution context</h2>'
                '<p>File requests and approved commands use the current working tree. '
                'MCP servers start there, but tools may access other locations. '
                'Commands and tools can modify files and are not sandboxed.</p>'
                f'<p role="status">{h(status)}</p>'
                '<p>Ignored files, external dependencies, and later changes can also affect results. '
                'MCP servers may access other locations; Relay cannot verify what they inspect.</p></div>'
            )

        latest = session.iterations[-1] if session.iterations else None
        message_html = ""
        if latest:
            for result in latest.request_results:
                if result["type"] in ("file", "listing", "mcp_schema"):
                    label = "MCP tool schema" if result["type"] == "mcp_schema" else result["type"].capitalize()
                    notice = f' {h(result["notice"])}' if result.get("notice") else ""
                    message_html += (
                        f'<li>{h(label)}: <code>{h(result["path"])}</code> included in the follow-up.{notice}</li>'
                    )
                elif result["type"] == "error":
                    message_html += f'<li class="error">{h(result["message"])}</li>'
                elif result["type"] == "withheld":
                    message_html += f"""<li>Git-ignored file: <code>{h(result["path"])}</code>.
Its contents will stay out of this follow-up unless you approve.
<form method="post" action="/share-file">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="request" value="{e(result["id"])}">
  <button type="submit">Include this file once</button>
</form></li>"""
            for error in latest.errors:
                message_html += f'<li class="error">{h(error)}</li>'
            for action in latest.actions:
                if action.get("action") == "complete":
                    message_html += f'<li>Chatbot marked the task complete: {h(action.get("summary", ""))}</li>'
        if message_html:
            message_html = f'<div class="card"><h2>Latest response</h2><ul>{message_html}</ul></div>'
        if latest and session.review_target:
            message_html += f'<div class="card"><h2>Review response</h2><pre>{h(latest.response)}</pre></div>'

        changes_html = ""
        changes = list(session.pending_changes)
        if changes:
            changes_html = '<div class="card"><h2>Pending changes</h2>'
            for change in changes:
                changes_html += f'<h3>{h(change.type)}: {h(change.path)}</h3><pre>{h(change.preview or "(no text difference)")}</pre>'
            changes_html += """
              <form method="post" action="/apply" class="row">
                <input type="hidden" name="session" value="%s">
                <input type="hidden" name="reviewed" value="%s">
                <input class="primary" type="submit" value="Approve and apply all changes">
                <button type="submit" formaction="/discard">Discard these proposals</button>
              </form>
            """ % (e(sid), e(" ".join(change.id for change in changes)))
            changes_html += "</div>"

        commands_html = ""
        is_running = any(command.status == "running" for command in session.pending_commands)
        if session.pending_commands or latest:
            commands_html = '<div class="card"><h2>Commands</h2>'
            current_round = latest.number if latest else None
            commands_html += f'<h3>Current round{f" ({current_round})" if current_round is not None else ""}</h3>'
            commands_html += f'<p id="round-summary" role="status">{h(current_round_summary(session))}</p>'
            grouped: dict[int | None, list[CommandProposal]] = {}
            for command in session.pending_commands:
                grouped.setdefault(command.iteration_number, []).append(command)
            rounds: list[int | None] = []
            if current_round is not None:
                rounds.append(current_round)
            rounds.extend(sorted(
                (number for number in grouped if number is not None and number != current_round),
                reverse=True,
            ))
            if None in grouped:
                rounds.append(None)
            history_html: list[str] = []
            history_count = 0
            history_open = False
            for number in rounds:
                is_previous = number != current_round or number is None
                round_commands = grouped.get(number, [])
                round_html = ""
                if is_previous:
                    heading = f"Round {number} (previous)" if number is not None else "Earlier commands (round unknown)"
                    round_html = f"<h3>{h(heading)}</h3>"
                round_key = "unknown" if number is None else str(number)
                actionable_commands = [
                    command for command in round_commands
                    if command.status == "pending"
                ]
                if actionable_commands:
                    round_html += f"""
<form method="post" action="/execute" class="row command-form" data-command-round="{e(round_key)}">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="round" value="{e(round_key)}">
  <input class="primary" type="submit" value="Approve and execute all pending commands in this round ({len(actionable_commands)})" {'disabled' if is_running else ''}>
</form>
"""
                for command in round_commands:
                    round_html += f"""
<section data-command-id="{e(command.id)}" data-command-round="{e(round_key)}" data-command-status="{e(command.status)}">
<h4>{h(command.command)}</h4>
<p>{"MCP server: " + h(command.mcp_server) if command.mcp_server else "Working directory: <code>" + h(command.cwd) + "</code>"}</p>
<p class="command-status" role="status">{h(command_status_text(command))}</p>
"""
                    if command.mcp_server is not None:
                        round_html += (
                            "<p class=\"error\">This tool may execute arbitrary code or change files outside the repository. "
                            "Relay cannot preview or roll back tool side effects. Review all arguments.</p>"
                            f"<pre>{h(json.dumps(command.mcp_arguments, ensure_ascii=False, indent=2))}</pre>"
                        )
                    if command.status == "executed" and command.result:
                        result = command.result
                        if "mcp_result" in result:
                            round_html += f"<details><summary>MCP result</summary><pre>{h(json.dumps(result['mcp_result'], ensure_ascii=False, indent=2))}</pre></details>"
                        else:
                            round_html += f"""
<pre>STDOUT\n{h(result['stdout'])}\n\nSTDERR\n{h(result['stderr'])}</pre>
"""
                    elif command.status != "running":
                        round_html += f"""
<form method="post" action="/execute" class="row command-form">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="proposal" value="{e(command.id)}">
  <input class="primary" type="submit" value="{'Approve and retry' if command.status == 'interrupted' else 'Approve tool call' if command.mcp_server else 'Approve and execute'}" {'disabled' if is_running else ''}>
</form>
"""
                    if command.status not in ("running", "interrupted"):
                        round_html += f"""
<form method="post" action="/command-dismiss" class="row">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="proposal" value="{e(command.id)}">
  <button type="submit">Dismiss</button>
</form>
"""
                    round_html += "</section>"
                if is_previous:
                    history_html.append(round_html)
                    history_count += len(round_commands)
                    history_open = history_open or any(command.status != "executed" for command in round_commands)
                else:
                    commands_html += round_html
            if history_count:
                commands_html += (
                    f'<details id="command-history"{" open" if history_open else ""}>'
                    f'<summary>Previous commands ({history_count})</summary>'
                    + "".join(history_html) + "</details>"
                )
            commands_html += "</div>"

        approved_html = ""
        if session.approved_commands:
            approved_html = '<div class="card"><h2>Reuse approved commands</h2>'
            for index, approved in enumerate(session.approved_commands):
                approved_html += f"""
<form method="post" action="/reuse" class="row">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="command_index" value="{index}">
  <code>{h(approved["command"])}</code>
  <code>{h(approved["cwd"])}</code>
  <input type="submit" value="Queue again">
</form>
"""
            approved_html += "</div>"

        files_html = ", ".join(h(path) for path in session.modified_files) if session.modified_files else "(none)"
        rollback_html = ""
        if session.modified_files or session.snapshots:
            rollback_html = f"""
<form method="post" action="/rollback" onsubmit="return confirm('Restore all files changed by this session to their pre-change contents?');">
  <input type="hidden" name="session" value="{e(sid)}">
  <button class="danger" type="submit">Rollback applied changes</button>
</form>
"""

        next_step = next_step_for(session)

        prompt_label = "Initial prompt" if not latest else "Follow-up message"
        prompt_html = f"""
<div class="card">
  <h2>{prompt_label}</h2>
  <p>{"Includes the commit diff and review instructions." if not latest and session.review_target else "Includes the task, repository structure, and response format." if not latest else "Contains only new results and status since the latest chatbot response."}</p>
  <div class="row">
    <button id="copy-prompt" class="primary" type="button" {'disabled' if is_running else ''}>Copy {prompt_label.lower()}</button>
    <span id="copy-status" role="status" aria-live="polite"></span>
  </div>
  <details>
    <summary>Preview {prompt_label.lower()}</summary>
    <textarea id="prompt" class="prompt" aria-label="{prompt_label}" readonly>{e(session.prompt)}</textarea>
  </details>
</div>
""" if session.prompt else ""

        body = f"""
<div class="row"><h1>Relay session</h1><a href="/?session={e(urllib.parse.quote(session.id))}">New session</a></div>
<div class="grid">
  <div>
    <div class="card">
      <h2>Session</h2>
      <p><strong>Repository:</strong> <code>{h(session.repo)}</code></p>
      {f'<p><strong>Merge base:</strong> <code>{h(session.review_base)}</code><br><strong>Target:</strong> <code>{h(session.review_target)}</code></p>' if session.review_target else ''}
      <p><strong>Iterations:</strong> {len(session.iterations)}</p>
      <p><strong>Modified files:</strong> {files_html}</p>
      {f'<details><summary>Task</summary><pre>{h(session.task)}</pre></details>' if not session.review_target else ''}
      {rollback_html}
    </div>
    <div id="review-checkout">{checkout_html}</div>
    <div id="approved-commands">{approved_html}</div>
    <div id="mcp-panel">{servers_html}</div>
  </div>
  <div>
    <div id="next-step" class="card next-step"><h2>Next step</h2><p>{h(next_step)}</p></div>
    {message_html}
    {changes_html}
    <p id="command-action-error" class="error" role="alert"></p>
    <p id="command-refresh-error" class="error" role="alert"></p>
    <div id="commands-panel" data-session="{e(sid)}">{commands_html}</div>
    <div id="prompt-panel">{prompt_html}</div>
    <div class="card">
      <h2>Paste chatbot response</h2>
      <form method="post" action="/response">
        <input type="hidden" name="session" value="{e(sid)}">
        <textarea name="response" placeholder="Paste the complete response, including JSON action blocks." required></textarea>
        <br><br>
        <input id="process-response" class="primary" type="submit" value="Process response" {'disabled' if is_running else ''}>
      </form>
    </div>
  </div>
</div>
<script>
  function updatePreset(form, resetName) {{
    const select = form.elements.preset;
    if (resetName && form.elements.name.value === (select.dataset.previousName || "")) {{
      form.elements.name.value = select.value;
    }}
    select.dataset.previousName = select.value;
  }}
  function initializePresetForms() {{
    document.querySelectorAll('form[action="/mcp-connect"]').forEach(form => updatePreset(form, false));
  }}
  document.addEventListener("change", (event) => {{
    if (event.target.matches('form[action="/mcp-connect"] select[name="preset"]')) {{
      updatePreset(event.target.form, true);
    }}
  }});
  initializePresetForms();

  document.addEventListener("click", async (event) => {{
    if (!event.target.matches(".pick-mcp-executable")) return;
    const form = event.target.closest("form");
    const input = form.elements.command;
    const error = form.querySelector(".mcp-picker-error");
    event.target.disabled = true;
    error.textContent = "";
    try {{
      const response = await fetch("/pick-executable", {{
        method: "POST", headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ path: input.value }})
      }});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "File picker failed.");
      if (result.path) input.value = result.path;
    }} catch (failure) {{
      error.textContent = "File picker failed: " + failure.message;
    }} finally {{
      event.target.disabled = false;
    }}
  }});

  document.addEventListener("click", async (event) => {{
    if (event.target.id !== "copy-prompt") return;
    const promptText = document.getElementById("prompt");
    const copyStatus = document.getElementById("copy-status");
    try {{
      await navigator.clipboard.writeText(promptText.value);
      copyStatus.textContent = "Copied. Paste it into the same chatbot conversation.";
      copyStatus.className = "success";
    }} catch (error) {{
      promptText.parentElement.open = true;
      promptText.focus();
      promptText.select();
      copyStatus.textContent = "Could not copy. The message is selected for manual copying.";
      copyStatus.className = "error";
    }}
  }});

  const commandPanel = document.getElementById("commands-panel");
  const sessionId = commandPanel.dataset.session;
  const refreshError = document.getElementById("command-refresh-error");
  const actionError = document.getElementById("command-action-error");
  let submitting = false;
  let timer = null;

  async function refreshCommandStatus() {{
    try {{
      const response = await fetch("/command-status?id=" + encodeURIComponent(sessionId), {{cache: "no-store"}});
      if (!response.ok) throw new Error("Status request failed (" + response.status + ").");
      const data = await response.json();
      refreshError.textContent = "";
      const roundSummary = document.getElementById("round-summary");
      if (roundSummary) roundSummary.textContent = data.round_summary;
      let running = false;
      for (const command of data.commands) {{
        const section = Array.from(commandPanel.querySelectorAll("[data-command-id]"))
          .find(item => item.dataset.commandId === command.id);
        if (!section) continue;
        if (command.status === "running") {{
          running = true;
          section.querySelector(".command-status").textContent = command.text;
          section.dataset.commandStatus = command.status;
        }}
      }}
      if (!running && !submitting) {{
        const page = await fetch("/session?id=" + encodeURIComponent(sessionId), {{cache: "no-store"}});
        if (!page.ok) throw new Error("Could not refresh command results (" + page.status + ").");
        const updated = new DOMParser().parseFromString(await page.text(), "text/html");
        const disclosures = ["#prompt-panel details", "#command-history"];
        const openStates = disclosures.map(selector => document.querySelector(selector)?.open);
        for (const id of ["commands-panel", "approved-commands", "next-step", "prompt-panel", "mcp-panel", "review-checkout"]) {{
          document.getElementById(id).innerHTML = updated.getElementById(id).innerHTML;
        }}
        initializePresetForms();
        disclosures.forEach((selector, index) => {{
          const details = document.querySelector(selector);
          if (details && openStates[index] !== undefined) details.open = openStates[index];
        }});
        document.getElementById("process-response").disabled = false;
        clearInterval(timer);
        timer = null;
      }}
    }} catch (error) {{
      refreshError.textContent = "Could not refresh command status: " + error.message + ". Retrying; do not rerun until the status is known.";
    }}
  }}

  function startPolling() {{
    if (!timer) timer = setInterval(refreshCommandStatus, 1000);
  }}

  document.addEventListener("submit", async (event) => {{
    const form = event.target;
    if (!form.matches(".command-form")) return;
    event.preventDefault();
    if (submitting) return;
    submitting = true;
    refreshError.textContent = "";
    actionError.textContent = "";
    const commandSection = form.closest("[data-command-id]");
    if (commandSection) {{
      commandSection.querySelector(".command-status").textContent = "Starting command...";
    }} else {{
      commandPanel.querySelectorAll("[data-command-id]").forEach(section => {{
        if (section.dataset.commandRound === form.dataset.commandRound
            && section.dataset.commandStatus === "pending") {{
          section.querySelector(".command-status").textContent = "Queued for execution...";
        }}
      }});
    }}
    commandPanel.querySelectorAll('input[type="submit"]').forEach(button => button.disabled = true);
    document.getElementById("process-response").disabled = true;
    const copy = document.getElementById("copy-prompt");
    if (copy) copy.disabled = true;
    document.querySelector("#next-step p").textContent = "Starting command. Wait for it to finish before sending the follow-up.";
    startPolling();
    try {{
      const forms = form.dataset.commandRound
        ? Array.from(commandPanel.querySelectorAll("[data-command-id]"))
            .filter(section => section.dataset.commandRound === form.dataset.commandRound
              && section.dataset.commandStatus === "pending")
            .map(section => section.querySelector("form.command-form"))
            .filter(Boolean)
        : [form];
      for (const commandForm of forms) {{
        const response = await fetch(commandForm.action, {{method: "POST", body: new URLSearchParams(new FormData(commandForm))}});
        if (!response.ok) {{
          const page = new DOMParser().parseFromString(await response.text(), "text/html");
          throw new Error(page.querySelector(".error pre")?.textContent || "Could not execute command.");
        }}
      }}
    }} catch (error) {{
      actionError.textContent = "Command request failed: " + error.message + ". Check its status before retrying.";
    }} finally {{
      submitting = false;
      await refreshCommandStatus();
    }}
  }});

  if (commandPanel.querySelector('[data-command-status="running"]')) startPolling();
</script>
"""
        self.send_html(body)


def main() -> None:
    host = os.environ.get("RELAY_HOST", "127.0.0.1")
    port = int(os.environ.get("RELAY_PORT", "8765"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Relay is running at http://{host}:{port}")
    print(f"State directory: {STATE_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        HARNESS.close()


if __name__ == "__main__":
    main()
