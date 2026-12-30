"""Tests for the node agent's Ollama auto-start functionality."""

from __future__ import annotations

import asyncio
import logging
import signal
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fleet_manager.models.config import NodeSettings
from fleet_manager.node.agent import NodeAgent


def _free_port() -> int:
    """Grab an unused TCP port (small race, fine for tests)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def agent():
    settings = NodeSettings(
        node_id="test-node",
        ollama_host="http://localhost:11434",
        router_url="http://localhost:4373",
    )
    return NodeAgent(settings)


@pytest.mark.asyncio
async def test_ensure_ollama_already_running(agent):
    """If Ollama is already healthy, _ensure_ollama returns True immediately."""
    agent.ollama.is_healthy = AsyncMock(return_value=True)

    result = await agent._ensure_ollama()

    assert result is True
    agent.ollama.is_healthy.assert_called_once()


@pytest.mark.asyncio
async def test_ensure_ollama_starts_when_down(agent):
    """If Ollama is down, _ensure_ollama starts it and waits for health."""
    # First call: not healthy. Second call (after start): healthy.
    agent.ollama.is_healthy = AsyncMock(side_effect=[False, True])

    with patch("fleet_manager.node.agent.shutil.which", return_value="/usr/local/bin/ollama"), \
         patch("fleet_manager.node.agent.subprocess.Popen") as mock_popen:
        mock_popen.return_value = MagicMock(pid=12345)

        result = await agent._ensure_ollama()

    assert result is True
    mock_popen.assert_called_once()
    assert agent._ollama_process is not None
    assert agent._ollama_process.pid == 12345


@pytest.mark.asyncio
async def test_ensure_ollama_binary_not_found(agent):
    """If ollama binary is not in PATH, return False."""
    agent.ollama.is_healthy = AsyncMock(return_value=False)

    with patch("fleet_manager.node.agent.shutil.which", return_value=None):
        result = await agent._ensure_ollama()

    assert result is False


@pytest.mark.asyncio
async def test_ensure_ollama_start_fails(agent):
    """If subprocess.Popen raises, return False."""
    agent.ollama.is_healthy = AsyncMock(return_value=False)

    with patch("fleet_manager.node.agent.shutil.which", return_value="/usr/local/bin/ollama"), \
         patch("fleet_manager.node.agent.subprocess.Popen", side_effect=OSError("permission denied")):
        result = await agent._ensure_ollama()

    assert result is False


@pytest.mark.asyncio
async def test_ensure_ollama_timeout(agent):
    """If Ollama never becomes healthy within the timeout, return False."""
    agent.ollama.is_healthy = AsyncMock(return_value=False)

    with patch("fleet_manager.node.agent.shutil.which", return_value="/usr/local/bin/ollama"), \
         patch("fleet_manager.node.agent.subprocess.Popen") as mock_popen, \
         patch("fleet_manager.node.agent._OLLAMA_START_TIMEOUT", 2), \
         patch("fleet_manager.node.agent._OLLAMA_POLL_INTERVAL", 1.0):
        mock_popen.return_value = MagicMock(pid=99999)

        result = await agent._ensure_ollama()

    assert result is False


@pytest.mark.asyncio
async def test_start_exits_if_ollama_unavailable(agent):
    """Agent.start() should return early if Ollama can't be started."""
    agent.ollama.is_healthy = AsyncMock(return_value=False)

    with patch("fleet_manager.node.agent.shutil.which", return_value=None):
        # start() should return without entering the heartbeat loop
        await agent.start()

    # _running should have been set True then exited gracefully
    assert agent._running is True  # set at top of start()


# --- Embedding sidecar bind failure must not crash the node ---
# Regression for docs/issues/embedding-sidecar-bind-failure-crashes-node.md:
# uvicorn's sys.exit(1) on a busy port used to escape create_task() as a
# SystemExit and kill the whole node. We now bind eagerly and fail soft.


def test_bind_sidecar_socket_free_port_returns_socket(agent):
    """A free port yields a bound socket the caller can hand to uvicorn."""
    port = _free_port()

    sock = agent._bind_sidecar_socket("127.0.0.1", port, "test sidecar")

    assert sock is not None
    assert sock.getsockname()[1] == port
    sock.close()


def test_bind_sidecar_socket_busy_port_returns_none(agent):
    """A busy port returns None (fail soft) instead of raising."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    busy_port = holder.getsockname()[1]

    try:
        result = agent._bind_sidecar_socket("127.0.0.1", busy_port, "test sidecar")
        assert result is None  # no OSError, no SystemExit — just soft failure
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_ensure_embedding_server_survives_port_conflict():
    """A busy embedding port disables the sidecar but keeps the node alive.

    Without the eager bind, uvicorn would sys.exit(1) inside the asyncio task
    and the SystemExit would propagate out of the event loop, exiting the
    process. Here the method must simply return with the port set to 0.
    """
    # Pick a free port P, then point ollama_host at P-4 so the vision embedding
    # port (ollama_port + 4) resolves to exactly P. Hold P so the bind conflicts.
    port = _free_port()
    settings = NodeSettings(
        node_id="test-node",
        ollama_host=f"http://localhost:{port - 4}",
        router_url="http://localhost:4373",
    )
    agent = NodeAgent(settings)

    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("0.0.0.0", port))
    holder.listen(1)

    fake_metrics = MagicMock()
    fake_metrics.models_available = [MagicMock(name="dinov2-vit-s14")]

    try:
        with patch(
            "fleet_manager.node.collector._detect_vision_embedding_models",
            return_value=fake_metrics,
        ):
            # Must not raise SystemExit or anything else.
            await agent._ensure_embedding_server()

        assert agent._embedding_port == 0
        assert agent._embedding_server_task is None
    finally:
        holder.close()


# --- Windows: herd-node could not start at all (issue #8) ---
# loop.add_signal_handler is POSIX-only; Windows' ProactorEventLoop raises
# NotImplementedError.  Unguarded, it escaped start() before the heartbeat
# loop, so a Windows node never registered and the router showed an empty
# fleet.  Reported against 0.11.2 on Python 3.15 / Windows 11.


@pytest.mark.asyncio
async def test_drain_handlers_skipped_on_windows(agent):
    """The guard is what makes `herd-node` start on Windows at all.

    Asserting "does not raise" would pass against a loop that happens to
    support the call, so this also proves the call was never attempted.
    """
    loop = asyncio.get_running_loop()

    with patch("fleet_manager.node.agent.sys.platform", "win32"), \
         patch.object(loop, "add_signal_handler") as add_handler:
        agent._install_drain_handlers()

    add_handler.assert_not_called()


@pytest.mark.asyncio
async def test_drain_handlers_installed_on_posix(agent):
    """The guard must not cost POSIX its graceful drain — the whole reason
    the handlers exist.  Both signals, or Ctrl+C stops deregistering."""
    loop = asyncio.get_running_loop()

    with patch("fleet_manager.node.agent.sys.platform", "linux"), \
         patch.object(loop, "add_signal_handler") as add_handler:
        agent._install_drain_handlers()

    assert {c.args[0] for c in add_handler.call_args_list} == {
        signal.SIGTERM,
        signal.SIGINT,
    }


@pytest.mark.asyncio
async def test_windows_node_is_told_it_will_not_deregister(agent, caplog):
    """Silent degradation is the dishonest option: without the handlers a
    stopped Windows node lingers as online until its heartbeat goes stale,
    and an operator who is not told reads that as a bug."""
    with caplog.at_level(logging.INFO, logger="fleet_manager.node.agent"), \
         patch("fleet_manager.node.agent.sys.platform", "win32"):
        agent._install_drain_handlers()

    assert "Windows" in caplog.text
    assert "deregister" in caplog.text


@pytest.mark.asyncio
async def test_unguarded_add_signal_handler_would_have_broken_start(agent):
    """Pins the failure mode itself, not just the guard.

    A loop that raises NotImplementedError (what Windows does) must still let
    _install_drain_handlers return on win32.  If someone removes the platform
    check, this is the test that reproduces issue #8 rather than merely
    noticing a missing branch.
    """
    loop = asyncio.get_running_loop()

    def unsupported(*_args, **_kwargs):
        raise NotImplementedError

    with patch("fleet_manager.node.agent.sys.platform", "win32"), \
         patch.object(loop, "add_signal_handler", side_effect=unsupported):
        agent._install_drain_handlers()  # must not raise


@pytest.mark.asyncio
async def test_failed_discovery_ends_with_one_clear_line(caplog):
    """Behind a firewall that drops UDP 5353 the node used to exit through three
    nested tracebacks with the useful line at the bottom (2026-11-19, a node
    container in a Linux VM). It now logs that line and exits non-zero."""
    agent = NodeAgent(NodeSettings(node_id="lan-node", telemetry=False))
    discoverer = MagicMock()
    discoverer.discover = AsyncMock(
        side_effect=TimeoutError(
            "Could not discover Fleet Manager router via mDNS within 30.0s. "
            "Use --router-url to specify manually."
        )
    )
    with (
        patch.object(agent, "_ensure_ollama", AsyncMock(return_value=True)),
        patch("fleet_manager.node.agent.FleetServiceDiscoverer", return_value=discoverer),
        caplog.at_level(logging.ERROR),
        pytest.raises(SystemExit) as exit_info,
    ):
        await agent.start()
    assert exit_info.value.code == 1
    assert "--router-url" in caplog.text


@pytest.mark.asyncio
async def test_restart_refuses_an_ollama_the_os_runs(agent, monkeypatch):
    """Under launchd or systemd, setting our own env changes nothing for Ollama,
    and would make the node report values Ollama never received."""
    import os

    monkeypatch.delenv("OLLAMA_NUM_PARALLEL", raising=False)
    agent._ensure_ollama = AsyncMock()
    await agent._restart_ollama({"OLLAMA_NUM_PARALLEL": "2"})
    assert "OLLAMA_NUM_PARALLEL" not in os.environ
    agent._ensure_ollama.assert_not_called()


class TestDrainOrdering:
    """A heartbeat already on its way must reach the router before the drain
    signal: arriving after it, it would put the stopped node back online
    (issue #11)."""

    def _agent(self):
        agent = NodeAgent(
            NodeSettings(node_id="gpu-box", router_url="http://router:11435", telemetry=False)
        )
        resp = MagicMock()
        resp.json.return_value = {"status": "draining", "requests_in_progress": 2}
        agent._http = MagicMock()
        agent._http.post = AsyncMock(return_value=resp)
        agent._http.aclose = AsyncMock()
        agent.ollama.close = AsyncMock()
        return agent

    @pytest.mark.asyncio
    async def test_drain_waits_for_a_heartbeat_in_flight(self):
        agent = self._agent()
        await agent._heartbeat_lock.acquire()  # a heartbeat being sent
        drain = asyncio.create_task(agent._drain())
        await asyncio.sleep(0.05)
        agent._http.post.assert_not_called()
        assert agent._draining is True  # no further heartbeat may start
        agent._heartbeat_lock.release()
        await drain
        agent._http.post.assert_called_once()
        assert agent._http.post.call_args.kwargs["json"]["draining"] is True

    @pytest.mark.asyncio
    async def test_logs_what_is_still_running(self, caplog):
        agent = self._agent()
        with caplog.at_level(logging.INFO):
            await agent._drain()
        assert "2 request(s)" in caplog.text
        assert "/fleet/nodes/gpu-box" in caplog.text

    @pytest.mark.asyncio
    async def test_a_second_signal_does_not_drain_twice(self):
        agent = self._agent()
        await agent._drain()
        await agent._drain()
        agent._http.post.assert_called_once()


@pytest.mark.asyncio
async def test_drain_stops_embedding_servers_without_an_error(caplog):
    """A clean stop asks uvicorn to exit rather than cancelling its task, which
    logged the lifespan's CancelledError as an ERROR traceback per server."""
    import uvicorn
    from fastapi import FastAPI

    agent = NodeAgent(NodeSettings(node_id="gpu-box", telemetry=False))
    agent.ollama.close = AsyncMock()
    for _ in range(3):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(FastAPI(), log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        agent._servers.append((server, task))
    while not all(s.started for s, _ in agent._servers):
        await asyncio.sleep(0.01)
    tasks = [t for _, t in agent._servers]

    with caplog.at_level(logging.ERROR):
        await agent._drain()

    assert all(t.done() and not t.cancelled() for t in tasks)
    assert "CancelledError" not in caplog.text
    assert agent._servers == []


class TestLanProxyRetry:
    @pytest.mark.asyncio
    async def test_retries_after_loopback_ip_until_lan_ip_available(self):
        agent = NodeAgent(NodeSettings(node_id="gpu-box", telemetry=False))
        fake_proxy = MagicMock()
        fake_proxy.start = AsyncMock(return_value=True)

        fake_client = AsyncMock()
        fake_client.get = AsyncMock(side_effect=OSError("not reachable"))
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("fleet_manager.node.agent.get_local_ip", return_value="127.0.0.1"),
            patch("fleet_manager.node.agent.OllamaProxy", return_value=fake_proxy),
        ):
            await agent._ensure_lan_proxy()
        assert agent._lan_proxy_checked is False
        assert agent._ollama_proxy is None

        with (
            patch("fleet_manager.node.agent.get_local_ip", return_value="10.0.0.25"),
            patch("fleet_manager.node.agent.httpx.AsyncClient", return_value=fake_client),
            patch("fleet_manager.node.agent.OllamaProxy", return_value=fake_proxy),
        ):
            await agent._ensure_lan_proxy()
        assert agent._lan_proxy_checked is True
        assert agent._ollama_proxy is fake_proxy
        fake_proxy.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_marks_checked_when_ollama_already_reachable_on_lan(self):
        agent = NodeAgent(NodeSettings(node_id="gpu-box", telemetry=False))
        ok_resp = MagicMock(status_code=200)
        fake_client = AsyncMock()
        fake_client.get = AsyncMock(return_value=ok_resp)
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("fleet_manager.node.agent.get_local_ip", return_value="10.0.0.25"),
            patch("fleet_manager.node.agent.httpx.AsyncClient", return_value=fake_client),
        ):
            await agent._ensure_lan_proxy()
            await agent._ensure_lan_proxy()
        assert agent._lan_proxy_checked is True
        assert agent._ollama_proxy is None
        fake_client.get.assert_awaited_once()
