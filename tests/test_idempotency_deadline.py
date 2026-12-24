"""Idempotency (workflow-contract.md:53; KIO3 controller.py:84-156) and deadlines (KIO3 controller.py:100-112,
180-192, 364-381)."""
from fastapi.testclient import TestClient

from conftest import deadline, payload, post
from kio12.app import build_state, build_tasks_app
from kio12.backend import MockBackend
from kio12.store import Execution, TaskStore


def test_duplicate_replays_stored_response_without_new_model_call(client, state):
    body = payload()
    first = post(client, body).json()
    n_calls = len(state.backend.calls)
    second = post(client, payload(deadline_at=deadline(120))).json()  # same key, new deadline (excluded from hash)
    assert second == first
    assert len(state.backend.calls) == n_calls


def test_same_key_different_inputs_conflict(client):
    post(client, payload())
    r = post(client, payload(task="Another task text."))
    assert r.status_code == 200 and r.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_in_progress_duplicate_409(client, state):
    body = payload(idempotency_key="p" * 64)
    from kio12.schemas import Kio1TaskRequest
    req = Kio1TaskRequest.model_validate(body)
    state.store.reserve(Execution(req.idempotency_key, req.workflow_id, req.step_id, req.agent_id,
                                  req.semantic_hash(), "in_progress", None))
    r = post(client, body)
    assert r.status_code == 409


def test_results_survive_restart(settings):
    store = TaskStore(settings.state_db)
    s1 = build_state(settings=settings, backend=MockBackend(settings), store=store)
    first = post(TestClient(build_tasks_app(s1)), payload()).json()
    s2 = build_state(settings=settings, backend=MockBackend(settings), store=TaskStore(settings.state_db))
    second = post(TestClient(build_tasks_app(s2)), payload(deadline_at=deadline(30))).json()
    assert second == first and s2.backend.calls == []


def test_deadline_already_passed(client, state):
    r = post(client, payload(deadline_at=deadline(-1)))
    j = r.json()
    assert r.status_code == 200 and j["status"] == "failed"
    assert j["error"] == {"code": "DEADLINE_EXCEEDED",
                          "message": "Task deadline_at had already passed before execution started.",
                          "retryable": True}
    assert state.backend.calls == []


def test_deadline_exceeded_during_model_call_and_replayed(client, state):
    state.backend.delay_s = 1.0
    body = payload(deadline_at=deadline(0.6), idempotency_key="t" * 64)
    j = post(client, body).json()
    assert j["status"] == "failed" and j["error"]["code"] == "DEADLINE_EXCEEDED" and j["error"]["retryable"]
    state.backend.delay_s = 0
    assert post(client, body).json() == j  # terminal response is stored and replayed


def test_model_timeout_is_bounded_by_deadline(client, state):
    post(client, payload(deadline_at=deadline(30)))
    assert 25 < state.backend.calls[-1]["timeout"] <= 30


def test_invalid_deadline(client):
    assert post(client, payload(deadline_at="tomorrow")).json()["error"]["code"] == "INVALID_DEADLINE"
    j = post(client, payload(deadline_at="2026-12-24T12:00:00", idempotency_key="z" * 64)).json()
    assert j["error"]["code"] == "INVALID_DEADLINE"  # no timezone


def test_backend_crash_still_stores_terminal_response(client, state):
    def boom(messages, options):
        raise RuntimeError("unexpected")
    state.backend.script = boom
    body = payload(idempotency_key="e" * 64)
    j = post(client, body).json()
    assert j["status"] == "failed" and j["error"]["code"] == "INTERNAL_ERROR"
    assert state.store.get(body["idempotency_key"]).status == "failed"


def test_model_unavailable_is_retryable_failure(client, state):
    from kio12.backend import ModelUnavailable

    def down(messages, options):
        raise ModelUnavailable("ollama unreachable: ConnectError")
    state.backend.script = down
    j = post(client, payload(idempotency_key="u" * 64)).json()
    assert j["error"]["code"] == "MODEL_UNAVAILABLE" and j["error"]["retryable"] is True
