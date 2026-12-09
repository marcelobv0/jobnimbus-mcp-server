# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.1] - Unreleased

### Added

- A Claude Desktop extension (`jobnimbus-mcp-server-<version>.mcpb`, attached to each release): double-click to install, then fill in a form. No terminal and no Python needed. The server reads `JOBNIMBUS_EXTENSION` to tell Claude to point to the extension's settings instead of a command, and creates the upload folder itself when uploads are allowed.

### Fixed

- The project links on PyPI pointed to a placeholder GitHub account. They now point to the real repository.
- The Windows tests assumed macOS and Linux paths. They now pass on Windows.

## [0.2.0] - 2026-12-09

First open-source release. Version 0.1.0 was built for one company. Version 0.2.0 works with any JobNimbus account.

### Added

- Every custom field is available by its display name. `jobnimbus_get_job` and `jobnimbus_get_contact` list each custom field that has a value, with dates, numbers and yes/no values read by type. New `fields` and `include_empty` parameters limit the list or add empty fields.
- Custom field filters: `jobnimbus_search_jobs` and `jobnimbus_count_jobs_by_status` take `custom_filters` with the operators `equals`, `not_equals`, `in`, `contains`, `starts_with`, `is_set`, `is_not_set`, `gt`, `gte`, `lt` and `lte`. Values are checked against the field's type and dropdown options. `jobnimbus_search_jobs` also takes `fields` to show chosen custom fields for each job.
- `jobnimbus_get_account_schema` now shows dropdown options, required and hidden flags, and file types.
- `jobnimbus_list_files` and `jobnimbus_get_file`: list the files on a job or contact, and read them. Photos are shown, PDFs and text files come back as text, and an optional download folder keeps copies.
- `jobnimbus_get_job_history`: who changed which field or status of a job, and when, read from the activity log.
- Five new write tools: `jobnimbus_update_job_fields`, `jobnimbus_update_contact_fields`, `jobnimbus_change_job_status`, `jobnimbus_update_task` and `jobnimbus_upload_file`.
- Write switches per kind. `JOBNIMBUS_ALLOW_WRITES` takes a list of `notes`, `tasks`, `fields`, `status` and `files`, or `all`.
- New settings: `JOBNIMBUS_RUN_AUTOMATIONS`, `JOBNIMBUS_DEFAULT_WORKFLOW`, `JOBNIMBUS_UPLOAD_DIRS`, `JOBNIMBUS_DOWNLOAD_DIR` and `JOBNIMBUS_MAX_FILE_MB`.
- Safeguards on writes: field values are validated, values already in place are not rewritten, `expected` and `expected_status` stop a write over someone else's change, and field updates are read back. Notes, tasks and uploads are guarded against duplicates for 10 minutes.
- New commands: `set-key` (stores the API key in the macOS Keychain, or in the user config file on other systems), `configure` (changes the settings file the server reads, creating the user config file if there is none; `--show` prints the settings), and `describe-account` (a Markdown catalog of workflows, custom fields, types and users). `check` and the two Claude installers remain.
- Installation with `uvx`: the package is published on PyPI as `jobnimbus-mcp-server`, and the installers register `uvx jobnimbus-mcp-server serve`. The `--from-source DIR` flag keeps the old form for development.
- A per-user config file at `~/.config/jobnimbus-mcp/.env` (`%APPDATA%\jobnimbus-mcp\.env` on Windows), found automatically, with a `JOBNIMBUS_ENV_FILE` override.
- A Claude Code plugin and marketplace (`/plugin marketplace add marcelobv0/jobnimbus-mcp-server`) that start the server and add two skills: `jobnimbus-setup` (guided setup) and `jobnimbus-map-account` (an interview that saves a personal `jobnimbus-profile` skill).
- `tzdata` is a dependency, so the server starts on Windows, which has no time zone database.
- Tool annotations mark tools that replace existing values as destructive, so clients can ask for confirmation.
- Continuous integration on Linux, macOS and Windows, and a release workflow that tests, publishes to PyPI with trusted publishing and creates a GitHub release.

### Changed

- The project is general-purpose. The field map is gone: nothing is configured per account, and Claude sees custom fields by the names you use in JobNimbus.
- Contact name and company search now runs on the JobNimbus side and covers every contact. Before, it read up to 2,000 records.
- `JOBNIMBUS_ALLOW_WRITES=true` is deprecated. It still works and means `notes,tasks`, as it did in 0.1.0, and logs a hint to name the kinds.
- Writes skip JobNimbus automations and notifications by default. Set `JOBNIMBUS_RUN_AUTOMATIONS=true` to let them run. In 0.1.0 they always ran.
- `workflow` is optional on `jobnimbus_list_stale_jobs` and `jobnimbus_count_jobs_by_status`. The server uses `JOBNIMBUS_DEFAULT_WORKFLOW`, then the account's only job workflow, and otherwise lists the choices. Stale checks cover every open status of the workflow unless `statuses` is given.
- The package is named `jobnimbus-mcp-server` on PyPI. The `jobnimbus-mcp` command still works as an alias. The Python module, the Keychain service and the config folder keep the name `jobnimbus-mcp`.
- The settings file is looked up in this order: `JOBNIMBUS_ENV_FILE`, the user config file, then `.env` in a source checkout. Environment variables still win. The API key comes from the environment, the file, then the macOS Keychain.

### Removed

- The field map (`field_map.yaml`, `JOBNIMBUS_FIELD_MAP`, the "Mapped fields" section and `include_unmapped_fields`). Use custom fields by display name instead.
- The `discover` command. `describe-account` replaces it and writes one Markdown file instead of a `discovery/` folder.

### Security

- Uploads read only from the folders you list in `JOBNIMBUS_UPLOAD_DIRS`, resolve symbolic links and `..` first, and are limited by `JOBNIMBUS_MAX_FILE_MB`. With no folder set, uploads are refused.
- Downloads follow JobNimbus' redirect only to its own file host (`files.jobnimbus.com`), and never send the API key there. Saved copies never overwrite a file and are readable only by you.
- The server has no delete, owner-change or generic API passthrough, and never sends archive flags.
- `set-key` and `configure` leave the settings file they write readable only by you (permission 600).

## [0.1.0]

- First version: read jobs, contacts, tasks, notes and activities; add notes and follow-up tasks; Claude Desktop and Claude Code installers.
