# Relay

Relay is a lightweight, local-only coding-agent harness for manually using an existing web-based chatbot without API access.

## Requirements

- Windows 11 or another supported desktop OS
- Python 3.11+
- Git on `PATH`
- No third-party Python packages

## Run

```powershell
python app.py
```

Open `http://127.0.0.1:8765`. Set `RELAY_HOST`, `RELAY_PORT`, and `RELAY_STATE_DIR` to change environment settings.

## Workflow

1. Enter a repository path or use **Browse...** to select a folder, then enter a coding task.
2. Use **Copy initial prompt** to send the task to the chatbot.
3. Paste the chatbot response back into Relay.
4. Relay executes file/directory requests and queues changes or commands.
5. Review diffs and approve changes before they are applied.
6. Review commands and working directories, then approve execution. Relay shows
   commands grouped by round and summarizes the current round, including
   whether all commands ran. Output appears when each command ends.
7. Copy the follow-up message into the same chatbot conversation. It includes
   only new requested files, listings, command results, and change status—not
   the original instructions or earlier responses.

The session page shows the next step and summaries of requested files. Expand
the message preview if you want to inspect the full text before copying it.
Continue in the same chatbot conversation so it retains the earlier context.

Relay never commits or pushes. Session state is stored outside the repository.

The folder picker opens on the computer running Relay and requires Python's
`tkinter` and a graphical desktop. Manual path entry remains available.
Commands saved before round tracking was introduced appear under **Earlier
commands (round unknown)** rather than being assigned a guessed round.

## Response protocol

Return one or more actions in a fenced JSON block:

```json
{"action":"request_files","paths":["src/app.py"]}
```

Supported actions:

- `request_files`: `paths`
- `request_listing`: `path`
- `replace_file`: `path`, `content`
- `apply_diff`: `path`, `diff`
- `run_command`: `command`, `cwd`
- `complete`: `summary`
