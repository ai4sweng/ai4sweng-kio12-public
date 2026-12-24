from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("KIO12_BACKEND", "mock")

from kio12.app import build_state, build_tasks_app  # noqa: E402
from kio12.backend import MockBackend  # noqa: E402
from kio12.config import Settings  # noqa: E402
from kio12.store import TaskStore  # noqa: E402
from kio12.uc2 import build_uc2_app  # noqa: E402

C_VULN = "#include <string.h>\nvoid f(char *s) {\n    char b[8];\n    strcpy(b, s);\n}\n"
PY_SAFE = "def add(a, b):\n    return a + b\n"


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KIO12_BACKEND", "mock")
    monkeypatch.setenv("KIO12_STATE_DB", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("KIO12_GATEWAY_TOKEN", "uc2-test-token")
    monkeypatch.setenv("KIO12_DEADLINE_MARGIN_S", "0.1")
    return Settings()


@pytest.fixture
def state(settings):
    return build_state(settings=settings, backend=MockBackend(settings), store=TaskStore(settings.state_db))


@pytest.fixture
def client(state):
    return TestClient(build_tasks_app(state))


@pytest.fixture
def uc2(state):
    return TestClient(build_uc2_app(state))


def deadline(seconds: float = 60) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def payload(**over) -> dict:
    p = {
        "schema_version": "1.0", "workflow_id": "wf-1", "step_id": "s1", "agent_id": "KIO12",
        "capability": "security_review", "task": "Review the code for vulnerabilities.",
        "data": {"code": C_VULN, "language": "C"}, "dependency_results": {},
        "idempotency_key": "k" * 64, "deadline_at": deadline(),
    }
    p.update(over)
    return p


def post(client, body, key=None, headers=None, raw=None):
    h = {"Content-Type": "application/json"}
    if isinstance(body, dict):
        h["Idempotency-Key"] = body.get("idempotency_key", "") if key is None else key
    h.update(headers or {})
    return client.post("/tasks", content=raw if raw is not None else json.dumps(body), headers=h)
