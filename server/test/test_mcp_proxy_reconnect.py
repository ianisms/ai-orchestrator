"""Regression tests for the 2026-12-13 Home Assistant outage.

The tools server lost its upstream MCP connection, removed the proxied tools and then never
reconnected: the tool-list-changed notification raised (a client session that had been closed
with DELETE stays in the session manager with closed streams), the exception escaped
RemoteMCPServer._run and the reconnect task died without a log line.

Run inside the tools image (needs mcp, hypercorn, uvicorn), from any directory:

    python -m unittest discover -s /ai/server/test -p "test_mcp_proxy_reconnect.py" -v
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_SERVER_DIR = Path(__file__).resolve().parents[1] / "tools_server"
if str(TOOLS_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_SERVER_DIR))

import anyio  # noqa: E402
import httpx  # noqa: E402
import mcp.types as types  # noqa: E402
import uvicorn  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

import mcp_proxy  # noqa: E402
from mcp_proxy import MCPServerConfig, RemoteMCPServer  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_for(predicate, timeout: float, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")
        await asyncio.sleep(0.05)


async def _port_open(port: int) -> bool:
    try:
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


class _FakeToolManager:
    def get_tool(self, _name):
        return None


class _FakeServer:
    def __init__(self) -> None:
        self._tool_manager = _FakeToolManager()

    def remove_tool(self, _name: str) -> None:
        return None


def _config(name: str = "fakeha", url: str = "http://127.0.0.1:1/mcp") -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        url=url,
        allowed_tools=set(),
        denied_tools=set(),
        headers={},
        verify_ssl=True,
        sse_method="GET",
        added_prompts=[],
        tool_overrides={},
    )


class ReconnectLoopUnitTest(unittest.IsolatedAsyncioTestCase):
    """RemoteMCPServer._run must keep retrying whatever the notify callback does."""

    async def _run_loop_with_notify(self, notify) -> tuple[int, RemoteMCPServer]:
        remote = RemoteMCPServer(
            config=_config(),
            server=_FakeServer(),
            logger=logging.getLogger("test.proxy"),
            notify_changed=notify,
            retry_seconds=0.02,
        )
        attempts = 0

        async def fake_connect_once() -> None:
            nonlocal attempts
            attempts += 1
            # One proxied tool was registered, then the upstream went away.
            remote._proxies["fakeha__light_on"] = object()
            raise httpx.ConnectError("All connection attempts failed")

        remote._connect_once = fake_connect_once  # type: ignore[method-assign]
        await remote.start()
        await asyncio.sleep(0.5)
        return attempts, remote

    async def _stop(self, remote: RemoteMCPServer) -> None:
        with contextlib.suppress(Exception):
            await remote.stop()

    async def test_loop_survives_notify_that_raises(self) -> None:
        async def notify() -> None:
            raise anyio.ClosedResourceError()

        attempts, remote = await self._run_loop_with_notify(notify)
        try:
            self.assertFalse(remote._task.done(), "reconnect task died after the notify callback raised")
            self.assertGreaterEqual(attempts, 3, "reconnect loop stopped retrying")
        finally:
            await self._stop(remote)

    async def test_loop_survives_notify_that_hangs(self) -> None:
        async def notify() -> None:
            await asyncio.Event().wait()

        original = getattr(mcp_proxy, "NOTIFY_TIMEOUT_S", None)
        mcp_proxy.NOTIFY_TIMEOUT_S = 0.05
        try:
            attempts, remote = await self._run_loop_with_notify(notify)
            try:
                self.assertGreaterEqual(attempts, 3, "reconnect loop is stuck behind a hanging notify")
            finally:
                await self._stop(remote)
        finally:
            if original is None:
                del mcp_proxy.NOTIFY_TIMEOUT_S
            else:
                mcp_proxy.NOTIFY_TIMEOUT_S = original


class OutageEndToEndTest(unittest.IsolatedAsyncioTestCase):
    """The real tools_server/app.py against a local stand-in for Home Assistant."""

    async def asyncSetUp(self) -> None:
        # Registered first: cleanups also run when the rest of setUp fails, so a missing
        # dependency cannot leave RemoteMCPServer patched for the tests that follow.
        self._remotes: list[RemoteMCPServer] = []
        self._app_task: asyncio.Task | None = None
        self._upstream_server: uvicorn.Server | None = None
        self._upstream_task: asyncio.Task | None = None
        self._old_env: dict[str, str | None] = {}
        self._orig_init = RemoteMCPServer.__init__
        self._orig_ping = RemoteMCPServer._ping_loop
        self._tmp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self._cleanup)
        tmp = Path(self._tmp.name)
        self.upstream_port = _free_port()
        self.front_port = _free_port()
        (tmp / "tools").mkdir()
        (tmp / "mcp-servers.yaml").write_text(
            "mcp_servers:\n"
            '  - name: "fakeha"\n'
            f'    url: "http://127.0.0.1:{self.upstream_port}/mcp"\n',
            encoding="utf-8",
        )
        self._env = {
            "TOOLS_MCP_HOST": "127.0.0.1",
            "TOOLS_MCP_PORT": str(self.front_port),
            "TOOLS_DIR": str(tmp / "tools"),
            "TOOLS_MCP_SERVERS_CONFIG": str(tmp / "mcp-servers.yaml"),
            "TOOLS_GLOBAL_CONFIG_PATH": str(tmp / "absent.yaml"),
            "TOOLS_CONFIG_PATH": str(tmp / "absent2.yaml"),
            "LOG_LEVEL": "WARNING",
        }
        self._old_env = {key: os.environ.get(key) for key in self._env}
        os.environ.update(self._env)

        # Speed the proxy up: 0.2 s retry and 0.2 s ping in place of 10 s and 60 s.
        orig_init = self._orig_init
        remotes = self._remotes

        def fast_init(remote, *args, **kwargs):
            kwargs["retry_seconds"] = 0.2
            orig_init(remote, *args, **kwargs)
            remotes.append(remote)

        async def fast_ping(remote, session, closed_event):
            while not closed_event.is_set():
                await asyncio.sleep(0.2)
                try:
                    await session.send_ping()
                except Exception:
                    closed_event.set()

        RemoteMCPServer.__init__ = fast_init  # type: ignore[method-assign]
        RemoteMCPServer._ping_loop = fast_ping  # type: ignore[method-assign]

        await self._start_upstream()

        import app as tools_app

        self._app_task = asyncio.create_task(tools_app.main(), name="tools_app_main")
        await _wait_for(lambda: _port_open(self.front_port), 20, "tools server port")

    async def _cleanup(self) -> None:
        # app.main() never stops its proxy manager, so end the reconnect loops here.
        for remote in self._remotes:
            remote._running = False
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(remote.stop(), timeout=5)
        if self._app_task is not None:
            self._app_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._app_task, timeout=5)
        await self._stop_upstream()
        RemoteMCPServer.__init__ = self._orig_init  # type: ignore[method-assign]
        RemoteMCPServer._ping_loop = self._orig_ping  # type: ignore[method-assign]
        for key, value in self._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    async def _start_upstream(self) -> None:
        upstream = FastMCP(name="fakeha", host="127.0.0.1", port=self.upstream_port, streamable_http_path="/mcp")

        @upstream.tool()
        def light_on(name: str) -> str:
            """Turn on a light."""
            return f"on:{name}"

        config = uvicorn.Config(
            upstream.streamable_http_app(), host="127.0.0.1", port=self.upstream_port, log_level="warning"
        )
        self._upstream_server = uvicorn.Server(config)
        self._upstream_task = asyncio.create_task(self._upstream_server.serve(), name="fake_upstream")
        await _wait_for(lambda: _port_open(self.upstream_port), 10, "upstream port")

    async def _stop_upstream(self) -> None:
        if self._upstream_server is None or self._upstream_task is None:
            return
        self._upstream_server.should_exit = True
        self._upstream_server.force_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self._upstream_task, timeout=10)
        self._upstream_server = None
        self._upstream_task = None

    async def test_proxy_reconnects_and_notifies_after_upstream_outage(self) -> None:
        url = f"http://127.0.0.1:{self.front_port}/mcp"
        notifications = 0

        async def on_message(message) -> None:
            nonlocal notifications
            if isinstance(message, types.ServerNotification) and isinstance(
                message.root, types.ToolListChangedNotification
            ):
                notifications += 1

        async def tool_names(session: ClientSession) -> set[str]:
            return {tool.name for tool in (await session.list_tools()).tools}

        # 1. A short-lived client connects and closes cleanly (sends DELETE), like a one-off
        #    retry session, a test client or an orchestrator restart. Its transport stays in
        #    the session manager, terminated, with closed streams.
        async with streamable_http_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()

        # 2. The long-lived client: the orchestrator.
        async with streamable_http_client(url) as (read, write, _):
            async with ClientSession(read, write, message_handler=on_message) as session:
                await session.initialize()

                async def has_tool() -> bool:
                    return "fakeha__light_on" in await tool_names(session)

                await _wait_for(has_tool, 10, "proxied tool to be registered")
                await asyncio.sleep(0.3)  # let the standalone GET stream attach
                seen_before = notifications

                # 3. Home Assistant goes away.
                await self._stop_upstream()

                async def tool_gone() -> bool:
                    return "fakeha__light_on" not in await tool_names(session)

                await _wait_for(tool_gone, 15, "proxied tool to be removed after the outage")

                # 4. Home Assistant comes back. The proxy must reconnect by itself.
                await self._start_upstream()
                await _wait_for(has_tool, 15, "proxied tool to come back after the upstream returned")

                # 5. The long-lived client was told about both changes.
                await _wait_for(
                    lambda: notifications - seen_before >= 2,
                    5,
                    "tool-list-changed notifications (removed, then registered) on the live session",
                )


if __name__ == "__main__":
    unittest.main()
