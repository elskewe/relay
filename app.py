from __future__ import annotations

import html
import json
import os
import sys
import tempfile
import urllib.parse
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from relay_harness import CommandProposal, Harness, RelayError


DEFAULT_REPO = str(Path.cwd())
STATE_DIR = Path(os.environ.get("RELAY_STATE_DIR", Path(tempfile.gettempdir()) / "relay-harness"))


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
    .grid {{ display:grid; grid-template-columns:minmax(260px,360px) 1fr; gap:16px }}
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
    .error {{ color:var(--danger) }}
    .success {{ color:var(--ok) }}
    code {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace }}
    table {{ border-collapse:collapse; width:100% }} th,td {{ border-bottom:1px solid var(--border); text-align:left; padding:8px }}
  </style>
</head>
<body><main>{body}</main></body>
</html>"""


HARNESS = Harness(STATE_DIR)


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

    def send_json(self, value: dict[str, str], status: HTTPStatus = HTTPStatus.OK) -> None:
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

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self.render_index()
            return
        if parsed.path == "/session":
            sid = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            self.render_session(sid)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/pick-directory":
            self.handle_pick_directory()
            return
        values = self.post_values()
        try:
            if parsed.path == "/start":
                session = HARNESS.start(values.get("repo", ""), values.get("task", ""))
                self.send_redirect("/session?id=" + session.id)
            elif parsed.path == "/response":
                sid = values["session"]
                session = HARNESS.load(sid)
                messages = HARNESS.process_response(session, values.get("response", ""))
                session.last_messages = messages  # type: ignore[attr-defined]
                HARNESS.save(session)
                self.send_redirect("/session?id=" + sid)
            elif parsed.path == "/apply":
                sid = values["session"]
                session = HARNESS.load(sid)
                HARNESS.apply_pending_changes(session)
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
                )
                session.pending_commands.append(proposal)
                HARNESS.save(session)
                self.send_redirect("/session?id=" + sid)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except (RelayError, KeyError, json.JSONDecodeError) as exc:
            self.send_html(f'<div class="card error"><h2>Operation failed</h2><pre>{h(exc)}</pre><p><a href="/">Back</a></p></div>', HTTPStatus.BAD_REQUEST)

    def handle_pick_directory(self) -> None:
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
            path = pick_directory(payload["path"])
        except (ValueError, UnicodeDecodeError, RelayError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self.send_json({"path": path})

    def render_index(self) -> None:
        body = f"""
<div class="card">
  <h1>Relay</h1>
  <p>Local LLM coding-agent harness. No API keys or external services are used.</p>
  <form method="post" action="/start">
    <label for="repo">Repository path</label>
    <div class="row path-row">
      <input id="repo" name="repo" value="{e(DEFAULT_REPO)}" required>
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
<script>
  const browse = document.getElementById("browse");
  const repo = document.getElementById("repo");
  const pickerError = document.getElementById("picker-error");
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
</script>
"""
        self.send_html(body)

    def render_session(self, sid: str) -> None:
        try:
            session = HARNESS.load(sid)
        except RelayError as exc:
            self.send_html(f'<div class="card error">{h(exc)}<br><a href="/">Start new session</a></div>', HTTPStatus.NOT_FOUND)
            return

        messages = getattr(session, "last_messages", [])
        message_html = ""
        for message in messages:
            if message["type"] == "file":
                message_html += f'<div class="card"><h3>File requested: {h(message["path"])}</h3><pre>{h(message["content"])}</pre></div>'
            elif message["type"] == "listing":
                message_html += f'<div class="card"><h3>Listing: {h(message["path"])}</h3><pre>{h(message["content"])}</pre></div>'
            elif message["type"] == "change":
                message_html += f'<div class="card"><h3>Change queued: {h(message["change"]["path"])}</h3></div>'
            elif message["type"] == "command":
                message_html += f'<div class="card"><h3>Command queued</h3><pre>{h(message["command"]["command"])}</pre></div>'
            elif message["type"] == "complete":
                message_html += f'<div class="card success"><h3>LLM marked task complete</h3>{h(message["summary"])}</div>'
            elif message["type"] == "error":
                message_html += f'<div class="card error"><h3>Action error</h3><pre>{h(message["message"])}</pre></div>'

        changes_html = ""
        if session.pending_changes:
            changes_html = '<div class="card"><h2>Pending changes</h2>'
            for change in session.pending_changes:
                changes_html += f'<h3>{h(change.path)}</h3><pre>{h(change.preview or "(no preview)")}</pre>'
            changes_html += """
              <form method="post" action="/apply" class="row">
                <input type="hidden" name="session" value="%s">
                <input class="primary" type="submit" value="Approve and apply all changes">
              </form>
            """ % e(sid)
            changes_html += "</div>"

        commands_html = ""
        if session.pending_commands:
            commands_html = '<div class="card"><h2>Commands</h2>'
            for command in session.pending_commands:
                if command.status == "executed" and command.result:
                    result = command.result
                    commands_html += f"""
<h3>{h(command.command)}</h3>
<p>Working directory: <code>{h(command.cwd)}</code> | Exit code: {result['exit_code']} | Duration: {result['duration_seconds']}s</p>
<pre>STDOUT\n{h(result['stdout'])}\n\nSTDERR\n{h(result['stderr'])}</pre>
"""
                else:
                    commands_html += f"""
<h3>{h(command.command)}</h3>
<p>Working directory: <code>{h(command.cwd)}</code></p>
<form method="post" action="/execute" class="row">
  <input type="hidden" name="session" value="{e(sid)}">
  <input type="hidden" name="proposal" value="{e(command.id)}">
  <input class="primary" type="submit" value="Approve and execute">
</form>
"""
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

        body = f"""
<div class="row"><h1>Relay session</h1><a href="/">New session</a></div>
<div class="grid">
  <div>
    <div class="card">
      <h2>Task</h2>
      <pre>{h(session.task)}</pre>
      <p><strong>Repository:</strong> <code>{h(session.repo)}</code></p>
      <p><strong>Iterations:</strong> {len(session.iterations)}</p>
      <p><strong>Modified files:</strong> {files_html}</p>
      {rollback_html}
    </div>
    {changes_html}
    {commands_html}
    {approved_html}
  </div>
  <div>
    <div class="card">
      <h2>Prompt to copy into chatbot</h2>
      <textarea id="prompt" class="prompt" readonly>{e(session.prompt)}</textarea>
      <div class="row">
        <button id="copy-prompt" type="button">Copy prompt</button>
        <span id="copy-status" role="status" aria-live="polite"></span>
      </div>
    </div>
    <div class="card">
      <h2>Paste chatbot response</h2>
      <form method="post" action="/response">
        <input type="hidden" name="session" value="{e(sid)}">
        <textarea name="response" placeholder="Paste the complete response, including JSON action blocks." required></textarea>
        <br><br>
        <input class="primary" type="submit" value="Process response">
      </form>
    </div>
    {message_html}
  </div>
</div>
<script>
  const promptText = document.getElementById("prompt");
  const copyStatus = document.getElementById("copy-status");
  document.getElementById("copy-prompt").addEventListener("click", async () => {{
    try {{
      await navigator.clipboard.writeText(promptText.value);
      copyStatus.textContent = "Prompt copied.";
      copyStatus.className = "success";
    }} catch (error) {{
      promptText.focus();
      promptText.select();
      copyStatus.textContent = "Could not copy. The prompt is selected for manual copying.";
      copyStatus.className = "error";
    }}
  }});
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


if __name__ == "__main__":
    main()
