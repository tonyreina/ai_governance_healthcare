"""The HTTP front of the service: one path, one method, a token, and no query string.

Everything here runs before the MCP SDK sees a request, and none of it reads the token's
value: a request either carries a bearer header or it does not. Whether the token is
right is the agent API's answer, given to the tool that asked.

* ``/healthz`` answers the container's health check, and nothing else is served but
  ``/mcp``. Anything else is a 404.
* Host and Origin are validated (DNS rebinding, per the MCP transport guidance), before
  the token is looked at. No CORS header is ever sent and OPTIONS is not served, so a
  page in a browser cannot call this service.
* Only POST is served: stateless JSON responses need nothing else. GET and DELETE are
  405.
* A query string is refused. A token has no business in a URL, and a refused request
  is not logged with its query.
* The log has one line per request: the method, the path and the status. Never a
  header, a query or a body.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import MutableMapping
from typing import Any

from mcp.server.transport_security import TransportSecurityMiddleware
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .bearer import bearer_token
from .config import Settings
from .logs import flush_dropped
from .server import build_server, http_app, transport_security
from .upstream import Message as Words
from .upstream import Upstream

log = logging.getLogger("chai.mcp.access")

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
KNOWN_PATHS = frozenset({MCP_PATH, HEALTH_PATH})
KNOWN_METHODS = frozenset({"GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"})


# The one content coding a request may carry (an HTTP value, RFC 9110).
IDENTITY_CODING = "identity"
# The ASGI message a server waits for before it stops (a protocol value, not ours).
LIFESPAN_SHUTDOWN_COMPLETE = "lifespan.shutdown.complete"


def _body_complete(message: MutableMapping[str, Any]) -> bool:
    """Is this the last piece of the request body, or not a piece of it at all?"""
    is_piece = message["type"] == "http.request"  # enum-ok: ASGI protocol value
    return not is_piece or not message.get("more_body")


def _source_of(scope: Scope) -> str:
    """The source the proxy observed (X-Client-Address, set by the proxy and passed on
    by the gate), as an IP address; ``unknown`` for anything else."""
    for name, value in scope.get("headers") or ():
        if name == b"x-client-address":
            try:
                return str(ipaddress.ip_address(value.decode("latin-1").strip()))
            except ValueError:
                return UNKNOWN
    return UNKNOWN


UNKNOWN = "unknown"


class BodyTimeout(Exception):
    """The request's body was not complete in time."""


class Guard:
    """Pure ASGI, so it sees a request before any framework does."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self._body_timeout = settings.body_timeout_seconds
        self._per_source = settings.max_requests_per_source
        # Requests in progress, by source, counted from the moment the headers are in
        # (before the body), so one source's slow bodies cannot hold every connection.
        self._in_progress: dict[str, int] = {}
        self._security = TransportSecurityMiddleware(transport_security(settings))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":  # enum-ok: ASGI protocol value

            async def stopping(message: MutableMapping[str, Any]) -> None:
                # The last moment a stopping service can write: what the log bucket
                # dropped and never said is said now (chai_mcp.logs.flush_dropped).
                if message["type"] == LIFESPAN_SHUTDOWN_COMPLETE:
                    flush_dropped()
                await send(message)  # type: ignore[arg-type]

            await self.app(scope, receive, stopping)
            return
        if scope["type"] != "http":  # enum-ok: ASGI protocol value
            await self.app(scope, receive, send)
            return
        status = 500

        async def watching(message: MutableMapping[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":  # enum-ok: ASGI protocol value
                status = message["status"]
            await send(message)  # type: ignore[arg-type]

        deadline = time.monotonic() + self._body_timeout

        complete = False

        async def bounded() -> MutableMapping[str, Any]:
            """The body must arrive whole by the deadline, or the request is dropped.
            Once it has, nothing more is timed: the rest is the response."""
            nonlocal complete
            if complete:
                return await receive()  # type: ignore[return-value]
            left = deadline - time.monotonic()
            try:
                async with asyncio.timeout(max(left, 0)):
                    message = await receive()
            except TimeoutError:
                raise BodyTimeout from None
            complete = _body_complete(message)
            return message  # type: ignore[return-value]

        source = _source_of(scope)
        counted = scope["path"] == MCP_PATH
        if counted:
            self._in_progress[source] = self._in_progress.get(source, 0) + 1
        try:
            if counted and self._in_progress[source] > self._per_source:
                refusal: Response | None = PlainTextResponse(
                    "Too many requests in progress from this source.",
                    status_code=429,
                    headers={"Retry-After": "1"},
                )
            else:
                refusal = await self._refusal(scope)
            if refusal is not None:
                await refusal(scope, receive, watching)
            else:
                await self.app(scope, bounded, watching)  # type: ignore[arg-type]
        except BodyTimeout:
            if status == 500:  # nothing was sent yet
                await PlainTextResponse("Request timeout.", status_code=408)(
                    scope, receive, watching
                )
        finally:
            if counted:
                left = self._in_progress[source] - 1
                if left:
                    self._in_progress[source] = left
                else:
                    del self._in_progress[source]
            # The method, the path if it is ours, and the status. Never the query, a
            # header or a body: a token a client put there is not logged.
            # A path is logged only if it is one of ours; any other is a client's text.
            seen = scope["path"] if scope["path"] in KNOWN_PATHS else "(other)"
            verb = scope["method"] if scope["method"] in KNOWN_METHODS else "(other)"
            log.info("%s %s %s", verb, seen, status)

    async def _refusal(self, scope: Scope) -> Response | None:
        path, method = scope["path"], scope["method"]
        if path == HEALTH_PATH and method == "GET":  # enum-ok: HTTP method
            return JSONResponse({"status": "ok"})
        if path != MCP_PATH:
            return PlainTextResponse("Not found.", status_code=404)
        request = Request(scope)
        # Host and Origin first: a rebinding page never gets as far as being told
        # whether it sent a token.
        bad = await self._security.validate_request(
            request,
            is_post=method == "POST",  # enum-ok: HTTP method
        )
        if bad is not None:
            return bad
        if method != "POST":  # enum-ok: HTTP method
            return PlainTextResponse(
                "Method not allowed.", status_code=405, headers={"Allow": "POST"}
            )
        encoding = request.headers.get("content-encoding", "").strip().lower()
        if encoding and encoding != IDENTITY_CODING:
            return PlainTextResponse("Unsupported content encoding.", status_code=415)
        if scope.get("query_string"):
            return PlainTextResponse("No query string is accepted.", status_code=400)
        if bearer_token(request.headers.get("authorization")) is None:
            return PlainTextResponse(
                Words.NO_TOKEN.value,
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return None


def create_app(settings: Settings, *, upstream: Upstream | None = None) -> Starlette:
    mcp, upstream = build_server(settings, upstream)
    app = http_app(mcp, settings)
    # Held so a test can look for what must not be here: a token kept after its call.
    app.state.mcp, app.state.upstream = mcp, upstream
    app.add_middleware(Guard, settings=settings)  # type: ignore[arg-type]
    return app
