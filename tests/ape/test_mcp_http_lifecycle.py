"""Exercise the same MCP HTTP lifecycle as a scaffold attempt, using local clients."""

import asyncio
import logging
import signal
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastmcp import Client, FastMCP
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ape.toolkits import mcp_manager
from ape.toolkits.mcp_manager import MCPManager


@pytest.fixture
def manager(monkeypatch):
    # Preserve pytest's process-wide log handlers while exercising the real servers.
    monkeypatch.setattr(MCPManager, "_configure_fastmcp_logger", lambda self: None)
    monkeypatch.setattr(MCPManager, "_configure_uvicorn_logger", lambda self: None)
    return make_manager()


def make_manager():
    task = SimpleNamespace(data=SimpleNamespace(task_id="lifecycle"), register_task_tools=AsyncMock())
    logger = logging.LoggerAdapter(logging.getLogger(__name__), {})
    return MCPManager(task, logger, SimpleNamespace(scaffold_type="claude_code"))


async def assert_listener_closed(url):
    endpoint = urlsplit(url)
    with pytest.raises(ConnectionRefusedError):
        _, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
        writer.close()
        await writer.wait_closed()


def test_http_cleanup_closes_listener_and_finishes_server_tasks(manager):
    async def check():
        # The SSE library starts one watcher per loop. A running sibling includes
        # it in the baseline; every additional task belongs to the new session.
        sibling = make_manager()
        await sibling.setup_http_mode(custom_enabled_tools=set())
        try:
            before = asyncio.all_tasks()
            await manager.setup_http_mode(custom_enabled_tools=set())
            url = manager.get_server_url()
            # A scaffold subprocess can disconnect without sending a session DELETE.
            async with streamable_http_client(url, terminate_on_close=False) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
            await manager.cleanup()
            assert asyncio.all_tasks() <= before
            await assert_listener_closed(url)
        finally:
            await sibling.cleanup()

    asyncio.run(check())


def test_retry_closes_failed_listener_before_replacement_serves(manager, monkeypatch):
    ready = manager._wait_for_http_server_ready
    setup = manager._setup_http_mode_once
    first_url = None
    attempts = []

    async def fail_first_readiness_check(timeout):
        nonlocal first_url
        await ready(timeout)
        if first_url is None:
            first_url = manager._server_url
            raise RuntimeError("injected readiness failure")

    async def check_retry(enabled_tools, attempt):
        attempts.append(attempt)
        if attempt:
            await assert_listener_closed(first_url)
        await setup(enabled_tools, attempt)

    monkeypatch.setattr(manager, "_wait_for_http_server_ready", fail_first_readiness_check)
    monkeypatch.setattr(manager, "_setup_http_mode_once", check_retry)

    async def check():
        await manager.setup_http_mode(custom_enabled_tools=set())
        try:
            assert attempts == [0, 1]
            async with Client(manager.get_server_url()) as client:
                assert await client.list_tools() == []
        finally:
            await manager.cleanup()

    asyncio.run(check())


def test_closing_first_server_preserves_sibling_and_worker_signal_handler(manager):
    async def check():
        original_handler = signal.getsignal(signal.SIGTERM)
        sibling = make_manager()
        await manager.setup_http_mode(custom_enabled_tools=set())
        try:
            await sibling.setup_http_mode(custom_enabled_tools=set())
            assert signal.getsignal(signal.SIGTERM) == original_handler
            await manager.cleanup()
            async with Client(sibling.get_server_url()) as client:
                assert await client.list_tools() == []
        finally:
            await sibling.cleanup()
            await manager.cleanup()
        assert signal.getsignal(signal.SIGTERM) == original_handler

    asyncio.run(check())


def test_cancelling_cleanup_finishes_shutdown_before_delivering_cancellation(manager):
    async def check():
        await manager.setup_http_mode(custom_enabled_tools=set())
        url = manager.get_server_url()
        teardown = asyncio.create_task(manager.cleanup())
        await asyncio.sleep(0)  # Let cleanup request shutdown.
        teardown.cancel()
        with pytest.raises(asyncio.CancelledError):
            await teardown
        await assert_listener_closed(url)
        assert not manager.is_setup
        await manager.cleanup()

    asyncio.run(check())


def test_slow_lifespan_is_reported_and_finishes_after_cleanup_deadline(manager, monkeypatch):
    async def check():
        closing = asyncio.Event()
        allow_exit = asyncio.Event()
        exited = asyncio.Event()

        @asynccontextmanager
        async def lifespan(server):
            yield
            closing.set()
            await allow_exit.wait()
            exited.set()

        async def register(server):
            server.mount(FastMCP("slow-provider", lifespan=lifespan))

        manager.task.register_task_tools = register
        await manager.setup_http_mode(custom_enabled_tools=set())
        url = manager.get_server_url()
        # Use a short deadline for this check. Teardown must still own the lifespan.
        monkeypatch.setattr(mcp_manager, "_HTTP_SHUTDOWN_TIMEOUT", 0.5)
        try:
            with pytest.raises(TimeoutError, match="shutdown"):
                await manager.cleanup()
            assert closing.is_set()
            assert not exited.is_set()
            await assert_listener_closed(url)
        finally:
            allow_exit.set()

        await manager.cleanup()
        assert exited.is_set()
        assert not manager.is_setup

    asyncio.run(check())


def test_stopping_model_relay_leaves_mcp_available(manager, monkeypatch):
    from ape.scaffolds.claude_code.relay import ClaudeCodeRelaySession

    relay = ClaudeCodeRelaySession(mcp_manager._allocate_port(), SimpleNamespace(model_name="local-test"))
    monkeypatch.setattr(relay, "_configure_uvicorn_logging", lambda: None)

    async def check():
        await relay.start()
        try:
            await manager.setup_http_mode(custom_enabled_tools=set())
            await relay.stop()
            # Allow the SSE shutdown watcher (500 ms polling interval) to observe relay shutdown.
            await asyncio.sleep(0.6)
            async with asyncio.timeout(2), Client(manager.get_server_url()) as client:
                await client.list_tools()
        finally:
            await manager.cleanup()
            await relay.stop()

    asyncio.run(check())
