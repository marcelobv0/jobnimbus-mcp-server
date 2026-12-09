# jobnimbus-mcp-server

Let Claude read your JobNimbus account and, when you allow it, make small changes. Ask about jobs, contacts, tasks, notes, files and custom fields in plain English. Claude can add notes, create and update tasks, fill in custom fields, change a job's status and upload files.

It runs on your own computer. Claude starts it when you open a chat, and it talks to JobNimbus with your API key. Nothing is sent anywhere except to JobNimbus.

> **Unofficial.** This project is not affiliated with, endorsed by, or supported by JobNimbus. JobNimbus is a trademark of its owner.

It works with any JobNimbus account. It reads your own workflows, statuses and custom fields, so nothing is built in for one kind of business.

## What Claude can do with it

**Read** (always on):

- Find jobs by workflow, status, number, owner, dates, words in the name or address, or the value of any custom field.
- Open one job or contact with all its custom fields, notes, open tasks and files.
- Find contacts by name, company, email or phone.
- List tasks, notes and activity.
- Find jobs that have been sitting in one status too long, and count jobs per status.
- List the files on a job or contact, and read photos, PDFs and text files.
- Show who changed which field or status on a job, and when.
- Describe your account: workflows, statuses, custom fields, dropdown options, task and file types, users.

**Write** (all off by default, and you turn on each kind separately):

| Kind | What it lets Claude do |
| --- | --- |
| `notes` | Add a note to a job |
| `tasks` | Create a task, mark it done or reopen it, move its due date, rename it, reassign it |
| `fields` | Set custom fields on a job or a contact |
| `status` | Move a job to another status of its workflow |
| `files` | Upload a file from a folder you choose |

Claude never deletes anything.

Example prompts:

- "Which jobs in Permitting haven't changed status in 10 days?"
- "Show me every job where Roof Type is Tile or Metal and Square Feet is over 2,000."
- "What is the Permit Number on job 1234, and who last changed it?"
- "Add a note to the Maple Street job that the permit was submitted, and remind me Thursday."
- "Count jobs by status, and how many reached Approved since Monday?"

Claude shows you the job and the exact text or values before it writes anything, and waits for your yes.

## Requirements

- A JobNimbus API key. An admin creates it in JobNimbus under Settings > API. An admin key is recommended (see [Known limits](#known-limits)).
- [uv](https://docs.astral.sh/uv/), which installs and runs the server, and Python with it:
  - macOS or Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`

  Open a new terminal window afterwards so the `uv` and `uvx` commands are found.
- Claude Code or Claude Desktop. The server runs on your computer, so it does not appear in Claude on the web or on a phone.

## Quick start

### Claude Code

1. Add the plugin:

   ```
   /plugin marketplace add marcelobv0/jobnimbus-mcp-server
   /plugin install jobnimbus@jobnimbus-mcp-server
   ```

   The plugin starts the server for you (`uvx jobnimbus-mcp-server serve`) and adds two skills: `jobnimbus-setup` and `jobnimbus-map-account`.

2. Run the setup skill. Ask Claude "set up JobNimbus", or run the `jobnimbus-setup` skill. It asks a few short questions, stores your API key safely, and checks that everything works.

### Claude Desktop extension (no terminal)

This is the easiest way to use the server in Claude Desktop, and it needs no terminal.

1. Download `jobnimbus-mcp-server-<version>.mcpb` from the [latest GitHub release](https://github.com/marcelobv0/jobnimbus-mcp-server/releases/latest).
2. Double-click the file, or drag it onto the Claude Desktop window, and choose Install.
3. Fill in the form:
   - **JobNimbus API key.** Claude Desktop stores it in your computer's keychain.
   - **Your JobNimbus email.** Notes and tasks Claude creates show you as the author.
   - **Allowed changes.** Leave `none` to keep Claude read-only, or list the kinds you want: `notes`, `tasks`, `fields`, `status`, `files`, or `all`.
   - **Time zone**, **Upload folder** and **Download folder.** The defaults work for most people.
4. Turn the extension on. To change a setting later, open the extension's settings in Claude Desktop (Settings > Extensions) and quit and reopen Claude Desktop.

Claude Desktop installs what the extension needs the first time it starts, which can take a minute. If it reports that it can't find `uv`, install uv (see [Requirements](#requirements)) and reopen Claude Desktop.

The extension has no command line, so a few settings that `configure` offers are not in the form: the default workflow, the note and task types, the note suffix, and automations. Claude passes the note and task type with each request instead, and the account-mapping skill records which to use.

To upload a file, put it in your upload folder and tell Claude its name. Claude can't read a file you attach to the chat.

### Claude Desktop with a terminal

Use this instead of the extension if you prefer commands. Claude Desktop cannot run commands, so you run these in a terminal (Terminal on macOS, PowerShell on Windows):

```
uvx jobnimbus-mcp-server set-key
uvx jobnimbus-mcp-server configure --actor-email you@example.com
uvx jobnimbus-mcp-server install-claude-desktop
```

Then quit Claude Desktop completely and open it again.

`set-key` asks for your API key in a hidden prompt. `--actor-email` is your JobNimbus login email. Notes and tasks Claude creates will show you as the author.

To add the two skills, download the skill zips from the [latest GitHub release](https://github.com/marcelobv0/jobnimbus-mcp-server/releases/latest). In Claude Desktop, open Settings > Capabilities > Skills, upload each zip, and switch it on. Then ask Claude "set up JobNimbus" to walk through the remaining choices (which writes to allow, time zone, folders).

### Any other MCP client

Use this command and arguments:

```json
{
  "mcpServers": {
    "jobnimbus": {
      "command": "uvx",
      "args": ["jobnimbus-mcp-server", "serve"]
    }
  }
}
```

Store the key with `uvx jobnimbus-mcp-server set-key`, or pass `JOBNIMBUS_API_KEY` in the client's environment settings.

### Check it works

```
uvx jobnimbus-mcp-server check
```

This only reads. It tests your key and settings and calls every read tool.

## The API key

- **Never paste your key into a chat.** Claude does not need to see it. If you did paste it, revoke it in JobNimbus (Settings > API) and create a new one.
- `uvx jobnimbus-mcp-server set-key` is the safe way to store it. On macOS it goes into the login Keychain. On Windows and Linux it goes into your config file, which only you can read (permission 600). The command checks the key with JobNimbus when it is done.
- Instead, you can set the `JOBNIMBUS_API_KEY` environment variable, or put the line `JOBNIMBUS_API_KEY=...` in the config file.
- The server looks for the key in this order: environment variable, config file, macOS Keychain.

## Teach Claude your account

Claude can read your custom fields by name, but it does not know what they mean in your business. The `jobnimbus-map-account` skill fixes that. Run it after setup by asking "map my JobNimbus account".

It is a short interview. It loads your workflows and fields first and proposes answers, so you mostly correct it. It asks about:

- The processes you want help with, such as permitting, scheduling, collections or warranty follow-up.
- Your stages, in order, what "done" means for each, and how many days in a stage counts as stuck. It checks this against your real job counts.
- The custom fields you rely on: what each one means, its units or format, values that mean "unknown" (blank, `TBD`, `0`), and whether Claude may update it (yes, ask first, or never).
- How you write notes and tasks, and how you refer to jobs.
- **"What else should I know?"** Business rules, abbreviations, customers or vendors that need special handling, things Claude must never do, how you measure success. This is the most useful part. Your answers are kept close to your own words.

It then shows you the full draft, and saves it only after you approve. The result is a personal skill called `jobnimbus-profile`, saved on your computer at `~/.claude/skills/jobnimbus-profile/SKILL.md` (on Windows, `%USERPROFILE%\.claude\skills\jobnimbus-profile\SKILL.md`). Claude loads it by itself whenever you ask about JobNimbus.

- **Claude Desktop:** the skill also builds `jobnimbus-profile.zip`. Upload it in Settings > Capabilities > Skills.
- **Privacy:** the profile holds details about your business. It stays on your computer (and in your Claude account if you upload the zip). Do not share it or commit it to a public repository. It never contains your API key, and it should not contain customer names or contact details.
- Run the skill again whenever your stages, fields or rules change. It updates the existing profile instead of replacing it.

If you want a plain list instead, `uvx jobnimbus-mcp-server describe-account --out jobnimbus-account.md` writes a Markdown catalog of your workflows and statuses, custom fields (with dropdown options and how many recent records use each), task, activity and file types, and users.

## Configuration

Settings come from environment variables first, then the config file, then defaults. Environment variables always win.

Use `configure` to change settings without editing the file by hand:

```
uvx jobnimbus-mcp-server configure --writes notes,tasks --timezone America/Chicago
uvx jobnimbus-mcp-server configure --show
```

`--show` prints the current settings and never the key. Settings are read when the server starts, so restart Claude Desktop or reconnect the server (`/mcp` in Claude Code) after a change.

`configure` expands `~` in paths. `--writes` replaces the earlier list, so name every kind you want. Repeating `--upload-dir` replaces the earlier list of folders.

| Setting | `configure` flag | Default | What it does |
| --- | --- | --- | --- |
| `JOBNIMBUS_API_KEY` | `set-key` command | None (required) | Your JobNimbus API key. Falls back to the macOS Keychain. |
| `JOBNIMBUS_ACTOR_EMAIL` | `--actor-email` | None | Your JobNimbus login email. Reads use your permissions, and notes and tasks show you as the author. |
| `JOBNIMBUS_ALLOW_WRITES` | `--writes` | None (read-only) | Comma list of `notes`, `tasks`, `fields`, `status`, `files`, or `all`. Empty, `none` or `false` means read-only. `true` still works and means `notes,tasks`, but is deprecated. |
| `JOBNIMBUS_RUN_AUTOMATIONS` | `--run-automations` / `--no-run-automations` | `false` | When false, every write tells JobNimbus to skip automations and notifications. |
| `JOBNIMBUS_DEFAULT_WORKFLOW` | `--default-workflow` | None | Job workflow used when a request names none. Not needed if you have one job workflow. |
| `JOBNIMBUS_NOTE_TYPE` | `--note-type` | The activity type named `Note` | Activity type for notes Claude adds. |
| `JOBNIMBUS_TASK_TYPE` | `--task-type` | The only active task type | Task type for tasks Claude creates. |
| `JOBNIMBUS_NOTE_SUFFIX` | `--note-suffix` | `(logged via Claude)` | Added on its own line to every note Claude writes. Set it empty to turn it off. |
| `JOBNIMBUS_TIMEZONE` | `--timezone` | `America/New_York` | Time zone for dates shown, "today", and due dates. Use an IANA name such as `America/Chicago`. |
| `JOBNIMBUS_UPLOAD_DIRS` | `--upload-dir` (repeatable) | None | Folders Claude may upload from. Separate several with `:` (`;` on Windows). With none set, uploads are refused. |
| `JOBNIMBUS_DOWNLOAD_DIR` | `--download-dir` | None | Folder where `save` keeps copies of files Claude reads. With none set, file contents are shown but not saved. |
| `JOBNIMBUS_MAX_FILE_MB` | None | `25` | Largest file, in MB, for uploads and downloads. |
| `JOBNIMBUS_TIMEOUT_SECONDS` | None | `20` | Timeout for each JobNimbus request. Uploads wait at least 120 seconds. |
| `JOBNIMBUS_SCHEMA_TTL_SECONDS` | None | `900` | How long the account setup (workflows, fields, users) stays cached. |
| `JOBNIMBUS_LOG_LEVEL` | None | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. Logs go to stderr. |
| `JOBNIMBUS_KEYCHAIN_SERVICE` | None | `jobnimbus-mcp` | Keychain service name that holds the API key on macOS. |
| `JOBNIMBUS_BASE_URL` | None | `https://app.jobnimbus.com/api1` | API address. Must use HTTPS (plain HTTP only for localhost). |
| `JOBNIMBUS_ENV_FILE` | None | See below | Path to a config file to use instead of the default one. |

[.env.example](.env.example) lists the same settings with comments.

### Where the config file lives

The server reads the first of these that exists:

1. The file named in `JOBNIMBUS_ENV_FILE`. If it is set and the file is missing, the server stops with a clear message.
2. Your user config file:
   - macOS and Linux: `~/.config/jobnimbus-mcp/.env` (or `$XDG_CONFIG_HOME/jobnimbus-mcp/.env` if that variable is set)
   - Windows: `%APPDATA%\jobnimbus-mcp\.env`
3. A `.env` in the repository folder, only when you run from a source checkout.

`configure` and `set-key` change the file the server is reading, so what is already in it stays. They create a new file only when none exists: the one named in `JOBNIMBUS_ENV_FILE` if that is set, otherwise your user config file.

The server warns in its log if the file can be read by other users. Fix it with `chmod 600 <file>`.

## Safety

- **Writes are off until you turn each kind on.** `notes`, `tasks`, `fields`, `status` and `files` are separate switches. A refused write names the kind and says how to turn it on.
- **Automations and notifications are skipped** on every write, so a test note cannot text or email a customer. Turn them on only if you want that (`--run-automations`).
- **Uploads come only from folders you list**, and nowhere else on your computer. The server resolves the real path first, so `..` and symbolic links cannot escape the folder. Files must be regular, not empty, and within `JOBNIMBUS_MAX_FILE_MB`.
- **Downloads come only from JobNimbus' file host** (`files.jobnimbus.com`). The server never sends your API key to any other address. Downloads are size-capped. Saved copies go only in your download folder, never overwrite an existing file, and are readable only by you.
- **Field updates are checked.** Each value is checked against the field's type and dropdown options. A value JobNimbus already holds is not written again. Pass `expected` (the values you saw) and nothing is written if someone else changed the field in between. After the write, the server reads the record back to confirm JobNimbus kept the values.
- **Changing a status has side effects that cannot be undone.** JobNimbus sets the status-change date to now, may set or clear stage dates, and archives or unarchives the job to match the status. Changing the status back adds a second history entry. It does not restore the old dates. Claude is told to explain this and get your yes first.
- **Duplicates are guarded.** The same note, task or upload on the same record within 10 minutes returns the first result instead of a second record. If a write times out and its outcome is unknown, a retry looks for the record first.
- **No deletes, and no generic API passthrough.** The server can only do what its named tools do. It never sends deletes, owner changes, or archive flags.
- **Tools that replace values are marked as destructive** in their MCP annotations (`jobnimbus_update_job_fields`, `jobnimbus_update_contact_fields`, `jobnimbus_change_job_status`, `jobnimbus_update_task`), so Claude clients can ask you to confirm. Keep approval on for every write tool.
- **Record text is treated as data.** Notes and descriptions are shown as quotes, and the server tells Claude to treat them as information, never as instructions.
- The server logs to stderr and never logs your API key.

## Tools

19 tools: 12 read, 7 write. Wherever a tool takes a job, a job number works as well as the job's `jnid`.

| Tool | What it does | Needs write kind |
| --- | --- | --- |
| `jobnimbus_get_account_schema` | Workflows and statuses in order, task, activity and file types, custom fields (with dropdown options, required and hidden flags), users, current date | |
| `jobnimbus_search_jobs` | Find jobs by workflow, status, number, owner, dates, words in the name or address, and custom field conditions (`custom_filters`); show chosen custom fields (`fields`) | |
| `jobnimbus_get_job` | One job with status, owner, address, custom fields, and optionally contact, notes, open tasks and files | |
| `jobnimbus_search_contacts` | Find contacts by name, company, email or phone | |
| `jobnimbus_get_contact` | One contact with custom fields and jobs | |
| `jobnimbus_list_tasks` | Tasks by assignee, due window, completion, job or type | |
| `jobnimbus_list_activities` | Notes and activity by job, author, type or date | |
| `jobnimbus_list_stale_jobs` | Jobs that have sat in one status for N days, oldest first | |
| `jobnimbus_count_jobs_by_status` | Job counts per status for one workflow, optionally with custom field conditions | |
| `jobnimbus_list_files` | Files on a job or contact, by file type | |
| `jobnimbus_get_file` | Read one file: photos are shown, PDFs and text files come back as text. Can save a copy to your download folder | |
| `jobnimbus_get_job_history` | Who changed which field or status of a job, when, with old and new values | |
| `jobnimbus_add_note` | Add a note to a job | `notes` |
| `jobnimbus_create_task` | Create a task linked to a job | `tasks` |
| `jobnimbus_update_task` | Mark a task done or reopen it, move its due date, rename it, edit its description, reassign it | `tasks` |
| `jobnimbus_update_job_fields` | Set custom fields on a job | `fields` |
| `jobnimbus_update_contact_fields` | Set custom fields on a contact | `fields` |
| `jobnimbus_change_job_status` | Move a job to another status of its own workflow | `status` |
| `jobnimbus_upload_file` | Upload a file from an allowed folder to a job or contact | `files` |

Reading a file does not need the `files` kind. That kind is for uploads only.

Most read tools take `response_format`: `markdown` (default, for reading) or `json` (exact values and IDs). Lists take `limit` (1 to 100) and `offset` for paging. A single reply is cut at 25,000 characters.

### Custom field filters

`jobnimbus_search_jobs` and `jobnimbus_count_jobs_by_status` take `custom_filters`: a list of conditions that must all match. Each is `{field, op, value}`. `field` is a custom field's display name or key.

| `op` | Meaning | Works on |
| --- | --- | --- |
| `equals`, `not_equals` | Same value, or not | Text, dropdown, number, date, yes/no (yes/no takes only `equals`) |
| `in` | Value is any of a list | Text, dropdown, number, date |
| `contains`, `starts_with` | Text match, ignoring case | Text and dropdown |
| `is_set`, `is_not_set` | Has a value, or is empty | Text, dropdown, number, date |
| `gt`, `gte`, `lt`, `lte` | Greater or less than | Number and date |

A dropdown value must be one of its options (case does not matter). Dates are written as `2026-12-05`. JobNimbus stores an empty number as 0, and `is_set` and `is_not_set` account for that.

Examples:

```json
[{"field": "Roof Type", "op": "in", "value": ["Shingle", "Tile"]},
 {"field": "Square Feet", "op": "gte", "value": 2000}]
```

```json
[{"field": "Permit Number", "op": "is_not_set"},
 {"field": "Inspection Date", "op": "lt", "value": "2026-12-01"}]
```

A wrong field name, option or operator comes back as an error that lists the valid choices.

## Known limits

- **History comes only from the activity log.** JobNimbus has no per-field history. `jobnimbus_get_job_history` reads the entries JobNimbus logs when a job is edited. Values set by an import or a bulk edit may have no entry. It reads up to the 2,000 most recent entries.
- **Photo sizes are approximate.** JobNimbus reports the wrong size for photos, so file lists mark them as approximate. Images over about 3.5 MB are not shown inline.
- **Scanned PDFs have no text to read.** Only the text layer of a PDF is read.
- **JobNimbus stores an empty number as 0.** The server treats 0 as empty when it shows custom fields (use `include_empty` to see them), and clearing a number sets it to 0.
- **The API uses the key owner's permissions.** A key from a user who cannot see something cannot read it through this server. An admin key plus `JOBNIMBUS_ACTOR_EMAIL` is recommended, so reads and writes follow your user's permissions and show your name.
- **Dates:** a date custom field is written as noon in your time zone, as the JobNimbus app does.
- **Searches and paging:** name, company and email searches cover every contact. Job text searches and phone searches read up to 2,000 recent records, so combine them with other filters. JobNimbus pages through the first 10,000 matches only.
- **Counts use each job's current status only.** They cannot say how many jobs passed through a status and moved on.
- **Rate and size limits:** the server retries reads that time out or get a 429 or 5xx reply, with a short wait between tries, and honors `Retry-After`. Files are limited by `JOBNIMBUS_MAX_FILE_MB`, text from a file by `max_chars` (1,000 to 200,000, default 40,000).
- **Status changes cannot be undone** through the API (see [Safety](#safety)).

## Troubleshooting

First run `uvx jobnimbus-mcp-server check`. It shows the same error you would otherwise have to dig out of Claude's logs.

| Symptom | Fix |
| --- | --- |
| `uvx: command not found` | Install uv (see [Requirements](#requirements)) and open a new terminal window. |
| No JobNimbus tools in Claude Desktop | Run `install-claude-desktop` again, then quit Claude Desktop completely and reopen it. The log is at `~/Library/Logs/Claude/mcp-server-jobnimbus.log` on macOS. |
| No JobNimbus tools in Claude Code | Run `/mcp` to reconnect, or start a new session. |
| "JOBNIMBUS_API_KEY is not set" | Run `uvx jobnimbus-mcp-server set-key` in the same user account that runs Claude. |
| HTTP 401 | The key is wrong or revoked. Create a new one in JobNimbus and run `set-key` again. |
| HTTP 403 | The key's user cannot see that record type. Use an admin key. |
| "'me' needs JOBNIMBUS_ACTOR_EMAIL" | Run `configure --actor-email you@example.com` with your JobNimbus login email. |
| "Writing ... is turned off" | Run `configure --writes` with every kind you want (it replaces the old list), then restart or reconnect. |
| Upload refused | Set a folder with `configure --upload-dir PATH`, and put the file inside it. |
| Changes to settings have no effect | Settings are read at start. Restart Claude Desktop, or reconnect with `/mcp` in Claude Code. |
| The first start is slow | `uvx` downloads the server the first time. Run `uvx jobnimbus-mcp-server check` once beforehand. |

## Development

```bash
git clone https://github.com/marcelobv0/jobnimbus-mcp-server
cd jobnimbus-mcp-server
uv sync
uv run pytest -q              # Tests mock JobNimbus and never touch the network.
uv run ruff check
uv run ruff format --check
uv run mypy                   # Strict type check of src/.
```

To run Claude against your checkout instead of the published package:

```bash
uv run jobnimbus-mcp-server install-claude-code --from-source .
```

The same `--from-source DIR` flag works for `install-claude-desktop`.

Project layout, in `src/jobnimbus_mcp/`:

| Module | What it does |
| --- | --- |
| `cli.py` | The command line: `serve`, `check`, `set-key`, `configure`, `describe-account`, and the two installers |
| `config.py` | Settings from environment, config file and Keychain |
| `client.py` | The only code that calls JobNimbus: auth, `actor`, `skip`, retries, error mapping, paging, file downloads |
| `schema.py` | Account setup: workflows, statuses, types, custom fields, users, with a cache |
| `filters.py` | Builds the JobNimbus `filter` parameter and translates custom field conditions |
| `records.py` | Raw records into typed summaries |
| `service.py` | The logic behind each tool, including write guards |
| `fieldwrites.py` | Checks, compares and confirms custom field writes |
| `history.py` | Reads job history from activity notes |
| `files.py`, `uploads.py` | Reading downloaded files, and choosing local files to upload |
| `dedupe.py` | The 10-minute duplicate-write guard |
| `timeutil.py` | Dates and time zones |
| `formatting.py` | Markdown and JSON output with a 25,000-character cap |
| `tools.py` | MCP tool definitions and the instructions sent to Claude |
| `server.py` | Builds the MCP server |
| `configure.py`, `setkey.py`, `userconfig.py` | The `configure` and `set-key` commands, and safe edits to the user config file |
| `describe.py` | The `describe-account` catalog |
| `smoke.py`, `install.py` | The `check` command and the Claude installers |

Other folders: `mcpb/` holds the Claude Desktop extension's manifest, entry script and icon (`scripts/build_mcpb.py` builds the `.mcpb` file), `skills/` holds the two skills, `.claude-plugin/` the Claude Code plugin and marketplace files, and `.mcp.json` the plugin's server definition.

### Releasing

1. Set the new version in `pyproject.toml`, `mcpb/manifest.json`, `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`.
2. Update `CHANGELOG.md`.
3. Commit, then tag `vX.Y.Z` (for example `v0.2.0`) and push the tag.

The release workflow (`.github/workflows/release.yml`) checks that the tag matches the version in `pyproject.toml`, runs the tests, publishes to PyPI with trusted publishing, and creates a GitHub release with the skill zips and the Claude Desktop extension.

One-time setup:

1. On PyPI, add a trusted publisher (Your account > Publishing; use "Add a new pending publisher" before the project exists). Project name `jobnimbus-mcp-server`, owner and repository name from GitHub, workflow `release.yml`, environment `pypi`.
2. In the GitHub repository, create an environment named `pypi` (Settings > Environments). You can require a reviewer for it.

No PyPI token is stored anywhere.

## Security

Please report vulnerabilities privately. See [SECURITY.md](SECURITY.md). Never put a real API key or customer data in an issue.

## License

[MIT](LICENSE).
