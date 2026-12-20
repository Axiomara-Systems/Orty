"""Tiny MCP server for tests: `python fake_mcp_server.py stdio` or `... http <port>`."""
import sys

from mcp.server.fastmcp import Context, FastMCP

port = int(sys.argv[2]) if len(sys.argv) > 2 else 8000
mcp = FastMCP("fake", host="127.0.0.1", port=port, stateless_http=True, json_response=True)


@mcp.tool()
def echo(text: str) -> str:
    """Return the text."""
    return f"echo:{text}"


@mcp.tool()
def whoami(ctx: Context) -> str:
    """Return the agent id and whether a bearer token arrived."""
    headers = ctx.request_context.request.headers if ctx.request_context.request else {}
    return f"agent={headers.get('x-agent-id', '-')} bearer={'yes' if headers.get('authorization', '').startswith('Bearer ') else 'no'}"


@mcp.tool()
def boom() -> str:
    """Always fails."""
    raise RuntimeError("boom")


if __name__ == "__main__":
    mcp.run("stdio" if sys.argv[1] == "stdio" else "streamable-http")
