"""POST /tasks (KIO1 contract v1) and GET /health.

Validation order, status codes and messages follow AI4SWENG-KIO3 (feat/kio1-integration, f6ea34a)
src/features/kio1_task/router.py:22-103; idempotency, deadline and size handling follow
src/features/kio1_task/controller.py:74-156, 324-381, 474-504. The model work is delegated to
mapping.provisional_review().
"""
from __future__ import annotations

import hmac
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .mapping import SUPPORTED_CAPABILITIES, provisional_review
from .schemas import (CORRELATION_FIELDS, MAX_PAYLOAD_BYTES, SUPPORTED_SCHEMA_VERSION, Kio1TaskError,
                      Kio1TaskRequest, Kio1TaskResponse)
from .store import Execution

log = logging.getLogger("kio12.tasks")


def _err(code: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=code, content={"error": message})


def build_router(app_state: Any) -> APIRouter:
    router = APIRouter(tags=["KIO1 Orchestrator Tasks"])

    @router.get("/health")
    async def health() -> JSONResponse:
        # KIO3 health/router.py:8-11 shape; 503 until the model is ready (compose healthcheck / `up --wait`).
        try:
            ready = await app_state.backend.ready()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=503, content={"status": "unavailable", "agent_id": "KIO12",
                                                          "error": type(exc).__name__})
        if not ready.get("ok"):
            return JSONResponse(status_code=503, content={"status": "unavailable", "agent_id": "KIO12",
                                                          "error": "model not loaded"})
        return JSONResponse(status_code=200, content={"status": "ok", "agent_id": "KIO12"})

    @router.post("/tasks", status_code=status.HTTP_200_OK)
    async def post_task(http_request: Request) -> JSONResponse:
        s = app_state.settings
        # KIO3 router.py:28-36 (optional Bearer token)
        if s.kio1_token:
            expected = f"Bearer {s.kio1_token}"
            if not hmac.compare_digest(http_request.headers.get("authorization", ""), expected):
                return _err(401, "Invalid or missing bearer token.")
        # KIO3 router.py:38-44
        media_type = http_request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            return _err(415, "Content-Type must be application/json.")
        # KIO3 router.py:46-56
        raw_body = await http_request.body()
        if len(raw_body) == 0:
            return _err(400, "Task body must contain 1 byte to 1 MiB.")
        if len(raw_body) > MAX_PAYLOAD_BYTES:
            return _err(413, "Task body must not exceed 1 MiB.")
        # KIO3 router.py:58-64
        try:
            payload: Any = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return _err(400, "Task body must be valid JSON.")
        # KIO3 router.py:66-73
        if not isinstance(payload, dict) or any(
                not isinstance(payload.get(f), str) or not payload[f] for f in CORRELATION_FIELDS):
            return _err(400, "Missing task correlation fields.")
        # KIO3 router.py:75-85
        if payload["schema_version"] != SUPPORTED_SCHEMA_VERSION:
            return _err(400, "Unsupported schema_version.")
        if payload["agent_id"] != s.agent_id:
            return _err(400, "Incorrect agent_id for this service.")
        # KIO3 router.py:87-92
        if http_request.headers.get("idempotency-key") != payload["idempotency_key"]:
            return _err(400, "Idempotency-Key header must match the body.")
        # KIO3 router.py:94-100
        try:
            req = Kio1TaskRequest.model_validate(payload)
        except ValidationError as exc:
            return JSONResponse(status_code=400, content={
                "error": "Invalid task request payload.",
                "details": json.loads(exc.json(include_url=False, include_input=False))})
        return await _handle(app_state, req)

    return router


async def _handle(app_state: Any, req: Kio1TaskRequest) -> JSONResponse:
    started = time.monotonic()
    status_label = "failed"
    try:
        # KIO3 controller.py:75-82
        cap_error = _validate_capabilities(req)
        if cap_error is not None:
            resp = _failed(req, cap_error)
            status_label = resp.status
            return JSONResponse(status_code=200, content=resp.to_contract_dict())
        deadline, deadline_error = _parse_deadline(req.deadline_at)
        if deadline_error is not None:
            resp = _failed(req, deadline_error)
            status_label = resp.status
            return JSONResponse(status_code=200, content=resp.to_contract_dict())
        assert deadline is not None

        # KIO3 controller.py:84-98 (reserve before execution)
        request_hash = req.semantic_hash()
        reserved, existing = app_state.store.reserve(Execution(
            idempotency_key=req.idempotency_key, workflow_id=req.workflow_id, step_id=req.step_id,
            agent_id=req.agent_id, request_hash=request_hash, status="in_progress", response_payload=None))
        if not reserved:
            # KIO3 controller.py:121-156
            if existing.request_hash != request_hash:
                resp = _failed(req, Kio1TaskError(code="IDEMPOTENCY_CONFLICT",
                                                  message="Idempotency key was already used with different task inputs.",
                                                  retryable=False))
            elif existing.status == "in_progress":
                status_label = "in_progress_duplicate"
                return JSONResponse(status_code=409, content={
                    "error": "A task with this idempotency key is already in progress.",
                    "workflow_id": req.workflow_id, "step_id": req.step_id})
            elif existing.response_payload is not None:
                status_label = "replayed"
                return JSONResponse(status_code=200, content=existing.response_payload)
            else:
                resp = _failed(req, Kio1TaskError(code="INTERNAL_ERROR",
                                                  message="Stored idempotency record is missing its terminal response.",
                                                  retryable=False))
            status_label = resp.status
            return JSONResponse(status_code=200, content=resp.to_contract_dict())

        # KIO3 controller.py:100-112
        def seconds_left() -> float:
            return (deadline - datetime.now(timezone.utc)).total_seconds()

        if seconds_left() <= 0:
            resp = _failed(req, Kio1TaskError(code="DEADLINE_EXCEEDED",
                                              message="Task deadline_at had already passed before execution started.",
                                              retryable=True))
        else:
            try:
                result, error = await provisional_review(req, app_state.backend, app_state.settings, seconds_left)
            except Exception as exc:  # noqa: BLE001 - never leave a reserved key without a terminal response
                log.error("task execution error: workflow_id=%s step_id=%s error_type=%s",
                          req.workflow_id, req.step_id, type(exc).__name__)
                result, error = None, Kio1TaskError(code="INTERNAL_ERROR",
                                                    message=f"{type(exc).__name__} during review.", retryable=True)
            resp = _success(req, result) if error is None else _failed(req, error)
            resp = _enforce_size(req, resp)
        app_state.store.complete(req.idempotency_key, resp.status, resp.to_contract_dict())
        status_label = resp.status
        return JSONResponse(status_code=200, content=resp.to_contract_dict())
    finally:
        # workflow-contract.md:56: IDs, status and duration only - never payloads
        log.info("KIO1 task finished: workflow_id=%s step_id=%s agent_id=%s status=%s duration_ms=%d",
                 req.workflow_id, req.step_id, req.agent_id, status_label, int((time.monotonic() - started) * 1000))


def _validate_capabilities(req: Kio1TaskRequest) -> Kio1TaskError | None:
    """KIO3 controller.py:324-362 with KIO12's supported set."""
    if req.capability not in SUPPORTED_CAPABILITIES:
        return Kio1TaskError(code="UNSUPPORTED_CAPABILITY", message=f"Unsupported capability: '{req.capability}'.",
                             retryable=False)
    if req.capabilities is not None:
        if not req.capabilities:
            return Kio1TaskError(code="INVALID_CAPABILITIES",
                                 message="capabilities must be a nonempty list when provided.", retryable=False)
        if len(set(req.capabilities)) != len(req.capabilities):
            return Kio1TaskError(code="INVALID_CAPABILITIES", message="capabilities must not contain duplicates.",
                                 retryable=False)
        if req.capability not in req.capabilities:
            return Kio1TaskError(code="INVALID_CAPABILITIES",
                                 message="capability must be included in capabilities.", retryable=False)
        unsupported = [c for c in req.capabilities if c not in SUPPORTED_CAPABILITIES]
        if unsupported:
            return Kio1TaskError(code="UNSUPPORTED_CAPABILITY",
                                 message=f"Unsupported capabilities: {', '.join(unsupported)}.", retryable=False)
    return None


def _parse_deadline(raw: str) -> tuple[datetime | None, Kio1TaskError | None]:
    """KIO3 controller.py:364-381."""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, Kio1TaskError(code="INVALID_DEADLINE",
                                   message="deadline_at must be a valid ISO-8601 UTC timestamp.", retryable=False)
    if parsed.tzinfo is None:
        return None, Kio1TaskError(code="INVALID_DEADLINE",
                                   message="deadline_at must include a timezone offset (UTC).", retryable=False)
    return parsed.astimezone(timezone.utc), None


def _enforce_size(req: Kio1TaskRequest, resp: Kio1TaskResponse) -> Kio1TaskResponse:
    """KIO3 controller.py:474-491."""
    if len(json.dumps(resp.to_contract_dict(), allow_nan=False).encode("utf-8")) <= MAX_PAYLOAD_BYTES:
        return resp
    return _failed(req, Kio1TaskError(code="RESPONSE_TOO_LARGE",
                                      message="Serialized task response exceeds the 1 MiB KIO1 contract limit.",
                                      retryable=False))


def _base(req: Kio1TaskRequest) -> dict[str, str]:
    return {f: getattr(req, f) for f in ("schema_version", "workflow_id", "step_id", "agent_id", "idempotency_key")}


def _failed(req: Kio1TaskRequest, error: Kio1TaskError) -> Kio1TaskResponse:
    return Kio1TaskResponse(**_base(req), status="failed", error=error)


def _success(req: Kio1TaskRequest, result: dict[str, Any] | None) -> Kio1TaskResponse:
    return Kio1TaskResponse(**_base(req), status="succeeded", result=result or {})
