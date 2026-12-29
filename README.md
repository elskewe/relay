# Relay

Relay is a lightweight, local-only coding-agent harness for manually using an existing web-based chatbot without API access.

## Requirements

- Windows 11 or another supported desktop OS
- Python 3.11+
- Git on `PATH`
- No third-party Python packages for the base harness; MCP support is optional.

## Run

```powershell
python app.py
```

Open `http://127.0.0.1:8765`.
`RELAY_PORT` changes the port.
Keep `RELAY_HOST` on loopback; the web UI has no login.

### Saved sessions

Sessions contain file contents and command output in plain text.
On Windows, they live in `%LOCALAPPDATA%\Relay\sessions` under your profile.
On other systems, the directory is `$XDG_STATE_HOME/relay` (default `~/.local/state/relay`).
Set `RELAY_STATE_DIR` to use a different private directory; on Unix it must belong to you and have owner-only permissions.

## Workflow

1. Choose a repository from **Recent folders**, enter a path, or use **Browse...**, then enter a coding task.
2. Use **Copy initial prompt** to send the task to the chatbot.
3. Paste the chatbot response back into Relay.
4. Relay handles file requests automatically but asks before including a Git-ignored file in the next message.
5. Review diffs and approve changes before they are applied.
   If applying a batch stops with an error, check `git status` before retrying: earlier changes in the batch may already be on disk.
6. Review commands and working directories, then approve execution.
   Relay shows commands grouped by round and summarizes the current round, including whether all commands ran.
   Output appears when each command ends.
7. Copy the follow-up message into the same chatbot conversation.
   It includes only new requested files, listings, command results, and change status—not the original instructions or earlier responses.

The session page shows the next step and summaries of requested files.
Expand the message preview if you want to inspect the full text before copying it.
Continue in the same chatbot conversation so it retains the earlier context.

Relay does not commit or push on its own.
Approved commands and tools run with your permissions and can read files that Relay's file requests would withhold.

The folder picker opens on the computer running Relay and requires Python's `tkinter` and a graphical desktop.

### Review commits

Enter base and target branch names or commit IDs under **Review commits**.
When branches are used, the diff starts at their newest common ancestor, like a GitHub pull request.
If the target differs from the current `HEAD`, Relay asks before checking it out in detached `HEAD` state.
Git stops the checkout if it would overwrite an ignored file.
Git decides whether other local changes can be preserved; preserved changes are included in requested file context.
File requests, approved commands, and MCP servers use the current working tree; MCP tools may access other locations.
Diffs over 2 MB are rejected; binary changes and submodule contents cannot be reviewed as text.

## Response protocol

Return actions in a fenced JSON block as one object or an array of objects:

```json
[
  {"action":"request_files","paths":["src/app.py"]},
  {"action":"request_listing","path":"src"}
]
```

For compatibility, consecutive JSON objects separated by whitespace in a single fenced block are also accepted.
Malformed batches are rejected without processing any of their actions.

Supported actions:

- `request_files`: `paths`, optional `start_line` and `end_line` (1-based, inclusive).
  Responses are capped at 10,000 characters per file (`FILE_MAX_CONTENT_LENGTH` in `relay_harness.py`) with a truncation notice; request narrower ranges to read more.
  Truncation preserves whole lines unless the first requested line alone exceeds the limit.
- `request_listing`: `path`, optional `recursive` (`true` lists every file below `path`, capped at 1000 entries)
- `search_files`: literal `query`, optional directory `path` and repository-relative `glob` (case-insensitive)
- `replace_file`: `path`, `content`; optionally replace a line range instead of the whole file
  using `start_line` and `end_line` (1-based, inclusive).
- `apply_diff`: `path`, `diff` (one file per diff; for small files, `replace_file` is often simpler)
- `delete_file`: `path` (proposes removing a tracked file; requires approval before applying)
- `move_file`: `path`, `destination` (proposes renaming a file; requires approval before applying)
- `run_command`: `command`, `cwd`
- `complete`: `summary`

## Local MCP servers (optional)

Install MCP support in the Python environment you use to run Relay:

```powershell
python -m pip install -r requirements-mcp.txt
python app.py
```

In a session, expand **Local MCP servers > Set up a local server**:

1. Choose **MATLAB** or **Custom stdio server**.
2. Enter a name and choose the trusted local server executable using **Browse...** or enter its path.
   Extra arguments are a TOML array of strings, not a shell command.
3. Review the settings and click **Approve server startup and connect**.
4. Copy the updated initial prompt or follow-up into the chatbot.
   It contains the tool names with abbreviated descriptions (first sentence, up to 160 characters) and explains how to request schemas,
   which include the full descriptions.

Relay saves these settings in `mcp-servers.toml` under `%APPDATA%\Relay` on Windows or the user configuration directory on other platforms.
If `RELAY_STATE_DIR` is set, the settings are saved there instead.
In any new session, click **Start** for the saved server; no paths need to be entered again.
The repository-dependent preset arguments use the new session's repository.
Servers do **not** start automatically.
Relay keeps each stdio connection alive across rounds; after restarting Relay, use **Reconnect** in an existing session.

To change settings, disconnect and remove the server from the current session, forget its saved settings, then set it up again.
Existing configurations created before reusable settings remain available in their original sessions but must be set up once more to be reusable across sessions.
Built-in presets are defined in [mcp_presets.toml](mcp_presets.toml).
Server stderr and connection diagnostics go to Relay's terminal.

The chatbot can request selected tool schemas without running tools:

```json
{"action":"request_mcp_tools","server":"matlab","tools":["run_matlab_test_file"]}
```

It can then propose a call:

```json
{"action":"call_mcp_tool","server":"matlab","tool":"run_matlab_test_file","arguments":{"script_path":"C:\\Projects\\MyProject\\tests\\testExample.m"}}
```

Relay validates the arguments against the tool's input schema, displays them, and requires **Approve tool call** before executing.
Tool calls share the command running-state UI and round summary; their text, structured content, and other content blocks are preserved in the result and the next follow-up.
Only the latest round's results are included, not the entire tool catalog on every turn.
Binary/image content is retained as MCP data; a text-only chatbot may not be able to interpret those blocks.

### MATLAB setup

Download the Windows executable from the official [MATLAB MCP Server releases](https://github.com/matlab/matlab-mcp-server/releases).
MATLAB R2021a+ and an appropriate MATLAB license are required.
Install MATLAB on the execution computer.
If needed, specify its installation folder in **Extra arguments**, using a TOML literal string:

```toml
['--matlab-root=C:\Program Files\MATLAB\R2026a']
```

The MATLAB preset appends `--disable-telemetry=true`, and `--initial-working-folder=<repository>`.
These settings cannot be overridden through the extra arguments field.
MATLAB starts lazily on the first tool call by default.
Follow the [MathWorks licensing and usage requirements](https://github.com/matlab/matlab-mcp-server#licensing-and-usage): the server must not be shared by multiple users.

### Simulink Agentic Toolkit setup

The [Simulink Agentic Toolkit](https://github.com/matlab/simulink-agentic-toolkit) adds dedicated tools for reading, editing, checking, and simulating Simulink models to the MATLAB MCP server.
It requires MATLAB R2023a or later, Simulink, and an appropriate license.

1. Download the Windows [Agentic Toolkit Installer](https://github.com/matlab/agentic-toolkit-installer/releases/latest) and run it in PowerShell, replacing the example MATLAB path with your installation:

   ```powershell
   .\agentic-toolkit-installer.exe install --skip-configure --matlab-root "C:\Program Files\MATLAB\R2026a"
   .\agentic-toolkit-installer.exe status
   ```

   Note the `Storage:` path reported by `status`. The installer installs the toolkit and MATLAB MCP server; `--skip-configure` avoids configuring a separate coding agent.
2. In Relay, set up a local server with the **MATLAB** preset. Set **Executable** to `bin\matlab-mcp-server.exe` under the reported storage folder.
3. Add the toolkit extension and MATLAB installation to **Extra arguments** as a TOML array. Replace the example paths with your actual storage and MATLAB paths; use absolute paths rather than `%APPDATA%`:

   ```toml
   ['--matlab-root=C:\Program Files\MATLAB\R2026a', '--extension-file=C:\Users\YOURNAME\AppData\Roaming\MathWorks\Agentic Toolkits\v1\toolkits\simulink-agentic-toolkit\tools\tools.json']
   ```

   Relay's MATLAB preset still adds its telemetry and working-folder arguments.
4. Approve the connection. The updated prompt should list tools such as `model_overview`, `model_read`, and `model_edit`. To verify, run `satk_doctor` in MATLAB and ask the chatbot to describe a model using `model_overview` before requesting edits.

The toolkit's agent skills are separate from its MCP tools; Relay passes available tool descriptions to the chatbot but does not automatically load those skills.
See the [toolkit manual setup guide](https://github.com/matlab/simulink-agentic-toolkit/blob/main/Manual-Coding-Agent-Setup.md) for installing skills and further configuration.
As with other MCP calls, approval does not sandbox model changes or make them reversible; see [MCP behavior and limitations](#mcp-behavior-and-limitations).

### MCP behavior and limitations

MCP servers run with your permissions.
Approval is required for every tool call, but it does not sandbox the server: tools can affect files, run commands, or use the network outside the repository.
Relay cannot preview or roll back those effects.
A timeout may leave the result unknown; Relay does not retry automatically.

Only local stdio transport and tools are supported.
Remote HTTP servers, resources, prompts, server-requested LLM sampling, and external JSON schema references are not implemented.
Browser requests from other origins are rejected, including server startup and tool approval requests.

## Tests

```powershell
python -m unittest discover -s tests -v
```

MCP integration tests use a local fixture server, not MATLAB.
They run when the optional dependencies are installed; otherwise they are explicitly skipped.
The browser test is optional; to enable it, install `requirements-test.txt` and run `python -m playwright install chromium`.
