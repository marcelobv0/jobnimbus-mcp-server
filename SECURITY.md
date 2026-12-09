# Security policy

`jobnimbus-mcp-server` is an unofficial, community project. It is not affiliated
with, endorsed by, or supported by JobNimbus.

## Reporting a vulnerability

Please report security problems privately. Do not open a public issue.

Use GitHub private vulnerability reporting: go to the **Security** tab of this
repository and choose **Report a vulnerability** (a private security advisory).
Include the version, what you saw, and steps to reproduce. Do not include a
real API key or customer data in the report.

You can expect an acknowledgement within a few days. Fixes are released as a
new patch version and credited in the advisory unless you prefer otherwise.

## Supported versions

Only the latest minor release receives security fixes. Please upgrade
(`uvx jobnimbus-mcp-server@latest serve`) before reporting an issue you found on an
older version.

## Handling your API key

- Keep the key in the macOS Keychain (service `jobnimbus-mcp`; add it with
  `security add-generic-password -s jobnimbus-mcp -a "$USER" -w`, which prompts for the key), or in an environment variable, or in
  `~/.config/jobnimbus-mcp/.env` with `600` permissions.
- Never paste the key into a chat, an issue, a pull request, or a repository.
  If you did, revoke it in JobNimbus and create a new one.
- The server never logs the key.
- All writes are off by default. Enable them per kind with
  `JOBNIMBUS_ALLOW_WRITES`, for example `JOBNIMBUS_ALLOW_WRITES=notes,tasks`.
- The server never deletes records and has no generic API passthrough. It can
  only do what its named tools do.
