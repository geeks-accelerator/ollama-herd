"""Heartbeat endpoint — receives node agent heartbeats."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from pydantic import ValidationError

from fleet_manager.models.node import HeartbeatPayload
from fleet_manager.server.json_body import read_json_body

logger = logging.getLogger(__name__)
router = APIRouter(tags=["heartbeat"])


@router.post("/heartbeat")
async def receive_heartbeat(request: Request):
    """Process a node heartbeat or drain signal."""
    body = await read_json_body(request)

    # Handle drain signal
    if body.get("draining"):
        node_id = body.get("node_id", "unknown")
        logger.info(f"Drain signal received from {node_id}")
        request.app.state.registry.handle_drain(node_id)
        # So the node can log what it leaves running (the router has stopped
        # sending it new work; these were already admitted).
        in_progress = request.app.state.queue_mgr.requests_in_progress(node_id)
        return {"status": "draining", "node_id": node_id, "requests_in_progress": in_progress}

    try:
        payload = HeartbeatPayload(**body)
    except ValidationError as e:
        client = request.client.host if request.client else "?"
        logger.warning(f"Malformed heartbeat from {client}: {e}")
        raise

    registry = request.app.state.registry
    client_ip = request.client.host if request.client else ""
    node = await registry.update_from_heartbeat(payload, request_ip=client_ip)
    logger.debug(f"Heartbeat from {payload.node_id}: status={node.status.value}")

    # Check for pending commands from the context optimizer
    response = {"status": "ok", "node_status": node.status.value}
    optimizer = getattr(request.app.state, "context_optimizer", None)
    if optimizer:
        commands = optimizer.get_pending_commands(payload.node_id)
        if commands:
            response["commands"] = commands
            logger.info(
                f"Sending {len(commands)} command(s) to {payload.node_id}: "
                f"{[c['type'] for c in commands]}"
            )

    return response
