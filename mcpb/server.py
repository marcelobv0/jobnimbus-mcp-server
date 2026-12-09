"""Entry point for the Claude Desktop extension (`.mcpb`). Claude Desktop runs it with `uv run`."""

import sys

from jobnimbus_mcp.cli import main

if __name__ == "__main__":
    sys.exit(main(["serve"]))
