"""FastAPI entrypoint for ORVIX — Campus CCTV Alerting · Pilot."""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from orvix import db
from orvix.config import SESSION_COOKIE_NAME, STATIC_DIR, ensure_data_dirs
from orvix.dashboard import RuntimeServices, build_health_payload, register_routes
from orvix.security import verify_session_token


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_data_dirs()
    db.init_db()

    services = RuntimeServices()
    services.ws_manager.set_loop(asyncio.get_running_loop())
    app.state.services = services

    services.rule_engine.reload_rules()
    services.stream_manager.start()
    services.detection_manager.start()

    async def _health_loop() -> None:
        while True:
            await asyncio.sleep(2.0)
            await services.ws_manager.broadcast("health", build_health_payload(services))

    health_task = asyncio.create_task(_health_loop())
    try:
        yield
    finally:
        health_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await health_task
        services.detection_manager.stop()
        services.rule_engine.stop()
        services.stream_manager.stop()


app = FastAPI(
    title="ORVIX — Campus CCTV Alerting · Pilot",
    version="0.1.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
register_routes(app)


@app.get("/", include_in_schema=False)
def root_page(request: Request):
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if verify_session_token(token) is None:
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if verify_session_token(token) is not None:
        return RedirectResponse(url="/", status_code=302)
    return FileResponse(str(STATIC_DIR / "login.html"))
