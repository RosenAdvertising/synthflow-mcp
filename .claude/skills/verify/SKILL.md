---
name: verify
description: Build this MCP server, run it over stdio, and try to break it like a real client would.
---

Use a clean, disposable checkout and a fresh shell without credentials or `.env` files. Never deploy, print secrets, use client data or contact vendors. Never run setup or verification scripts, place calls or buy numbers.

1. Build it: `uv sync --locked --all-extras`. Stop on any build, isolation or test failure and give the error.
   - Block outbound traffic except loopback. In the same shell: `T=$(mktemp -d "${TMPDIR:-/tmp}/v.XXXXXX") && export HOME="$T" PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost SYNTHFLOW_MCP_USE_KEYRING=0 SYNTHFLOW_API_KEY=fake SYNTHFLOW_MCP_HOST=127.0.0.1 SYNTHFLOW_MCP_TRANSPORT=stdio && unset https_proxy http_proxy no_proxy all_proxy ALL_PROXY`
   - Test: `uv run --no-sync pytest -q`.
2. Run it and try to break it like a human would:
   - Start `.venv/bin/synthflow-mcp` over stdio. Send newline-delimited JSON-RPC `initialize`, `notifications/initialized`, `tools/list`, `prompts/list` and `resources/list`. Keep stdin open for replies. Require a nonempty tool list.
   - On a free port run `SYNTHFLOW_MCP_TRANSPORT=streamable-http PORT=8799 .venv/bin/synthflow-mcp`. After startup, `curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' -H 'Host: evil.example' -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:8799/mcp` must return 421.
   - Try an unknown tool, then `get_agent` and changed tools with missing, extra or wrong-type arguments, 100,000 characters, `../../x`, duplicate requests and a read-only test home. Restart without the fake key too. Stub all writes.
   - Flag errors that hide the fault, leak input, secrets or tracebacks, or let invalid data reach the dead proxy. Stop only your processes and discard your temporary copy.
3. Say what you ran and what it showed: the exact commands, redacted output, failures and what you did not check.

If a command here is wrong, fix this file in the same PR.
