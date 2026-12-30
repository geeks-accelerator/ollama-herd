"""Shared routing logic — holding queue with model fallback support."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator

import httpx
from fastapi.responses import JSONResponse

from fleet_manager.common.errors import (
    UPSTREAM_INCOMPLETE_MESSAGE,
    backend_error_detail,
    client_error_message,
    error_body,
)
from fleet_manager.models.node import MemoryPressure, NodeStatus
from fleet_manager.models.request import InferenceRequest, QueueEntry, RoutingResult
from fleet_manager.server.fleet_headers import affinity_from_breakdown, fleet_headers
from fleet_manager.server.model_knowledge import classify_model
from fleet_manager.server.queue_manager import ClientConcurrencyExceeded
from fleet_manager.server.scorer import ScoringEngine
from fleet_manager.server.session_affinity import prefix_key_for, session_key_for

logger = logging.getLogger(__name__)

HOLD_TIMEOUT = 30.0
HOLD_RETRY_INTERVAL = 2.0

# Track in-flight pulls to prevent duplicate concurrent pulls
_pulls_in_flight: set[str] = set()

# Recent VRAM fallback events for health visibility
_vram_fallback_events: list[dict] = []


def extract_tags(body: dict, headers=None) -> list[str]:
    """Extract tags from request body and headers.

    Sources (merged, deduplicated):
    1. body.metadata.tags (list of strings)
    2. X-Herd-Tags header (comma-separated)
    3. body.user (string, stored as "user:<value>")
    """
    tags = []

    # Source 1: metadata.tags in body
    metadata = body.get("metadata", {})
    if isinstance(metadata, dict):
        body_tags = metadata.get("tags", [])
        if isinstance(body_tags, list):
            tags.extend(str(t) for t in body_tags if t)

    # Source 2: X-Herd-Tags header
    if headers:
        header_val = headers.get("x-herd-tags", "")
        if header_val:
            tags.extend(t.strip() for t in header_val.split(",") if t.strip())

    # Source 3: user field
    user = body.get("user", "")
    if user:
        tags.append(f"user:{user}")

    # Deduplicate while preserving order
    seen = set()
    unique = []
    for t in tags:
        if t not in seen:
            seen.add(t)
            unique.append(t)

    return unique


def client_error_passthrough(exc, *, model: str = "", anthropic: bool = False):
    """Turn a backend **4xx** into the same 4xx for the caller, or None.

    Ollama answers some requests with a perfectly clear client error — e.g.
    ``400 {"error":"gemma3:4b does not support tools"}``. Letting that exception
    propagate makes FastAPI return an opaque **500 Internal Server Error**, so
    the caller is told the herd broke when in fact *their request* was invalid,
    and the real reason is buried in our logs (observed 2026-07-17).

    Only 4xx passes through. Returns ``None`` otherwise, and the caller
    answers with ``upstream_failure_response`` -- a backend failure, reported
    as one, rather than an opaque 500.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    status = exc.response.status_code
    if not (400 <= status < 500):
        return None

    msg = backend_error_detail(exc) or f"backend rejected the request ({status})"
    if model and model not in msg:
        msg = f"{msg} (model: {model})"

    return JSONResponse(
        status_code=status,
        content=error_body(msg, "invalid_request_error", anthropic=anthropic),
    )


def upstream_failure_response(
    message: str = UPSTREAM_INCOMPLETE_MESSAGE, *, anthropic: bool = False
) -> JSONResponse:
    """The **502** for a request whose backend failed it.

    Two ways that happens, one answer: the backend stream ended without
    completing (the default message), or it raised (via
    ``backend_failure_response``).  A streaming path answers this way only when
    the failure comes before its first chunk; after it, the headers are sent
    and it ends with an in-stream error event instead.

    Before 2026-10-22 the first case returned **200** with the partial text and
    a normal stop reason, indistinguishable from a real answer, and the second
    re-raised into an opaque ``Internal Server Error`` -- and because the
    exception left the app, uvicorn closed the connection, so the client's
    *next* request on it failed too.  By the time a route sees either, the
    proxy's pre-first-chunk retries are spent, so answering here loses none.
    502 because herd is a gateway and its upstream failed.  Envelope types
    follow each surface: Anthropic's ``api_error``, OpenAI's ``server_error``.
    """
    return JSONResponse(
        status_code=502,
        content=error_body(
            message,
            "api_error" if anthropic else "server_error",
            anthropic=anthropic,
        ),
    )


def client_concurrency_response(e: ClientConcurrencyExceeded) -> JSONResponse:
    """Build the 429 + Retry-After response for a per-client concurrency reject.

    Shared by every inference route so the backpressure signal is identical
    regardless of endpoint.  The ``{"error": {...}}`` shape is OpenAI/Anthropic
    friendly; Ollama clients read the message string too.
    """
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "message": (
                    f"Too many concurrent requests from this client "
                    f"(limit {e.limit}). Retry after {e.retry_after}s."
                ),
                "type": "rate_limit_exceeded",
            }
        },
        headers={"Retry-After": str(e.retry_after)},
    )


# Retry-After on the 429 for Ollama's queue-full 503.  The node's pending queue
# is full of requests that take seconds each: 10 s, what herd advertises for a
# busy MLX backend (``mlx_retry_after_seconds``'s default).
QUEUE_FULL_RETRY_AFTER_S = 10


def backend_failure_response(
    exc: BaseException,
    *,
    protocol: str,
    model: str = "",
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """The HTTP answer for a request whose backend failed it, in ``protocol``'s
    error shape (``ollama``, ``openai`` -- Responses shares it -- or
    ``anthropic``).  One mapping for every surface, streaming or not:

    * Ollama's queue-full 503 is a **429** + ``Retry-After``: the node is
      saturated, which is the client's cue to back off.  It is never retried
      on another node (``StreamingProxy._is_queue_full_error``), and it used to
      reach OpenAI and Anthropic clients as a 502 and streaming clients as a 200;
    * a backend 4xx is the caller's error and keeps its status
      (``client_error_passthrough``);
    * anything else is a **502**: herd is a gateway and its upstream failed.

    A streaming route uses it only before the first chunk; after that the
    headers are sent and the failure ends the stream in-protocol instead.
    """
    from fleet_manager.server.streaming import StreamingProxy

    anthropic = protocol == "anthropic"
    message = client_error_message(exc)
    if StreamingProxy._is_queue_full_error(exc):
        content = (
            {"error": message}
            if protocol == "ollama"
            else error_body(
                message,
                "rate_limit_error" if anthropic else "rate_limit_exceeded",
                anthropic=anthropic,
            )
        )
        resp = JSONResponse(status_code=429, content=content)
        resp.headers["Retry-After"] = str(QUEUE_FULL_RETRY_AFTER_S)
    elif protocol == "ollama":
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if not (isinstance(status, int) and 400 <= status < 500):
            status = 502
        resp = JSONResponse(status_code=status, content={"error": message})
    else:
        resp = client_error_passthrough(
            exc, model=model, anthropic=anthropic
        ) or upstream_failure_response(message, anthropic=anthropic)
    if headers:
        resp.headers.update(headers)
    return resp


def parse_allow_fallback(body: dict, headers=None) -> bool | None:
    """Strict mode for one request: ``False`` when the client asked to be
    served only the exact model, ``None`` otherwise.

    Sources: ``X-Fleet-No-Fallback: true`` (header) or ``{"fallback": false}``
    (body).  Substitution is otherwise decided by the router
    (``score_with_fallbacks``); there is no switch to force it.
    """
    if headers:
        raw = (headers.get("x-fleet-no-fallback") or "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return False
    if isinstance(body, dict) and body.get("fallback") is False:
        return False
    return None


def _remember_session_node(scorer, session_key: str, results, prefix_key: str = "") -> None:
    """Pin this conversation to whichever node actually won.

    Recorded here rather than in each route so every surface — OpenAI, Ollama,
    Anthropic, Responses — gets affinity without repeating itself, and so the
    pin always reflects the node that was *really* chosen (after fallbacks,
    pulls and upgrades), not the one first considered.
    """
    tracker = getattr(scorer, "_sessions", None)
    if tracker is None or not results:
        return
    # The same TTL'd map holds both: a conversation pin and a prompt-head pin.
    for key in (session_key, prefix_key):
        if key:
            tracker.remember(key, results[0].node_id)


async def score_with_fallbacks(
    inference_req: InferenceRequest,
    scorer,
    queue_mgr,
    registry,
    *,
    proxy=None,
    settings=None,
    allow_fallback: bool | None = None,
) -> tuple[list[RoutingResult], str]:
    """
    Try scoring the primary model, then each fallback in order.

    When the requested model is not loaded anywhere, it is loaded on the best
    node, unless every node would have to evict a resident model to load it
    (the winner's ``eviction`` signal is negative).  Only then is it served by
    the best *loaded* model of the same category instead of a slow cold load
    (``_try_vram_fallback``).  Never by a model of another category.

    ``allow_fallback=False`` is strict mode, per request
    (``X-Fleet-No-Fallback: true`` or ``"fallback": false``): serve the exact
    requested model or return no result, and the route surfaces an explicit
    error.

    If no model exists on any node and auto-pull is enabled, pulls the primary
    model onto the best available node and retries.

    Returns (results, actual_model) where actual_model is the model that was
    successfully scored. Returns ([], "") if no model/node combination works.
    """
    models_to_try = [inference_req.model] + inference_req.fallback_models
    estimated_tokens = ScoringEngine.estimate_tokens(
        inference_req.messages, inference_req.raw_body.get("tools")
    )
    # Stash it on the request so the trace can carry it.  Computed here anyway
    # for the context_fit signal, so this costs nothing and avoids a fourth
    # token estimator -- there are already three with different consumers
    # (routing, compaction triggers, the client-facing count_tokens endpoint),
    # and adding one is the debt this project keeps removing.
    inference_req.estimated_tokens = estimated_tokens
    substitution_allowed = allow_fallback is not False

    # --- First pass: try all models, check if any are HOT ---
    cold_results: tuple[list[RoutingResult], str] | None = None
    queue_depths = queue_mgr.get_queue_depths()
    # Conversation identity, so a returning turn prefers the node that still
    # holds its prefix. Empty for stateless callers — signal 8 then scores 0 and
    # routing is unchanged.
    session_key = session_key_for(inference_req)
    # And the shared prompt head (system + tools), for a new conversation's
    # first turn — see prefix_key_for.  Empty for short heads.
    prefix_key = prefix_key_for(inference_req)

    for model in models_to_try:
        results = scorer.score_request(
            model, queue_depths, estimated_tokens, session_key=session_key, prefix_key=prefix_key
        )
        if results:
            winner = results[0]
            hot_threshold = settings.score_model_hot if settings else 50.0
            if winner.scores_breakdown.get("thermal", 0) >= hot_threshold:
                # Model is loaded in VRAM — use it directly
                if model != inference_req.model:
                    logger.info(
                        f"Fallback: '{inference_req.model}' unavailable, using '{model}' instead"
                    )
                _remember_session_node(scorer, session_key, results, prefix_key)
                return results, model
            # Model scored but only COLD/WARM — save as fallback
            if cold_results is None:
                cold_results = (results, model)

    # --- A node can load it without evicting anything: load it there ---
    # Results are sorted, so the winner is such a node whenever one exists.
    # Substituting here answered every request for qwen2.5 with phi4 while an
    # empty node could have loaded qwen2.5 (fleet benchmark 2026-11-20).
    if cold_results is not None and cold_results[0][0].scores_breakdown.get("eviction", 0) >= 0:
        _remember_session_node(scorer, session_key, cold_results[0], prefix_key)
        return cold_results

    # --- Every load would evict: serve a loaded model of the same category ---
    if substitution_allowed and cold_results is not None:
        fallback_result = _try_vram_fallback(
            inference_req,
            scorer,
            queue_depths,
            estimated_tokens,
            models_to_try,
        )
        if fallback_result:
            _remember_session_node(scorer, session_key, fallback_result[0], prefix_key)
            return fallback_result

    # --- Return cold results if available (will trigger cold load) ---
    if cold_results is not None:
        _remember_session_node(scorer, session_key, cold_results[0], prefix_key)
        return cold_results

    # --- Holding queue: model exists but no node available ---
    deadline = time.time() + HOLD_TIMEOUT
    hold_logged = False
    while time.time() < deadline:
        for model in models_to_try:
            queue_depths = queue_mgr.get_queue_depths()
            results = scorer.score_request(
                model,
                queue_depths,
                estimated_tokens,
                session_key=session_key,
                prefix_key=prefix_key,
            )
            if results:
                if model != inference_req.model:
                    logger.info(
                        f"Fallback: '{inference_req.model}' unavailable, using '{model}' instead"
                    )
                _remember_session_node(scorer, session_key, results, prefix_key)
                return results, model

        # Check if ANY of the models exist on any node
        any_exists = False
        for model in models_to_try:
            model_exists = any(
                model in (n.ollama.models_available if n.ollama else [])
                or model in [m.name for m in (n.ollama.models_loaded if n.ollama else [])]
                for n in registry.get_all_nodes()
            )
            if model_exists:
                any_exists = True
                break

        if not any_exists:
            logger.debug(f"None of models {models_to_try} exist on any node, stopping hold")
            break

        if not hold_logged:
            logger.info(
                f"Holding request for {inference_req.model}: model exists but no node "
                f"available, will retry for up to {HOLD_TIMEOUT}s"
            )
            hold_logged = True

        await asyncio.sleep(HOLD_RETRY_INTERVAL)

    if hold_logged:
        logger.warning(
            f"Holding queue timeout: no node became available for "
            f"{inference_req.model} within {HOLD_TIMEOUT}s"
        )

    # Auto-pull: model doesn't exist on any node — try pulling it
    if proxy and settings and getattr(settings, "auto_pull", False):
        pulled_model = await _try_auto_pull(
            models_to_try,
            scorer,
            queue_mgr,
            registry,
            proxy,
            settings,
            estimated_tokens,
        )
        if pulled_model:
            _remember_session_node(scorer, session_key, pulled_model[0])
            return pulled_model

    return [], ""


# Status written when routing rejects a request before any node was chosen.  Kept
# distinct from "failed" (a node was picked and the backend errored) so the two
# causes stay separable, and it is deliberately NOT "completed"/"retried", which
# means it counts toward the error rate in `trace_store` — the client did get an
# error, so it should.
REJECTED_STATUS = "rejected"


# Returned to a client that disconnected while its request was still queued.
# Nobody reads it; nginx's "client closed request" code says what happened.
CLIENT_GONE_STATUS = 499


async def dispatched_stream(request, future, entry, trace_store, *, poll_s: float = 0.5):
    """Await a queued request's stream through its first chunk -- or cancel it
    if the client leaves first.

    With the queue enforcing concurrency, a request can wait in herd's queue.
    Starlette doesn't cancel a route on client disconnect while it awaits, so a
    client that times out mid-wait still had its request dispatched later, run
    in full for nobody, holding a slot real requests need (found live: 15 such
    requests in one queue).  Polling ``is_disconnected`` while waiting and
    cancelling the future lets the worker skip it instead.

    Then the first chunk (``first_chunk``), because the proxy retries on other
    nodes while producing it: only after it does ``entry`` say which node
    served, after how many retries, at what score -- and only before it can a
    failure still be answered with a status instead of a 200 stream.

    Returns the stream (its first chunk included), or ``None`` when the client
    is gone -- the caller returns ``Response(status_code=CLIENT_GONE_STATUS)``.
    Leaving while queued is recorded as a ``client_disconnected`` trace here;
    leaving while the first chunk is awaited cancels the stream, which the
    proxy traces the same way.  Raises the stream's error if it fails before
    its first chunk (the proxy has traced that too); answer it with
    ``backend_failure_response``.
    """
    while True:
        done, _ = await asyncio.wait({future}, timeout=poll_s)
        if done:
            return await first_chunk(request, future.result(), poll_s=poll_s)
        if await request.is_disconnected():
            if not future.cancel() and future.exception() is None:
                # The worker handed the stream over during that await: nobody
                # will read it, so close it, which settles the request and
                # frees its slot rather than leaving it to the reaper.
                await future.result().aclose()
            req = entry.request
            logger.info(f"Client left while {req.request_id[:8]} was queued — not dispatching")
            if trace_store is not None:
                try:
                    await trace_store.record_trace(
                        request_id=req.request_id,
                        model=req.model,
                        original_model=req.original_model or req.model,
                        node_id=entry.assigned_node or "",
                        status="client_disconnected",
                        error_message="Client disconnected while queued, before dispatch",
                        client_ip=req.client_ip,
                        original_format=str(getattr(req, "original_format", "") or ""),
                        tags=list(req.tags or []),
                    )
                except Exception as exc:  # pragma: no cover - a trace must never fail the request
                    logger.warning(f"Could not trace queued disconnect: {exc!r}")
            return None


_END = object()


async def first_chunk(request, stream, *, poll_s: float = 0.5) -> AsyncIterator | None:
    """Wait for ``stream``'s first chunk; return a stream that yields it, then the rest.

    Returns ``None`` if the client disconnects first: the wait is cancelled, so
    a cold load nobody will read stops holding its slot.  Raises the stream's
    own error if it fails before producing anything.  An empty stream comes
    back empty.  Used by ``dispatched_stream`` and by the MLX passthroughs,
    which stream from ``mlx_lm.server`` without the queue.
    """
    it = aiter(stream)
    task = asyncio.ensure_future(anext(it, _END))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_s)
            if done:
                break
            if await request.is_disconnected():
                task.cancel()
                await asyncio.wait({task})
                with contextlib.suppress(BaseException):
                    task.result()  # retrieved, so it is never logged as unhandled
                return None
    finally:
        if not task.done():  # this route was cancelled while waiting
            task.cancel()
    first = task.result()
    if first is _END:
        return it

    async def _from_first():
        yield first
        async for chunk in it:
            yield chunk

    return _from_first()


async def first_mlx_chunk(
    request, mlx_proxy, inference_req: InferenceRequest, *, trace_store, t_start: float
) -> tuple[AsyncIterator | None, Exception | None]:
    """Open an admitted ``mlx_lm.server`` stream through its first chunk.

    The MLX twin of ``dispatched_stream`` (MLX has no queue entry and no
    retries, so its headers are right before the stream starts; its status is
    not): a stream that fails before producing anything is answered with a
    status rather than a 200 carrying an error event.  The route acquired the
    model's slot; when no stream comes back this releases it and traces the
    outcome, since no generator will run to do either.

    Returns ``(stream, None)``; ``(None, exc)`` when it failed -- answer with
    ``backend_failure_response``; ``(None, None)`` when the client left first.
    """
    from fleet_manager.common.errors import describe_exception
    from fleet_manager.server.mlx_proxy import record_trace_mlx, strip_mlx_prefix

    stream = failure = None
    try:
        stream = await first_chunk(
            request, mlx_proxy.stream_openai(inference_req, already_admitted=True)
        )
    except Exception as exc:  # noqa: BLE001 -- returned to the route to answer
        failure = exc
        logger.error(
            f"MLX stream for {inference_req.request_id[:8]} failed before any output: "
            f"{type(exc).__name__}: {describe_exception(exc)}"
        )
    finally:
        if stream is None:
            mlx_proxy._release_slot(strip_mlx_prefix(inference_req.model))
            mlx_proxy.pop_token_counts(inference_req.request_id)
            record_trace_mlx(
                trace_store,
                inference_req,
                t_start,
                None,
                "failed" if failure is not None else "client_disconnected",
                error_message=(
                    describe_exception(failure)
                    if failure is not None
                    else "Client disconnected before the first chunk"
                ),
            )
    return stream, failure


async def record_routing_rejection(
    trace_store,
    inference_req,
    *,
    reason: str,
    original_format: str = "",
    client_ip: str = "",
    tags: list[str] | None = None,
) -> None:
    """Record a trace for a request rejected before a node was selected.

    Without this the rejection is invisible to every consumer of the trace store:
    the request never reaches `record_trace`, which only runs after a winner is
    chosen.  On 2026-09-28 four requests hit the 30s holding-queue timeout and
    returned 503 to their clients while the day's traces showed **zero**
    non-completed rows — so the dashboard reported 100% success while bots were
    getting errors, and several status reports repeated that figure.

    Failures here are swallowed: a trace-write problem must never turn a 503 into
    a 500.  `trace_store` already counts its own write failures for the
    `trace_store_write_failures` health check.
    """
    if trace_store is None:
        return
    try:
        await trace_store.record_trace(
            request_id=getattr(inference_req, "request_id", "") or "",
            model=getattr(inference_req, "model", "") or "",
            original_model=getattr(inference_req, "model", "") or "",
            # No node was selected — that is the whole point of this record.
            node_id="",
            status=REJECTED_STATUS,
            error_message=reason,
            original_format=original_format,
            client_ip=client_ip,
            tags=tags or getattr(inference_req, "tags", None) or [],
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "Could not record routing rejection for %s: %s: %s",
            getattr(inference_req, "model", "?"),
            type(exc).__name__,
            exc or "(no detail)",
        )


def direct_proxy_tracer(
    trace_store,
    *,
    model: str,
    node_id: str,
    client_ip: str,
    original_format: str,
    tags: list[str],
    request_id: str,
    original_model: str | None = None,
    score: float | None = None,
    scores_breakdown: dict | None = None,
):
    """Return ``trace(status, *, error=None, prompt_tokens=None, retry_count=0)``.

    For routes that POST to a backend directly, bypassing the queue and
    ``StreamingProxy`` (native text embedding, rerank, vision embedding, and
    the Ollama embed path).  Those never reach ``StreamingProxy``'s trace
    recording, so each one recorded nothing until it carried its own copy of
    this closure — and the vision path never got one, leaving its traffic,
    latency and failures out of every dashboard and health check.
    ``request_id`` is the one the route bound for ``X-Request-Id``.  The Ollama
    embed path is scored, so it also passes ``score`` and the breakdown.
    Latency is measured from this call.
    """
    start_ms = time.time() * 1000

    def trace(
        status: str, *, error: str | None = None, prompt_tokens=None, retry_count: int = 0
    ) -> None:
        if trace_store:
            asyncio.ensure_future(
                trace_store.record_trace(
                    request_id=request_id,
                    model=model,
                    original_model=original_model or model,
                    node_id=node_id,
                    score=score,
                    scores_breakdown=scores_breakdown,
                    status=status,
                    latency_ms=time.time() * 1000 - start_ms,
                    prompt_tokens=prompt_tokens,
                    retry_count=retry_count,
                    client_ip=client_ip,
                    original_format=original_format,
                    error_message=error,
                    tags=tags,
                )
            )

    return trace


EMBEDDING_COUNT_MISMATCH = "backend returned the wrong number of embeddings"
"""Trace text for a mismatch.  Digit-free on purpose: ``categorize_error``
matches status-like numbers anywhere in a message without an HTTP prefix,
so "500 inputs" would be filed as ``server_error``.  Counts go to the log and
to the client."""


def embedding_count_mismatch(body: dict, result) -> tuple[int, int] | None:
    """``(expected, got)`` when a backend did not return one vector per input.

    The check every embed path makes before recording ``completed``.  Without
    it, Ollama's ``/api/embed`` answering a legacy ``prompt`` body with
    ``{"embeddings": []}`` was traced as a success, and so was fastembed
    dropping an empty string, which shifts every later vector by one.
    ``None`` when the counts agree, or when there is no text ``input`` to
    count (an image request, an unrecognised shape).
    """
    texts = body.get("input")
    if isinstance(texts, str):
        expected = 1
    elif isinstance(texts, list):
        expected = len(texts)
    else:
        return None
    vectors = result.get("embeddings") if isinstance(result, dict) else None
    got = len(vectors) if isinstance(vectors, list) else 0
    return None if got == expected else (expected, got)


def _try_vram_fallback(
    inference_req: InferenceRequest,
    scorer,
    queue_depths: dict[str, int],
    estimated_tokens: int,
    exclude_models: list[str],
) -> tuple[list[RoutingResult], str] | None:
    """Serve a loaded model of the requested model's category instead.

    Reached only when loading the requested model would evict a resident one
    on every node.  Never another category: answering a coding request with a
    reasoning model, or images with a text model (the 2026-04-23 incident: 20
    gemma3:27b vision requests answered by gpt-oss:120b with the images
    dropped), is a wrong answer, not a slower one.  Also declined when the
    requested model has much higher usage priority than the candidate: it
    should load instead.
    """
    from fleet_manager.server import model_preloader
    from fleet_manager.server.model_preloader import get_model_priority

    category = classify_model(inference_req.model)
    loaded_options = scorer.score_loaded_models(
        category.value,
        queue_depths,
        estimated_tokens,
        exclude_models=exclude_models,
    )
    if not loaded_options:
        return None
    best_result, best_model = loaded_options[0]

    # A text model cannot see images: it would answer confidently about content
    # it was never shown.  Category matching alone does not rule that out.
    if inference_req.has_images and classify_model(best_model).value != "vision":
        logger.error(
            f"VRAM fallback BLOCKED: request carries images and the loaded "
            f"'{best_model}' cannot see them (requested '{inference_req.model}')."
        )
        return None

    # Priority check: don't route a high-priority model to a
    # low-priority one.  The requested model should cold-load instead.
    # Read current cache via module attribute (rebinds are module-local).
    priority_cache = model_preloader._priority_cache
    req_priority = get_model_priority(inference_req.model, priority_cache)
    fallback_priority = get_model_priority(best_model, priority_cache)
    if req_priority > 0 and req_priority > fallback_priority * 2:
        logger.info(
            f"VRAM fallback blocked: '{inference_req.model}' "
            f"(priority={req_priority:.0f}) outranks "
            f"'{best_model}' (priority={fallback_priority:.0f}) — "
            f"will cold-load instead"
        )
        return None

    logger.info(
        f"VRAM fallback: '{inference_req.model}' ({category.value}) would evict "
        f"on every node, routing to loaded '{best_model}' instead"
    )
    _record_vram_fallback(inference_req.model, best_model, category.value)
    return [best_result], best_model


def _record_vram_fallback(requested: str, actual: str, category: str) -> None:
    """Record a VRAM fallback event for health visibility."""
    _vram_fallback_events.append(
        {
            "timestamp": time.time(),
            "requested_model": requested,
            "actual_model": actual,
            "category": category,
        }
    )
    # Keep last 100 events
    if len(_vram_fallback_events) > 100:
        _vram_fallback_events.pop(0)


def get_vram_fallback_events(hours: float = 24) -> list[dict]:
    """Return VRAM fallback events from the last N hours."""
    cutoff = time.time() - (hours * 3600)
    return [e for e in _vram_fallback_events if e["timestamp"] >= cutoff]


async def _try_auto_pull(
    models_to_try,
    scorer,
    queue_mgr,
    registry,
    proxy,
    settings,
    estimated_tokens,
) -> tuple[list[RoutingResult], str] | None:
    """Attempt to auto-pull the first model and retry scoring."""
    model = models_to_try[0]  # Pull the primary model

    # Skip if already being pulled by another request
    if model in _pulls_in_flight:
        logger.info(f"Auto-pull: {model} already being pulled, waiting...")
        # Wait for the other pull to finish, then retry scoring
        deadline = time.time() + settings.auto_pull_timeout
        while model in _pulls_in_flight and time.time() < deadline:
            await asyncio.sleep(2.0)
        # Retry scoring — model should now be available
        queue_depths = queue_mgr.get_queue_depths()
        # No session_key: this is the VRAM-fallback path, choosing a different
        # model entirely, so no node holds a warm prefix for it.
        results = scorer.score_request(model, queue_depths, estimated_tokens)
        if results:
            return results, model
        return None

    # Pick the best node to pull onto
    node_id = _pick_pull_node(registry, model, scorer)
    if not node_id:
        logger.warning(f"Auto-pull: no suitable node for {model}")
        return None

    _pulls_in_flight.add(model)
    try:
        logger.info(f"Auto-pulling {model} onto {node_id}")
        success = await asyncio.wait_for(
            proxy.pull_model(node_id, model),
            timeout=settings.auto_pull_timeout,
        )
        if not success:
            logger.warning(f"Auto-pull {model} on {node_id} failed")
            return None

        # Pull succeeded — inject model into registry so scorer sees it
        # immediately (next heartbeat will bring the full truth).
        logger.info(f"Auto-pull {model} on {node_id} complete, retrying routing")
        node = registry.get_node(node_id)
        if node and node.ollama and model not in node.ollama.models_available:
            node.ollama.models_available.append(model)

        queue_depths = queue_mgr.get_queue_depths()
        # No session_key here: _try_auto_pull runs after a cold pull, so no node
        # holds a warm prefix to prefer. score_with_fallbacks records the pin
        # for whichever node this returns.
        results = scorer.score_request(model, queue_depths, estimated_tokens)
        if results:
            return results, model
        logger.warning(f"Auto-pull {model} succeeded but scoring still fails")
        return None
    except TimeoutError:
        logger.warning(
            f"Auto-pull {model} on {node_id} timed out after {settings.auto_pull_timeout}s"
        )
        return None
    finally:
        _pulls_in_flight.discard(model)


def _pick_pull_node(registry, model: str, scorer) -> str | None:
    """Pick the node to pull ``model`` onto: one it can run on at all, preferring
    the most memory free without evicting a resident model."""
    best_node = None
    best_free = -1.0

    for node in registry.get_all_nodes():
        if node.status == NodeStatus.OFFLINE:
            continue
        if not node.ollama or not node.memory:
            continue
        # Stays unconditional here, unlike the scorer's elimination: this
        # function exists to choose a node to PULL a model onto, so every
        # candidate is by definition a cold load -- the one thing critical
        # pressure should actually withhold.
        if node.memory.pressure == MemoryPressure.CRITICAL:
            continue
        if node.capacity and node.capacity.mode == "paused":
            continue

        # What it costs on this node: weights plus KV at the context it would
        # run with, as the scorer sizes every cold load.
        model_size = scorer._model_fit_cost_gb(model, node)
        if node.memory_for_load_gb() < model_size:
            continue
        free = node.memory_free_without_evicting_gb()
        if free > best_free:
            best_free = free
            best_node = node.node_id

    return best_node


def check_context_overflow(entry: QueueEntry, registry) -> dict[str, str]:
    """Return overflow warning headers if estimated tokens exceed the context
    window of the node that served ``entry``."""
    inference_req = entry.request
    ctx_score = (entry.routing_breakdown or {}).get("context_fit", 0)
    if ctx_score >= 0:
        return {}

    # Look up the serving node's context_length for the model
    node_id = entry.assigned_node
    estimated_tokens = inference_req.estimated_tokens or 0  # set when it was scored
    node = registry.get_node(node_id)
    ctx_length = 0
    if node and node.ollama:
        for m in node.ollama.models_loaded:
            if m.name == inference_req.model and m.context_length > 0:
                ctx_length = m.context_length
                break

    logger.warning(
        f"Context overflow: ~{estimated_tokens} estimated tokens exceeds "
        f"{ctx_length} context window on {node_id} — "
        f"input may be truncated by Ollama"
    )
    # Persist it.  This detection has existed as long as the context_fit signal
    # has, and it already tells the *client* via the header below -- but it was
    # fire-and-forget, so "how often is input being truncated?" had no answer.
    # Recorded through the same channel as every other context condition so
    # health_engine can aggregate it the way it aggregates override_inert.
    # Import is local: routing is imported by the route modules at startup and
    # streaming imports none of them, but a module-level edge here would make
    # that ordering load-bearing for no benefit.
    from fleet_manager.server.streaming import _record_context_protection

    if ctx_length > 0:
        inference_req.overflow_context_length = ctx_length
    _record_context_protection(
        "overflow",
        inference_req.model,
        node_id,
        estimated_tokens,
        ctx_length,
    )
    return {
        "X-Fleet-Context-Overflow": (
            f"estimated_tokens={estimated_tokens}; context_length={ctx_length}"
        ),
    }


def served_headers(
    entry: QueueEntry,
    *,
    requested_model: str,
    registry,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """``X-Fleet-*`` for the node that actually served ``entry``.

    Built from the queue entry, not the first-choice ``RoutingResult``: a retry
    moves the request to another node and puts that node, its score and its
    breakdown on the entry, and counts the retry (``entry.retry_count``, the
    retries before the attempt that served).  So call it once the stream has
    produced its first chunk -- ``dispatched_stream`` returns then -- or after
    it failed, when it names the last node tried.
    """
    served_model = entry.request.model
    return fleet_headers(
        node_id=entry.assigned_node,
        served_model=served_model,
        requested_model=requested_model,
        backend="mlx" if served_model.startswith("mlx:") else "ollama",
        score=entry.routing_score,
        retries=entry.retry_count,
        affinity=affinity_from_breakdown(entry.routing_breakdown),
        extra={**check_context_overflow(entry, registry), **(extra or {})},
    )


def get_all_fleet_models(registry) -> set[str]:
    """Collect all model names from all nodes (including offline)."""
    all_models = set()
    for n in registry.get_all_nodes():
        if n.ollama:
            all_models.update(m.name for m in n.ollama.models_loaded)
            all_models.update(n.ollama.models_available)
    return all_models


def get_fleet_loaded_and_ondisk(registry) -> tuple[set[str], set[str]]:
    """Split ONLINE-node models into (currently loaded, available on disk)."""
    return fleet_loaded_and_ondisk(registry.get_online_nodes())


def fleet_loaded_and_ondisk(online_nodes) -> tuple[set[str], set[str]]:
    """``get_fleet_loaded_and_ondisk`` over a list of online nodes.

    Used by Anthropic auto-routing to prefer a resident model (no cold load)
    over one that would have to be pulled into memory, and by the health
    checks that must agree with it (they hold a node list, not the registry).
    Healthy MLX servers are counted as loaded (they're always-resident
    subprocesses) and carry the ``mlx:`` prefix under which they're routed.
    Callers pass online nodes only — we can't route to the others.
    """
    loaded: set[str] = set()
    ondisk: set[str] = set()
    for n in online_nodes:
        if n.ollama:
            loaded.update(m.name for m in n.ollama.models_loaded)
            ondisk.update(n.ollama.models_available)
        for s in getattr(n, "mlx_servers", None) or []:
            if getattr(s, "status", None) == "healthy" and getattr(s, "model", None):
                name = f"mlx:{s.model}"
                loaded.add(name)
                ondisk.add(name)
    # On-disk is a superset of loaded by intent (a loaded model is also present).
    ondisk |= loaded
    return loaded, ondisk


def get_fleet_capabilities(registry) -> dict[str, set[str]]:
    """Ollama-reported capabilities per model, unioned across ONLINE nodes."""
    return fleet_capabilities(registry.get_online_nodes())


def fleet_capabilities(online_nodes) -> dict[str, set[str]]:
    """``get_fleet_capabilities`` over a list of online nodes.

    The fleet-level view of ``model_has_capability``, for decisions made across
    nodes (auto-routing, ``/v1/models``, the health checks that must agree with
    them).  Presence-only like that helper: a model missing here, or missing a
    capability, means "unknown" — callers OR this with their name heuristics,
    so it can only widen what they detect.
    """
    caps: dict[str, set[str]] = {}
    for n in online_nodes:
        meta = getattr(n.ollama, "models_available_meta", None) or {}
        for name, m in meta.items():
            if m is not None and m.capabilities:
                caps.setdefault(name, set()).update(m.capabilities)
    return caps
