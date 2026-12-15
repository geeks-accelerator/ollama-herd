"""A body that is not a JSON object is the client's error, on every route."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import fleet_manager.server.routes as routes_pkg
from fleet_manager.models.config import ServerSettings
from fleet_manager.server.app import create_app
from tests.test_server.test_routes import create_test_app

PLAIN = [
    "/api/chat",
    "/api/generate",
    "/api/embed",
    "/api/embeddings",
    "/api/show",
    "/api/pull",
    "/heartbeat",
    "/fleet/pin",
    "/dashboard/api/settings",
    "/dashboard/api/pull",
    "/dashboard/api/delete",
    "/dashboard/api/pinned-models",
    "/dashboard/api/benchmarks",
    "/dashboard/api/benchmarks/start",
]
OPENAI = [
    "/v1/chat/completions",
    "/v1/embeddings",
    "/v1/images/generations",
    "/v1/rerank",
    "/v1/responses",
]
ANTHROPIC = ["/v1/messages", "/v1/messages/count_tokens"]
BAD = {"malformed": b"{bad", "not-utf8": b'{"a": "\x89PNG\xff"}', "list": b"[1]", "empty": b""}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    app = create_test_app(tmp_path=tmp_path_factory.mktemp("json"))
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.mark.parametrize("body", BAD.values(), ids=BAD.keys())
@pytest.mark.parametrize("path", PLAIN + OPENAI + ANTHROPIC)
def test_bad_body_is_a_400_in_the_callers_format(client, path, body):
    resp = client.post(path, content=body)
    assert resp.status_code == 400, resp.text
    data = resp.json()
    if path in PLAIN:
        assert "JSON" in data["error"]
        return
    assert "JSON" in data["error"]["message"]
    assert data["error"]["type"] == "invalid_request_error"
    assert (data.get("type") == "error") is (path in ANTHROPIC)


def test_the_real_app_answers_it_too():
    # create_test_app registers the handler itself; this is the app that ships.
    client = TestClient(create_app(ServerSettings()), raise_server_exceptions=False)
    assert client.post("/api/chat", content=b"{bad").status_code == 400


def test_no_route_reads_the_body_for_itself():
    offenders = [
        p.name
        for p in Path(routes_pkg.__file__).parent.glob("*.py")
        if "request.json()" in p.read_text(encoding="utf-8")
    ]
    assert offenders == []
