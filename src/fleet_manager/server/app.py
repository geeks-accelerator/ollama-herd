"""FastAPI application factory with lifespan management."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from fleet_manager.common.discovery import FleetServiceAdvertiser
from fleet_manager.common.logging_config import setup_logging
from fleet_manager.models.config import ServerSettings
from fleet_manager.server.json_body import InvalidJSONBody, invalid_json_body_response
from fleet_manager.server.latency_store import LatencyStore
from fleet_manager.server.mlx_proxy import MlxProxy
from fleet_manager.server.offline_alert import OfflineAlerter
from fleet_manager.server.pinned_models import PinnedModelsStore
from fleet_manager.server.queue_manager import QueueManager
from fleet_manager.server.rebalancer import Rebalancer
from fleet_manager.server.registry import NodeRegistry
from fleet_manager.server.scorer import ScoringEngine
from fleet_manager.server.session_affinity import SessionAffinityTracker
from fleet_manager.server.streaming import StreamingProxy
from fleet_manager.server.trace_store import TraceStore

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: register mDNS, init stores, start monitors. Shutdown: cleanup."""
    settings: ServerSettings = app.state.settings

    # Set up structured JSONL logging to ~/.fleet-manager/logs/
    setup_logging(data_dir=settings.data_dir)

    # Initialize components
    registry = NodeRegistry(settings)
    # node_offline is CRITICAL but pull-only; the alerter is what makes an
    # absent fleet announce itself.  Off unless FLEET_OFFLINE_ALERT is set,
    # so default behavior is byte-identical to before.
    offline_alerter = OfflineAlerter(settings)
    registry.on_node_offline = offline_alerter.node_went_offline
    latency_store = LatencyStore(settings.data_dir)
    await latency_store.initialize()
    trace_store = TraceStore(settings.data_dir)
    await trace_store.initialize()
    # Keeps a conversation on the node holding its warm prefix cache — see
    # server/session_affinity.py for why that matters more than it looks.
    sessions = SessionAffinityTracker()
    scorer = ScoringEngine(settings, registry, latency_store, sessions=sessions)
    app.state.sessions = sessions
    queue_mgr = QueueManager(registry=registry, settings=settings)
    streaming_proxy = StreamingProxy(
        registry, latency_store, trace_store, settings=settings, queue_mgr=queue_mgr
    )
    rebalancer = Rebalancer(settings, registry, scorer, queue_mgr, streaming_proxy)

    # MLX backend — opt-in alternative serving path for models that can't fit
    # alongside the Ollama 3-model cap.  See `docs/plans/mlx-backend-for-large-models.md`.
    # The resolver lets the proxy dispatch to the right node+port per model
    # when multiple MLX servers are running across the fleet (see
    # ``docs/issues/multi-mlx-server-support.md``).  Legacy single-URL config
    # still works via the ``base_url`` positional.
    mlx_proxy: MlxProxy | None = None
    if getattr(settings, "mlx_enabled", False):

        def _mlx_url_resolver(model_key: str) -> str | None:
            return registry.resolve_mlx_url(model_key)

        mlx_proxy = MlxProxy(
            settings.mlx_url,  # legacy fallback when registry has no match
            trace_store=trace_store,
            url_resolver=_mlx_url_resolver,
            max_queue_depth=getattr(settings, "mlx_max_queue_depth", 10),
            retry_after_seconds=getattr(settings, "mlx_retry_after_seconds", 10),
            read_timeout_s=getattr(settings, "mlx_read_timeout_s", 1800.0),
            wall_clock_timeout_s=getattr(
                settings,
                "mlx_wall_clock_timeout_s",
                300.0,
            ),
            max_inflight_per_model=getattr(
                settings,
                "mlx_max_inflight_per_model",
                1,
            ),
        )
        logger.info(
            f"MLX backend enabled (fallback={settings.mlx_url}, "
            f"resolver=registry; admission: 1 in-flight + "
            f"{mlx_proxy.max_queue_depth} queued max)"
        )

    # Context Hygiene Compactor — shrinks bloated tool_result blocks before
    # the main model sees them.  Closes the effective-context gap between
    # local and hosted Claude on agent workloads.  See plan file.
    context_compactor = None
    if getattr(settings, "context_compaction_enabled", False):
        from fleet_manager.common.ollama_client import OllamaClient
        from fleet_manager.server.context_compactor import (
            ContextCompactor,
            CuratorSelector,
            OllamaCurator,
            SummaryCache,
        )
        from fleet_manager.server.model_preloader import _parse_pinned_models

        # Local Ollama on the router's machine hosts the curator model.
        # (Could extend to point at a specific node's Ollama later.)
        curator_client = OllamaClient(base_url="http://localhost:11434")
        curator = OllamaCurator(
            curator_client,
            model=settings.context_compaction_model,
        )
        summary_cache = SummaryCache(
            Path(settings.data_dir).expanduser() / "context_summaries.sqlite",
        )

        # Dynamic curator selection: prefer already-hot idle models
        # (especially pinned-but-idle) over cold-loading the default.
        # See CuratorSelector docstring for the full ranking policy.
        curator_selector = None
        resolve_curator_context = None
        idle_window = getattr(settings, "context_compaction_idle_window_s", 120)
        if idle_window > 0:
            curator_selector = CuratorSelector(
                default_model=settings.context_compaction_model,
                idle_window_s=idle_window,
                min_params_b=getattr(
                    settings,
                    "context_compaction_curator_min_params_b",
                    7.0,
                ),
            )

            # Late-bind: resolved fresh each compaction so selector sees
            # current fleet state (hot models, activity, pin toggles).
            async def resolve_curator_context():
                env_pins = _parse_pinned_models(
                    getattr(settings, "pinned_models", ""),
                )
                per_node_pins = app.state.pinned_store.load()
                activity = await trace_store.get_request_count_by_model(
                    seconds=idle_window,
                )
                return {
                    "nodes": registry.get_online_nodes(),
                    "env_pins": env_pins,
                    "per_node_pins": per_node_pins,
                    "activity": activity,
                }

        context_compactor = ContextCompactor(
            curator=curator,
            cache=summary_cache,
            budget_tokens=settings.context_compaction_budget_tokens,
            preserve_last_turns=settings.context_compaction_preserve_turns,
            curator_selector=curator_selector,
            resolve_curator_context=resolve_curator_context,
        )
        logger.info(
            f"Context Compactor enabled "
            f"(default curator={settings.context_compaction_model}, "
            f"dynamic selection={'on' if curator_selector else 'off'}, "
            f"idle_window={idle_window}s, "
            f"budget={settings.context_compaction_budget_tokens} tokens, "
            f"preserve={settings.context_compaction_preserve_turns} turns)"
        )

    # Store on app state
    app.state.registry = registry
    app.state.offline_alerter = offline_alerter
    app.state.scorer = scorer
    app.state.queue_mgr = queue_mgr
    app.state.streaming_proxy = streaming_proxy
    app.state.mlx_proxy = mlx_proxy
    app.state.context_compactor = context_compactor
    app.state.pinned_store = PinnedModelsStore(
        Path(settings.data_dir).expanduser() / "pinned_models.json",
    )
    # Stable-cut Layer-1 clearing state.  Persistent set of tool_use_ids
    # whose tool_results have been cleared — once in, stays in.  Preserves
    # MLX prefix-cache stability across turns.  See
    # ``server/clearing_store.py`` for the full rationale.
    from fleet_manager.server.clearing_store import ClearingStore

    app.state.clearing_store = ClearingStore(
        Path(settings.data_dir).expanduser() / "cleared_tool_uses.sqlite",
    )
    app.state.latency_store = latency_store
    app.state.trace_store = trace_store
    from fleet_manager.server.context_optimizer import ContextOptimizer

    context_optimizer = ContextOptimizer(settings, registry, trace_store)
    app.state.rebalancer = rebalancer
    app.state.context_optimizer = context_optimizer

    # Start mDNS advertisement
    advertiser = FleetServiceAdvertiser(
        settings.port, settings.mdns_service_name, settings.mdns_service_type, host=settings.host
    )
    await advertiser.start()
    advertiser_task = asyncio.create_task(advertiser.watch_address())

    # Start background tasks
    monitor_task = asyncio.create_task(registry.monitor_heartbeats())
    # Short in-memory history of node metrics for the Overview's live charts.
    from fleet_manager.server.fleet_history import FleetHistory

    fleet_history = FleetHistory(registry, queue_mgr)
    app.state.fleet_history = fleet_history
    history_task = asyncio.create_task(fleet_history.run())
    # Ask each node's backend, at the URL herd dispatches to, whether it has the
    # models the node reports (the backend_mismatch check).
    from fleet_manager.server.backend_verifier import BackendVerifier

    verifier_task = asyncio.create_task(BackendVerifier(registry, streaming_proxy).run())
    rebalancer_task = asyncio.create_task(rebalancer.run())
    optimizer_task = asyncio.create_task(context_optimizer.run())
    queue_mgr.start_reaper()

    # Priority model preloader — loads most-used models after first node registers
    from fleet_manager.server.model_preloader import preload_priority_models

    preload_task = asyncio.create_task(
        preload_priority_models(
            registry,
            trace_store,
            streaming_proxy,
            settings,
            pinned_store=app.state.pinned_store,
        )
    )

    # Periodic WAL checkpoint task — fires ``PRAGMA wal_checkpoint(PASSIVE)``
    # on both store writer connections every 10s.  Defense-in-depth against
    # ``wal_autocheckpoint=100`` only firing on write-page volume; the
    # explicit cadence ensures the WAL gets drained between dashboard read
    # snapshots even under low write traffic.  See
    # ``docs/plans/trace-store-read-connection-and-checkpoint.md`` and the
    # 2026-05-16 follow-up to the 2026-05-15 observation.
    async def _wal_checkpoint_loop():
        interval_s = 10.0
        while True:
            try:
                await asyncio.sleep(interval_s)
                # PASSIVE is non-blocking — advances what it can and returns.
                # Each call returns ``(busy, log_pages, checkpointed)``.  A
                # ``busy`` value > 0 means at least one reader's snapshot
                # held back the checkpoint; that's normal under load and
                # the autocheckpoint or the next tick will catch up.
                ts = await trace_store.checkpoint_passive()
                ls = await latency_store.checkpoint_passive()
                # Only INFO-log when a checkpoint was contested AND a
                # non-trivial number of pages remain unwritten — keeps
                # the log quiet under healthy operation.
                for store_name, result in (("trace", ts), ("latency", ls)):
                    if result is None:
                        continue
                    busy, log_pages, checkpointed = result
                    if busy and log_pages > 100:
                        logger.info(
                            f"wal_checkpoint({store_name}): busy=1 "
                            f"log_pages={log_pages} checkpointed={checkpointed}"
                        )
                    else:
                        logger.debug(
                            f"wal_checkpoint({store_name}): busy={busy} "
                            f"log_pages={log_pages} checkpointed={checkpointed}"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — never let this task die
                logger.warning(f"wal_checkpoint_loop tick failed: {exc}")

    # Anonymous community telemetry — one payload per HERD per day, sent from
    # here because the router is the only component that knows the fleet is one
    # fleet.  Default on with FLEET_TELEMETRY=false; run_scheduler returns
    # immediately when disabled.  See server/community_telemetry.py.
    from fleet_manager import __version__ as _fleet_version
    from fleet_manager.server.community_telemetry import (
        run_scheduler as _run_community_telemetry,
    )

    community_telemetry_task = asyncio.create_task(
        _run_community_telemetry(settings, registry, _fleet_version)
    )

    checkpoint_task = asyncio.create_task(_wal_checkpoint_loop())

    logger.info(f"Ollama Herd ready on port {settings.port}")

    yield

    # Shutdown
    monitor_task.cancel()
    rebalancer_task.cancel()
    optimizer_task.cancel()
    preload_task.cancel()
    community_telemetry_task.cancel()
    checkpoint_task.cancel()
    advertiser_task.cancel()
    history_task.cancel()
    verifier_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await advertiser_task
    with contextlib.suppress(asyncio.CancelledError):
        await history_task
    with contextlib.suppress(asyncio.CancelledError):
        await verifier_task
    with contextlib.suppress(asyncio.CancelledError):
        await monitor_task
    with contextlib.suppress(asyncio.CancelledError):
        await rebalancer_task
    with contextlib.suppress(asyncio.CancelledError):
        await optimizer_task
    with contextlib.suppress(asyncio.CancelledError):
        await checkpoint_task
    await queue_mgr.shutdown()
    await streaming_proxy.close()
    if mlx_proxy is not None:
        await mlx_proxy.close()
    await advertiser.stop()
    await trace_store.close()
    await latency_store.close()
    logger.info("Ollama Herd shut down")


def create_app(settings: ServerSettings | None = None) -> FastAPI:
    if settings is None:
        settings = ServerSettings()

    app = FastAPI(
        title="Ollama Herd",
        description="Smart inference router that herds your Ollama instances into one endpoint",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = settings

    # Register routes
    from fleet_manager.server.routes import (
        anthropic_compat,
        dashboard,
        embedding_compat,
        fleet,
        heartbeat,
        image_compat,
        ollama_compat,
        openai_compat,
        responses_compat,
        transcription_compat,
    )

    app.include_router(heartbeat.router)
    app.include_router(openai_compat.router)
    app.include_router(ollama_compat.router)
    app.include_router(anthropic_compat.router)
    app.include_router(responses_compat.router)
    app.include_router(image_compat.router)
    app.include_router(transcription_compat.router)
    app.include_router(embedding_compat.router)
    app.include_router(fleet.router)
    app.include_router(dashboard.router)
    app.add_exception_handler(InvalidJSONBody, invalid_json_body_response)

    @app.get("/")
    async def root():
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/dashboard")

    @app.head("/")
    async def root_head():
        # Liveness probe.  Ollama answers HEAD / with 200, and OllamaKit (the
        # client library behind Ollamac and Enchanted) checks reachability with
        # exactly that request, requiring a 2xx.  A GET-only route made FastAPI
        # answer 405, so those apps declared the router offline.  GET / keeps
        # redirecting browsers to the dashboard; HEAD has no body to redirect.
        from fastapi.responses import Response

        return Response(status_code=200, media_type="text/plain; charset=utf-8")

    # X-Request-Id on every response whose route bound one, unhandled 500s
    # included -- see fleet_headers.py.
    from fleet_manager.server.fleet_headers import install_request_id_header

    install_request_id_header(app)

    # Opt-in CORS (FLEET_CORS_ORIGINS).  No-op when unset — see server/cors.py.
    from fleet_manager.server.cors import install_cors

    if install_cors(app, settings.cors_origins):
        logger.info(f"CORS enabled for origins: {settings.cors_origins}")

    return app
