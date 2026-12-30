"""Node agent — runs on each device, collects metrics, sends heartbeats."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import httpx
import psutil

from fleet_manager.common.discovery import FleetServiceDiscoverer
from fleet_manager.common.logging_config import UVICORN_LOG_CONFIG
from fleet_manager.common.ollama_client import OllamaClient
from fleet_manager.common.system_metrics import get_local_ip
from fleet_manager.models.config import NodeSettings
from fleet_manager.node.collector import collect_heartbeat
from fleet_manager.node.ollama_proxy import OllamaProxy

if TYPE_CHECKING:
    import uvicorn

logger = logging.getLogger(__name__)

# One summary line per this many SUCCESSFUL heartbeats.  The line is emitted
# only after a send succeeds, so its *absence* is the outage signal and a
# counter that goes backwards means the agent restarted.  Both are easy to
# misread from timestamps alone -- at the default 5s interval the line lands
# every ~5 min, so a naive "gap > 2 min" scan flags every healthy interval as
# an outage.  The line therefore states its own sampling rate; see the format
# in the heartbeat loop below.
HEARTBEAT_SUMMARY_EVERY = 60

# How long to wait for Ollama to become healthy after starting it.
_OLLAMA_START_TIMEOUT = 30
_OLLAMA_POLL_INTERVAL = 1.0


class NodeAgent:
    def __init__(self, settings: NodeSettings):
        self.settings = settings
        self.node_id = settings.node_id or socket.gethostname().split(".")[0]
        self.ollama = OllamaClient(settings.ollama_host)
        self.router_url: str | None = settings.router_url or None
        self._http: httpx.AsyncClient | None = None
        self._running = False
        # Set by ``_drain``.  The lock orders a heartbeat already on its way
        # before the drain signal: one landing after it would put the node
        # back online at the router, which would route to a machine about to
        # lose its Ollama, and call it an outage when it went quiet (#11).
        self._draining = False
        self._heartbeat_lock = asyncio.Lock()
        self._capacity_learner = None
        self._ollama_process: subprocess.Popen | None = None
        self._ollama_proxy: OllamaProxy | None = None
        self._lan_proxy_checked: bool = False
        self._image_server_task: asyncio.Task | None = None
        self._image_port: int = 0
        self._transcription_process: subprocess.Popen | None = None
        self._transcription_port: int = 0
        self._embedding_server_task: asyncio.Task | None = None
        self._embedding_port: int = 0
        self._text_embedding_server_task: asyncio.Task | None = None
        self._text_embedding_port: int = 0
        # The in-process uvicorn servers (image, vision and text embeddings),
        # stopped by asking each to exit (``_stop_servers``).  Cancelling the
        # task instead made uvicorn log its lifespan's CancelledError as an
        # ERROR traceback, three per clean stop.
        self._servers: list[tuple[uvicorn.Server, asyncio.Task]] = []

        # MLX backend (Phase 2 of docs/plans/mlx-backend-for-large-models.md).
        # When FLEET_NODE_MLX_ENABLED is true the node agent advertises models
        # from mlx_lm.server alongside Ollama's in each heartbeat.  Phase 3
        # MLX backend: the node manages `mlx_lm.server` subprocess(es) via the
        # supervisor set, configured entirely through FLEET_NODE_MLX_SERVERS.
        # Health, models, and per-server status are collected from the set at
        # heartbeat time — there is no separate poll-only client path.
        if getattr(settings, "mlx_enabled", False):
            logger.info("MLX backend enabled on node — managing servers via FLEET_NODE_MLX_SERVERS")
        self._mlx_supervisor_set = None  # MlxSupervisorSet | None

    async def _ensure_ollama(self) -> bool:
        """Check if Ollama is running; if not, try to start it.

        Returns True if Ollama is healthy, False if we couldn't start it.
        """
        if await self.ollama.is_healthy():
            logger.info(f"Ollama is healthy at {self.settings.ollama_host}")
            return True

        logger.warning(
            f"Ollama is not reachable at {self.settings.ollama_host}, attempting to start it..."
        )

        ollama_bin = shutil.which("ollama")
        if not ollama_bin:
            logger.error(
                "Ollama binary not found in PATH. "
                "Install Ollama from https://ollama.com and try again."
            )
            return False

        # Start 'ollama serve' as a detached background process.
        # Bind to 0.0.0.0 so the router can reach us over the LAN.
        import os

        env = os.environ.copy()
        env.setdefault("OLLAMA_HOST", "0.0.0.0:11434")
        try:
            # Detach child so it survives parent exit
            popen_kwargs: dict = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            self._ollama_process = subprocess.Popen(
                [ollama_bin, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **popen_kwargs,
            )
            logger.info(
                f"Started ollama serve (pid={self._ollama_process.pid}, "
                f"OLLAMA_HOST={env['OLLAMA_HOST']})"
            )
        except Exception as e:
            logger.error(f"Failed to start Ollama: {e}")
            return False

        # Wait for Ollama to become healthy
        for _i in range(int(_OLLAMA_START_TIMEOUT / _OLLAMA_POLL_INTERVAL)):
            await asyncio.sleep(_OLLAMA_POLL_INTERVAL)
            if await self.ollama.is_healthy():
                logger.info("Ollama is now running and healthy")
                return True

        logger.error(
            f"Ollama did not become healthy within {_OLLAMA_START_TIMEOUT}s. "
            "Check if another instance is already running or if port is in use."
        )
        return False

    def _install_drain_handlers(self) -> None:
        """Drain on SIGTERM/SIGINT where the event loop supports it.

        ``add_signal_handler`` is a POSIX-only API: Windows runs a
        ``ProactorEventLoop``, which raises ``NotImplementedError``.  Calling it
        unguarded here meant ``herd-node`` could not start on Windows *at all* —
        the exception escaped ``start()`` before the heartbeat loop, so a node
        never registered and the router showed an empty fleet.  Reported as
        issue #8 against 0.11.2 on Python 3.15 / Windows 11, with the diagnosis
        and this guard; the reporter also noted this was the one unguarded call,
        while ``_ensure_ollama`` already branched on ``win32`` for its Popen
        flags.

        The consequence is logged rather than swallowed: without these handlers
        Ctrl+C kills the process instead of running ``_drain()``, so the node
        does not deregister and the router carries it as online until the
        heartbeat goes stale.  That is a real difference in behaviour on a
        platform we claim to support, and an operator who is not told will read
        the stale node as a bug.  The message deliberately offers no
        alternative command, because there is none: ``_drain`` is node-
        initiated (it POSTs ``draining`` to the router's heartbeat route) and
        nothing lets the router ask a node to drain.
        """
        if sys.platform == "win32":
            logger.info(
                "Windows: no SIGTERM/SIGINT drain handlers (the event loop "
                "does not support them). Stopping this node will not "
                "deregister it — the router keeps it until the heartbeat "
                "goes stale, then marks it offline. There is no remote drain "
                "command; drain is node-initiated."
            )
            return

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(self._drain()))

    async def start(self):
        """Main entry point. Discovers router, registers, starts polling."""
        self._running = True
        self._http = httpx.AsyncClient(timeout=10.0)

        # Ensure Ollama is running before we begin
        if not await self._ensure_ollama():
            logger.error("Cannot proceed without Ollama. Exiting.")
            return

        # Initialize capacity learner if enabled
        if self.settings.enable_capacity_learning:
            mem = psutil.virtual_memory()
            total_gb = mem.total / (1024**3)
            from fleet_manager.node.capacity_learner import AdaptiveCapacityLearner

            self._capacity_learner = AdaptiveCapacityLearner(
                total_memory_gb=total_gb,
                data_dir=self.settings.data_dir,
                node_id=self.node_id,
            )
            logger.info(
                f"Capacity learning enabled: {total_gb:.0f}GB total memory, "
                f"{self._capacity_learner.days_observed} days observed"
            )

        # Discover router if not configured
        if not self.router_url:
            logger.info("Discovering Fleet Manager router via mDNS...")
            discoverer = FleetServiceDiscoverer(self.settings.mdns_service_type)
            try:
                ip, port = await discoverer.discover()
            except (TimeoutError, OSError) as exc:
                # Its message already says what to do (--router-url).  Raised,
                # it reached the user as three nested tracebacks with that line
                # at the bottom (a container behind a firewall that drops UDP
                # 5353, 2026-11-19).  Exit non-zero so a restart policy retries.
                logger.error(f"{exc} Exiting.")
                raise SystemExit(1) from None
            self.router_url = f"http://{ip}:{port}"
            logger.info(f"Found router at {self.router_url}")
        else:
            logger.info(f"Using configured router at {self.router_url}")

        # Auto-start LAN proxy if Ollama is only on localhost
        await self._ensure_lan_proxy()

        # Start image generation server if mflux is available
        await self._ensure_image_server()

        # Start transcription server if mlx-qwen3-asr is available
        await self._ensure_transcription_server()

        # Start vision embedding server if models are downloaded
        await self._ensure_embedding_server()

        # Start native text embedding server if fastembed is installed
        await self._ensure_text_embedding_server()

        # Phase 3: MLX subprocess auto-start (docs/plans/mlx-backend-for-large-models.md)
        await self._ensure_mlx_server()

        # Community telemetry is sent by the ROUTER, not here.  A node cannot
        # know the fleet is one fleet: v1 sent per-node, so a 3-Mac herd showed
        # up as 3 installs and any fleet-wide total was multiplied by the node
        # count.  See server/community_telemetry.py.

        # Install signal handlers for graceful drain
        self._install_drain_handlers()

        # Prime psutil cpu_percent (first call always returns 0.0)
        psutil.cpu_percent(interval=None)

        logger.info(f"Node agent started: {self.node_id}")
        logger.info(f"Ollama: {self.settings.ollama_host}")
        logger.info(f"Router: {self.router_url}")
        logger.info(f"Heartbeat interval: {self.settings.heartbeat_interval}s")

        self._ollama_failures = 0
        self._connection_failures = 0  # Since last successful heartbeat
        self._connection_failures_total = 0  # Since agent start
        heartbeat_count = 0
        last_summary_at = time.monotonic()

        while self._running:
            try:
                payload = await collect_heartbeat(
                    self.node_id,
                    self.ollama,
                    self.settings.ollama_host,
                    capacity_learner=self._capacity_learner,
                    mlx_supervisor_set=self._mlx_supervisor_set,
                    mlx_bind_host=getattr(
                        self.settings,
                        "mlx_bind_host",
                        "127.0.0.1",
                    ),
                    # So the backend-client probe can exclude the router: it
                    # proxies to our Ollama over the LAN and is the one remote
                    # peer that must never be reported as a bypasser.
                    router_url=self.router_url or "",
                    gpu_memory_gb=self.settings.gpu_memory_gb,
                )
                if self._image_port:
                    payload.image_port = self._image_port
                if self._transcription_port:
                    payload.transcription_port = self._transcription_port
                if self._embedding_port:
                    payload.vision_embedding_port = self._embedding_port
                if self._text_embedding_port:
                    payload.text_embedding_port = self._text_embedding_port
                payload.connection_failures = self._connection_failures
                payload.connection_failures_total = self._connection_failures_total
                async with self._heartbeat_lock:
                    if self._draining:
                        break
                    await self._send_heartbeat(payload)
                # Reset recent failures on successful heartbeat
                if self._connection_failures > 0:
                    logger.info(
                        f"Router reconnected after {self._connection_failures} "
                        f"failed attempts ({self._connection_failures_total} total)"
                    )
                self._connection_failures = 0
                self._ollama_failures = 0
                heartbeat_count += 1

                if heartbeat_count % HEARTBEAT_SUMMARY_EVERY == 0:
                    models_loaded = len(payload.ollama.models_loaded) if payload.ollama else 0
                    models_available = len(payload.ollama.models_available) if payload.ollama else 0
                    now_m = time.monotonic()
                    span_m = (now_m - last_summary_at) / 60.0
                    last_summary_at = now_m
                    logger.info(
                        f"Heartbeat #{heartbeat_count} "
                        f"({HEARTBEAT_SUMMARY_EVERY} ok in {span_m:.1f}m, "
                        f"1 line per {HEARTBEAT_SUMMARY_EVERY} ok sends): "
                        f"cpu={payload.cpu.utilization_pct:.0f}%, "
                        f"mem={payload.memory.used_gb:.1f}/{payload.memory.total_gb:.0f}GB "
                        f"({payload.memory.pressure.value}), "
                        # The agent's OWN memory, in the line that already gives
                        # this file its only long-run history.  System memory
                        # above is dominated by Ollama's resident weights, which
                        # is exactly why a 28 GB leak in THIS process left no
                        # trace anywhere (docs/issues.md, 2026-10-02).  `peak` is
                        # the diagnostic half: ONNX Runtime keeps the high-water
                        # mark, so current alone reads innocent afterwards.
                        f"self={payload.process_memory.footprint_gb:.2f}GB "
                        f"(peak {payload.process_memory.peak_gb:.2f}GB), "
                        f"models={models_loaded} loaded/{models_available} available"
                    )

            except httpx.ConnectError as e:
                self._connection_failures += 1
                self._connection_failures_total += 1
                logger.warning(f"Cannot reach router at {self.router_url}: {e}")
            except httpx.ConnectTimeout:
                self._connection_failures += 1
                self._connection_failures_total += 1
                logger.warning(
                    f"Connection to router timed out at {self.router_url} "
                    f"(is the firewall blocking port?)"
                )
            except httpx.HTTPStatusError as e:
                logger.error(
                    f"Router rejected heartbeat: HTTP {e.response.status_code} "
                    f"from {self.router_url}"
                )
            except Exception as e:
                if self._draining:
                    break  # the drain is closing the clients this cycle was using
                logger.warning(f"Heartbeat cycle failed: {type(e).__name__}: {e}")

                # If Ollama keeps failing, try to restart it
                if not await self.ollama.is_healthy():
                    self._ollama_failures += 1
                    logger.warning(
                        f"Ollama health check failed "
                        f"(consecutive failures: {self._ollama_failures})"
                    )
                    if self._ollama_failures >= 3:
                        logger.warning("Ollama appears down, attempting restart...")
                        await self._ensure_ollama()
                        self._ollama_failures = 0

            if not self._lan_proxy_checked and not self._draining:
                await self._ensure_lan_proxy()

            await asyncio.sleep(self.settings.heartbeat_interval)

    async def _ensure_lan_proxy(self):
        """Start a LAN proxy if Ollama is only listening on localhost.

        This makes Ollama reachable by the router over the network without
        requiring manual OLLAMA_HOST configuration on each node.
        """
        if self._lan_proxy_checked:
            return

        from urllib.parse import urlparse

        parsed = urlparse(self.settings.ollama_host)
        ollama_port = parsed.port or 11434

        lan_ip = get_local_ip()
        if not lan_ip or lan_ip == "127.0.0.1":
            return  # Can't determine LAN IP yet; heartbeat loop will retry

        # Test if Ollama is already reachable on the LAN IP
        try:
            async with httpx.AsyncClient() as test:
                resp = await test.get(f"http://{lan_ip}:{ollama_port}/", timeout=2)
                if resp.status_code == 200:
                    logger.info(
                        f"Ollama already reachable on LAN at "
                        f"{lan_ip}:{ollama_port}, no proxy needed"
                    )
                    self._lan_proxy_checked = True
                    return
        except Exception:
            pass  # Not reachable — need the proxy

        self._ollama_proxy = OllamaProxy(
            listen_host=lan_ip,
            listen_port=ollama_port,
            target_host=parsed.hostname or "127.0.0.1",
            target_port=ollama_port,
        )
        if await self._ollama_proxy.start():
            self._lan_proxy_checked = True
            logger.info(
                f"LAN proxy active: router can reach Ollama at http://{lan_ip}:{ollama_port}"
            )
        else:
            self._ollama_proxy = None

    async def _ensure_image_server(self):
        """Start a lightweight HTTP server for image generation if mflux is available."""
        from fleet_manager.node.collector import _detect_image_models

        image_metrics = _detect_image_models()
        if not image_metrics or not image_metrics.models_available:
            logger.debug("No mflux binaries found, skipping image server")
            return

        from urllib.parse import urlparse

        parsed = urlparse(self.settings.ollama_host)
        ollama_port = parsed.port or 11434
        image_port = ollama_port + 2  # 11434 → 11436

        try:
            import uvicorn
            from fastapi import FastAPI

            from fleet_manager.node.image_server import router as image_router

            app = FastAPI(title="Herd Image Server")
            app.include_router(image_router)

            config = uvicorn.Config(
                app,
                host="0.0.0.0",
                port=image_port,
                log_level="warning",
                log_config=UVICORN_LOG_CONFIG,
            )
            server = uvicorn.Server(config)
            self._image_server_task = asyncio.create_task(server.serve())
            self._servers.append((server, self._image_server_task))
            self._image_port = image_port

            models = ", ".join(m.name for m in image_metrics.models_available)
            logger.info(f"Image server started on 0.0.0.0:{image_port} (models: {models})")
        except Exception as e:
            logger.warning(f"Failed to start image server: {repr(e)}")
            self._image_port = 0

    async def _ensure_transcription_server(self):
        """Start mlx-qwen3-asr serve if available."""
        from fleet_manager.node.collector import _detect_transcription_models

        stt_metrics = _detect_transcription_models()
        if not stt_metrics or not stt_metrics.models_available:
            logger.debug("No mlx-qwen3-asr found, skipping transcription server")
            return

        from urllib.parse import urlparse

        parsed = urlparse(self.settings.ollama_host)
        ollama_port = parsed.port or 11434
        stt_port = ollama_port + 3  # 11434 → 11437

        binary = stt_metrics.models_available[0].binary
        try:
            import os

            env = os.environ.copy()
            env["MLX_ASR_API_KEY"] = "herd-internal"
            popen_kwargs: dict = {}
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            self._transcription_process = subprocess.Popen(
                [binary, "serve", "--port", str(stt_port), "--host", "0.0.0.0"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **popen_kwargs,
            )
            self._transcription_port = stt_port

            models = ", ".join(m.name for m in stt_metrics.models_available)
            logger.info(
                f"Transcription server started on 0.0.0.0:{stt_port} "
                f"(models: {models}, pid={self._transcription_process.pid})"
            )
        except Exception as e:
            logger.warning(f"Failed to start transcription server: {repr(e)}")
            self._transcription_port = 0

    def _bind_sidecar_socket(self, host: str, port: int, label: str) -> socket.socket | None:
        """Eagerly bind a listening socket for an in-process uvicorn sidecar.

        Returns the bound socket, or ``None`` if the port is unavailable.

        Binding here — rather than letting uvicorn bind lazily inside its
        ``asyncio`` task — is deliberate: a port conflict surfaces as a
        catchable ``OSError`` during setup instead of uvicorn's ``sys.exit(1)``
        (``SystemExit``) escaping a fire-and-forget task and taking down the
        whole node.  An optional embedding sidecar failing to grab its port
        must degrade only itself, not core inference routing.

        Mirrors uvicorn's own ``Config.bind_socket()`` (bind + ``SO_REUSEADDR``
        + inheritable); asyncio's ``create_server`` performs the ``listen()``
        when the pre-bound socket is handed to ``Server.serve(sockets=[...])``.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError as e:
            sock.close()
            logger.warning(
                f"{label} port {port} unavailable ({e.strerror or e}) — "
                f"{label} disabled; node continues serving"
            )
            return None
        sock.set_inheritable(True)
        return sock

    async def _ensure_embedding_server(self):
        """Start a vision embedding server if models are downloaded."""
        from fleet_manager.node.collector import _detect_vision_embedding_models

        embedding_metrics = _detect_vision_embedding_models()
        if not embedding_metrics or not embedding_metrics.models_available:
            logger.debug("No vision embedding models found, skipping embedding server")
            return

        from urllib.parse import urlparse

        parsed = urlparse(self.settings.ollama_host)
        ollama_port = parsed.port or 11434
        embedding_port = ollama_port + 4  # 11434 → 11438

        # Bind eagerly so a port conflict fails soft (this method returns) rather
        # than crashing the node via SystemExit from inside the uvicorn task.
        sock = self._bind_sidecar_socket("0.0.0.0", embedding_port, "vision embedding server")
        if sock is None:
            self._embedding_port = 0
            return

        try:
            import uvicorn
            from fastapi import FastAPI

            from fleet_manager.node.embedding_server import router as embed_router

            app = FastAPI(title="Herd Vision Embedding Server")
            app.include_router(embed_router)

            config = uvicorn.Config(
                app,
                host="0.0.0.0",
                port=embedding_port,
                log_level="warning",
                log_config=UVICORN_LOG_CONFIG,
            )
            server = uvicorn.Server(config)
            self._embedding_server_task = asyncio.create_task(server.serve(sockets=[sock]))
            self._servers.append((server, self._embedding_server_task))
            self._embedding_port = embedding_port

            models = ", ".join(m.name for m in embedding_metrics.models_available)
            logger.info(
                f"Vision embedding server started on 0.0.0.0:{embedding_port} (models: {models})"
            )
        except Exception as e:
            sock.close()
            logger.warning(f"Failed to start embedding server: {repr(e)}")
            self._embedding_port = 0

    async def _ensure_text_embedding_server(self):
        """Start a native text embedding server if fastembed is installed.

        Mirrors ``_ensure_embedding_server()`` for vision embeddings.  The
        server starts whenever fastembed is importable — models are downloaded
        lazily on the first request, so no pre-pull step is required.  Port is
        ``ollama_port + 5`` (11439 when Ollama is on 11434).
        """
        try:
            import fastembed  # noqa: F401  — availability probe
        except ImportError:
            logger.debug(
                "fastembed not installed — text embedding server skipped. "
                "Run `uv sync --extra embedding` to enable."
            )
            return

        from urllib.parse import urlparse

        parsed = urlparse(self.settings.ollama_host)
        ollama_port = parsed.port or 11434
        text_embedding_port = ollama_port + 5  # 11434 → 11439

        # Bind eagerly so a port conflict fails soft (this method returns) rather
        # than crashing the node via SystemExit from inside the uvicorn task.
        sock = self._bind_sidecar_socket("0.0.0.0", text_embedding_port, "text embedding server")
        if sock is None:
            self._text_embedding_port = 0
            return

        try:
            import uvicorn
            from fastapi import FastAPI

            from fleet_manager.node.text_embedding_server import router as te_router

            app = FastAPI(title="Herd Text Embedding Server")
            app.include_router(te_router)

            config = uvicorn.Config(
                app,
                host="0.0.0.0",
                port=text_embedding_port,
                log_level="warning",
                log_config=UVICORN_LOG_CONFIG,
            )
            server = uvicorn.Server(config)
            self._text_embedding_server_task = asyncio.create_task(server.serve(sockets=[sock]))
            self._servers.append((server, self._text_embedding_server_task))
            self._text_embedding_port = text_embedding_port

            logger.info(
                f"Text embedding server started on 0.0.0.0:{text_embedding_port} "
                f"(fastembed, nomic-embed-text-v1.5-Q on first request)"
            )
        except Exception as e:
            sock.close()
            logger.warning(f"Failed to start text embedding server: {repr(e)}")
            self._text_embedding_port = 0

    async def _ensure_mlx_server(self):
        """Spawn one ``mlx_lm.server`` subprocess per FLEET_NODE_MLX_SERVERS entry.

        FLEET_NODE_MLX_SERVERS='[{...},{...}]' is the single config surface;
        each entry becomes one subprocess managed by ``MlxSupervisorSet``.

        No-op when MLX isn't enabled or no servers are configured.
        One failing subprocess doesn't block the others — the set
        reports per-server status in the heartbeat so the dashboard
        surfaces which URLs are healthy.
        """
        if not getattr(self.settings, "mlx_enabled", False):
            return

        specs = self._parse_mlx_specs()
        if not specs:
            logger.warning(
                "FLEET_NODE_MLX_ENABLED=true but FLEET_NODE_MLX_SERVERS is "
                "empty or invalid — no MLX servers to start.  Set it to a JSON "
                'array, e.g. [{"model":"mlx-community/...","port":11440}].'
            )
            return

        from fleet_manager.node.mlx_supervisor import MlxSupervisorSet

        bind_host = getattr(self.settings, "mlx_bind_host", "127.0.0.1")
        headroom = float(getattr(self.settings, "mlx_memory_headroom_gb", 10.0))
        self._mlx_supervisor_set = MlxSupervisorSet(
            specs,
            bind_host=bind_host,
            memory_headroom_gb=headroom,
        )
        logger.info(
            f"Starting {len(specs)} MLX server(s): "
            f"{', '.join(f'{s.model}@{s.port}' for s in specs)} "
            f"(bind_host={bind_host}, headroom={headroom}GB)"
        )
        results = await self._mlx_supervisor_set.start_all()
        ok_count = sum(1 for v in results.values() if v)
        if ok_count == 0:
            logger.warning(
                "All MLX servers failed to start — continuing with Ollama only. "
                "Check ~/.fleet-manager/logs/mlx-server-<port>.log for details "
                "(one log file per configured port)."
            )
        elif ok_count < len(specs):
            logger.warning(
                f"MLX supervisor set: {ok_count}/{len(specs)} servers started. "
                f"See heartbeat mlx_servers field for per-server status."
            )
        else:
            logger.info(f"All {ok_count} MLX servers healthy")

    def _parse_mlx_specs(self):
        """Translate ``FLEET_NODE_MLX_SERVERS`` into ``list[MlxServerSpec]``.

        This JSON array is the single MLX config surface. Empty / invalid ⇒
        empty list (MLX stays off). A single-model deploy is just a one-entry
        array: ``[{"model": "...", "port": 11440}]``.
        """
        import json as _json

        from fleet_manager.node.mlx_supervisor import MlxServerSpec

        raw = (getattr(self.settings, "mlx_servers", "") or "").strip()
        if not raw:
            return []
        try:
            data = _json.loads(raw)
        except _json.JSONDecodeError as exc:
            logger.error(
                f"FLEET_NODE_MLX_SERVERS is not valid JSON ({exc}); "
                "ignoring.  Check for trailing commas or mismatched quotes."
            )
            return []
        if not isinstance(data, list):
            logger.error(
                f"FLEET_NODE_MLX_SERVERS must be a JSON array, got {type(data).__name__}; ignoring."
            )
            return []
        specs = []
        for entry in data:
            if not isinstance(entry, dict):
                logger.error(
                    f"FLEET_NODE_MLX_SERVERS entry must be a JSON "
                    f"object, got {type(entry).__name__}; skipping: {entry!r}"
                )
                continue
            try:
                specs.append(MlxServerSpec.from_dict(entry))
            except ValueError as exc:
                logger.error(f"FLEET_NODE_MLX_SERVERS bad entry: {exc}")
        return specs

    async def _send_heartbeat(self, payload):
        resp = await self._http.post(
            f"{self.router_url}/heartbeat",
            json=payload.model_dump(),
        )
        if resp.status_code != 200:
            logger.warning(f"Heartbeat response: HTTP {resp.status_code} body={resp.text[:200]}")
            resp.raise_for_status()

        # Process commands from the router
        try:
            data = resp.json()
            for cmd in data.get("commands", []):
                await self._handle_command(cmd)
        except Exception:
            pass  # Don't fail heartbeat on command processing errors

    async def _handle_command(self, cmd: dict):
        """Process a command from the router (e.g., restart Ollama)."""
        cmd_type = cmd.get("type", "")
        if cmd_type == "restart_ollama":
            env = cmd.get("env", {})
            reason = cmd.get("reason", "router command")
            logger.info(f"Command: restart Ollama (reason: {reason}, env: {env})")
            await self._restart_ollama(env)
        else:
            logger.warning(f"Unknown command type: {cmd_type}")

    async def _restart_ollama(self, env_overrides: dict[str, str] | None = None):
        """Restart the Ollama this agent started, with optional env var changes.

        Only an Ollama herd-node spawned itself can be restarted from here.  One
        run by the OS (Ollama.app under launchd, the systemd service on Linux)
        reads its configuration from there, so setting the variables in our own
        environment changed nothing for Ollama, while ``_ollama_env`` -- which
        trusts our environment first -- reported values Ollama never received.
        """
        import os
        import signal

        if self._ollama_process is None:
            logger.warning(
                "Router asked to restart Ollama%s, but this node did not start Ollama "
                "(it is run by the OS), so it cannot. Apply the change where Ollama is "
                "configured and restart it there.",
                f" with {env_overrides}" if env_overrides else "",
            )
            return

        logger.info("Restarting Ollama...")

        # Kill current Ollama process
        try:
            self._ollama_process.send_signal(signal.SIGTERM)
            self._ollama_process.wait(timeout=15)
        except Exception as e:
            logger.warning(f"Error stopping Ollama: {e}")
            import contextlib

            with contextlib.suppress(Exception):
                self._ollama_process.kill()
        self._ollama_process = None

        # Apply env overrides
        if env_overrides:
            for key, value in env_overrides.items():
                os.environ[key] = value
                logger.info(f"Set env: {key}={value}")

        # Wait a moment for port to free
        await asyncio.sleep(2)

        # Restart via the existing startup mechanism
        await self._ensure_ollama()
        logger.info("Ollama restarted successfully")

    async def _stop_servers(self, timeout: float = 5.0) -> None:
        """Stop the in-process uvicorn servers the way uvicorn stops itself.

        ``should_exit`` runs uvicorn's own shutdown: it stops accepting, lets
        requests in progress finish, and runs the lifespan shutdown, so nothing
        is logged as an error.  One still busy after ``timeout`` is cancelled.
        """
        for server, _task in self._servers:
            server.should_exit = True
        for _server, task in self._servers:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            except Exception:
                pass  # already failed; it logged when it did
        self._servers.clear()

    async def _drain(self):
        """Graceful shutdown: signal the router, then stop."""
        if self._draining:
            return  # a second SIGTERM/SIGINT while the first is shutting down
        self._draining = True
        self._running = False
        logger.info("Drain signal received, shutting down...")
        if self._capacity_learner:
            self._capacity_learner.save()
        if self._http and self.router_url:
            try:
                async with self._heartbeat_lock:
                    resp = await self._http.post(
                        f"{self.router_url}/heartbeat",
                        json={"node_id": self.node_id, "draining": True},
                    )
                in_progress = resp.json().get("requests_in_progress", 0)
                if in_progress:
                    logger.info(
                        f"Router stopped sending this node work; {in_progress} "
                        "request(s) it already sent are still running against "
                        "Ollama. Stop Ollama once GET "
                        f"{self.router_url}/fleet/nodes/{self.node_id} reports "
                        '"drained": true.'
                    )
            except Exception as e:
                logger.warning(f"Failed to send drain signal to router: {e}")
        await self._stop_servers()
        if self._transcription_process:
            self._transcription_process.terminate()
            with contextlib.suppress(Exception):
                self._transcription_process.wait(timeout=5)
        if self._ollama_proxy:
            await self._ollama_proxy.stop()
        await self.ollama.close()
        # MLX subprocess(es) — graceful shutdown of everything we spawned.
        if self._mlx_supervisor_set is not None:
            with contextlib.suppress(Exception):
                await self._mlx_supervisor_set.stop_all()
        if self._http:
            await self._http.aclose()
