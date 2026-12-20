import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from service.integrations.mcp_client import McpConfigError, McpHub, parse_config  # noqa: E402

FAKE = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def http_url():
    port = _free_port()
    proc = subprocess.Popen([sys.executable, FAKE, "http", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.2)
    yield f"http://127.0.0.1:{port}/mcp"
    proc.terminate()
    proc.wait(timeout=10)


def _hub(spec, environ=None):
    return McpHub(parse_config({"servers": {"fake": spec}}), environ or {})


def test_http_list_and_call_with_allowlist_and_token(http_url):
    hub = _hub(
        {"url": http_url, "token_env": "FAKE_TOKEN", "headers": {"X-Agent-Id": "orty"}, "allow_tools": ["echo", "whoami"]},
        {"FAKE_TOKEN": "s3cret"},
    )
    tools = {t["name"]: t for t in hub.list_tools("fake")}
    assert tools["echo"]["allowed"] and not tools["boom"]["allowed"]
    assert hub.call_tool("fake", "echo", {"text": "hi"}).text == "echo:hi"
    assert hub.call_tool("fake", "whoami").text == "agent=orty bearer=yes"


def test_tool_outside_allowlist_is_refused_without_a_request():
    hub = _hub({"url": "http://127.0.0.1:1/mcp", "allow_tools": ["echo"]})  # nothing listens here
    result = hub.call_tool("fake", "boom")
    assert not result.ok and "not allowed" in result.error


def test_tool_error_and_connection_failure_are_reported_not_raised(http_url):
    assert not _hub({"url": http_url, "allow_tools": ["boom"]}).call_tool("fake", "boom").ok
    down = _hub({"url": "http://127.0.0.1:1/mcp", "allow_tools": ["*"], "timeout_seconds": 3}).call_tool("fake", "echo", {"text": "x"})
    assert not down.ok and down.error


def test_stdio_server():
    hub = _hub({"transport": "stdio", "command": sys.executable, "args": [FAKE, "stdio"], "allow_tools": ["*"]})
    assert hub.call_tool("fake", "echo", {"text": "yo"}).text == "echo:yo"


def test_missing_token_variable_is_a_clear_error(http_url):
    result = _hub({"url": http_url, "token_env": "NOPE", "allow_tools": ["*"]}).call_tool("fake", "echo", {"text": "x"})
    assert not result.ok and "NOPE" in result.error


@pytest.mark.parametrize("spec", [
    {"url": "ftp://x"},
    {"transport": "stdio"},
    {"url": "http://x/mcp", "token": "inline-secret"},
    {"url": "http://x/mcp", "allow_tools": "echo"},
    {"transport": "carrier-pigeon"},
])
def test_bad_config_is_rejected(spec):
    with pytest.raises(McpConfigError):
        parse_config({"servers": {"s": spec}})


def test_from_env_reads_file_and_missing_file_means_no_servers(tmp_path):
    assert McpHub.from_env({"ORTY_MCP_CONFIG": str(tmp_path / "none.json")}).list_servers() == []
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"servers": {"v": {"url": "http://127.0.0.1:8765/mcp", "allow_tools": ["speak"]}}}))
    assert McpHub.from_env({"ORTY_MCP_CONFIG": str(cfg)}).list_servers() == [
        {"name": "v", "transport": "http", "allow_tools": ["speak"]}
    ]
    cfg.write_text("{nope")
    with pytest.raises(McpConfigError):
        McpHub.from_env({"ORTY_MCP_CONFIG": str(cfg)})


def test_works_when_called_from_inside_a_running_event_loop():
    import asyncio

    async def inner():
        return McpHub({}, {}).list_servers()

    assert asyncio.run(inner()) == []
    hub = _hub({"transport": "stdio", "command": sys.executable, "args": [FAKE, "stdio"], "allow_tools": ["*"]})

    async def call_in_loop():
        return hub.call_tool("fake", "echo", {"text": "loop"})

    assert asyncio.run(call_in_loop()).text == "echo:loop"
