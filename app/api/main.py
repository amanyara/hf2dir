"""FastAPI application: mounts API routes, static web UI, and /healthz."""
from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth import AuthMiddleware
from app.api.routes import router as api_router
from app.container import get_container
from app.config import get_settings

app = FastAPI(title="hf2dir", version="1.0.0")

_settings = get_settings()
app.add_middleware(
    AuthMiddleware,
    enabled=_settings.auth_enabled,
    jwt_secret=_settings.jwt_secret_key,
    dev_user=_settings.auth_dev_user,
)
app.include_router(api_router)


@app.get("/healthz")
def healthz():
    # touch the container so DB/config errors surface here
    try:
        get_container().repository.list(limit=1)
        return JSONResponse({"status": "ok"})
    except Exception as exc:  # pragma: no cover
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


_WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "web")


@app.get("/")
def index():
    return FileResponse(os.path.join(_WEB_DIR, "index.html"))


if os.path.isdir(_WEB_DIR):
    app.mount("/static", StaticFiles(directory=_WEB_DIR), name="static")
