"""The loop's door to outside tools (MCP). No provider is wired yet; when MCP support lands, the loop is its main user.

A provider is anything with these two async methods. The loop never calls a tool for a client: a `use_tool` item can
only come from Orty himself (source "loop" or "operator"), and each call is recorded in the loop session.
"""
from typing import Any, Protocol


class LoopToolProvider(Protocol):
    name: str

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class NullToolProvider:
    """Stands in until MCP is configured: no tools, and any call says so plainly."""

    name = "none"

    async def list_tools(self) -> list[dict[str, Any]]:
        return []

    async def call_tool(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("No MCP tool provider is configured for Orty's loop")
