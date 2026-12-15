"""Native text embedding routes — proxies text embed requests to the best node.

Clients hit POST /api/embed with a text embedding model name (e.g.,
"nomic-embed-text") and this route transparently forwards to whichever
node is running the fastembed server on port 11439, returning an
Ollama-compatible response.

Node selection prefers idle nodes with more available memory, mirroring
the vision embedding scoring in embedding_compat.py.

The public API surface is:
  is_text_embedding_model()     — re-exported for import in ollama_compat.py
  embed_text()                  — embed handler, reached via /api/embed
  proxy_to_native_text_server() — the shared proxy core; /v1/rerank uses it too
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import NamedTuple

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse

from fleet_manager.common.errors import client_error_message, describe_exception
from fleet_manager.models.node import NodeStatus
from fleet_manager.node.text_embedding_models import (
    TEXT_EMBEDDING_MODEL_NAMES,
    get_model_spec,
    is_text_embedding_model,
)
from fleet_manager.server.fleet_headers import bind_request_id, fleet_headers
from fleet_manager.server.json_body import read_json_body
from fleet_manager.server.routes.routing import (
    EMBEDDING_COUNT_MISMATCH,
    direct_proxy_tracer,
    embedding_count_mismatch,
    record_routing_rejection,
)
from fleet_manager.server.streaming import post_idempotent

logger = logging.getLogger(__name__)

# Re-export so ollama_compat.py only needs one import from this module
__all__ = [
    "RERANK",
    "is_text_embedding_model",
    "embed_text",
    "proxy_to_native_text_server",
]


def _score_text_embedding_candidates(candidates):
    """Score nodes for text embedding — prefer idle, more available memory."""
    scored = []
    for node in candidates:
        score = 0.0
        if node.text_embedding and node.text_embedding.processing:
            score -= 50.0
        if node.memory:
            score += node.memory.available_gb * 0.5
        if node.cpu:
            score -= node.cpu.utilization_pct * 0.2
        scored.append((score, node))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


@dataclass(frozen=True)
class _NativeKind:
    """What differs between the requests the native text server answers."""

    label: str  # used in messages: "text embedding"
    path: str  # node route
    original_format: str  # trace field
    tags: tuple[str, ...]  # trace tags
    serves: Callable  # node -> bool: can this node answer?
    count_tokens: Callable  # backend result -> int | None
    node_in_body: bool  # add "node" to the JSON body?
    # body, result -> (expected, got) when the result is unusable, else None
    count_mismatch: Callable | None = None


def _int_or_none(value) -> int | None:
    try:
        return int(value or 0) or None
    except (TypeError, ValueError):
        return None


EMBED = _NativeKind(
    label="text embedding",
    path="/embed",
    original_format="embed",
    tags=("embed", "text-embed"),
    serves=lambda n: n.text_embedding_port > 0,
    # The backend computes `prompt_eval_count` (a word-count approximation —
    # see node/text_embedding_server.py).  Before it was traced, every embed row
    # had prompt_tokens NULL, which made embed latency unexplainable: on
    # 2026-10-01 `nomic-embed-text:latest` averaged 324 ms and the bare name
    # 1,624 ms, same node, same backend, with no recorded way to tell whether
    # batch size was the reason.
    count_tokens=lambda result: _int_or_none(result.get("prompt_eval_count")),
    node_in_body=True,
    # fastembed drops empty strings, which would shift every later vector.
    count_mismatch=embedding_count_mismatch,
)

RERANK = _NativeKind(
    label="rerank",
    path="/rerank",
    original_format="rerank",
    tags=("rerank",),
    # Only nodes that advertise a reranker: an older agent's server has no
    # /rerank route, so routing to it would 404 for no reason.
    serves=lambda n: (
        n.text_embedding_port > 0
        and bool(n.text_embedding)
        and any(getattr(m, "kind", "embed") == "rerank" for m in n.text_embedding.models_available)
    ),
    count_tokens=lambda result: _int_or_none((result.get("usage") or {}).get("total_tokens")),
    # Jina/Cohere response shape — the node is in X-Fleet-Node, not the body,
    # so strict clients decoding the documented fields see nothing extra.
    node_in_body=False,
)


def _size_mb(model: str) -> int | None:
    """Download size of a known model — first requests fetch the weights."""
    try:
        return get_model_spec(model)["size_mb"]
    except KeyError:
        return None


# How long to tell a client to wait when the node serving a native model is
# away.  A restarted herd-node re-registers on its first heartbeat, and a
# restarted router repopulates its registry the same way -- seconds, not minutes.
NATIVE_RETRY_AFTER_SECONDS = 10


def _no_native_server(registry, model: str, kind: _NativeKind) -> tuple[str, bool]:
    """Why no online node can take this request, and whether retrying can help.

    The registry keeps a drained or timed-out node with its last heartbeat, so a
    node that serves ``kind`` but is restarting is still recognisable.  Telling
    that apart from "no node has fastembed" is the point: on 2026-10-04 a client
    hit a one-minute herd-node restart, was told to install fastembed (already
    installed), and abandoned herd as unable to embed.
    """
    away = sorted(
        n.node_id
        for n in registry.get_all_nodes()
        if n.status == NodeStatus.OFFLINE and kind.serves(n)
    )
    if away:
        return (
            f"The native {kind.label} server for '{model}' runs on "
            f"{', '.join(away)}, which is not online right now (restarting or "
            f"offline). Retry in {NATIVE_RETRY_AFTER_SECONDS}s.",
            True,
        )
    if not registry.get_online_nodes():
        return (
            f"No node is online to serve '{model}' right now. A restarting node "
            f"or router re-registers within seconds; retry in "
            f"{NATIVE_RETRY_AFTER_SECONDS}s.",
            True,
        )
    # Embeddings only reach here when native is this herd's backend for them
    # (``text_embedding_backend``); reranking has no Ollama path at all.
    why = (
        " This herd has served it natively, so it stays on that backend "
        "(Ollama's copy of the model produces different vectors)."
        if kind is EMBED
        else ""
    )
    return (
        f"No node is running the native {kind.label} server for '{model}'.{why} "
        "Install fastembed on a node: `uv sync --extra embedding`, "
        "then restart herd-node.",
        False,
    )


async def proxy_to_native_text_server(
    request: Request, *, model: str, body: dict, kind: _NativeKind
) -> JSONResponse:
    """Send ``body`` to the best node's native fastembed server; trace the outcome.

    Shared by embedding (``embed_text``) and reranking (``/v1/rerank``): pick a
    node that ``kind.serves``, POST to ``kind.path``, and map timeouts (504),
    transport errors (502) and backend errors (passed through) the same way for
    both, leaving one trace per outcome.
    """
    registry = request.app.state.registry
    trace_store = request.app.state.trace_store
    client_ip = request.client.host if request.client else ""
    request_id = bind_request_id(request)
    candidates = [n for n in registry.get_online_nodes() if kind.serves(n)]
    if not candidates:
        # Logged and traced like any other rejection: this path used to return
        # before both, so a minute of failed embeds left no record anywhere.
        reason, transient = _no_native_server(registry, model, kind)
        logger.warning(f"{kind.label.capitalize()} for '{model}' rejected (503): {reason}")
        await record_routing_rejection(
            trace_store,
            SimpleNamespace(model=model, request_id=request_id),
            reason=reason,
            original_format=kind.original_format,
            client_ip=client_ip,
            tags=list(kind.tags),
        )
        return JSONResponse(
            status_code=503,
            content={"error": reason},
            headers={"Retry-After": str(NATIVE_RETRY_AFTER_SECONDS)} if transient else None,
        )

    best = _score_text_embedding_candidates(candidates)

    client = request.app.state.streaming_proxy._get_client(
        best.node_id, port=best.text_embedding_port or 11439
    )
    logger.info(f"{kind.label.capitalize()}: model={model} → {best.node_id} ({client.base_url})")

    trace = direct_proxy_tracer(
        trace_store,
        model=model,
        node_id=best.node_id,
        client_ip=client_ip,
        original_format=kind.original_format,
        tags=list(kind.tags),
        request_id=request_id,
    )

    size = _size_mb(model)
    # Forward the request body as-is to the node's native server
    timeout = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)
    try:
        resp = await post_idempotent(
            client,
            kind.path,
            label=f"{kind.label.capitalize()} on {best.node_id}",
            json=body,
            timeout=timeout,
        )
    except httpx.ReadTimeout:
        err_msg = "ReadTimeout — model may still be downloading" + (
            f" ({size} MB on first request)" if size else " on first request"
        )
        logger.error(f"{kind.label.capitalize()} timeout on {best.node_id} — {err_msg}")
        trace("failed", error=err_msg)
        return JSONResponse(
            status_code=504,
            content={
                "error": (
                    f"{kind.label.capitalize()} timed out on {best.node_id}. "
                    "If this is the first request, the model"
                    + (f" ({size} MB)" if size else "")
                    + " may still be "
                    "downloading — retry in 30 seconds."
                ),
                "node": best.node_id,
            },
        )
    except Exception as exc:
        detail = describe_exception(exc)
        logger.error(f"{kind.label.capitalize()} transport error on {best.node_id}: {detail}")
        trace("failed", error=f"{type(exc).__name__}: {detail}")
        return JSONResponse(
            status_code=502,
            content={
                # Never the backend's address: logs and traces keep the full text.
                "error": f"{kind.label.capitalize()} failed: {client_error_message(exc)}",
                "node": best.node_id,
            },
        )

    if not resp.is_success:
        try:
            downstream_body = resp.json()
        except Exception:
            downstream_body = {"error": resp.text[:500]}
        downstream_body.setdefault("node", best.node_id)
        trace("failed", error=f"HTTP {resp.status_code}: {resp.text[:200]}")
        return JSONResponse(status_code=resp.status_code, content=downstream_body)

    result = resp.json()
    mismatch = kind.count_mismatch(body, result) if kind.count_mismatch else None
    if mismatch:
        expected, got = mismatch
        logger.error(
            f"{kind.label.capitalize()} on {best.node_id}: backend returned {got} "
            f"embedding(s) for {expected} input(s) (model={model})"
        )
        trace("failed", error=EMBEDDING_COUNT_MISMATCH)
        return JSONResponse(
            status_code=502,
            content={
                "error": f"backend returned {got} embedding(s) for {expected} input(s)",
                "node": best.node_id,
            },
        )
    trace("completed", prompt_tokens=kind.count_tokens(result))
    if kind.node_in_body:
        result["node"] = best.node_id
    return JSONResponse(
        content=result,
        headers=fleet_headers(
            node_id=best.node_id,
            served_model=model,
            requested_model=model,
            backend="native",
        ),
    )


class TextEmbeddingBackend(NamedTuple):
    """Which backend serves the native-list text embedding models, and why."""

    native: bool  # True: the fastembed server; False: Ollama
    # Kept on Ollama although a node now runs the native server, because
    # Ollama is what this herd's vectors have come from.
    held_on_ollama: bool = False


async def text_embedding_backend(registry, trace_store) -> TextEmbeddingBackend:
    """Where ``nomic-embed-text`` and friends go: whichever backend served them last.

    fastembed and Ollama produce different vectors for the same model name
    (cosine ~0.95 measured for one text), and one index must never mix them,
    so the choice is sticky in **both** directions:

    - Never served: native if any node runs the native server (no contention
      with LLM slots), otherwise Ollama.  Before the Ollama path existed, a
      herd without the ``embedding`` extra 503'd every request (2026-11-20).
    - Last served natively: native, even while that node is restarting (the
      client gets a 503 to retry, not a vector from the other backend).
    - Last served by Ollama: Ollama, even once a node starts the native server,
      because installing the ``embedding`` extra must not silently switch an
      index's backend.  It moves to native only when no node's Ollama has the
      model any more: removing it from Ollama is the deliberate switch, and
      the ``text_embedding_backend_held`` check says so.

    Read from the trace store, so the answer survives a router restart.  One
    definition, shared by ``dispatch_embed`` and the health checks.
    """
    nodes = registry.get_all_nodes()
    native_available = any(EMBED.serves(n) for n in nodes)
    last = await trace_store.last_served_format(TEXT_EMBEDDING_MODEL_NAMES) if trace_store else None
    if last is None:
        return TextEmbeddingBackend(native=native_available)
    if last == EMBED.original_format:
        return TextEmbeddingBackend(native=True)
    in_ollama = any(
        set(n.ollama.models_available or []) & TEXT_EMBEDDING_MODEL_NAMES for n in nodes if n.ollama
    )
    if native_available and not in_ollama:
        return TextEmbeddingBackend(native=True)
    return TextEmbeddingBackend(native=False, held_on_ollama=native_available)


async def embed_text(request: Request):
    """Proxy a text embedding request to the best node's fastembed server.

    Reached via ``ollama_compat.dispatch_embed`` when the requested model is in
    the text embedding registry — the caller sees the same Ollama-compatible
    JSON shape regardless of which path was taken.  It has no route of its
    own: an ``/api/embed-text`` decorator sat on a router ``app.py`` never
    mounted, and was removed rather than mounted (2026-10-27).

    Request (Ollama /api/embed compatible):
        {
            "model": "nomic-embed-text",
            "input": "text or list of texts"
        }

    Response (Ollama /api/embed compatible):
        {
            "model": "nomic-embed-text",
            "embeddings": [[...]],
            "total_duration": 45123456,
            "load_duration": 0,
            "prompt_eval_count": 5,
            "node": "<node_id>"
        }
    """
    # Use cached body from /api/embed redirect, or parse fresh
    body = getattr(request.state, "_parsed_body", None)
    if body is None:
        body = await read_json_body(request)
    model = body.get("model", "nomic-embed-text")
    return await proxy_to_native_text_server(request, model=model, body=body, kind=EMBED)
