# MCP client support

Orty can use MCP servers that you configure. It ships with no servers configured and knows nothing about any
particular one: a fresh install uses whatever MCP server setup you point it at, whether that is a customer's own
servers or none at all. Nothing else in Orty imports or exposes this module (`tests/test_mcp_boundary.py` pins that).

## Configuration

A JSON file named by `ORTY_MCP_CONFIG` (default `~/.orty/mcp.json`). A missing file means no servers.

```json
{"servers": {
  "voice": {
    "transport": "http",
    "url": "https://mcp.example.com/mcp",
    "token_env": "ORTY_MCP_VOICE_TOKEN",
    "headers": {"X-Agent-Id": "orty"},
    "allow_tools": ["speak"],
    "timeout_seconds": 30
  },
  "local": {
    "transport": "stdio",
    "command": "/path/to/server",
    "args": ["--flag"],
    "env_from": ["SOME_ENV_NAME"],
    "allow_tools": ["*"]
  }
}}
```

- **Tokens never go in the file.** `token_env` names an environment variable; the value is sent as a Bearer token.
  A `token` key is rejected.
- **`allow_tools` is deny-by-default.** List the tool names the agent may call, or `"*"` for all of that server's tools.
  Listing a server's tools is always allowed. A call outside the list is refused before any request is made.
- **Logging.** Every call logs server, tool, argument *names* only, duration and outcome, never the values.
- **Transports.** `http` (streamable HTTP) and `stdio` (a command speaking MCP on stdin/stdout).
  `stdio` only passes the environment variables named in `env_from`, plus the SDK's safe defaults.

## Servers that do not speak the full protocol

The client expects a standard MCP server: an `initialize` handshake, `tools/list` with input schemas, and tool results
as MCP content blocks. A server that does not (for example one that only answers `tools/list` and `tools/call`) is
reached through a small stdio adapter that you run beside it and configure as an ordinary `stdio` server. The adapter
lives with that deployment, not in Orty.

## Trying it

```bash
python -m service.integrations.mcp_client servers
python -m service.integrations.mcp_client tools <server>
python -m service.integrations.mcp_client call <server> <tool> '{"arg": "value"}'
```
