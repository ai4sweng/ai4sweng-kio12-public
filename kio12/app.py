"""Application wiring: one process, two listeners sharing one backend (and one GPU lock).

:8000  KIO1 contract (POST /tasks, GET /health)  - on kio1-network only, never host-published
:8001  UC2 endpoint  (POST /api/chat, GET /health) - host-published only via docker/compose.uc2-port.yml
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI

from .backend import make_backend
from .config import Settings
from .store import TaskStore
from .tasks import build_router
from .uc2 import build_uc2_app


@dataclass
class AppState:
    settings: Settings
    backend: Any
    store: TaskStore


def build_state(settings: Optional[Settings] = None, backend: Any = None,
                store: Optional[TaskStore] = None) -> AppState:
    settings = settings or Settings()
    return AppState(settings=settings, backend=backend or make_backend(settings),
                    store=store or TaskStore(settings.state_db))


def build_tasks_app(state: AppState) -> FastAPI:
    app = FastAPI(title="KIO12 (KIO1 contract v1)", version="v3", docs_url=None, redoc_url=None)
    app.include_router(build_router(state))
    return app


async def _serve() -> None:
    logging.basicConfig(level=os.getenv("KIO12_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    state = build_state()
    stale = state.store.stale_in_progress()
    if stale:
        logging.getLogger("kio12").warning("%d idempotency keys left in_progress by an earlier run; duplicates get "
                                           "409 until reconciled (workflow-contract.md:53)", len(stale))
    servers = [
        uvicorn.Server(uvicorn.Config(build_tasks_app(state), host="0.0.0.0", port=8000, log_level="warning",
                                      access_log=False)),
        uvicorn.Server(uvicorn.Config(build_uc2_app(state), host="0.0.0.0", port=8001, log_level="warning",
                                      access_log=False)),
    ]
    await asyncio.gather(*(srv.serve() for srv in servers))


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
