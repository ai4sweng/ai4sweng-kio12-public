"""UC2 endpoint: Ollama-compatible POST /api/chat with a Bearer token.

- auth(): token from KIO12_GATEWAY_TOKEN, accepted with or without "Bearer ", constant-time compare; 500 if no
  token is configured, 401 if wrong.
- POST /api/chat: body not validated, model must be allowed (400), "stream" forced to false, Ollama's JSON and
  status code returned unchanged; 502 unreachable, 504 timeout.
- GET /health: agent_id, status, ok, models_ready.
- Routes also answer under KIO12_PATH_PREFIX, for a reverse proxy.
Served on its own port (8001 in the container) so it can be published without publishing /tasks.
"""
from __future__ import annotations

import secrets
from typing import Any, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .backend import ModelTimeout, ModelUnavailable


def build_uc2_app(app_state: Any) -> FastAPI:
    s = app_state.settings
    app = FastAPI(title="KIO12 UC2 endpoint", version="v3", docs_url=None, redoc_url=None)
    router = APIRouter()

    def auth(request: Request) -> None:
        if not s.gateway_token:
            raise HTTPException(500, "KIO12_GATEWAY_TOKEN is not set")
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(given, s.gateway_token):
            raise HTTPException(401, "unauthorized")

    @router.get("/health")
    async def health() -> JSONResponse:
        try:
            ready = await app_state.backend.ready()
            names = set(ready.get("models", []))
            return JSONResponse({"agent_id": "KIO12", "status": "ok", "ok": True,
                                 "models_ready": sorted(s.allowed_models & names)})
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"agent_id": "KIO12", "status": "unavailable", "ok": False, "error": str(exc)},
                                status_code=503)

    @router.post("/api/chat", dependencies=[Depends(auth)])
    async def chat(request: Request) -> JSONResponse:
        body: Optional[dict[str, Any]] = await request.json()
        if not isinstance(body, dict) or body.get("model") not in s.allowed_models:
            raise HTTPException(400, f"model not allowed: {(body or {}).get('model') if isinstance(body, dict) else None}")
        body["stream"] = False
        try:
            code, data = await app_state.backend.chat_passthrough(body)
        except ModelTimeout as exc:
            raise HTTPException(504, "ollama timeout") from exc
        except ModelUnavailable as exc:
            raise HTTPException(502, str(exc)) from exc
        return JSONResponse(data, status_code=code)

    app.include_router(router)
    if s.path_prefix:
        app.include_router(router, prefix=s.path_prefix, include_in_schema=False)
    return app
