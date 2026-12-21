"""The dashboard: account, risk, trades, strategies and the emergency controls.

It listens on this machine only. Put HTTPS in front before opening it to a network.
"""

from __future__ import annotations

import hmac
import os
import threading
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from ats.audit import AuditLog
from ats.control import ControlError, Mode, SystemControl
from ats.library import MAX_BYTES, LibraryError, StrategyLibrary
from ats.risk import load_limits
from ats.runtime import Runtime
from ats.strategy import load_strategy

PAGE = (Path(__file__).parent / "page.html").read_text(encoding="utf-8")


def create_app(state: Path, risk: Path, strategy: Path, token: str | None = None) -> FastAPI:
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

    def controlled(action: Callable[[SystemControl, AuditLog], Any]) -> Any:
        def run(library: StrategyLibrary, audit: AuditLog) -> Any:
            spec = library.active() or load_strategy(strategy)
            control = SystemControl(state / "control.db", audit, spec, load_limits(risk))
            try:
                return action(control, audit)
            except ControlError as error:
                raise HTTPException(409, str(error)) from None
            finally:
                control.close()

        return call(run)

    @app.get("/api/state", dependencies=guard)
    def current() -> Any:
        runtime = Runtime(state / "runtime.db")
        try:
            bot, commands = runtime.state(), runtime.recent()
        finally:
            runtime.close()

        def read(control: SystemControl, audit: AuditLog) -> dict[str, Any]:
            return {
                "mode": control.mode,
                "paused": control.paused,
                "halted": control.halt_reason,
                "blockers": {m.value: control.blockers(m) for m in Mode if m is not Mode.RESEARCH},
                "bot": bot,
                "commands": commands,
                "log": [asdict(e) for e in audit.latest(60)],
            }

        return controlled(read)

    @app.post("/api/control/{action}", dependencies=guard)
    def steer(action: str) -> Any:
        def act(control: SystemControl, _: AuditLog) -> dict[str, Any]:
            match action:
                case "pause":
                    control.pause("web")
                case "resume":
                    control.resume("web")
                case "halt":
                    control.halt("emergency stop from the dashboard")
                case "clear-halt":
                    control.clear_halt("web")
                case "paper":
                    control.set_mode(Mode.PAPER, "web")
                case "research":
                    control.set_mode(Mode.RESEARCH, "web")
                case _:
                    raise HTTPException(404, "no such control")
            return {"mode": control.mode, "entries_allowed": control.entries_allowed}

        return controlled(act)

    @app.post("/api/commands/{name}", dependencies=guard)
    def command(name: str, argument: str = "") -> dict[str, int]:
        """Asks the trading process to act. The result appears under recent commands."""
        runtime = Runtime(state / "runtime.db")
        try:
            return {"id": runtime.ask(name, argument)}
        except ValueError as error:
            raise HTTPException(404, str(error)) from None
        finally:
            runtime.close()

    return app
