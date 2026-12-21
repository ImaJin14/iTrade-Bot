"""Small web page to upload, compare and switch strategies.

It listens on this machine only. Put HTTPS in front before opening it to a network.
"""

from __future__ import annotations

import hmac
import os
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from ats.audit import AuditLog
from ats.control import SystemControl
from ats.library import MAX_BYTES, LibraryError, StrategyLibrary
from ats.risk import load_limits

PAGE = (Path(__file__).parent / "page.html").read_text(encoding="utf-8")


def create_app(state: Path, risk: Path, token: str | None = None) -> FastAPI:
    secret = token or os.environ.get("ATS_TOKEN", "")
    if len(secret) < 16:
        raise RuntimeError("set ATS_TOKEN to a password of at least 16 characters")
    state.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="ATS", docs_url=None, redoc_url=None, openapi_url=None)
    lock = threading.Lock()

    def signed_in(request: Request) -> None:
        given = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(given.encode(), secret.encode()):
            raise HTTPException(401, "wrong password")

    def call(action: Any) -> Any:
        """Open the stores for one request, so the CLI and the page always agree."""
        with lock:
            audit = AuditLog(state / "audit.db")
            library = StrategyLibrary(state / "strategies.db", audit)
            try:
                return action(library, audit)
            except LibraryError as error:
                raise HTTPException(422, str(error)) from None
            finally:
                library.close()
                audit.close()

    guard = [Depends(signed_in)]

    @app.get("/", response_class=HTMLResponse)
    def page() -> HTMLResponse:
        policy = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        policy += "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return HTMLResponse(PAGE, headers={"Content-Security-Policy": policy})

    @app.get("/api/strategies", dependencies=guard)
    def listing() -> Any:
        return call(lambda library, _: [asdict(e) for e in library.entries()])

    @app.post("/api/strategies", dependencies=guard)
    async def upload(request: Request) -> Any:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BYTES:
                raise HTTPException(413, "the file is too large")
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                422, "this is not a text file; a PDF or Word plan must be turned into rules first"
            ) from None
        return call(lambda library, _: asdict(library.upload(text, "web")))

    @app.get("/api/strategies/{reference}", dependencies=guard)
    def source(reference: str) -> PlainTextResponse:
        return PlainTextResponse(call(lambda library, _: library.source(reference)))

    @app.get("/api/diff/{old}/{new}", dependencies=guard)
    def diff(old: str, new: str) -> PlainTextResponse:
        return PlainTextResponse(call(lambda library, _: library.diff(old, new)))

    @app.post("/api/strategies/{reference}/activate", dependencies=guard)
    def activate(reference: str) -> Any:
        def action(library: StrategyLibrary, audit: AuditLog) -> dict[str, str]:
            spec = library.activate(reference, "web")
            # Opening control with the new rules is what drops live mode and old evidence.
            control = SystemControl(state / "control.db", audit, spec, load_limits(risk))
            mode = control.mode
            control.close()
            return {"version": spec.version, "mode": mode}

        return call(action)

    return app
