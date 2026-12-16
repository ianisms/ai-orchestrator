"""The orchestrator's cached tool list must not stay stale.

On 2026-12-13 the tools server dropped its 24 Home Assistant tools and the list-changed
notification never arrived. The orchestrator kept offering the cached list for 18 hours and
every call came back "Unknown tool". Three cases, each against a real MCP server on loopback:

  1. a tool disappears with no notification: the periodic refresh picks it up;
  2. a call returns "Unknown tool": the list is refreshed at once;
  3. the tools server restarts (the session id is no longer known): the client reconnects
     without waiting for a user turn to hit the error.

Run inside the orchestrator image, from any directory.
"""
from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import unittest
from pathlib import Path

# modules/ must come before modules/orchestrator: both contain a package named "tools".
MODULES_ROOT = Path(__file__).resolve().parents[1] / "modules"
for _p in (MODULES_ROOT / "orchestrator", MODULES_ROOT):
    while str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

import uvicorn  # noqa: E402
import mcp.types as types  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

from orchestrator.tools.mcp_client import MCPToolClient  # noqa: E402
from tools import registry as tools_registry  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _cached_names() -> set[str]:
    return {tool["function"]["name"] for tool in tools_registry.list_tools()}


async def _wait_for(predicate, timeout: float, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}; cached tools: {sorted(_cached_names())}")
        await asyncio.sleep(0.05)


def _reset_sse_exit_state() -> None:
    # sse-starlette keeps a process-wide "server is exiting" flag. Each test here starts and
    # stops its own server on its own event loop, so clear the flag left by the previous one.
    try:
        from sse_starlette.sse import AppStatus
    except Exception:
        return
    AppStatus.should_exit = False
    if hasattr(AppStatus, "should_exit_event"):
        AppStatus.should_exit_event = None


class _ToolsServer:
    def __init__(self, port: int, tool_names: tuple[str, ...]) -> None:
        self.mcp = FastMCP(name="tools", host="127.0.0.1", port=port, streamable_http_path="/mcp")
        for name in tool_names:
            self.mcp.add_tool(lambda: "ok", name=name, description=f"{name} tool")
        config = uvicorn.Config(self.mcp.streamable_http_app(), host="127.0.0.1", port=port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        self._server.should_exit = True
        self._server.force_exit = True
        if self._task is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._task, timeout=10)


class StaleToolListTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _reset_sse_exit_state()
        tools_registry.set_tools([])
        self.port = _free_port()
        self.server = _ToolsServer(self.port, ("alpha", "beta"))
        await self.server.start()
        self.client = MCPToolClient(f"http://127.0.0.1:{self.port}/mcp", retry_delay_s=0.2)

    async def asyncTearDown(self) -> None:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.client.stop(), timeout=5)
        await self.server.stop()
        tools_registry.set_tools([])

    async def _connect(self, refresh_interval_s: float) -> None:
        self.client._refresh_interval_s = refresh_interval_s
        self.client.start()
        self.assertTrue(await self.client.wait_ready(timeout=10))
        self.assertEqual(_cached_names(), {"alpha", "beta"})

    async def test_periodic_refresh_picks_up_a_change_without_notification(self) -> None:
        await self._connect(refresh_interval_s=0.3)
        self.server.mcp.remove_tool("beta")  # no list-changed notification is sent
        await _wait_for(lambda: _cached_names() == {"alpha"}, 5, "the cached list to drop 'beta'")

    async def test_unknown_tool_result_refreshes_the_list(self) -> None:
        await self._connect(refresh_interval_s=0)  # timer off: only the call can trigger it
        self.server.mcp.remove_tool("beta")
        result = await self.client.call_tool("beta", {})
        self.assertIn("Unknown tool", result)
        await _wait_for(lambda: _cached_names() == {"alpha"}, 5, "the cached list to drop 'beta'")

    async def test_tools_server_restart_is_noticed_without_a_tool_call(self) -> None:
        await self._connect(refresh_interval_s=0.3)
        old_session = self.client._session
        # What a tools-server restart looks like to the client: the server no longer knows
        # the session id (it answers 400, as in the orchestrator log of 2026-12-14 17:14:15),
        # and the tool list may differ.
        self.server.mcp.session_manager._server_instances.clear()
        self.server.mcp.remove_tool("beta")
        self.server.mcp.add_tool(lambda: "ok", name="gamma", description="gamma tool")

        def reconnected() -> bool:
            session = self.client._session
            return session is not None and session is not old_session and _cached_names() == {"alpha", "gamma"}

        await _wait_for(reconnected, 15, "a new session and the new tool list")

    async def test_tool_call_after_tools_server_restart_succeeds_first_time(self) -> None:
        # Timer off: only the tool call itself can notice the dead session.
        await self._connect(refresh_interval_s=0)
        old_session = self.client._session

        async def rejected(*_args, **_kwargs):
            # What mcp raises when the server answers 404 for a session id it no longer knows
            # (seen live on 2026-12-14 22:41:37 UTC after the tools container was recreated).
            from mcp.shared.exceptions import McpError
            raise McpError(types.ErrorData(code=32600, message="Session terminated"))

        old_session.send_request = rejected  # type: ignore[method-assign]
        text = await self.client.call_tool("alpha", {})
        self.assertFalse(text.startswith("Tool error"), text)

        def reconnected() -> bool:
            session = self.client._session
            return session is not None and session is not old_session

        await _wait_for(reconnected, 15, "a new long-lived session")
        self.assertFalse((await self.client.call_tool("alpha", {})).startswith("Tool error"))

    async def test_other_tool_call_errors_are_not_retried(self) -> None:
        await self._connect(refresh_interval_s=0)
        old_session = self.client._session
        calls = 0

        async def broken(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("connection reset while the tool was running")

        old_session.send_request = broken  # type: ignore[method-assign]
        text = await self.client.call_tool("alpha", {})
        self.assertTrue(text.startswith("Tool error"), text)
        self.assertEqual(calls, 1)
        self.assertIs(self.client._session, old_session)


    async def _hang_then_count_repeats(self, **call_kw) -> tuple[str, int]:
        """The long-lived session never answers; count how often the call is sent again."""
        await self._connect(refresh_interval_s=0)
        repeats = 0

        async def never_answers(*_args, **_kwargs):
            await asyncio.sleep(60)

        async def one_off(name, arguments):
            nonlocal repeats
            repeats += 1
            return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

        self.client._session.send_request = never_answers  # type: ignore[method-assign]
        self.client._call_tool_one_off = one_off  # type: ignore[method-assign]
        text = await self.client.call_tool("alpha", {}, **call_kw)
        return text, repeats

    async def test_timed_out_call_is_not_sent_twice(self) -> None:
        # The first request may have run on the tools server: a repeat would add the
        # shopping list item, or apply the volume step, a second time.
        text, repeats = await self._hang_then_count_repeats()
        self.assertEqual(repeats, 0)
        self.assertTrue(text.startswith("Tool error"), text)
        self.assertIn("timed out", text)

    async def test_timed_out_read_is_repeated_when_the_caller_allows_it(self) -> None:
        text, repeats = await self._hang_then_count_repeats(retry_on_timeout=True)
        self.assertEqual(repeats, 1)
        self.assertEqual(text, "ok")


if __name__ == "__main__":
    unittest.main()
