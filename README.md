# Jarvoss Computer

Jarvoss Computer uses an outbound HTTPS connection to the private Jarvoss Cloud workspace. Third-party desktop applications stay independently installed. This checkout reuses the spreadsheet adapter in `apps/office-suite`. Keep the existing suite licence and notice with that adapter if distributing it.

## Start

1. In Jarvoss Cloud, open Connections, select the allowed computer actions, and choose **Connect this computer**.
2. Start the controller with Python 3.11 or later. For spreadsheet support, the Python interpreter also needs the suite's `openpyxl` dependency.
3. Enter the pairing credential at the prompt. Keep the process running while you want Jarvoss to access your approved folder.

```sh
python apps/computer/jarvoss_computer.py https://jarvoss.example /path/to/approved-folder --allow-app gimp
```

Repeat `--allow-app` to approve additional installed applications. Discovery checks fixed installation paths for GIMP, Inkscape, Blender and LibreOffice on Linux and macOS, and LibreOffice on Windows. File types are restricted by the application adapter. Launch receipts report the process status or exit code. The controller accepts relative paths scoped to the folder you select. Text operations support UTF-8 `.txt` and `.csv` files. Text creation is exclusive and returns a readback receipt. Spreadsheet edits preserve backups and reopen the saved workbook.

## Capability and dispatch contract

Through Jarvoss's authenticated MCP gateway, use `list_connections` to discover the workspace's approved tools and `run_task` or `ask_jarvoss` to use them. For a typed workflow, use the paired computer's account identifier in `with.app`.

| Capability | Arguments | Human approval |
| --- | --- | --- |
| `computer.list_apps` | None | No |
| `computer.get_status` | None | No |
| `computer.list_files` | None | No |
| `computer.read_file` | `file` | No |
| `computer.launch_app` | `application` | Yes |
| `computer.open_file` | `application`, `file` | Yes |
| `computer.write_file` | `file`, `text` | Yes |
| `computer.capture_screen` | optional `region` (`x`, `y`, `width`, `height`, at most 1920x1080) | Yes |
| `computer.send_input` | `actions`: up to 10 of `click` (`x`, `y`, optional `button`), `type` (`text`, up to 200 printable characters) or `key` (enter, tab, escape, backspace, arrows, ctrl+a/c/v/s/z) | Yes |
| `computer.list_editors` | None | No |
| `computer.call_editor` | `application` (an editor id such as `gridcraft`), `tool`, `arguments` | Yes |
| `apps.read_tool` with `inspect_workbook` | `file`, optional `sheet`, optional `range` | No |
| `apps.call_tool` with `edit_workbook` | `file`, optional `sheet`, `changes` | Yes |

The controller uses `POST /api/connections/computer` with its pairing credential as a bearer token. A poll advertises installed, locally approved application IDs and can atomically claim one waiting job. The job carries its run and step IDs, tool name and validated arguments. The controller posts a receipt with those same IDs. Jarvoss records the outcome in the original run. A device that loses its connection before taking a job can pick it up after reconnecting. An already claimed job stays held until its receipt arrives or its deadline passes. Disconnect the computer in Connections to revoke its credential.

The extracted private controller bundle has also completed approved workflow and one-off workbook edits, readback and revocation on macOS arm64 over local HTTPS. The operation boundary resolves the approved folder to its canonical path, including macOS temporary-folder aliases. This does not establish macOS screen/input acceptance or a native installer; those require separate OS-permission and distribution checks.

The controller runs as the current OS user and provides no general shell interface or inbound network listener. Screen capture and keyboard or mouse input are off unless you start the controller with `--allow-screen` and `--allow-input`, and the workspace must also have approved those actions on the connection. Every use needs a person's approval. A capture is saved as `capture-<time>.png` inside your approved folder (pixels are never uploaded) and the receipt carries its size and SHA-256 so a later step can verify it. Input is validated in full before any of it is performed, clicks must land on the screen, and no shell commands or other key chords are accepted. Linux uses `xdotool` and ImageMagick `import` and was tested on an Xvfb display. The macOS (`screencapture`, `osascript`) and Windows (PowerShell) backends are implemented but **not yet run on those systems**; they also need the OS screen-recording and accessibility permissions. Run the supplied source only from a trusted checkout. Public distribution and installer packaging require a licence and security review of the components shipped.

## Native editors

Start the controller with `--allow-editor <id>` (repeat per editor; ids: wordcraft, gridcraft, deckcraft, pdfcraft, photocraft, filmcraft, vectorcraft, lightcraft, effectcraft, designcraft) and configure each editor's MCP program with `<ID>_MCP_COMMAND` and `<ID>_MCP_ARGS` (Jarvoss Desktop does both). `list_editors` performs a real MCP handshake (initialize, tools list) and reports configured, trusted and handshake status per editor, so an editor that only exists as a file is never reported as working; only editors that answered are advertised to Jarvoss. `call_editor` runs one tool of an approved editor with its working folder set to the approved folder. It refuses a program that other users could replace (group- or world-writable, or in a world-writable folder), a tool the editor does not list, and any argument naming a place outside the folder (absolute, `~`, drive, `file:`, backslash or `..`). The receipt lists every file the call created or modified with its size and SHA-256, for an independent readback. The editor is a separate program running as you: the folder check covers the arguments Jarvoss passes, not what the editor itself does with its own file access.

## Private bundle and Linux background service

From the private checkout, build a source ZIP with `python3 apps/computer/package.py jarvoss-computer.zip`. The ZIP contains the controller, workbook adapter, licence and notices. It includes no Cloud source, pairing data, or third-party editor binaries. Use it for private testing pending redistribution review.

On a Linux desktop using systemd user sessions, extract the ZIP under `~/.local/share/jarvoss-computer`. Use Python and openpyxl installed for your distribution or set the unit's `ExecStart` to your preferred Python interpreter with openpyxl. Set the following in `~/.config/jarvoss-computer/settings`:

```ini
JARVOSS_COMPUTER_URL=https://jarvoss.example
JARVOSS_COMPUTER_FOLDER="/absolute/path/to/folder"
JARVOSS_COMPUTER_APP_OPTIONS="--allow-app gimp"
```

Save the pairing token in `~/.config/jarvoss-computer/pairing` with permissions `0600`. Copy `jarvoss-computer.service` to `~/.config/systemd/user/`, then run `systemctl --user daemon-reload` and `systemctl --user enable --now jarvoss-computer.service`. Availability is visible in Connections. After revocation, replace the credential and restart the service to pair again.

For direct execution, `--credential-file` accepts the same private token file. Leave that option out to enter the token interactively.

## Freefall desktop control and the authorized window

**Freefall backend.** `--allow-freefall-app APP` lets approved tasks control that one application through Freefall's own `freefall mcp` program (set `FREEFALL_MCP_COMMAND` and `FREEFALL_MCP_ARGS`; the exercised revision is in `FREEFALL_PIN`). Each control call needs the person's approval and an authorization naming one application that expires within an hour, and the runner enforces an allow-list of tools and modes (`dry-run`, `background`, `guide`; `drive` only with `--allow-freefall-drive`), a call budget, and a stop that is never blocked. A frame Freefall returns is reduced to a size and digest and is never saved or sent on. **The application is checked against Freefall, not against the request.** Before every control call except stop, the runner calls Freefall's `observe` and refuses unless Freefall's own live session reports `target_app` equal to the authorized application and `capture` of `app` (only that application's windows). A session bound to another application, or to the whole screen, is refused before anything is sent. Run Freefall's client bound to the application and kept alive: `freefall-linux --private APP --mode background --hold --seconds N` (the pinned revision adds `--hold`; without it the client exits after one task).

**Tasks are non-blocking, watched, and hold their workflow step open.** `run_task` starts the task in Freefall and the runner stays free (it polls every second while a task runs), but it does **not** report the step finished: the step's receipt is held back until the task reaches a terminal outcome, so a workflow never continues past an unfinished task. A watchdog thread checks every second that (1) the authorization has not expired, (2) Freefall's own session is still bound to the same application and captures only its windows, and (3) the task's state. Anything that stops being true orders Freefall's own `stop`, and **the task stays supervised in a `stopping` state, retried every second, until Freefall confirms the stop**; an unconfirmed stop never removes a task from supervision. Jarvoss can also stop it: the runner reports the runs it is controlling in each poll, and the reply names runs that were cancelled or failed (`freefall_stop: [run ids]`), or says `freefall_stop: true` when `call_freefall` was removed from this computer's permissions; a rejected pairing (HTTP 401/403) keeps ordering the stop until Freefall confirms every one, and only then does the runner exit. On start the runner stops any task an earlier run of this program left behind. The held receipt is `verified` only for a task Freefall reports `done` while the session was still bound; a stopped, expired, cancelled or unbound task completes the step as not verified, with its `reason`, and the step fails.

**Receipts say what Freefall confirmed.** `verified` is true only for: an observation of the bound session; a `run_task` that Freefall reports `done` in a session still bound at the end; a `freefall_status` read of a task that Freefall reports `done` and that the watchdog saw still bound to the application at the end; an `act` whose every line ended `(ok)` or `(ok, simulated)`; a `point` that reported `pointer done`; a `set_mode` the session now shows. A task stopped by expiry, cancellation, revocation or a binding change is reported with its `reason` and is never verified. A dry run is labelled `simulated` and is never recorded as verified live work. The person's Esc-twice in Freefall's client also stops a task at once.

Freefall is MIT licensed; its notice is kept in the public export.

**Authorized window.** `--allow-stream-app APP` lets a person in Jarvoss show that one application's own window on their Immersive displays for 1 to 60 minutes. The runner captures only that window (never the desktop), as a small JPEG, and only while the person's authorization is open; the server keeps the newest frame in memory only. Linux/X11 today (needs `xwininfo` and ImageMagick `import`); other platforms refuse to start it.
