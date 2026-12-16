"""The MCP client is agent-side infrastructure. Product code must not import it yet.

When the agent layer that uses it exists, list that module in ALLOWED and say why.
"""
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "service"
ALLOWED = {"mcp_client.py"}


def test_only_allowed_modules_reference_the_mcp_client():
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if p.name not in ALLOWED and "mcp_client" in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


def test_no_http_route_exposes_mcp_calls():
    routes = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (SRC / "api" / "routes").glob("*.py"))
    assert "/mcp" not in routes
