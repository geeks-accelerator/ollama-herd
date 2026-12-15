"""One way to read a JSON request body, and one 400 when it is not one.

Every route read ``await request.json()`` for itself.  Most let the decode error
escape as a 500, and the ones that caught it disagreed on what to catch (a body
that is not UTF-8 raises ``UnicodeDecodeError``, not ``JSONDecodeError``).
"""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from fleet_manager.common.errors import error_body

logger = logging.getLogger(__name__)


class InvalidJSONBody(Exception):
    """The request body is not a JSON object."""


async def read_json_body(request: Request) -> dict:
    """The request's JSON object, or ``InvalidJSONBody`` (answered with a 400)."""
    try:
        body = await request.json()
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        raise InvalidJSONBody("request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise InvalidJSONBody("request body must be a JSON object")
    return body


async def invalid_json_body_response(request: Request, exc: InvalidJSONBody) -> JSONResponse:
    """Answer in the error format of the API the client called."""
    path = request.url.path
    client = request.client.host if request.client else "?"
    logger.warning(f"400 on {path} from {client}: {exc}")
    if path.startswith("/v1/"):
        content = error_body(
            str(exc), "invalid_request_error", anthropic=path.startswith("/v1/messages")
        )
    else:
        content = {"error": str(exc)}
    return JSONResponse(status_code=400, content=content)
