"""MCP client: lets Orty use configured MCP servers.

Config is a JSON file named by ORTY_MCP_CONFIG (default ~/.orty/mcp.json):

    {"servers": {
        "voice": {
            "transport": "http",
            "url": "http://127.0.0.1:8765/mcp",
            "token_env": "ORTY_MCP_VOICE_TOKEN",
            "headers": {"X-Agent-Id": "orty"},
            "allow_tools": ["speak"],
            "timeout_seconds": 30
        },
        "local": {
            "transport": "stdio",
            "command": "/path/to/server", "args": ["--flag"],
            "env_from": ["SOME_ENV_NAME"],
            "allow_tools": ["*"]
        }
    }}

Rules:
- Tokens are never in the file; `token_env` names an environment variable.
- `allow_tools` is deny-by-default. List tool names, or "*" to allow all of that server's tools.
  Listing tools is always allowed; calling a tool outside the list is refused before any request.
- Every call is logged (server, tool, argument names only, duration, outcome), never the values.

The same module is also used by Codey (with CODEY_MCP_CONFIG); keep the two copies in step.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("service.mcp")

CONFIG_ENV = "ORTY_MCP_CONFIG"
DEFAULT_CONFIG_PATH = "~/.orty/mcp.json"
MAX_RESULT_CHARS = 20000


class McpConfigError(ValueError):
    """The MCP config file is missing something or has something wrong."""


@dataclass(frozen=True)
class ServerConfig:
    name: str
    transport: str  # "http" or "stdio"
    url: str = ""
    token_env: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    command: str = ""
    args: tuple[str, ...] = ()
    env_from: tuple[str, ...] = ()
    allow_tools: tuple[str, ...] = ()
    timeout_seconds: float = 30.0

    def allows(self, tool: str) -> bool:
        return "*" in self.allow_tools or tool in self.allow_tools


@dataclass(frozen=True)
class McpResult:
    ok: bool
    text: str = ""
    structured: Any = None
    error: str = ""


def parse_config(raw: dict) -> dict[str, ServerConfig]:
    servers = raw.get("servers")
    if not isinstance(servers, dict):
        raise McpConfigError("config needs a 'servers' object")
    parsed: dict[str, ServerConfig] = {}
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            raise McpConfigError(f"server '{name}' must be an object")
        transport = str(spec.get("transport", "http")).lower()
        if transport not in ("http", "stdio"):
            raise McpConfigError(f"server '{name}': transport must be 'http' or 'stdio'")
        if transport == "http" and not str(spec.get("url", "")).startswith(("http://", "https://")):
            raise McpConfigError(f"server '{name}': http transport needs an http(s) url")
        if transport == "stdio" and not spec.get("command"):
            raise McpConfigError(f"server '{name}': stdio transport needs a command")
        if "token" in spec:
            raise McpConfigError(f"server '{name}': put the token in an environment variable and name it with token_env")
        allow = spec.get("allow_tools", [])
        if not isinstance(allow, list) or not all(isinstance(t, str) for t in allow):
            raise McpConfigError(f"server '{name}': allow_tools must be a list of tool names")
        parsed[name] = ServerConfig(
            name=name,
            transport=transport,
            url=str(spec.get("url", "")),
            token_env=str(spec.get("token_env", "")),
            headers={str(k): str(v) for k, v in dict(spec.get("headers", {})).items()},
            command=str(spec.get("command", "")),
            args=tuple(str(a) for a in spec.get("args", [])),
            env_from=tuple(str(e) for e in spec.get("env_from", [])),
            allow_tools=tuple(allow),
            timeout_seconds=float(spec.get("timeout_seconds", 30)),
        )
    return parsed


def _run(coro):
    """Run a coroutine from sync code, even when the caller already has an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class McpHub:
    """Connects to the configured servers on demand (one short session per call)."""

    def __init__(self, servers: dict[str, ServerConfig], environ: dict[str, str] | None = None):
        self.servers = servers
        self._environ = environ if environ is not None else os.environ

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "McpHub":
        env = environ if environ is not None else os.environ
        path = Path(env.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH).expanduser()
        if not path.exists():
            return cls({}, env)  # no config means no servers, not an error
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise McpConfigError(f"{path}: not valid JSON ({exc})") from exc
        return cls(parse_config(raw), env)

    # ---- public, synchronous API -------------------------------------------------

    def list_servers(self) -> list[dict]:
        return [
            {"name": s.name, "transport": s.transport, "allow_tools": list(s.allow_tools)}
            for s in self.servers.values()
        ]

    def list_tools(self, server: str) -> list[dict]:
        """Tools the server offers, each marked with whether this agent may call it."""
        cfg = self._server(server)
        tools = _run(self._with_session(cfg, self._list_tools))
        for tool in tools:
            tool["allowed"] = cfg.allows(tool["name"])
        return tools

    def call_tool(self, server: str, tool: str, arguments: dict | None = None) -> McpResult:
        cfg = self._server(server)
        arguments = arguments or {}
        if not cfg.allows(tool):
            logger.warning("mcp.denied server=%s tool=%s", server, tool)
            return McpResult(ok=False, error=f"tool '{tool}' is not allowed for server '{server}'")
        started = time.monotonic()
        try:
            result = _run(self._with_session(cfg, lambda session: self._call(session, tool, arguments)))
        except Exception as exc:  # network, auth, protocol: report, never crash the caller
            logger.warning("mcp.error server=%s tool=%s error=%s", server, tool, type(exc).__name__)
            return McpResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        logger.info(
            "mcp.call server=%s tool=%s args=%s ms=%d ok=%s",
            server, tool, sorted(arguments), int((time.monotonic() - started) * 1000), result.ok,
        )
        return result

    # ---- internals ---------------------------------------------------------------

    def _server(self, name: str) -> ServerConfig:
        try:
            return self.servers[name]
        except KeyError:
            raise McpConfigError(f"no MCP server named '{name}' is configured") from None

    def _headers(self, cfg: ServerConfig) -> dict[str, str]:
        headers = dict(cfg.headers)
        if cfg.token_env:
            token = self._environ.get(cfg.token_env, "")
            if not token:
                raise McpConfigError(f"server '{cfg.name}': environment variable {cfg.token_env} is not set")
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _with_session(self, cfg: ServerConfig, action):
        from mcp import ClientSession

        timeout = cfg.timeout_seconds
        if cfg.transport == "http":
            from mcp.client.streamable_http import streamablehttp_client

            async with streamablehttp_client(cfg.url, headers=self._headers(cfg), timeout=timeout) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), timeout)
                    return await asyncio.wait_for(action(session), timeout)

        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = {name: self._environ[name] for name in cfg.env_from if name in self._environ}
        params = StdioServerParameters(command=cfg.command, args=list(cfg.args), env=env or None)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout)
                return await asyncio.wait_for(action(session), timeout)

    @staticmethod
    async def _list_tools(session) -> list[dict]:
        listed = await session.list_tools()
        return [
            {"name": t.name, "description": t.description or "", "input_schema": t.inputSchema}
            for t in listed.tools
        ]

    @staticmethod
    async def _call(session, tool: str, arguments: dict) -> McpResult:
        outcome = await session.call_tool(tool, arguments)
        text = "\n".join(c.text for c in outcome.content if getattr(c, "type", "") == "text")
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "\n[truncated]"
        if outcome.isError:
            return McpResult(ok=False, text=text, error=text or "tool reported an error")
        return McpResult(ok=True, text=text, structured=getattr(outcome, "structuredContent", None))


def main(argv: list[str] | None = None) -> int:
    """`python -m service.integrations.mcp_client servers | tools <server> | call <server> <tool> '<json args>'`"""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    hub = McpHub.from_env()
    if not args or args[0] == "servers":
        print(json.dumps(hub.list_servers(), indent=2))
    elif args[0] == "tools" and len(args) == 2:
        print(json.dumps(hub.list_tools(args[1]), indent=2))
    elif args[0] == "call" and len(args) >= 3:
        result = hub.call_tool(args[1], args[2], json.loads(args[3]) if len(args) > 3 else {})
        print(result.text if result.ok else f"ERROR: {result.error}")
        return 0 if result.ok else 1
    else:
        print(main.__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
