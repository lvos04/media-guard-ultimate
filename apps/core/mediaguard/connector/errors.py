"""Contractfouten en begrensde invoer, uitsluitend op de nieuwe routes."""

from __future__ import annotations

import sqlite3
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from mediaguard.auth import SCOPE_DENIED_DETAIL
from mediaguard.db import Busy, Error

MAX_BYTES = 1048576


class ConnectorError(BaseModel):
    code: str
    message: str
    details: dict[str, Any]
    trace_id: UUID


DATABASE_UNAVAILABLE = {
    "model": ConnectorError, "description": "De database is tijdelijk niet beschikbaar.",
    "headers": {"Retry-After": {"schema": {"type": "integer", "minimum": 1},
                                "description": "Wachttijd in seconden."}},
}


def query_faults(request: Request, *allowed: str) -> list[dict[str, Any]]:
    params = request.query_params
    faults = []
    if params.keys() - set(allowed):
        faults.append({"veld": ["query"], "type": "onbekend_veld"})
    for field in allowed:
        if len(params.getlist(field)) > 1:
            faults.append({"veld": ["query", field], "type": "dubbel_veld"})
    return faults


def is_connector(path: str) -> bool:
    return path == "/connector/v1" or path.startswith("/connector/v1/")


def failure(
    status: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"code": code, "message": message, "details": details or {}, "trace_id": str(uuid4())},
        status_code=status,
        headers={**(headers or {}), "Cache-Control": "no-store"},
    )


def cursor_expired() -> JSONResponse:
    return failure(409, "cursor_expired", "De cursor is verlopen. Begin opnieuw zonder cursor.",
                   {"restart": True})


def temporary_database_error(exc: Exception) -> bool:
    if isinstance(exc, Busy):  # PostgreSQL: slot- of wachttijd verstreken, server weg
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return str(exc) in {
            "database is locked", "database table is locked", "unable to open database file",
        }
    return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN)


def database_failure(path: str, exc: Exception) -> JSONResponse | None:
    if temporary_database_error(exc) and (
        path in ("/connector/v1/events", "/connector/v1/items", "/api/v1/events/stream")
        or path.startswith("/connector/v1/evidence/")
    ):
        return failure(503, "database_unavailable", "De database is tijdelijk niet beschikbaar",
                       headers={"Retry-After": "5"})
    return None


def install(app: FastAPI) -> None:
    @app.exception_handler(sqlite3.OperationalError)
    @app.exception_handler(Error)
    async def sqlite_error(request: Request, exc: Exception):
        # Ook de sessie- en API-sleutelcontrole lopen vóór de SSE-response opent.
        if response := database_failure(request.url.path, exc):
            return response
        raise exc

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if not is_connector(request.url.path):
            return await http_exception_handler(request, exc)
        if exc.status_code == 403 and exc.detail == SCOPE_DENIED_DETAIL:
            return failure(403, "scope_ontbreekt", "Deze API-sleutel mist het vereiste recht",
                           {"reason": "scope_ontbreekt"}, exc.headers)
        code, message = {
            401: ("unauthorized", "Niet ingelogd of ongeldige aanmelding"),
            403: ("forbidden", "Onvoldoende rechten voor deze route"),
            404: ("not_found", "Route niet gevonden"),
            405: ("method_not_allowed", "Deze methode is niet toegestaan"),
            429: ("rate_limited", "Te veel verzoeken"),
        }.get(exc.status_code, ("dependency_unavailable", "Verzoek niet beschikbaar"))
        details = {"reason": code} if exc.status_code in (401, 403) else {}
        return failure(exc.status_code, code, message, details, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation(request: Request, exc: RequestValidationError):
        from mediaguard.api.settings import secret_put

        if request.scope.get("endpoint") is secret_put:
            return JSONResponse({"detail": [{"loc": err["loc"], "type": err["type"]}
                                            for err in exc.errors()]}, status_code=422)
        if not is_connector(request.url.path):
            return await request_validation_exception_handler(request, exc)
        return failure(
            422,
            "validation_error",
            "Ongeldige invoer",
            {"fouten": [{"veld": list(e["loc"]), "type": e["type"]} for e in exc.errors()]},
        )


class InputLimit:
    """ASGI vóór routering en auth; begrenst ook chunked invoer zonder Content-Length."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (is_connector(path) or path in ("/healthz", "/readyz")):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = 0
        too_large = length > MAX_BYTES
        body = bytearray()
        while not too_large:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BYTES:
                too_large = True
                break
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        if too_large:
            await failure(
                413, "payload_too_large", "Verzoek is te groot", {"max_bytes": MAX_BYTES}
            )(scope, receive, send)
            return
        # Gebruik de contractpaden zonder eindslash. Een routerredirect kan het
        # interne kernadres van de webproxy in Location terugsturen.
        if is_connector(path) and path.endswith("/"):
            await failure(404, "not_found", "Route niet gevonden")(scope, receive, send)
            return
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        started = False

        async def track(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                # Versheid komt van observed_at, nooit van een proxycache.
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k != b"cache-control"
                ] + [(b"cache-control", b"no-store")]
            await send(message)

        try:
            await self.app(scope, replay, track)
        except Exception as exc:  # noqa: BLE001 - geen interne fouttekst naar de connector
            if started:
                raise
            response = database_failure(path, exc) or failure(
                500, "internal_error", "Interne fout bij het lezen van de toestand",
            )
            await response(scope, receive, send)
