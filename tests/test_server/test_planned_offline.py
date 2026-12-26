"""A node stopped on purpose is not an alarm (issue #11).

A node whose herd-node shut down cleanly (drain), or that an operator marked
stopped, stays OFFLINE for routing but raises no ``node_offline`` CRITICAL and
shows as "stopped" until its next heartbeat.  A node that just goes quiet is
still CRITICAL.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from fleet_manager.models.node import NodeStatus
from fleet_manager.server.health_engine import HealthEngine
from tests.conftest import make_heartbeat, make_node
from tests.test_server.test_routes import create_test_app


class FakeRegistry:
    def __init__(self, nodes):
        self._nodes = nodes

    def get_all_nodes(self):
        return self._nodes


def _offline_ids(report):
    return {r.node_id for r in report.recommendations if r.check_id == "node_offline"}


class TestRegistry:
    async def test_drain_records_a_planned_stop(self, registry):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        registry.handle_drain("gpu-box")
        node = registry.get_node("gpu-box")
        assert node.status == NodeStatus.OFFLINE
        assert node.stopped_at is not None

    async def test_a_stopped_node_is_not_routed_to(self, registry):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        registry.handle_drain("gpu-box")
        assert registry.get_online_nodes() == []

    async def test_next_heartbeat_clears_it(self, registry):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        registry.handle_drain("gpu-box")
        node = await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        assert node.status == NodeStatus.ONLINE
        assert node.stopped_at is None

    async def test_mark_stopped_unknown_node(self, registry):
        assert registry.mark_stopped("nope") is None

    async def test_mark_stopped_refuses_a_node_still_sending_heartbeats(self, registry):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        with pytest.raises(ValueError, match="still sending heartbeats"):
            registry.mark_stopped("gpu-box")
        assert registry.get_node("gpu-box").stopped_at is None

    @pytest.mark.parametrize("status", [NodeStatus.OFFLINE, NodeStatus.DEGRADED])
    async def test_mark_stopped_a_node_that_went_quiet(self, registry, status):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        registry.get_node("gpu-box").status = status
        node = registry.mark_stopped("gpu-box")
        # A degraded node is still routed to; once someone says it is gone, it
        # must not be.
        assert node.status == NodeStatus.OFFLINE
        assert node.stopped_at is not None
        assert registry.get_online_nodes() == []

    async def test_marking_again_keeps_when_it_stopped(self, registry):
        await registry.update_from_heartbeat(make_heartbeat(node_id="gpu-box"))
        registry.handle_drain("gpu-box")
        first = registry.get_node("gpu-box").stopped_at
        registry.mark_stopped("gpu-box")
        assert registry.get_node("gpu-box").stopped_at == first


class TestHealth:
    async def test_stopped_node_raises_nothing(self):
        node = make_node("gpu-box", status=NodeStatus.OFFLINE)
        node.last_heartbeat = time.time() - 3600
        node.stopped_at = time.time() - 3600
        report = await HealthEngine().analyze(FakeRegistry([node]), None)
        assert _offline_ids(report) == set()
        assert report.vitals.nodes_offline == 0
        assert report.vitals.nodes_stopped == 1

    async def test_unplanned_offline_is_still_critical_and_says_how_to_mark_it(self):
        planned = make_node("gpu-box", status=NodeStatus.OFFLINE)
        planned.stopped_at = time.time()
        gone = make_node("studio", status=NodeStatus.OFFLINE)
        gone.last_heartbeat = time.time() - 300
        report = await HealthEngine().analyze(FakeRegistry([planned, gone]), None)
        assert _offline_ids(report) == {"studio"}
        rec = next(r for r in report.recommendations if r.check_id == "node_offline")
        assert rec.severity == "critical"
        assert "/fleet/nodes/studio/mark-stopped" in rec.fix
        assert report.vitals.nodes_offline == 1
        assert report.vitals.nodes_stopped == 1


@pytest.fixture
def client():
    with TestClient(create_test_app()) as c:
        yield c


def _node(client, node_id):
    return next(n for n in client.get("/fleet/status").json()["nodes"] if n["node_id"] == node_id)


class TestRoutes:
    def test_drain_shows_as_stopped_until_the_next_heartbeat(self, client):
        hb = make_heartbeat(node_id="gpu-box").model_dump()
        client.post("/heartbeat", json=hb)
        assert _node(client, "gpu-box")["stopped"] is False

        client.post("/heartbeat", json={"node_id": "gpu-box", "draining": True})
        node = _node(client, "gpu-box")
        assert node["status"] == "offline"  # unchanged for routing clients
        assert node["stopped"] is True
        assert node["stopped_at"] > 0

        client.post("/heartbeat", json=hb)
        node = _node(client, "gpu-box")
        assert node["status"] == "online"
        assert node["stopped"] is False

    def test_mark_stopped(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        client.app.state.registry.get_node("gpu-box").status = NodeStatus.OFFLINE

        resp = client.post("/fleet/nodes/gpu-box/mark-stopped")
        assert resp.status_code == 200
        assert resp.json()["stopped"] is True
        assert _node(client, "gpu-box")["stopped"] is True

    def test_health_reflects_the_mark_at_once(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        client.app.state.registry.get_node("gpu-box").status = NodeStatus.OFFLINE

        def offline_findings():
            recs = client.get("/dashboard/api/health").json()["recommendations"]
            return [r["node_id"] for r in recs if r["check_id"] == "node_offline"]

        assert offline_findings() == ["gpu-box"]  # and now cached for 30 s
        client.post("/fleet/nodes/gpu-box/mark-stopped")
        assert offline_findings() == []

    def test_mark_stopped_unknown_node_is_404(self, client):
        resp = client.post("/fleet/nodes/nope/mark-stopped")
        assert resp.status_code == 404
        assert "nope" in resp.json()["error"]

    def test_mark_stopped_online_node_is_409(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        resp = client.post("/fleet/nodes/gpu-box/mark-stopped")
        assert resp.status_code == 409
        assert "Stop herd-node" in resp.json()["error"]
        assert _node(client, "gpu-box")["stopped"] is False


class TestDrained:
    """``drained``: a stopped node has finished what herd already sent it, so
    its Ollama can be stopped without failing a request (issue #11)."""

    def _entry(self, node_id):
        from fleet_manager.models.request import InferenceRequest
        from fleet_manager.server.queue_manager import QueueEntry

        req = InferenceRequest(model="m", messages=[{"role": "user", "content": "hi"}])
        return QueueEntry(request=req, assigned_node=node_id)

    def _queue(self, client, node_id):
        from fleet_manager.server.queue_manager import DeviceModelQueue

        qm = client.app.state.queue_mgr
        return qm._queues.setdefault(f"{node_id}:m", DeviceModelQueue(node_id=node_id, model="m"))

    def test_counts_only_that_nodes_work(self, client):
        busy = self._queue(client, "gpu-box")
        e = self._entry("gpu-box")
        busy.in_flight[e.request.request_id] = e
        busy.pending.put_nowait(self._entry("gpu-box"))
        busy.direct = 1
        other = self._queue(client, "other")
        o = self._entry("other")
        other.in_flight[o.request.request_id] = o

        assert client.app.state.queue_mgr.requests_in_progress("gpu-box") == 3

    def test_unknown_node_is_404(self, client):
        resp = client.get("/fleet/nodes/nope")
        assert resp.status_code == 404
        assert "nope" in resp.json()["error"]

    def test_a_running_node_is_never_drained(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        node = client.get("/fleet/nodes/gpu-box").json()
        assert node["status"] == "online"
        assert node["requests_in_progress"] == 0
        assert node["drained"] is False

    def test_drained_once_the_last_request_finishes(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        q = self._queue(client, "gpu-box")
        e = self._entry("gpu-box")
        q.in_flight[e.request.request_id] = e

        resp = client.post("/heartbeat", json={"node_id": "gpu-box", "draining": True})
        assert resp.json()["requests_in_progress"] == 1
        node = client.get("/fleet/nodes/gpu-box").json()
        assert node["stopped"] is True
        assert node["requests_in_progress"] == 1
        assert node["drained"] is False

        del q.in_flight[e.request.request_id]
        assert client.get("/fleet/nodes/gpu-box").json()["drained"] is True

    def test_mark_stopped_reports_it_too(self, client):
        client.post("/heartbeat", json=make_heartbeat(node_id="gpu-box").model_dump())
        client.app.state.registry.get_node("gpu-box").status = NodeStatus.OFFLINE
        body = client.post("/fleet/nodes/gpu-box/mark-stopped").json()
        assert body["drained"] is True
        assert body["requests_in_progress"] == 0
