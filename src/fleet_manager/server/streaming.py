"""Streaming proxy — forwards requests to Ollama instances and converts formats."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable

import httpx

from fleet_manager.common.errors import (
    CLIENT_ERROR_STATUS,
    UPSTREAM_INCOMPLETE_MESSAGE,
    backend_error_detail,
    categorize_error,
    describe_backend_stream_error,
    describe_exception,
    describe_upstream_incomplete,
    error_body,
    ollama_line_has_output,
    ollama_stream_error,
)
from fleet_manager.models.request import InferenceRequest, QueueEntry, RequestFormat
from fleet_manager.server import debug_log
from fleet_manager.server.registry import NodeRegistry
from fleet_manager.server.session_affinity import prefix_key_for, session_key_for
from fleet_manager.server.tool_call_repair import recover_tool_call_from_ollama_error

logger = logging.getLogger(__name__)


async def post_idempotent(client: httpx.AsyncClient, path: str, *, label: str, **kwargs):
    """POST an idempotent request (an embedding, a rerank), retrying once when
    the pooled connection it reused had just been closed by the server.

    ``ReadError`` / ``RemoteProtocolError`` on a kept-alive connection is that
    case: run 6 lost 3 of about 23,000 vision embeddings to it while the node's
    server answered in ~20 ms throughout.  One immediate retry opens a fresh
    connection.  Timeouts and refused connections are not retried here: they
    say the server is in trouble, not the connection.  Only for requests that
    are safe to send twice -- never image generation or transcription submit.
    """
    try:
        return await client.post(path, **kwargs)
    except (httpx.ReadError, httpx.RemoteProtocolError) as e:
        logger.info(f"{label}: {type(e).__name__} on a reused connection, retrying once")
        return await client.post(path, **kwargs)


# Context protection event tracking (same pattern as VRAM fallbacks in routing.py)
_context_protection_events: list[dict] = []

# Models the backend has told us cannot serve /api/generate — embedding models,
# for instance.  Module-level and exposed via a getter, matching
# ``_context_protection_events``, because the health engine is stateless and
# consumes cross-module state through exactly this pattern.
_non_generatable_models: set[str] = set()


def openai_finish_reason(done_reason: str, has_tool_calls: bool) -> str:
    """Ollama ``done_reason`` -> OpenAI ``finish_reason``.

    The OpenAI surface had no mapper at all: both the streaming done-chunk and
    the non-streaming response hard-coded ``"stop"``, so a client that hit
    ``max_tokens`` was told the model chose to stop and could not tell its
    answer was cut off.  Anthropic (``_map_done_reason``) and Responses
    (``_map_status``) each already had one; this is the missing third.
    """
    if has_tool_calls:
        return "tool_calls"
    if done_reason == "length":
        return "length"
    return "stop"


def openai_stream_error(message: str) -> str:
    """An in-stream OpenAI error event, sent *instead of* ``[DONE]``.

    The OpenAI SDKs raise on a ``data:`` payload carrying ``error``, so the
    client sees a failed request rather than a short successful one.
    ``[DONE]`` is reserved for streams that really finished.
    """
    return f"data: {json.dumps(error_body(message, 'server_error'))}\n\n"


def get_non_generatable_models() -> frozenset[str]:
    """Models a backend has refused ``/api/generate`` for, learned at runtime.

    Empty until a real backend response teaches it, so nothing is excluded on a
    guess.  Complements ``model_has_capability(node, model, "embedding")``, which
    is authoritative but only when the node's Ollama reports capabilities at all.
    """
    return frozenset(_non_generatable_models)


def _record_context_protection(
    action: str,
    model: str,
    node_id: str,
    client_num_ctx: int,
    loaded_ctx: int,
    upgrade_model: str | None = None,
) -> None:
    """Record a context protection event for health visibility."""
    _context_protection_events.append(
        {
            "timestamp": time.time(),
            "action": action,  # "stripped", "upgraded", "warning"
            "model": model,
            "node_id": node_id,
            "client_num_ctx": client_num_ctx,
            "loaded_ctx": loaded_ctx,
            "upgrade_model": upgrade_model,
        }
    )
    if len(_context_protection_events) > 200:
        _context_protection_events.pop(0)


# A prompt the backend evaluated at under this fraction of the router's estimate,
# when that estimate already exceeded the resident window, was truncated.  Ollama
# truncates silently and answers 200: measured 2026-10-27 on 0.40.2 at
# num_ctx=2048 with a ~6K-token prompt, one long message came back evaluated at
# 1,027 tokens and the same text split across turns at 34 (the long message
# dropped whole), and the model lost a fact planted at the start both times.
# Calibrated against 54,454 untruncated Ollama-format requests estimated at
# >=1,000 tokens: the lowest evaluated/estimate ratio was 0.70 (p1 0.73), so 0.5
# leaves a margin.  With tool definitions counted (2026-12-30), whole agent
# requests on gpt-oss:20b, which renders tools compactly, sat at 0.65 (Codex) to
# 0.83 (Claude Code), and a truncated Hermes one at 0.36.  It misses truncation
# that keeps most of the prompt (Ollama dropping one small message), deliberately:
# losing sensitivity is the cheaper error than reporting data loss that did not
# happen.
TRUNCATION_RATIO = 0.5


def confirmed_truncation(request, prompt_tokens: int | None) -> bool:
    """Did the backend evaluate far less of an overflowing prompt than was sent?

    Needs both halves: routing must have found the estimate over the resident
    window (``overflow_context_length``), and the backend's own count must fall
    below ``TRUNCATION_RATIO`` of the estimate.  Either alone is not evidence --
    the estimator runs ~8x low on tiny prompts and the overflow test is only an
    estimate.
    """
    estimated = request.estimated_tokens
    if not request.overflow_context_length or not estimated or prompt_tokens is None:
        return False
    return prompt_tokens < estimated * TRUNCATION_RATIO


def get_context_protection_events(hours: float = 24) -> list[dict]:
    """Return context protection events from the last N hours."""
    cutoff = time.time() - (hours * 3600)
    return [e for e in _context_protection_events if e["timestamp"] >= cutoff]


# Strong references to in-flight background tasks.  asyncio only holds a *weak*
# reference to a task (see the create_task docs), so a fire-and-forget task with
# no other reference can be garbage-collected mid-flight and silently vanish.
# This bit trace recording on error paths specifically: `_record_trace` schedules
# the write and the caller `raise`s on the next line with no further `await`, so
# the loop never runs the weakly-referenced task before the request tears down
# and GC collects it — completed-request traces survived (the route keeps
# awaiting afterward) but failed-request traces disappeared, making the
# dashboard's success rate blind to failures.  Keeping the task in a set until
# it finishes is the documented fix.
_background_tasks: set[asyncio.Task] = set()


def _create_logged_task(coro, *, name: str = "background"):
    """Create an asyncio task that logs exceptions instead of silently dropping them.

    Holds a strong reference until completion so the task can't be GC'd before it
    runs — critical for fire-and-forget trace writes on error paths.
    """
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task):
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error(f"Background task '{name}' failed: {exc}", exc_info=exc)

    task.add_done_callback(_on_done)
    return task


# Pre-warm is a load-only request, so its timeout must cover a cold model load
# off disk -- not a normal request's latency.  65 GB models routinely exceed 60s.
PRE_WARM_TIMEOUT_S = 900.0


class EmptyUpstreamStream(Exception):
    """The backend ended a stream with no line at all and no ``done``.

    Nothing reached the client, so it is retried on another node like a refused
    connection.  Run 6: a 24 GB Mac swapping with three models resident ended
    request after request this way in 0.0 s, and each one failed on that node
    while the other Mac sat idle.
    """


def _backend_url(node, port: int) -> str:
    """URL of a native backend on ``node``'s host (its Ollama URL's host)."""
    from urllib.parse import urlparse

    host = urlparse(node.ollama_base_url).hostname or "localhost"
    return f"http://{host}:{port}"


def _image_urls(messages: list[dict]) -> list[str]:
    """The http(s) image URLs in OpenAI-shaped messages."""
    urls = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if url.startswith(("http://", "https://")):
                    urls.append(url)
    return urls


async def fetch_image_urls(messages: list[dict]) -> dict[str, str]:
    """Fetch the http(s) image URLs in ``messages`` as base64, concurrently.

    Ollama takes only base64 images.  This used to be a blocking ``httpx.get``
    inside the message conversion, which stalled the router's event loop (every
    request in flight) for up to 30 s per image.  A URL that fails is logged
    and left out.
    """
    urls = list(dict.fromkeys(_image_urls(messages)))
    if not urls:
        return {}
    import base64

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:

        async def one(url: str) -> tuple[str, str | None]:
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                return url, base64.b64encode(resp.content).decode()
            except Exception as exc:  # noqa: BLE001 -- any failure drops the image
                logger.warning(
                    "Failed to fetch image URL %s: %s — use a data: URI instead", url, exc
                )
                return url, None

        results = await asyncio.gather(*(one(u) for u in urls))
    return {url: data for url, data in results if data}


def _ns_to_ms(value) -> float | None:
    """Ollama's nanosecond durations as milliseconds; None when absent."""
    try:
        return round(int(value) / 1e6, 1) if value else None
    except (TypeError, ValueError):
        return None


def request_timings(
    entry: QueueEntry,
    start_time: float,
    end_time: float,
    backend_ms: float | None,
    prefill_ms: float | None = None,
) -> dict[str, float]:
    """Where a request's time went, in milliseconds.

    ``route_ms`` from the request's arrival to its enqueue (scoring, holding
    for a node); ``queue_ms`` waiting for a slot; ``upstream_ms`` from sending
    to the node until the last byte; ``backend_ms`` Ollama's own
    ``total_duration``.  ``overhead_ms`` is herd's own time: arrival to finish,
    minus the queue wait (load, not overhead) and minus Ollama's time.  It
    includes the network hop to the node, which herd adds by existing.
    """
    req = entry.request
    started = entry.started_at or start_time
    timings = {
        "route_ms": round((entry.enqueued_at - req.created_at) * 1000, 1),
        "queue_ms": round((started - entry.enqueued_at) * 1000, 1),
        "upstream_ms": round((end_time - start_time) * 1000, 1),
    }
    if backend_ms is not None:
        timings["backend_ms"] = backend_ms
        timings["overhead_ms"] = round(
            (end_time - req.created_at) * 1000 - timings["queue_ms"] - backend_ms, 1
        )
    if prefill_ms is not None:
        timings["prefill_ms"] = prefill_ms  # Ollama's prompt_eval_duration
    return timings


class StreamingProxy:
    def __init__(
        self,
        registry: NodeRegistry,
        latency_store=None,
        trace_store=None,
        settings=None,
        queue_mgr=None,
    ):
        self._registry = registry
        # For ``pre_warm``'s keep-alive decision (``QueueManager.should_pin``).
        self._queue_mgr = queue_mgr
        # One pooled client per (node, backend port); port None is the node's
        # Ollama.  Native backends (embeddings, speech, images) share the pool
        # instead of opening a connection per request.
        self._clients: dict[tuple[str, int | None], httpx.AsyncClient] = {}
        self._client_urls: dict[tuple[str, int | None], str] = {}  # URL each was built for
        self._latency_store = latency_store
        self._trace_store = trace_store
        self._settings = settings
        # Token counts extracted from Ollama final chunks, keyed by request_id
        self._request_tokens: dict[str, tuple[int | None, int | None]] = {}
        # Extended request metadata: thinking tokens, done_reason, num_predict budget
        self._request_meta: dict[str, dict] = {}
        # done_reason kept separately from _request_meta, which routes pop to build
        # response headers. Trace recording runs in the queue worker while the route
        # runs in its own task, so reading done_reason out of _request_meta races the
        # route's pop — it lost ~8% of the time, always on the non-streaming path
        # where the route consumes everything at once. This dict is owned by the
        # trace path alone, mirroring _request_tokens.
        self._request_done_reason: dict[str, str] = {}
        # (output chunks, estimated tokens) the client received from a stream
        # that ended without done:true.  Written by stream_from_node at the
        # drop, popped by _record_incomplete -- owned by the trace path, like
        # _request_done_reason.  Estimates, so they reach the log, never a
        # measured trace column.
        self._request_partial: dict[str, tuple[int, int]] = {}
        # The message of the {"error": ...} line Ollama ended a stream with.
        # Written by stream_from_node, popped by _record_incomplete (trace
        # path only, like _request_partial): the stream is traced ``failed``
        # with the backend's reason.  Routes read the same line from their own
        # translator state, so nothing here races them.
        self._request_backend_error: dict[str, str] = {}
        # Ollama's own time for a request (its final line's total_duration),
        # owned by the trace path like _request_done_reason: the part of a
        # request's latency that is not herd's.
        self._request_backend_ms: dict[str, float] = {}
        # Ollama's prompt_eval_duration per request: the prefill time the
        # latency store turns into each node's cold prefill rate (session
        # affinity weighs re-reading a conversation with it).
        self._request_prefill_ms: dict[str, float] = {}
        # Models we've already warned about an inert num_ctx override for.
        self._inert_override_logged: set[tuple[str, int]] = set()
        # Models the backend has told us cannot serve /api/generate at all —
        # embedding models, for instance.  Pre-warming one is a permanent 400,
        # not a transient failure, so retrying it every preload cycle only
        # produces log noise: `nomic-embed-text:latest` failed 81 times in 30
        # hours before this existed.  Learned from the backend rather than from
        # a name heuristic, so it covers any model type with the same property.
        # Kept as a property-like alias onto the module-level set; see
        # get_non_generatable_models().
        self._non_generatable = _non_generatable_models

    def pop_token_counts(self, request_id: str) -> tuple[int | None, int | None]:
        """Remove and return (prompt_tokens, completion_tokens) for a request."""
        return self._request_tokens.pop(request_id, (None, None))

    def pop_request_meta(self, request_id: str) -> dict | None:
        """Remove and return extended request metadata for a request."""
        return self._request_meta.pop(request_id, None)

    def _get_client(self, node_id: str, port: int | None = None) -> httpx.AsyncClient:
        """The pooled client for a node's Ollama, or for its backend on ``port``.

        Native backends live on the node's host at their own port; ``port`` names
        one.  Requests pass their own ``timeout=`` where it differs from the
        default here.
        """
        node = self._registry.get_node(node_id)
        if not node:
            raise ValueError(f"Node {node_id} not found in registry")

        key = (node_id, port)
        current_url = node.ollama_base_url if port is None else _backend_url(node, port)
        # Recreate client if URL changed (e.g., node got a new LAN IP)
        if key in self._clients and self._client_urls.get(key) != current_url:
            logger.info(
                f"Node {node_id} URL changed from {self._client_urls[key]} "
                f"to {current_url}, recreating HTTP client"
            )
            _create_logged_task(
                self._clients[key].aclose(),
                name=f"close-stale-client-{node_id}",
            )
            del self._clients[key]

        if key not in self._clients:
            self._clients[key] = httpx.AsyncClient(
                base_url=current_url,
                timeout=httpx.Timeout(connect=10.0, read=600.0, write=10.0, pool=10.0),
            )
            self._client_urls[key] = current_url
        return self._clients[key]

    def _invalidate_client(self, node_id: str):
        """Discard a node's cached HTTP clients so the next request creates fresh ones.

        Called after connection errors to recover from stale connection pools.
        """
        stale = [key for key in self._clients if key[0] == node_id]
        if stale:
            logger.info(f"Invalidating HTTP client for {node_id} after connection error")
        for key in stale:
            _create_logged_task(
                self._clients.pop(key).aclose(),
                name=f"close-failed-client-{node_id}",
            )
            self._client_urls.pop(key, None)

    def make_process_fn(self, queue_key: str, queue_manager, scorer=None, settings=None):
        """Create a process function for the queue worker.

        If scorer and settings are provided, enables auto-retry on node failure.
        """
        proxy = self

        def process(entry: QueueEntry) -> AsyncIterator[str]:
            # The queue the entry is in *now*, not the one it was enqueued on:
            # the rebalancer moves pending entries (``move_pending``) and
            # updates ``assigned_node`` but not this closure.  Using the stale
            # key ran the request on the new node and booked it completed on
            # the old queue and failed on the new one -- run 6's dashboard
            # showed "6 failed" for six requests that all succeeded.
            key = (
                f"{entry.assigned_node}:{entry.request.model}" if entry.assigned_node else queue_key
            )
            if scorer and settings and getattr(settings, "max_retries", 0) > 0:
                return proxy._stream_with_retry(entry, key, queue_manager, scorer, settings)
            return proxy._stream_with_tracking(entry, key, queue_manager)

        return self._traced(process)

    def _traced(self, process):
        """``process``, with a failed trace when it raises before returning its
        stream.  The worker answers that with a 502 and the stream that would
        have traced the attempt never exists, so the request had no trace row
        and its ``X-Request-Id`` resolved to nothing."""

        def dispatch(entry: QueueEntry):
            start_time = time.time()
            try:
                return process(entry)
            except Exception as e:
                self._record_trace(
                    entry,
                    entry.assigned_node,
                    start_time,
                    None,
                    "failed",
                    error_message=describe_exception(e),
                )
                raise

        return dispatch

    async def _stream_with_tracking(
        self, entry: QueueEntry, queue_key: str, queue_manager
    ) -> AsyncIterator[str]:
        """Stream from Ollama with latency tracking and queue cleanup."""
        start_time = time.time()
        first_token_time = None
        error_occurred = False
        # Buffer chunks for debug log (only kept when debug_request_bodies=true).
        # Cap at 2 MB to prevent runaway memory on pathological streams.
        capture_chunks: list[str] = []
        debug_enabled = bool(
            self._settings and getattr(self._settings, "debug_request_bodies", False)
        )
        capture_bytes = 0
        DEBUG_CAPTURE_MAX_BYTES = 2 * 1024 * 1024
        try:
            pin = queue_manager.should_pin(entry.assigned_node, entry.request.model)
            async for chunk in self.stream_from_node(entry.assigned_node, entry.request, pin):
                if first_token_time is None:
                    first_token_time = time.time()
                # Progress (``QueueManager.progress``): what lets a 12-minute
                # legitimate generation be told apart from a stream that died
                # silently, the live rate's count, and a load's switch.
                queue_manager.progress(entry)
                if debug_enabled and capture_bytes < DEBUG_CAPTURE_MAX_BYTES:
                    capture_chunks.append(chunk)
                    capture_bytes += len(chunk)
                yield chunk
        except (GeneratorExit, asyncio.CancelledError) as gone:
            # Client disconnected (HTTP timeout, connection drop, etc.)
            # This is NOT a successful completion — the client never got the full response.
            # GeneratorExit if the stream was paused at a yield, CancelledError if
            # it was awaiting the backend: ``first_chunk`` cancels a stream whose
            # client left during a cold load, and Starlette cancels a disconnected
            # streaming response.  Same handling as ``_stream_with_retry``; with
            # only GeneratorExit caught, ``FLEET_MAX_RETRIES=0`` traced those
            # disconnects as ``incomplete``.
            error_occurred = True
            queue_manager.mark_failed(queue_key, entry)
            logger.warning(
                f"Client disconnected for {entry.request.request_id[:8]} on {entry.assigned_node}"
            )
            self._record_trace(
                entry,
                entry.assigned_node,
                start_time,
                first_token_time,
                "client_disconnected",
                error_message="Client disconnected before stream completed",
                response_chunks=capture_chunks,
            )
            self._request_tokens.pop(entry.request.request_id, None)
            self._request_done_reason.pop(entry.request.request_id, None)
            if isinstance(gone, asyncio.CancelledError):
                raise  # never swallow a cancellation
        except Exception as e:
            error_occurred = True
            # Invalidate stale client on connection errors so next request gets a fresh one
            if self._is_transport_error(e):
                self._invalidate_client(entry.assigned_node)
            queue_manager.mark_failed(queue_key, entry)
            logger.error(
                f"Stream error for {entry.request.request_id[:8]}: {type(e).__name__}: {e}"
            )
            # Record failed trace
            self._record_trace(
                entry,
                entry.assigned_node,
                start_time,
                first_token_time,
                "failed",
                error_message=describe_exception(e),
                response_chunks=capture_chunks,
            )
            raise
        finally:
            if not error_occurred:
                self._finish_stream(
                    entry,
                    entry.assigned_node,
                    queue_key,
                    queue_manager,
                    start_time,
                    first_token_time,
                    capture_chunks,
                )
            else:
                # Clean up token tracking on error
                self._request_tokens.pop(entry.request.request_id, None)
                self._request_done_reason.pop(entry.request.request_id, None)

    def _record_trace(
        self,
        entry: QueueEntry,
        node_id: str,
        start_time: float,
        first_token_time: float | None,
        status: str,
        error_message: str | None = None,
        response_chunks: list[str] | None = None,
    ):
        """Fire-and-forget trace recording.

        When ``settings.debug_request_bodies`` is true, also appends a full
        lifecycle record (including client body, ollama body, captured
        response chunks, and error) to the debug JSONL log.  Trace recording
        always runs first so DB writes aren't blocked by debug I/O.
        """
        now = time.time()
        elapsed_ms = (now - start_time) * 1000
        ttft_ms = (first_token_time - start_time) * 1000 if first_token_time else None
        timings = request_timings(
            entry,
            start_time,
            now,
            self._request_backend_ms.pop(entry.request.request_id, None),
            self._request_prefill_ms.pop(entry.request.request_id, None),
        )
        prompt_tokens, completion_tokens = self._request_tokens.get(
            entry.request.request_id, (None, None)
        )
        # Ollama's done_reason ("stop" | "length" | …) is already captured for
        # the response headers. Persisting it is what separates "the model chose
        # to stop" from "it exhausted num_predict" — otherwise a turn that ends
        # mid-task is only diagnosable by eyeballing completion_tokens.
        finish_reason = self._request_done_reason.pop(entry.request.request_id, "") or None
        if confirmed_truncation(entry.request, prompt_tokens):
            logger.warning(
                f"Input truncated: {entry.request.model} on {node_id} evaluated "
                f"{prompt_tokens} of ~{entry.request.estimated_tokens} estimated tokens "
                f"(window {entry.request.overflow_context_length}) and answered anyway"
            )
            _record_context_protection(
                "truncated",
                entry.request.model,
                node_id,
                entry.request.estimated_tokens,
                entry.request.overflow_context_length,
            )

        if self._trace_store:
            _create_logged_task(
                self._trace_store.record_trace(
                    request_id=entry.request.request_id,
                    model=entry.request.model,
                    original_model=entry.request.original_model or entry.request.model,
                    node_id=node_id,
                    score=entry.routing_score,
                    scores_breakdown=entry.routing_breakdown,
                    status=status,
                    latency_ms=elapsed_ms,
                    time_to_first_token_ms=ttft_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    retry_count=entry.retry_count,
                    fallback_used=entry.fallback_used,
                    excluded_nodes=entry.excluded_nodes if entry.excluded_nodes else None,
                    original_format=entry.request.original_format.value,
                    error_message=error_message,
                    tags=entry.request.tags if entry.request.tags else None,
                    finish_reason=finish_reason,
                    # What the router thought the request was, beside what the
                    # backend actually evaluated.  The pair answers "was this
                    # truncated?" after the fact and supplies the calibration
                    # data for a threshold -- see
                    # docs/plans/context-window-blindness.md.
                    estimated_tokens=entry.request.estimated_tokens,
                    timings=timings,
                ),
                name=f"trace-record-{entry.request.request_id[:8]}",
            )

        # Optional debug capture — full request/response body to JSONL.  Disabled
        # by default; enable with FLEET_DEBUG_REQUEST_BODIES=true on trusted fleets.
        if self._settings and getattr(self._settings, "debug_request_bodies", False):
            try:
                ollama_body = self._build_ollama_body(entry.request, node_id)
            except Exception:  # noqa: BLE001 — fall back to a marker rather than crash
                ollama_body = {"__error__": "failed to rebuild ollama body for debug"}
            debug_log.append_request(
                enabled=True,
                data_dir=self._settings.data_dir,
                retention_days=getattr(self._settings, "debug_request_retention_days", 7),
                record={
                    "request_id": entry.request.request_id,
                    "timestamp": start_time,
                    "node_id": node_id,
                    "model": entry.request.model,
                    "original_model": entry.request.original_model or entry.request.model,
                    "original_format": entry.request.original_format.value,
                    "tags": entry.request.tags or [],
                    "status": status,
                    "error": error_message,
                    "latency_ms": elapsed_ms,
                    "ttft_ms": ttft_ms,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "retry_count": entry.retry_count,
                    "fallback_used": entry.fallback_used,
                    "excluded_nodes": entry.excluded_nodes or [],
                    # A transcription's body carries the audio itself: size, not bytes.
                    "client_body": {
                        k: f"<{len(v)} bytes>" if isinstance(v, bytes) else v
                        for k, v in (entry.request.raw_body or {}).items()
                    },
                    "ollama_body": ollama_body,
                    "response_chunks": response_chunks or [],
                },
            )

    @staticmethod
    def _is_queue_full_error(e: Exception) -> bool:
        """True for Ollama's queue-saturation 503 ("maximum pending requests exceeded").

        This is emphatically NOT a transient failure: it means the node's
        pending-request queue is already full, so retrying just piles more load
        onto a saturated node — turning a flood into a bigger flood (observed
        2026-07-15: a benchmark's requests + 3x retries produced 156 503s in
        5 min).  Classified as non-retryable; every surface answers it with a
        429 + Retry-After (``routes.routing.backend_failure_response``).
        """
        if not isinstance(e, httpx.HTTPStatusError) or e.response.status_code != 503:
            return False
        try:
            body = e.response.text or ""
        except Exception:  # noqa: BLE001 — body may not be readable; treat as generic 503
            return False
        return "maximum pending requests" in body.lower()

    @staticmethod
    def _is_model_not_found_error(e: Exception) -> bool:
        """True when the backend answered 404 because it does not have the model.

        A routing fact about *that node*, not a client error: another node that
        lists the model may well serve it.  Ollama's two shapes are
        ``model 'x' not found`` (no manifest) and ``model "x" not found, try
        pulling it first`` (a manifest whose blobs are gone).  Before this a
        404 was terminal, so a node advertising a model its backend could not
        serve failed every request sent to it while a healthy peer sat idle:
        1,440 failures in a row on one install in community telemetry
        (docs/plans/backend-model-not-found.md).  A 404 for anything else -- a
        wrong endpoint -- is still terminal.
        """
        if not isinstance(e, httpx.HTTPStatusError) or e.response.status_code != 404:
            return False
        detail = (backend_error_detail(e) or "").lower()
        return "model" in detail and "not found" in detail

    @staticmethod
    def _is_transport_error(e: Exception) -> bool:
        """The connection itself failed, so the pooled client may be stale."""
        return isinstance(
            e,
            (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.ReadTimeout,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ),
        )

    @staticmethod
    def _is_retryable_error(e: Exception) -> bool:
        """Return True if the error is worth retrying on another node."""
        if StreamingProxy._is_transport_error(e) or isinstance(e, EmptyUpstreamStream):
            return True
        if StreamingProxy._is_model_not_found_error(e):
            return True
        if isinstance(e, httpx.HTTPStatusError):
            # Queue-full is a saturation signal — never retry it (would amplify).
            if StreamingProxy._is_queue_full_error(e):
                return False
            return e.response.status_code >= 500
        return False

    async def _stream_with_retry(
        self,
        entry: QueueEntry,
        queue_key: str,
        queue_manager,
        scorer,
        settings,
    ) -> AsyncIterator[str]:
        """Stream with automatic retry on pre-first-chunk infrastructure failures."""
        max_retries = settings.max_retries
        excluded_nodes = list(entry.excluded_nodes)
        current_node = entry.assigned_node
        current_queue_key = queue_key

        debug_enabled = bool(
            self._settings and getattr(self._settings, "debug_request_bodies", False)
        )
        DEBUG_CAPTURE_MAX_BYTES = 2 * 1024 * 1024

        while True:
            first_chunk_sent = False
            first_token_time = None
            start_time = time.time()
            capture_chunks: list[str] = []
            capture_bytes = 0
            try:
                pin = queue_manager.should_pin(current_node, entry.request.model)
                async for chunk in self.stream_from_node(current_node, entry.request, pin):
                    queue_manager.progress(entry)
                    if not first_chunk_sent:
                        first_chunk_sent = True
                        first_token_time = time.time()
                    if debug_enabled and capture_bytes < DEBUG_CAPTURE_MAX_BYTES:
                        capture_chunks.append(chunk)
                        capture_bytes += len(chunk)
                    yield chunk
            except (GeneratorExit, asyncio.CancelledError) as gone:
                # Client disconnected — not a successful completion.  It arrives
                # as GeneratorExit if the stream was paused at a yield, but as
                # CancelledError if it was awaiting the backend: Starlette ends a
                # disconnected streaming response by cancelling the task, which
                # mid-generation is the common case.  Catching only GeneratorExit
                # meant most disconnects left no trace and never left the queue.
                queue_manager.mark_failed(current_queue_key, entry)
                logger.warning(
                    f"Client disconnected for {entry.request.request_id[:8]} on {current_node}"
                )
                self._record_trace(
                    entry,
                    current_node,
                    start_time,
                    first_token_time,
                    "client_disconnected",
                    error_message="Client disconnected before stream completed",
                    response_chunks=capture_chunks,
                )
                self._request_tokens.pop(entry.request.request_id, None)
                self._request_done_reason.pop(entry.request.request_id, None)
                if isinstance(gone, asyncio.CancelledError):
                    raise  # never swallow a cancellation
                return
            except Exception as e:
                # Invalidate stale client on connection errors -- not on an
                # HTTP answer, which proves the connection works.
                if self._is_transport_error(e):
                    self._invalidate_client(current_node)

                if first_chunk_sent or not self._is_retryable_error(e):
                    # Cannot retry after chunks sent, or non-retryable error
                    queue_manager.mark_failed(current_queue_key, entry)
                    self._record_trace(
                        entry,
                        current_node,
                        start_time,
                        first_token_time,
                        "failed",
                        error_message=describe_exception(e),
                        response_chunks=capture_chunks,
                    )
                    if first_chunk_sent:
                        logger.error(
                            f"Stream error (after first chunk, cannot retry) "
                            f"for {entry.request.request_id[:8]}: {type(e).__name__}: {e}"
                        )
                    else:
                        logger.error(
                            f"Non-retryable error for {entry.request.request_id[:8]}: "
                            f"{type(e).__name__}: {describe_exception(e)}"
                        )
                    raise

                # Retryable pre-first-chunk failure.  ``entry.retry_count`` is
                # the number of retries *before* this attempt (0 on the first
                # node), which is what this attempt's trace row records and
                # what X-Fleet-Retries reports.  It only grows once another
                # node is actually tried, so the terminal row of a request that
                # tried three nodes says 2, not 3.
                excluded_nodes.append(current_node)
                entry.excluded_nodes = excluded_nodes
                # Remembered across requests: excluding the node only for this
                # one left every next request trying it first (backend_failures).
                failures = getattr(scorer, "failures", None)
                if failures is not None:
                    failures.record_failure(
                        current_node, entry.request.model, describe_exception(e)
                    )

                logger.warning(
                    f"Node {current_node} failed for {entry.request.request_id[:8]} "
                    f"(attempt {entry.retry_count + 1}/{max_retries + 1}): "
                    f"{type(e).__name__}: {e}"
                )

                if entry.retry_count >= max_retries:
                    # Retries exhausted — terminal failure.  Record it as
                    # "failed" (not another "retried") so the trace DB has a
                    # terminal outcome for this request; otherwise a request
                    # that burned every retry left only "retried" rows and no
                    # failure, and the dashboard's success rate never saw it.
                    queue_manager.mark_failed(current_queue_key, entry)
                    self._record_trace(
                        entry,
                        current_node,
                        start_time,
                        None,
                        "failed",
                        error_message=describe_exception(e),
                        response_chunks=capture_chunks,
                    )
                    raise

                # Is there anywhere else to send it?  Ask before recording
                # "retried": with no alternative this attempt is the terminal
                # failure, and the caller must see the backend's own error.
                # This used to raise RuntimeError("No available nodes after
                # excluding [...]") after a "retried" trace -- so a request that
                # failed on its only node left no terminal trace, and a backend
                # 404 "model not found" reached the client as an opaque 502.
                # Exclusion happens inside the scorer, before its "only if
                # nothing else is left" filters, so a node they set aside (one
                # that would strand a model, say) is still there for a retry
                # that has excluded the rest.
                results = scorer.score_request(
                    entry.request.model,
                    queue_manager.get_queue_depths(),
                    estimated_tokens=entry.request.estimated_tokens or 0,
                    session_key=session_key_for(entry.request),
                    prefix_key=prefix_key_for(entry.request),
                    excluded=excluded_nodes,
                )

                if not results:
                    queue_manager.mark_failed(current_queue_key, entry)
                    self._record_trace(
                        entry,
                        current_node,
                        start_time,
                        None,
                        "failed",
                        error_message=describe_exception(e),
                        response_chunks=capture_chunks,
                    )
                    logger.error(
                        f"No other node can serve {entry.request.model} for "
                        f"{entry.request.request_id[:8]} (excluded {excluded_nodes})"
                    )
                    raise

                # Record "retried" trace for this failed attempt (we will retry)
                self._record_trace(
                    entry,
                    current_node,
                    start_time,
                    None,
                    "retried",
                    error_message=describe_exception(e),
                    response_chunks=capture_chunks,
                )

                entry.retry_count += 1
                next_winner = results[0]
                entry.routing_score = next_winner.score
                entry.routing_breakdown = next_winner.scores_breakdown
                # Into the next node's queue through one of its workers
                # (``admit``): its load counts there, not on the node that
                # failed, and it runs inside that node's concurrency.
                await queue_manager.admit(entry, next_winner.queue_key)
                entry.assigned_node = current_node = next_winner.node_id
                current_queue_key = next_winner.queue_key

                logger.info(
                    f"Retrying {entry.request.request_id[:8]} on {current_node} "
                    f"(attempt {entry.retry_count + 1})"
                )
                continue
            else:
                failures = getattr(scorer, "failures", None)
                if failures is not None:
                    failures.record_success(current_node, entry.request.model)
                self._finish_stream(
                    entry,
                    current_node,
                    current_queue_key,
                    queue_manager,
                    start_time,
                    first_token_time,
                    capture_chunks,
                )
                return

    def _finish_stream(
        self,
        entry: QueueEntry,
        node_id: str,
        queue_key: str,
        queue_manager,
        start_time: float,
        first_token_time: float | None,
        capture_chunks: list[str],
    ) -> None:
        """Record the outcome of a stream that ended without raising.

        **One definition for both dispatch paths.**  This block used to exist
        twice -- in ``_stream_with_tracking`` and ``_stream_with_retry`` -- and
        the copies drifted: 0.11.0 added ``no_output`` detection to the
        tracking path only, while production always takes the retry path
        (``max_retries`` defaults to 2), so a zero-token completion could
        never be recorded as ``no_output`` there.  Found 2026-10-22 while
        extracting the incomplete branch for the same reason.

        Done-ness is read from ``_request_tokens``, which ``stream_from_node``
        populates only when it parses Ollama's ``done:true`` line.
        """
        request_id = entry.request.request_id
        if request_id not in self._request_tokens:
            self._record_incomplete(
                entry,
                node_id,
                queue_key,
                queue_manager,
                start_time,
                first_token_time,
                capture_chunks,
            )
            return

        elapsed_ms = (time.time() - start_time) * 1000
        # Read (don't pop) token counts — the route handler may still
        # need them for the OpenAI-compat usage response.
        prompt_tokens, completion_tokens = self._request_tokens.get(request_id, (None, None))
        # Feed running averages on the queue (dashboard).  Token
        # counts may be None for routes that don't surface them;
        # mark_completed handles that gracefully.
        queue_manager.mark_completed(
            queue_key,
            entry,
            latency_ms=elapsed_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        logger.info(
            f"Request {request_id[:8]} completed on {node_id} in "
            f"{elapsed_ms / 1000:.1f}s "
            f"(prompt={prompt_tokens}, completion={completion_tokens})"
        )
        # Record latency + tokens for dashboard and Signal 4
        if self._latency_store:
            _create_logged_task(
                self._latency_store.record(
                    node_id,
                    entry.request.model,
                    elapsed_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    prompt_eval_ms=self._request_prefill_ms.get(request_id),
                ),
                name=f"latency-record-{request_id[:8]}",
            )
        # A clean done:true with zero generated tokens is not a
        # completion -- the backend answered and the model produced
        # nothing, which is what a failed load looks like from the
        # client side.  Recorded distinctly so it stops being
        # counted as a normal response and stops reading as a model
        # refusal (the mistake an external project reported: a
        # failed load "pointed in the wrong direction").
        #
        # `completion_tokens` is Ollama's eval_count, which INCLUDES
        # reasoning tokens -- verified live: a thinking model given
        # num_predict=24 returned eval_count=24 with zero content
        # and 41 chars of thinking.  So this cannot misfire on a
        # thinking model that spent its budget reasoning, which it
        # would if it read content length instead.
        #
        # `is not None` matters more than the zero: 48,449 completed
        # traces on this fleet carry NULL counts (embeddings, MLX),
        # and treating NULL as zero would have classified every one
        # of them.  See docs/plans/context-window-blindness.md.
        produced_nothing = completion_tokens is not None and completion_tokens == 0
        if produced_nothing:
            # Non-destructive read: _record_trace pops this below.
            why = self._request_done_reason.get(request_id) or "unknown"
            logger.warning(
                f"Request {request_id[:8]} on {node_id} completed with zero "
                f"generated tokens (model={entry.request.model}, "
                f"done_reason={why}) — the backend answered but the "
                f"model produced nothing; check that node's "
                f"llama-server log for a load failure"
            )
        self._record_trace(
            entry,
            node_id,
            start_time,
            first_token_time,
            "no_output" if produced_nothing else "completed",
            response_chunks=capture_chunks,
        )

    def _record_incomplete(
        self,
        entry: QueueEntry,
        node_id: str,
        queue_key: str,
        queue_manager,
        start_time: float,
        first_token_time: float | None,
        capture_chunks: list[str],
    ) -> None:
        """The backend stream ended without ``done:true``: fail it honestly.

        ``stream_from_node`` has already ended the client's stream with an
        error terminal (see ``UPSTREAM_INCOMPLETE``); this records the same
        outcome on the herd side.  The partial-output counts it left in
        ``_request_partial`` go to the **log line**, not the trace: they are
        estimates (``len // 4``) and must not be mixed into the measured
        ``completion_tokens`` column, and digits in ``error_message`` would be
        mis-filed by ``_categorize_error`` (see ``describe_upstream_incomplete``).
        """
        request_id = entry.request.request_id
        chunks, est_tokens = self._request_partial.pop(request_id, (0, 0))
        backend_error = self._request_backend_error.pop(request_id, None)
        queue_manager.mark_failed(queue_key, entry)
        elapsed_ms = (time.time() - start_time) * 1000
        if backend_error:
            # The backend said why it stopped (already logged by
            # _recover_backend_errors), so this is a failure with a reason,
            # not a truncation.
            self._record_trace(
                entry,
                node_id,
                start_time,
                first_token_time,
                "failed",
                error_message=describe_backend_stream_error("Ollama", backend_error),
                response_chunks=capture_chunks,
            )
            return
        logger.warning(
            f"Incomplete stream for {request_id[:8]} on {node_id} — no done:true "
            f"after {elapsed_ms / 1000:.1f}s; client received {chunks} output "
            f"chunk(s) (~{est_tokens} tokens, estimated) and was sent an error terminal"
        )
        self._record_trace(
            entry,
            node_id,
            start_time,
            first_token_time,
            "incomplete",
            error_message=describe_upstream_incomplete("Ollama", produced_output=chunks > 0),
            response_chunks=capture_chunks,
        )

    async def stream_from_node(
        self, node_id: str, request: InferenceRequest, pin: bool = True
    ) -> AsyncIterator[str]:
        """Stream response from a node's Ollama, converting format if needed.
        ``pin``: see ``_build_ollama_body``."""
        client = self._get_client(node_id)
        ollama_body = self._build_ollama_body(
            request, node_id, await fetch_image_urls(request.messages), pin=pin
        )

        # Determine endpoint based on original request shape
        endpoint = "/api/chat"
        if request.raw_body.get("prompt") is not None and "messages" not in request.raw_body:
            endpoint = "/api/generate"

        # Track thinking vs output tokens for thinking-model awareness
        thinking_token_count = 0
        output_token_count = 0
        # Lines that carried something to the client before any done:true, and
        # whether done:true arrived.  Together they tell a truncated stream from
        # a finished one -- see UPSTREAM_INCOMPLETE.
        output_chunks = 0
        saw_done = False
        yielded_any = False
        saw_tool_calls = False
        # The message of an {"error": ...} line, which ends a stream instead of
        # done:true.  The OpenAI terminal below tells the client this, not "retry".
        stream_error: str | None = None
        # Error lines that arrived before anything with output.  Held back:
        # a stream that sends only an error produced nothing, so it must not
        # start the response (a 200) -- it is retried on a peer or answered
        # with the backend's status below.  Sent in order once output appears.
        held_errors: list[str] = []

        async with client.stream("POST", endpoint, json=ollama_body) as response:
            if response.status_code >= 400:
                body = await response.aread()
                logger.error(
                    f"Ollama {node_id} returned {response.status_code} for "
                    f"{request.model}: {body.decode(errors='replace')[:500]}"
                )
            response.raise_for_status()
            async for line in self._recover_backend_errors(
                response.aiter_lines(), node_id, request, ollama_body
            ):
                if not line:
                    continue
                line_error = None
                # Extract token counts and thinking/output breakdown
                try:
                    parsed = json.loads(line)
                    line_error = ollama_stream_error(parsed)
                    if line_error:
                        stream_error = line_error
                        self._request_backend_error[request.request_id] = line_error
                    # Count thinking vs output tokens from streaming chunks.
                    # Ollama sends thinking content in message.thinking and
                    # regular content in message.content.
                    msg = parsed.get("message", {})
                    if msg.get("tool_calls"):
                        saw_tool_calls = True
                    thinking_text = msg.get("thinking", "")
                    content_text = msg.get("content", "") or parsed.get("response", "")
                    if not parsed.get("done", False) and (
                        content_text or thinking_text or msg.get("tool_calls")
                    ):
                        output_chunks += 1
                    if thinking_text:
                        # Rough token estimate: ~4 chars per token
                        thinking_token_count += max(1, len(thinking_text) // 4)
                    if content_text and not parsed.get("done", False):
                        output_token_count += max(1, len(content_text) // 4)

                    if parsed.get("done", False):
                        # prompt_eval_count is the LOGICAL prompt size (as of
                        # Ollama 0.30.2 it INCLUDES cached prefix tokens), not
                        # "tokens actually computed" — a prefix-cache hit doesn't
                        # shrink it. Don't infer cache effectiveness from it; that
                        # exact mistake produced the false "zero prefix-cache
                        # reuse" report (see docs/issues/ollama-native-mlx-runner.md
                        # Q3). It IS the right value for context sizing.
                        prompt_tok = parsed.get("prompt_eval_count")
                        completion_tok = parsed.get("eval_count")
                        done_reason = parsed.get("done_reason", "")
                        saw_done = True
                        self._request_tokens[request.request_id] = (
                            prompt_tok,
                            completion_tok,
                        )
                        self._request_done_reason[request.request_id] = done_reason
                        backend_ms = _ns_to_ms(parsed.get("total_duration"))
                        if backend_ms is not None:
                            self._request_backend_ms[request.request_id] = backend_ms
                        prefill_ms = _ns_to_ms(parsed.get("prompt_eval_duration"))
                        if prefill_ms is not None:
                            self._request_prefill_ms[request.request_id] = prefill_ms
                        # Store extended metadata for headers
                        self._request_meta[request.request_id] = {
                            "backend_ms": backend_ms,
                            "thinking_tokens": thinking_token_count,
                            "output_tokens": output_token_count,
                            "done_reason": done_reason,
                            "prompt_tokens": prompt_tok,
                            "completion_tokens": completion_tok,
                            "num_predict": ollama_body.get("options", {}).get("num_predict"),
                        }
                except json.JSONDecodeError:
                    logger.warning(f"Malformed JSON from Ollama on {node_id}: {line[:200]}")
                    parsed = None
                if not yielded_any and line_error and not ollama_line_has_output(parsed):
                    held_errors.append(line)
                    continue
                for out in (*held_errors, line):
                    yielded_any = True
                    if request.original_format == RequestFormat.OPENAI:
                        yield self._ollama_to_openai_sse(
                            out, request.model, prior_tool_calls=saw_tool_calls
                        )
                    else:
                        yield out + "\n"
                held_errors.clear()

        if not saw_done and not yielded_any:
            backend_error = self._request_backend_error.pop(request.request_id, None)
            # Only an error, and one about the request (too long, malformed,
            # not found): answered as the status the backend meant, not
            # retried -- every peer would refuse it too, and each refusal would
            # count the peer as failing.  Anything else is the node's trouble.
            status = CLIENT_ERROR_STATUS.get(categorize_error(backend_error))
            if backend_error and status:
                raise httpx.HTTPStatusError(
                    f"HTTP {status}: {backend_error}",
                    request=response.request,
                    response=httpx.Response(
                        status, json={"error": backend_error}, request=response.request
                    ),
                )
            raise EmptyUpstreamStream(
                f"{node_id} ended the stream with no output"
                + (f": {backend_error}" if backend_error else "")
            )
        if not saw_done:
            # The backend ended the stream without its terminal line.  Leave the
            # partial-output counts for _record_incomplete's log line.  OpenAI is
            # the one surface translated *here*, so its error terminal is sent
            # here; Anthropic and Responses translate in their routes, which see
            # their translator unfinished and send theirs.  Ollama-native gets
            # nothing extra: a native client checks `done` itself, so the bare
            # end of stream is already the honest signal.
            self._request_partial[request.request_id] = (output_chunks, output_token_count)
        if request.original_format == RequestFormat.OPENAI:
            yield (
                "data: [DONE]\n\n"
                if saw_done
                else openai_stream_error(stream_error or UPSTREAM_INCOMPLETE_MESSAGE)
            )

    @staticmethod
    async def _recover_backend_errors(
        lines: AsyncIterator[str],
        node_id: str,
        request: InferenceRequest,
        ollama_body: dict,
    ) -> AsyncIterator[str]:
        """Pass Ollama's lines through, handling the error line that ends a failed stream.

        Ollama ends a failed stream with ``{"error": ...}`` instead of
        ``done:true``.  It is always logged -- without it the incomplete-stream
        warning can say *that* the backend gave up, never why.  When the error is
        gpt-oss's tool-call JSON failing Ollama's parser and the call can be
        rebuilt unambiguously (``recover_tool_call_from_ollama_error``), the
        error line is replaced by that tool call and a ``done:true`` line, so the
        client gets the call the model meant instead of a failed turn.  Token
        counts are unknown on that path and recorded as such.
        """
        async for line in lines:
            parsed = None
            if line and '"error"' in line:
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    parsed = None
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if not err:
                yield line
                continue
            err = str(err)
            recovered = recover_tool_call_from_ollama_error(err, ollama_body.get("tools"))
            if recovered:
                name, args = recovered
                # A repair that succeeded is routine with local models: INFO,
                # matching the Codex repairs (see 0.12.1).
                logger.info(
                    f"Recovered a {name} tool call for {request.request_id[:8]} on "
                    f"{node_id} ({request.model}) from Ollama's tool-call parse error"
                )
                base = {"model": parsed.get("model") or request.model}
                yield json.dumps(
                    {
                        **base,
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{"function": {"name": name, "arguments": args}}],
                        },
                        "done": False,
                    }
                )
                yield json.dumps(
                    {
                        **base,
                        "message": {"role": "assistant", "content": ""},
                        "done": True,
                        "done_reason": "stop",
                    }
                )
                continue
            # Keep head and tail: Ollama's tool-call parse error embeds the raw
            # call first and puts its reason last.
            shown = err if len(err) <= 900 else f"{err[:300]} … {err[-500:]}"
            logger.warning(
                f"Ollama {node_id} ended {request.request_id[:8]} ({request.model}) "
                f"with an error: {shown}"
            )
            yield line

    def _resolved_num_ctx(self, model: str) -> int | None:
        """The num_ctx this model should load with, or None if unconfigured.

        The preloader's ``_num_ctx_override``, so pre-warm, the streaming
        injection path and the memory estimates agree on one rule.
        """
        from fleet_manager.server.model_preloader import _num_ctx_override

        return _num_ctx_override(model, self._settings)

    def is_non_generatable(self, model: str) -> bool:
        """True when the backend has said this model cannot serve /api/generate.

        Lets the preloader skip a model that will always 400 instead of retrying
        it on every cycle.  Empty until a real backend response teaches it, so no
        model is excluded on a guess.
        """
        return model in getattr(self, "_non_generatable", set())

    async def pre_warm(
        self,
        node_id: str,
        model: str,
        num_ctx: int | None = None,
        breakdown: dict | None = None,
    ):
        """Send a load-only request to pre-warm a model on a node.

        ``num_ctx`` must be the same context the streaming path will inject for
        this model (see ``_apply_context_protection``).  Warming without it
        loaded the model at its own default and the first real request then
        reloaded it at the overridden size — churn, and it made the preloader's
        memory gate unanswerable, since the context decides the KV cache and
        the KV cache can be 5x the weights.  See
        docs/issues/model-sizing-ignores-kv-cache.md.
        """
        # Through the queue manager as a load (``QueueManager.loading``), so the
        # node stops pinning what it may evict and the load hold sees it; and
        # not at all when it would have to wait for a busy model
        # (``speculative_load_allowed``).  ``breakdown`` is the score that chose
        # this node, when the caller has one (the rebalancer).
        entry = QueueEntry(
            request=InferenceRequest(
                model=model,
                original_format=RequestFormat.OLLAMA,
                raw_body={"model": model, "prompt": ""},
                request_type="load",
            ),
            assigned_node=node_id,
            routing_breakdown=breakdown or {},
        )
        qm = self._queue_mgr
        if qm is not None and not qm.speculative_load_allowed(entry):
            logger.info(f"Pre-warm of {model} on {node_id} skipped: it would wait for a busy model")
            return
        with qm.loading(entry) if qm is not None else contextlib.nullcontext():
            await self._send_pre_warm(client_node=node_id, model=model, num_ctx=num_ctx)

    async def _send_pre_warm(self, client_node: str, model: str, num_ctx: int | None):
        node_id = client_node
        try:
            client = self._get_client(node_id)
            # Resolve the override ourselves when the caller did not pass one.
            # "Callers must remember to pass num_ctx" is a contract that gets
            # broken silently: `rebalancer._do_pre_warm` called this with no
            # num_ctx for as long as it existed, which would warm a model at
            # Ollama's default instead of its configured context — and the
            # override then "cannot apply" forever, because it only takes effect
            # on a cold load and this WAS the cold load.  The proxy has the
            # settings, so it should not depend on every call site being careful.
            if num_ctx is None:
                num_ctx = self._resolved_num_ctx(model)
            # Same keep-alive rule as a routed request (``_build_ollama_body``):
            # a pre-warm sent while a load waits on the node would cancel that
            # load's eviction of this model if it is resident.
            body: dict = {"model": model, "prompt": ""}
            if self._queue_mgr is None or self._queue_mgr.should_pin(node_id, model):
                body["keep_alive"] = -1
            if num_ctx and num_ctx > 0:
                body["options"] = {"num_ctx": num_ctx}
            resp = await client.post(
                "/api/generate",
                json=body,
                # A cold load is dominated by reading weights off disk, not by
                # anything we control: gpt-oss:120b (65 GB) takes 45-60s warm-cache
                # and minutes cold, and a backend that has to evict first can take
                # longer still.  120s used to abort mid-load, log a failure for a
                # load that was actually progressing, and leave the 12-minute
                # preload loop retrying against a backend already busy with the
                # previous attempt.  See docs/observations.md (2026-09-28).
                timeout=PRE_WARM_TIMEOUT_S,
            )
            if resp.status_code == 200:
                logger.info(f"Pre-warmed {model} on {node_id}")
            elif resp.status_code == 400 and "does not support generate" in (resp.text or ""):
                # Permanent, not transient: Ollama answers
                # {"error": "\"<model>\" does not support generate"} for an
                # embedding model.  Record it so the preloader stops choosing it,
                # and say so once instead of every cycle.
                if model not in self._non_generatable:
                    self._non_generatable.add(model)
                    logger.info(
                        "Pre-warm %s on %s: model does not support /api/generate "
                        "(embedding-only); it will not be pre-warmed again. Such "
                        "models are served on their own path and need no warming.",
                        model,
                        node_id,
                    )
            else:
                logger.warning(f"Pre-warm {model} on {node_id} failed: {resp.status_code}")
        except Exception as e:
            # NEVER interpolate a bare exception here.  httpx timeout/read errors
            # stringify to "", so `error: {e}` produced the literal
            # "Pre-warm gemma3:27b on bb error: " -- a 12-minute retry loop that
            # never said why, and cost hours of misdiagnosis on 2026-09-22.
            logger.warning(
                "Pre-warm %s on %s error: %s: %s",
                model,
                node_id,
                type(e).__name__,
                e or "(no detail)",
            )

    async def pull_model(
        self,
        node_id: str,
        model: str,
        progress_cb: Callable[[int, int, int, str], None] | None = None,
    ) -> bool:
        """Pull a model onto a node via Ollama /api/pull. Returns True on success.

        progress_cb(pct, completed_bytes, total_bytes, status) is called on each
        progress update if provided.
        """
        try:
            client = self._get_client(node_id)
            async with client.stream("POST", "/api/pull", json={"name": model}) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if data.get("error"):
                        logger.error(f"Pull {model} on {node_id} failed: {data['error']}")
                        return False
                    status = data.get("status", "")
                    if "completed" in data and "total" in data and data["total"] > 0:
                        pct = int(data["completed"] / data["total"] * 100)
                        logger.info(f"Pulling {model} on {node_id}: {status} {pct}%")
                        if progress_cb:
                            progress_cb(pct, data["completed"], data["total"], status)
                    elif status == "success":
                        logger.info(f"Pull {model} on {node_id}: success")
                        if progress_cb:
                            progress_cb(100, 0, 0, "success")
                    elif progress_cb:
                        progress_cb(-1, 0, 0, status)
            return True
        except Exception as e:
            logger.error(f"Pull {model} on {node_id} error: {type(e).__name__}: {e}")
            return False

    async def pull_model_streaming(self, node_id: str, model: str) -> AsyncIterator[bytes]:
        """Pull a model onto a node, yielding raw NDJSON bytes for the client.

        Yields each line from Ollama's /api/pull response verbatim, preserving
        the exact wire format (status, digest, total, completed).
        """
        client = self._get_client(node_id)
        async with client.stream("POST", "/api/pull", json={"name": model}) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if data.get("error"):
                    logger.error(f"Pull {model} on {node_id} failed: {data['error']}")
                status = data.get("status", "")
                if "completed" in data and "total" in data and data["total"] > 0:
                    pct = int(data["completed"] / data["total"] * 100)
                    logger.info(f"Pulling {model} on {node_id}: {status} {pct}%")
                elif status == "success":
                    logger.info(f"Pull {model} on {node_id}: success")
                yield line.encode() + b"\n"

    async def delete_model(self, node_id: str, model: str) -> bool:
        """Delete a model from a node via Ollama DELETE /api/delete."""
        try:
            client = self._get_client(node_id)
            resp = await client.request("DELETE", "/api/delete", json={"name": model}, timeout=30.0)
            if resp.status_code == 200:
                logger.info(f"Deleted {model} from {node_id}")
                return True
            else:
                logger.warning(f"Delete {model} on {node_id} failed: HTTP {resp.status_code}")
                return False
        except Exception as e:
            logger.error(f"Delete {model} on {node_id} error: {type(e).__name__}: {e}")
            return False

    def make_image_process_fn(self, queue_key: str, queue_manager, timeout: float = 120.0):
        """Create a process function for image generation queue entries.

        Unlike LLM process functions that return async generators, this wraps
        the image generation in a single-yield generator that marks completion
        immediately after the image bytes are produced.
        """
        proxy = self

        async def _generate_and_yield(entry: QueueEntry):
            png_bytes = await proxy._run_media_job(
                entry,
                queue_key,
                queue_manager,
                "Image",
                proxy.generate_image_on_node(entry.assigned_node, entry.request.raw_body, timeout),
            )
            yield png_bytes

        def process(entry: QueueEntry):
            return _generate_and_yield(entry)

        return self._traced(process)

    async def _run_media_job(self, entry: QueueEntry, queue_key: str, queue_manager, kind, job):
        """Await an image or transcription ``job``; settle the queue and trace it.

        One result, no stream, so the whole job is the attempt: ``completed``
        when it returns, ``failed`` when it raises, and ``client_disconnected``
        when it is cancelled -- ``first_chunk`` cancels it when the client
        leaves mid-generation.  These paths used to settle the queue without a
        trace row, so they were missing from every trace-based surface and
        their ``X-Request-Id`` resolved to nothing.  No first-token time: the
        "first token" is the whole result, and recording it would put
        multi-second generations into the fleet's TTFT figures.
        """
        rid = entry.request.request_id
        node_id = entry.assigned_node
        start_time = time.time()
        try:
            result = await job
        except asyncio.CancelledError:
            queue_manager.mark_failed(queue_key, entry)
            logger.warning(f"Client disconnected for {kind.lower()} {rid[:8]} on {node_id}")
            self._record_trace(
                entry,
                node_id,
                start_time,
                None,
                "client_disconnected",
                error_message="Client disconnected before the job completed",
            )
            raise
        except Exception as e:
            queue_manager.mark_failed(queue_key, entry)
            logger.error(f"{kind} {rid[:8]} failed on {node_id}: {repr(e)}")
            self._record_trace(
                entry, node_id, start_time, None, "failed", error_message=describe_exception(e)
            )
            raise
        elapsed_ms = (time.time() - start_time) * 1000
        logger.info(f"{kind} {rid[:8]} completed on {node_id} in {elapsed_ms:.0f}ms")
        # No token counts for these jobs — feed latency only.
        queue_manager.mark_completed(queue_key, entry, latency_ms=elapsed_ms)
        self._record_trace(entry, node_id, start_time, None, "completed")
        return result

    async def embed_image_on_node(self, node_id: str, body: dict, timeout: float = 30.0) -> dict:
        """Proxy a vision embedding request to a node's embedding server.

        Returns the embedding result dict on success, raises on failure.
        """
        node = self._registry.get_node(node_id)
        if not node:
            raise ValueError(f"Node {node_id} not found")
        client = self._get_client(node_id, port=node.vision_embedding_port or 11438)
        request_timeout = httpx.Timeout(connect=10.0, read=timeout, write=10.0, pool=10.0)
        resp = await post_idempotent(
            client,
            "/embed",
            label=f"Vision embedding on {node_id}",
            json=body,
            timeout=request_timeout,
        )
        resp.raise_for_status()
        return resp.json()

    async def transcribe_on_node(
        self, node_id: str, audio_bytes: bytes, filename: str, timeout: float = 300.0
    ) -> dict:
        """Proxy a transcription request to a node's STT server.

        The mlx-qwen3-asr server uses an async job API: submit → poll.
        This method handles both steps and returns the final result.
        """
        node = self._registry.get_node(node_id)
        if not node:
            raise ValueError(f"Node {node_id} not found")
        client = self._get_client(node_id, port=node.transcription_port or 11437)
        request_timeout = httpx.Timeout(connect=10.0, read=timeout, write=30.0, pool=10.0)
        auth = {"Authorization": "Bearer herd-internal"}

        # Submit job
        resp = await client.post(
            "/transcribe",
            files={"audio": (filename, audio_bytes)},
            headers=auth,
            timeout=request_timeout,
        )
        resp.raise_for_status()
        job = resp.json()
        job_id = job["job_id"]

        # Poll for completion
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = await client.get(f"/jobs/{job_id}", headers=auth, timeout=request_timeout)
            resp.raise_for_status()
            status = resp.json()
            if status["status"] == "completed":
                return status.get("result", status)
            if status["status"] == "failed":
                raise RuntimeError(
                    f"Transcription job {job_id} failed: {status.get('error', 'unknown')}"
                )
            await asyncio.sleep(0.5)

        raise TimeoutError(f"Transcription job {job_id} timed out")

    def make_transcription_process_fn(self, queue_key: str, queue_manager, timeout: float = 300.0):
        """Create a process function for transcription queue entries."""
        proxy = self

        async def _transcribe_and_yield(entry: QueueEntry):
            audio_bytes = entry.request.raw_body.get("_audio_bytes", b"")
            filename = entry.request.raw_body.get("_filename", "audio.wav")
            result = await proxy._run_media_job(
                entry,
                queue_key,
                queue_manager,
                "Transcription",
                proxy.transcribe_on_node(entry.assigned_node, audio_bytes, filename, timeout),
            )
            yield json.dumps(result)

        def process(entry: QueueEntry):
            return _transcribe_and_yield(entry)

        return self._traced(process)

    async def generate_image_on_node(
        self, node_id: str, body: dict, timeout: float = 120.0
    ) -> bytes:
        """Proxy an image generation request to a node's image server.

        Returns raw PNG bytes on success, raises on failure.
        """
        node = self._registry.get_node(node_id)
        if not node:
            raise ValueError(f"Node {node_id} not found")
        client = self._get_client(node_id, port=node.image_port or 11436)
        resp = await client.post(
            "/api/generate-image",
            json=body,
            timeout=httpx.Timeout(connect=10.0, read=timeout, write=10.0, pool=10.0),
        )
        resp.raise_for_status()
        return resp.content

    async def query_node_models(self, node_id: str) -> list[dict] | None:
        """Query a node's Ollama /api/tags for model details including disk size.

        Asks the URL herd dispatches to (``_get_client``), which is what makes it
        the right probe for ``backend_verifier``.  ``None`` means "could not
        ask" and ``[]`` means "asked, and it has nothing" -- the verifier must
        never read an unreachable backend as one that lost every model.
        """
        try:
            client = self._get_client(node_id)
            resp = await client.get("/api/tags", timeout=10.0)
            resp.raise_for_status()
            data = resp.json()
            result = []
            for m in data.get("models", []):
                size_bytes = m.get("size", 0)
                result.append(
                    {
                        "name": m.get("model", m.get("name", "")),
                        "size_gb": round(size_bytes / (1024**3), 2),
                        "parameter_size": m.get("details", {}).get("parameter_size", ""),
                        "quantization": m.get("details", {}).get("quantization_level", ""),
                        "family": m.get("details", {}).get("family", ""),
                    }
                )
            return result
        except Exception as e:
            logger.warning(f"Query models on {node_id} error: {type(e).__name__}: {e}")
            return None

    def _get_loaded_context(self, model: str, node_id: str) -> int:
        """Context ``model`` is resident at on ``node_id``, or 0 if unknowable.

        Delegates to ``serializers.resident_context_for`` so this and the
        health checks cannot drift.  This used to take the **first** matching
        entry, which is an arbitrary order when one name has two runners — see
        that helper for why 0 (unknown) is the only honest answer then.
        """
        from fleet_manager.server.serializers import resident_context_for

        return resident_context_for(model, self._registry.get_node(node_id))

    def _find_context_upgrade(self, model: str, required_ctx: int, node_id: str) -> str | None:
        """Find a loaded model with sufficient context and more parameters.

        Searches the assigned node first, then all other nodes. Returns the model
        name if a suitable upgrade is found, or None.
        """
        node = self._registry.get_node(node_id)
        if not node or not node.ollama:
            return None

        # Find the current model's size for comparison
        # Largest entry for the name, not the first.  With two runners for one
        # model the first is an arbitrary order, and this value gates "is the
        # upgrade bigger than what we have" -- understating it would switch to a
        # model that is not actually an upgrade.
        current_size = max(
            (lm.size_gb for lm in node.ollama.models_loaded if lm.name == model),
            default=0.0,
        )

        # Search this node first, then all nodes
        all_nodes = [node]
        for other in self._registry.get_all_nodes():
            if other.node_id != node_id and other.ollama:
                all_nodes.append(other)

        best_candidate = None
        best_size = current_size
        for n in all_nodes:
            if not n.ollama:
                continue
            for loaded in n.ollama.models_loaded:
                if loaded.name == model:
                    continue  # Skip the same model
                if (
                    (loaded.context_length or 0) >= required_ctx
                    and loaded.size_gb > best_size
                    and (best_candidate is None or loaded.size_gb < best_candidate[1])
                ):
                    best_candidate = (loaded.name, loaded.size_gb, n.node_id)

        if best_candidate:
            return best_candidate[0]  # Return model name
        return None

    def _log_override_inert_once(
        self, model: str, override: int, loaded_ctx: int, node_id: str
    ) -> None:
        """Report that a num_ctx override can't apply while the model is resident.

        Deduped by ``(model, loaded_ctx)``, NOT by model alone.  Keying on the
        model made this log actively misleading: it fired once when the model was
        resident at the override, and then stayed silent when the model later
        reloaded at a *different* context — so the only line in the log said
        "already resident at 32768" while the backend had been running 131072 for
        hours.  That cost real debugging time on 2026-09-28 and read like a stale
        cache when it was really a log that had said its one piece and stopped.

        Also records an event, because a log line is not a state: while the
        override is inert the fleet runs with the wrong KV allocation
        indefinitely, and nothing ever triggers the cold load that would fix it.
        ``health_engine._check_num_ctx_override_inert`` turns this into a visible,
        actionable card.
        """
        # Equal is not inert.  The caller's condition is `override <=
        # already_loaded_ctx`, which is right for *injection* -- there is no
        # point sending a value the strip branch would remove -- but at equality
        # the override is SATISFIED, not deferred.  Warning here told an operator
        # "cannot apply ... already resident at 32768" about a model resident at
        # exactly its configured 32768, with remediation steps for a problem that
        # did not exist, and recorded an `override_inert` event for it.  Fourth
        # instance of a check firing on correct behaviour in two weeks, after
        # priority_model_not_loaded, context_waste and the stale reaper.
        if override > 0 and loaded_ctx == override:
            logger.debug(
                "Dynamic num_ctx: %s already resident at its configured %d; "
                "the pin below sends it rather than injecting it here",
                model,
                override,
            )
            return

        key = (model, loaded_ctx)
        if key in self._inert_override_logged:
            return
        self._inert_override_logged.add(key)
        # A resident context LARGER than the override is the expensive case: the
        # override exists to shrink KV, and every request runs oversized until
        # something unloads the model.
        oversized = loaded_ctx > override
        logger.warning(
            f"Dynamic num_ctx: override num_ctx={override} for {model} cannot apply — "
            f"already resident at {loaded_ctx}"
            + (
                f" ({loaded_ctx / override:.1f}x the configured context, so its KV "
                f"cache is correspondingly oversized)"
                if oversized and override > 0
                else ""
            )
            + ". Shrinking would force an unload/reload, so the override is deferred "
            f"to the next cold load. To apply it now: `ollama stop {model}` on "
            f"{node_id}, then send one request through the router."
        )
        _record_context_protection("override_inert", model, node_id, override, loaded_ctx)

    def _pin_resident_num_ctx(self, body: dict, model: str, node_id: str, reason: str) -> int:
        """Send ``num_ctx`` equal to the context the model is already resident at.

        **An absent ``num_ctx`` is not neutral.**  Ollama fills it in from
        ``OLLAMA_CONTEXT_LENGTH`` (or, unset, its GPU-memory heuristic), and if
        that differs from the resident context it unloads and reloads the model
        -- the multi-minute stall this whole method exists to prevent.  Three
        places here used to leave the field absent on the belief that absence
        meant "keep what is loaded".

        Measured on the live fleet 2026-10-09, reproducible in two requests with
        ``OLLAMA_CONTEXT_LENGTH=131072`` and ``gemma3:27b`` pinned to 32768:

        1. cold load through the router injects 32768 -> ``-c 131072 -np 4``
           (32768 per slot).  Correct.
        2. one more request: resident now *equals* the override, so the inject
           branch declined and sent nothing -> Ollama applied 131072 -> the
           model reloaded at ``-c 524288 -np 4``, evicting ``gpt-oss:120b``.

        So the override could never hold for more than one request, which is the
        real reason ``gemma3:27b`` was found at 4x its configured context for
        days.  CLAUDE.md recorded that as "the override only applies on a cold
        load and nothing triggers one"; the cold load was in fact happening and
        being reverted immediately.

        Sending the resident value is strictly safer than omitting it: it is the
        value Ollama is already running, so its scheduler reuses the runner
        instead of reloading.  Returns the pinned value, or 0 when the resident
        context is unknown (no heartbeat yet) and nothing can be asserted.
        """
        resident = self._get_loaded_context(model, node_id)
        if resident <= 0:
            return 0
        options = body.setdefault("options", {})
        if options.get("num_ctx") == resident:
            return resident
        options["num_ctx"] = resident
        logger.info(
            f"Context protection: pinned num_ctx={resident} for {model} on "
            f"{node_id} ({reason}) — an absent num_ctx would let Ollama apply "
            f"its own default and reload the model"
        )
        _record_context_protection("pinned", model, node_id, resident, resident)
        return resident

    def _apply_context_protection(self, body: dict, model: str, node_id: str) -> None:
        """Strip or warn about num_ctx values that would trigger Ollama model reloads.

        When a client sends num_ctx different from the loaded model's context window,
        Ollama unloads and reloads the entire model. For large models this causes
        multi-minute hangs or deadlocks. This method intercepts and strips num_ctx
        when it's unnecessary (≤ loaded context), preventing the reload.

        When num_ctx exceeds the loaded context, searches for a loaded model with
        sufficient context and more parameters, and switches to it if found.
        """
        if not self._settings:
            return
        mode = getattr(self._settings, "context_protection", "strip")
        if mode == "passthrough":
            return

        # Dynamic num_ctx: inject override when client didn't specify num_ctx.
        # This sets the context a *cold* load comes up with. It cannot shrink a
        # model that is already resident at a larger window — Ollama would have
        # to unload and reload, the multi-minute hang this whole method exists
        # to prevent. So when the model is already loaded at or above the
        # override, don't inject a value the strip branch below is guaranteed to
        # remove: that produced 393 injected/393 stripped log pairs in 9 hours
        # and made a knob that was doing nothing look active.
        if getattr(self._settings, "dynamic_num_ctx", False):
            overrides = getattr(self._settings, "num_ctx_overrides", {})
            override = overrides.get(model, 0)
            if override > 0:
                options = body.get("options")
                if not options or "num_ctx" not in options:
                    already_loaded_ctx = self._get_loaded_context(model, node_id)
                    if already_loaded_ctx > 0 and override <= already_loaded_ctx:
                        self._log_override_inert_once(model, override, already_loaded_ctx, node_id)
                    else:
                        if "options" not in body:
                            body["options"] = {}
                        body["options"]["num_ctx"] = override
                        logger.info(f"Dynamic num_ctx: injected num_ctx={override} for {model}")
                        _record_context_protection("dynamic_override", model, node_id, override, 0)

        options = body.get("options")
        if not options or "num_ctx" not in options:
            # No num_ctx to protect -- but absence is not a no-op, so pin the
            # model where it is rather than letting Ollama's default decide.
            # Covers both the no-override case and an override already
            # satisfied by the resident context.
            self._pin_resident_num_ctx(body, model, node_id, "client sent none")
            return

        client_num_ctx = options["num_ctx"]
        loaded_ctx = self._get_loaded_context(model, node_id)
        if loaded_ctx == 0:
            # Unknown context — can't protect, pass through
            return

        if client_num_ctx <= loaded_ctx:
            if mode == "strip":
                # Replace, don't remove.  Removing it hands the decision to
                # OLLAMA_CONTEXT_LENGTH, which reloads the model when it
                # differs from the resident context -- the exact reload this
                # branch exists to avoid.  The client's smaller request is
                # still not honoured; it just gets the resident window.
                options["num_ctx"] = loaded_ctx
                logger.info(
                    f"Context protection: raised num_ctx={client_num_ctx} to the "
                    f"resident {loaded_ctx} for {model} on {node_id} "
                    f"(a smaller value, or none at all, would force a reload)"
                )
                _record_context_protection("pinned", model, node_id, client_num_ctx, loaded_ctx)
            else:
                logger.warning(
                    f"Context protection: client sent num_ctx={client_num_ctx} for {model} on "
                    f"{node_id} (loaded context={loaded_ctx}) — would trigger reload"
                )
                _record_context_protection("warning", model, node_id, client_num_ctx, loaded_ctx)
        else:
            # Client needs more context than loaded — try to find a bigger loaded model
            if mode == "strip":
                upgrade = self._find_context_upgrade(model, client_num_ctx, node_id)
                if upgrade:
                    body["model"] = upgrade
                    # Pin the *upgrade's* resident context, for the same reason:
                    # removing num_ctx would let Ollama's default reload the
                    # model we just switched to.
                    upgrade_ctx = self._get_loaded_context(upgrade, node_id)
                    if upgrade_ctx > 0:
                        options["num_ctx"] = upgrade_ctx
                    else:
                        del options["num_ctx"]
                        if not options:
                            body.pop("options", None)
                    logger.info(
                        f"Context protection: switched {model} → {upgrade} for "
                        f"num_ctx={client_num_ctx} on {node_id} (original context={loaded_ctx})"
                    )
                    _record_context_protection(
                        "upgraded", model, node_id, client_num_ctx, loaded_ctx, upgrade
                    )
                    return

            logger.warning(
                f"Context protection: client wants num_ctx={client_num_ctx} but {model} on "
                f"{node_id} only has context={loaded_ctx}"
            )
            _record_context_protection("warning", model, node_id, client_num_ctx, loaded_ctx)

    def _build_ollama_body(
        self,
        request: InferenceRequest,
        node_id: str,
        fetched_images: dict[str, str] | None = None,
        pin: bool = True,
    ) -> dict:
        """Convert normalized request to Ollama API format.

        ``fetched_images`` maps http(s) image URLs in the messages to base64,
        from ``fetch_image_urls``; a URL missing from it is dropped.

        ``pin`` adds ``keep_alive: -1`` (unless the client sent its own): herd
        keeps models loaded, not Ollama's idle timeout.  The caller passes
        False while a load may be waiting on the node
        (``QueueManager.should_pin``), because Ollama takes a request's
        ``keep_alive`` as the runner's (``useLoadedRunner``): it cancels an
        eviction under way, and the load, and every load behind it, then wait
        with no timeout for an unload that never comes.  Sent on every request,
        it stopped two nodes loading anything for the rest of a run (2026-11-20
        fleet benchmark, run 4).  The runner keeps the ``-1`` it had.
        """
        # ANTHROPIC and RESPONSES requests are pre-translated by their routes
        # into a ready-to-send body (messages, tools, options) in raw_body.
        # Treat them the same as OLLAMA for body construction.
        #
        # RESPONSES *must* be here: the fallback branch below rebuilds the body
        # from request.messages and drops `tools` entirely.  Omitting it meant
        # Codex's tool catalogue reached the route, survived translation, and
        # was then thrown away one layer later — so the model got no tools and
        # narrated actions it never took (2026-07-18).
        if (
            request.original_format
            in (RequestFormat.OLLAMA, RequestFormat.ANTHROPIC, RequestFormat.RESPONSES)
            and request.raw_body
        ):
            body = dict(request.raw_body)
            body["stream"] = True
            body["model"] = request.model
            # Strip tagging fields that Ollama doesn't understand
            body.pop("metadata", None)
            body.pop("fallback_models", None)
            if pin:
                body.setdefault("keep_alive", -1)
            # Protect against num_ctx triggering expensive model reloads
            self._apply_context_protection(body, request.model, node_id)
            # Auto-inflate num_predict for thinking models
            self._apply_thinking_overhead(body, request.model, node_id)
            return body

        body = {"model": request.model, "stream": True}
        if pin:
            body["keep_alive"] = -1

        if request.messages:
            body["messages"] = self._convert_messages_for_ollama(
                request.messages, fetched_images or {}
            )
        elif request.raw_body.get("prompt") is not None:
            body["prompt"] = request.raw_body["prompt"]

        # Carry tool definitions through.  Ollama's /api/chat accepts the OpenAI
        # tool shape natively, so this is a passthrough — but WITHOUT it this
        # branch silently drops `tools`, and the OPENAI format lands here (only
        # OLLAMA/ANTHROPIC/RESPONSES take the raw_body path above).  Effect: every
        # OpenAI-compatible client doing function calling got no tools and could
        # only reply in prose.  Verified 2026-07-18 — identical tools+prompt
        # produced a tool_call straight to Ollama and none through this route.
        for field in ("tools", "tool_choice"):
            value = request.raw_body.get(field)
            if value:
                body[field] = value

        options = {}
        if request.temperature != 0.7:
            options["temperature"] = request.temperature
        if request.max_tokens:
            options["num_predict"] = request.max_tokens
        if options:
            body["options"] = options

        # Protect against num_ctx triggering expensive model reloads.
        #
        # **This branch is where OpenAI-format requests land**, and it was
        # missing this call while the branch above had it.  The gate up there is
        # ``original_format in (OLLAMA, ANTHROPIC, RESPONSES)``, and
        # ``openai_compat`` sets ``RequestFormat.OPENAI`` -- so every
        # ``/v1/chat/completions`` request got no override injection, no
        # resident-context pin, no overflow detection and no strip/upgrade.
        #
        # Measured 2026-10-11 with ``glm-4.7-flash`` (configured 32768, no other
        # callers): 0 context-protection actions via ``/v1/chat/completions``
        # against 1 via ``/api/generate``.  A cold load over the OpenAI route
        # came up at **131072/slot instead of 32768** and sat at **48 GB
        # resident for a 19 GB model**.
        #
        # Fixed here rather than by adding OPENAI to the branch above, because
        # that branch also assumes an Ollama-shaped ``raw_body`` whose
        # generation params live under ``options`` -- OpenAI's are top-level,
        # the same distinction ``mlx_proxy._to_openai_body`` has to make.  This
        # is the point both formats converge on a body with an ``options`` dict,
        # and ``_apply_thinking_overhead`` was already called here for exactly
        # that reason.
        self._apply_context_protection(body, request.model, node_id)
        # Auto-inflate num_predict for thinking models
        self._apply_thinking_overhead(body, request.model, node_id)

        return body

    @staticmethod
    def _normalize_tool_call_arguments(msg: dict) -> dict:
        """Parse stringified tool_calls[].function.arguments back into objects.

        OpenAI's wire format always encodes `arguments` as a JSON *string*
        (e.g. `"{\"path\": \"/tmp\"}"`). Ollama's native /api/chat expects it
        as a JSON *object*. An OpenAI-format client replaying its own
        conversation history (assistant tool call -> tool result -> next
        turn) sends that string back verbatim; forwarded as-is, Ollama
        rejects the whole request with a 400 ("Value looks like object, but
        can't find closing '}' symbol") on every multi-turn tool-calling
        request. Undo the stringification before it reaches Ollama.
        """
        tool_calls = msg.get("tool_calls")
        if not tool_calls:
            return msg

        new_tool_calls = []
        changed = False
        for tc in tool_calls:
            fn = tc.get("function") if isinstance(tc, dict) else None
            args = fn.get("arguments") if isinstance(fn, dict) else None
            if isinstance(args, str):
                try:
                    parsed_args = json.loads(args)
                except json.JSONDecodeError:
                    new_tool_calls.append(tc)
                    continue
                tc = {**tc, "function": {**fn, "arguments": parsed_args}}
                changed = True
            new_tool_calls.append(tc)

        if not changed:
            return msg
        return {**msg, "tool_calls": new_tool_calls}

    @classmethod
    def _convert_messages_for_ollama(
        cls, messages: list[dict], fetched_images: dict[str, str] | None = None
    ) -> list[dict]:
        """Convert OpenAI-shaped messages to Ollama's /api/chat format.

        OpenAI uses content as a list of typed parts:
            {"type": "text", ...}, {"type": "image_url", ...}

        Ollama uses content as a string with a separate images field:
            {"content": "...", "images": ["base64data"]}

        Ollama takes only base64 images, so an http(s) image URL is replaced by
        its bytes from ``fetched_images`` (``fetch_image_urls``, which fetches
        asynchronously; this method does no I/O) and dropped if absent.

        Also normalizes tool_calls[].function.arguments — see
        _normalize_tool_call_arguments.
        """
        converted = []
        for msg in messages:
            msg = cls._normalize_tool_call_arguments(msg)
            content = msg.get("content")
            if not isinstance(content, list):
                converted.append(msg)
                continue

            text_parts = []
            images = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    text_parts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    # Extract base64 data from data URI
                    if url.startswith("data:"):
                        # Format: data:image/png;base64,XXXX
                        _, _, b64 = url.partition(",")
                        if b64:
                            images.append(b64)
                    elif url in (fetched_images or {}):
                        images.append(fetched_images[url])

            new_msg = {**msg, "content": "\n".join(text_parts)}
            if images:
                new_msg["images"] = images
            converted.append(new_msg)
        return converted

    def _apply_thinking_overhead(self, body: dict, model: str, node_id: str | None = None) -> None:
        """Auto-inflate num_predict for thinking models.

        Thinking models (deepseek-r1, gpt-oss, qwq) split their token budget
        between internal chain-of-thought reasoning and visible output. Small
        num_predict values result in empty responses because the entire budget
        is consumed by thinking. This inflates the budget to ensure enough
        tokens for both reasoning and output.

        Only applies when num_predict is explicitly set by the client. If the
        client doesn't set num_predict, Ollama uses the model's default (usually
        large enough), so no inflation is needed.

        A model thinks if the target node's Ollama *reports* the ``thinking``
        capability, or — for ``mlx:`` models and older agents that report
        nothing — if the name heuristic says so.  Over-detecting is free:
        ``num_predict`` is a ceiling, so a model that doesn't think still stops
        at end-of-sequence.  An explicit ``think: false`` turns it off.
        """
        from fleet_manager.server.model_knowledge import is_thinking_model
        from fleet_manager.server.serializers import model_has_capability

        if body.get("think") is False:
            return  # client disabled thinking — the whole budget is output
        node = self._registry.get_node(node_id) if node_id else None
        if not (model_has_capability(node, model, "thinking") or is_thinking_model(model)):
            return

        options = body.get("options", {})
        num_predict = options.get("num_predict")
        if num_predict is None:
            return  # Client didn't set a limit, Ollama will use model default

        # Get overhead settings
        overhead = 4.0
        min_predict = 1024
        if self._settings:
            overhead = getattr(self._settings, "thinking_overhead", 4.0)
            min_predict = getattr(self._settings, "thinking_min_predict", 1024)

        # Apply: inflate by multiplier, enforce minimum
        original = num_predict
        inflated = max(int(num_predict * overhead), min_predict)
        if inflated != original:
            if "options" not in body:
                body["options"] = {}
            body["options"]["num_predict"] = inflated
            logger.info(
                f"Thinking overhead: inflated num_predict {original} → {inflated} "
                f"for {model} (×{overhead}, min={min_predict})"
            )

    def _ollama_to_openai_sse(
        self, ollama_json_line: str, model: str, prior_tool_calls: bool = False
    ) -> str:
        """Convert a single Ollama NDJSON line to OpenAI SSE format.

        ``prior_tool_calls``: whether an earlier line of this stream carried tool
        calls.  The done line's ``finish_reason`` must say ``tool_calls`` even when
        the calls arrived before it -- gpt-oss on Ollama 0.40.2 puts them on the
        done line itself, but nothing guarantees that for every model, and the
        non-streaming path (which reads ``finish_reason`` from this stream) has
        always counted calls across all chunks.
        """
        try:
            data = json.loads(ollama_json_line)
        except json.JSONDecodeError:
            logger.warning(f"Malformed JSON in OpenAI SSE conversion: {ollama_json_line[:200]}")
            return ""

        chunk_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"

        msg = data.get("message") or {}
        # Ollama returns tool calls with `arguments` as an OBJECT; OpenAI clients
        # expect a JSON *string*.  Without this the whole tool call was dropped —
        # `_ollama_to_openai_sse` only ever emitted `delta.content`, so an
        # OpenAI-compatible client doing function calling saw the model's prose
        # and never the call it actually made (found 2026-07-18).
        tool_calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args if args is not None else {})
            tool_calls.append(
                {
                    "index": i,
                    "id": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": args},
                }
            )

        content = msg.get("content", "") or data.get("response", "")
        # A thinking model's reasoning, as Ollama's own /v1 endpoint and the
        # MLX path send it: ``delta.reasoning``.  It was dropped, so an OpenAI
        # client of gpt-oss saw nothing for the seconds the model thought and
        # never the reasoning itself (run 6: first chunk at 5.0 s, all content).
        thinking = msg.get("thinking") or data.get("thinking") or ""
        done = data.get("done", False)

        def _chunk(delta: dict, finish_reason: str | None) -> str:
            body = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
            return f"data: {json.dumps(body)}\n\n"

        delta: dict = {}
        if thinking:
            delta["reasoning"] = thinking
        if content:
            delta["content"] = content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        if not done:
            return _chunk(delta or {"content": ""}, None)

        # The done line can carry the turn's tool calls itself -- gpt-oss on
        # Ollama 0.40.2 always does.  This branch used to emit only the finish
        # chunk with an empty delta, so every OpenAI-format client was told
        # finish_reason "tool_calls" and never received a call: function
        # calling through /v1/chat/completions silently did nothing (found
        # 2026-10-22; Anthropic and Responses process the done line's calls and
        # were unaffected).  Send what the line carries first, then the finish.
        finish = _chunk(
            {},
            openai_finish_reason(
                data.get("done_reason", "") or "", bool(tool_calls) or prior_tool_calls
            ),
        )
        return (_chunk(delta, None) + finish) if delta else finish

    async def close(self):
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()
        logger.debug("StreamingProxy closed all HTTP clients")
