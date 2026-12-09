---
name: jobnimbus-setup
description: Guided first-time setup of the unofficial JobNimbus MCP server (jobnimbus-mcp-server). Asks the user for each setting one short group at a time (login email, API key, which writes to allow, automations, file folders, time zone, note style), stores the API key safely outside the chat, builds one configure command, registers the server in Claude Desktop or Claude Code, and runs a check. Use whenever the user wants to install, set up, connect, configure, reconfigure or fix the JobNimbus connector, mentions a JobNimbus API key, or sees JobNimbus tools missing, unauthorized or write-disabled errors, even if they do not say "setup".
---

# JobNimbus setup

Walk the user through connecting Claude to their JobNimbus account. Everything is configured by the `jobnimbus-mcp-server` command line tool, run with `uvx`. Settings go into a local config file, and the API key goes into the macOS Keychain (Windows/Linux: the user config file with 600 permissions). Nothing leaves the user's computer except calls to JobNimbus.

## Ground rules

- **The API key never goes in the chat.** Never ask for it, never put it in a command, never write it to a file. The user types it into a hidden prompt in their own terminal (`set-key`). If the user pastes a key anyway, stop, say it is now exposed, and tell them to revoke it in JobNimbus (Settings > API), create a new one, and store that one with `set-key`.
- **Ask, do not assume.** Ask one short group of questions at a time, wait for the answer, explain each setting in plain words, and recommend a safe default. Accept "you pick" by using the recommendation, and say what you picked.
- **Know your environment first.**
  - Shell tool available (Claude Code, Cowork): run the non-interactive commands yourself and show the output. Exception: `set-key` is interactive with hidden input, so the user always runs it in their own terminal window.
  - No shell tool (Claude Desktop chat): say once, "I cannot run commands here, so I will give you exact commands to paste into Terminal (macOS) or PowerShell (Windows) and you tell me what happens." Then give each command in its own code block, one step at a time.
- All commands start with `uvx jobnimbus-mcp-server`. Write them out in full every time so they can be pasted as is.
- Keep a running list of the answers so far and repeat it back before building the command.

## Step 0: Prerequisites

1. Check `uvx --version`. If it is missing, the user needs uv:
   - macOS/Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh` (or `brew install uv`)
   - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
   - Then open a new terminal window so the command is found.
2. If this might be a re-run, show current settings with `uvx jobnimbus-mcp-server configure --show` (it never prints the key). Only ask about what the user wants to change.

## Step 1: Who is the author?

Ask for the email they use to log in to JobNimbus.

Explain: notes and tasks Claude creates show this person as the author, so teammates see "Jane Doe" instead of an anonymous API user. It must be the login email of a real JobNimbus user. The API key used must be an admin key for this to work.

## Step 2: API key

1. Tell them to create or copy a key in JobNimbus under Settings > API (admin account).
2. Tell them to open their own terminal and run:
   ```
   uvx jobnimbus-mcp-server set-key
   ```
   It asks for the key with hidden input (nothing shows as they type or paste) and stores it in the macOS Keychain, or in the config file on Windows/Linux.
3. Wait for them to say it finished. Do not ask what the key was.

## Step 3: What may Claude change?

Explain: by default Claude can only read. Each kind of change is a separate switch, off until enabled.

| Switch | What it allows |
|---|---|
| `notes` | Add notes to jobs and contacts |
| `tasks` | Create tasks, mark them done, move due dates |
| `fields` | Update custom fields on jobs and contacts |
| `status` | Change a job's status |
| `files` | Upload files from folders they choose |

Recommend starting with `none` (read-only) or `notes,tasks` (low risk, easy to see and fix). They can add more later by running `configure` again.

If they pick `status`, warn clearly: when a job's status changes, JobNimbus resets the stage dates and the status-change date, and this cannot be undone through the API. Suggest enabling it last, once they trust the setup.

If they pick `fields`, mention that a wrong value written to a custom field overwrites the old one; the mapping skill later records which fields Claude may touch.

## Step 4: Automations

Ask: "When Claude adds a note or task, should JobNimbus run its automations and send notifications (for example automatic emails, texts or alerts to teammates)?"

Recommend **no** (the default). With no, Claude's writes skip automations and notifications, so a test note cannot text a customer. Turn it on only if their workflow depends on automations firing from Claude's changes. Flag: `--no-run-automations` or `--run-automations`.

## Step 5: Files

Ask about the download folder even if `files` is off, because reading files is separate from uploading.

- **Download folder** (optional): where files Claude fetches from a job (photos, permits, PDFs) are saved. Without it Claude can read a file's content but cannot save it. Suggest a dedicated folder, e.g. `Downloads/JobNimbus`. Files over 25 MB are refused.
- **Upload folders** (only if `files` was chosen): the only places Claude may upload from. Anything outside them is refused. Recommend one dedicated folder (e.g. `Documents/JobNimbus Uploads`) rather than Documents or the home folder. The flag can repeat for several folders.

Use absolute paths, for example `/Users/jane/Documents/JobNimbus Uploads` or `C:\Users\jane\Documents\JobNimbus Uploads`. Do not use `~`, because it does not expand inside quotes. Ask the user for their username if you do not know it.

## Step 6: Time zone and note style

- **Time zone:** used for due dates, "today" and dates shown in answers. Default `America/New_York`. Ask where the business operates and give the IANA name: `America/New_York`, `America/Chicago`, `America/Denver`, `America/Phoenix` (Arizona, no daylight saving), `America/Los_Angeles`, `America/Anchorage`, `Pacific/Honolulu`.
- **Note suffix:** short text appended to every note Claude writes so coworkers can tell. Default `(logged via Claude)`. They can change it, or turn it off with an empty string (`--note-suffix ""`). Recommend keeping it.

## Step 7: Note and task types

JobNimbus notes and tasks have a type (for example "Note" or "Phone Call"; "To Do" or "Follow Up"). Ask if they want Claude to use specific ones.

- If the `jobnimbus_get_account_schema` tool is already available and working, call it and offer the real list of activity types and task types to choose from.
- If not (the server is not registered yet), skip this for now: leave `--note-type` and `--task-type` out of the first command and come back to it after Step 10, running a short second `configure` with only those flags.
- Also ask for a **default workflow** (`--default-workflow`) if the account has more than one job workflow and they mostly work in one. Same lookup rule applies; skip it if there is only one.

## Step 8: Build and apply one `configure` command

Read the answers back in a short list, get a "yes", then compose a single command. Always include `--actor-email`, `--writes` and one of `--run-automations` / `--no-run-automations`, even when the value is the default, so the result is explicit. Add the other flags only when the user chose a non-default value or a folder. Quote any value that contains spaces or parentheses.

Flags: `--actor-email EMAIL`, `--writes LIST` (comma list of `notes,tasks,fields,status,files`, or `none` / `all`), `--run-automations` / `--no-run-automations`, `--timezone IANA`, `--note-suffix TEXT`, `--note-type NAME`, `--task-type NAME`, `--default-workflow NAME`, `--upload-dir PATH` (repeatable), `--download-dir PATH`.

Example (invented values):

```
uvx jobnimbus-mcp-server configure --actor-email jane@example.com --writes notes,tasks --no-run-automations --timezone America/Chicago --note-suffix "(logged via Claude)" --download-dir "/Users/jane/Downloads/JobNimbus"
```

- With a shell: run it, then run `uvx jobnimbus-mcp-server configure --show` and confirm the settings match what the user said.
- Without a shell: show the command in one code block, tell them to paste it into their terminal, then ask them to run `uvx jobnimbus-mcp-server configure --show` and paste back what it prints (safe: the key is never shown).

The command changes the settings file the server already reads, or creates the user config file (`~/.config/jobnimbus-mcp/.env`, or `%APPDATA%\jobnimbus-mcp\.env` on Windows) if there is none. The file gets 600 permissions.

## Step 9: Register the server

- **Claude Code:** if the JobNimbus plugin is installed, the server is already provided; reconnect it with `/mcp` (or start a new session) so it picks up the key and settings. If they use Claude Code without the plugin: `uvx jobnimbus-mcp-server install-claude-code`.
- **Claude Desktop:** run `uvx jobnimbus-mcp-server install-claude-desktop`, then fully quit Claude Desktop (not just close the window) and reopen it.
- Settings are read when the server starts, so any later `configure` run needs the same reconnect or restart.

## Step 10: Check

Run `uvx jobnimbus-mcp-server check`. It is read-only: it tests the key and calls every read tool. Report which parts passed and fix failures with the troubleshooting list below.

If `notes` or `tasks` are enabled, offer an optional write test: `uvx jobnimbus-mcp-server check --write-test <job id>` adds one note and one task to that job. Ask for a throwaway or test job they can clean up, never a customer's live job.

If Step 7 was deferred and the tools now work, call `jobnimbus_get_account_schema`, let the user pick note type, task type and default workflow, then run a short `configure` with only those flags and restart/reconnect again.

## Step 11: Next step

Tell them setup is done and summarize what is enabled in one line (for example: "read everything; add notes and tasks; automations off"). Then recommend the `jobnimbus-map-account` skill: it interviews them about their pipeline and custom fields and saves a personal profile so Claude understands their business. Offer to start it now. To change settings later, rerun this skill or `configure` with just the flags to change.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `uvx: command not found` | Install uv (Step 0), then open a new terminal window. |
| 401 / unauthorized from `check` | Wrong, revoked or non-admin key. Create a new admin key in JobNimbus (Settings > API) and run `set-key` again. |
| Actor email rejected / "not a user" | The email must match a JobNimbus user's login exactly. Rerun `configure --actor-email`. |
| "writes are disabled" / a write kind refused | That kind is not enabled. Rerun `configure --writes ...` with the full list wanted, then restart or reconnect. |
| Upload refused: folder not allowed | Rerun `configure` with `--upload-dir` (repeat the flag for every allowed folder), then confirm with `--show`. |
| Claude Desktop shows no JobNimbus tools | Run `install-claude-desktop` again, fully quit and reopen Desktop. |
| Claude Code shows no JobNimbus tools | `/mcp` to reconnect, or restart the session; without the plugin run `install-claude-code`. |
| Key not found after `set-key` | Run `set-key` again in the same user account that runs Claude; on Windows/Linux confirm the config file exists. |
| User pasted the key in chat | Revoke it in JobNimbus (Settings > API), create a new one, run `set-key`. |
