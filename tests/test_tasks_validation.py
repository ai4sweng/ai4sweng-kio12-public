"""POST /tasks request validation: KIO3 router.py:22-103 order and status codes; KIO1 contract v1."""
import json

from conftest import payload, post


def test_success_echoes_correlation_fields(client):
    body = payload()
    r = post(client, body)
    assert r.status_code == 200
    j = r.json()
    for f in ("schema_version", "workflow_id", "step_id", "agent_id", "idempotency_key"):
        assert j[f] == body[f]
    assert j["status"] == "succeeded" and isinstance(j["result"], dict)
    assert "error" not in j


def test_wrong_content_type_415(client):
    r = client.post("/tasks", content=json.dumps(payload()), headers={"Content-Type": "text/plain"})
    assert r.status_code == 415


def test_empty_body_400(client):
    r = client.post("/tasks", content=b"", headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_body_over_1mib_413(client):
    r = client.post("/tasks", content=b"{" + b" " * (1024 * 1024) + b"}", headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_invalid_json_400(client):
    r = post(client, {}, raw=b"{not json", key="x")
    assert r.status_code == 400 and r.json()["error"] == "Task body must be valid JSON."


def test_missing_correlation_field_400(client):
    body = payload()
    del body["step_id"]
    assert post(client, body).status_code == 400


def test_unsupported_schema_version_400(client):
    assert post(client, payload(schema_version="2.0")).status_code == 400


def test_wrong_agent_400(client):
    assert post(client, payload(agent_id="KIO3")).status_code == 400


def test_idempotency_header_must_match_400(client):
    r = post(client, payload(), key="different")
    assert r.status_code == 400 and "Idempotency-Key" in r.json()["error"]


def test_missing_idempotency_header_400(client):
    body = payload()
    r = client.post("/tasks", content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_unknown_field_rejected_400(client):
    r = post(client, payload(endpoint="http://evil"))  # extra="forbid" (KIO3 schemas.py:37)
    assert r.status_code == 400 and r.json()["error"] == "Invalid task request payload."


def test_task_too_long_400(client):
    assert post(client, payload(task="x" * 16001)).status_code == 400


def test_unsupported_capability_is_failed_200(client):
    r = post(client, payload(capability="detect_network_intrusions"))
    assert r.status_code == 200
    assert r.json()["status"] == "failed" and r.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert r.json()["error"]["retryable"] is False


def test_capabilities_list_rules(client):
    r = post(client, payload(capabilities=["security_review", "security_review"], idempotency_key="a" * 64))
    assert r.json()["error"]["code"] == "INVALID_CAPABILITIES"
    r = post(client, payload(capabilities=["runtime_security_check"], idempotency_key="b" * 64))
    assert r.json()["error"]["code"] == "INVALID_CAPABILITIES"  # capability not in list
    r = post(client, payload(capabilities=["security_review", "runtime_security_check"], idempotency_key="c" * 64))
    assert r.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    r = post(client, payload(capabilities=["security_review"], idempotency_key="d" * 64))
    assert r.json()["status"] == "succeeded"


def test_capabilities_list_rules_with_remediation(client):
    r = post(client, payload(capability="secure_code_remediation", capabilities=["security_review"]))
    assert r.json()["error"]["code"] == "INVALID_CAPABILITIES"
    r = post(client, payload(capability="remediate_vulnerable_code", idempotency_key="a" * 64))
    assert r.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"


def test_bearer_token_when_configured(state, monkeypatch):
    from fastapi.testclient import TestClient
    from kio12.app import build_tasks_app
    state.settings.kio1_token = "kio1-secret"
    c = TestClient(build_tasks_app(state))
    assert post(c, payload()).status_code == 401
    assert post(c, payload(), headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert post(c, payload(), headers={"Authorization": "Bearer kio1-secret"}).status_code == 200


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "agent_id": "KIO12"}


def test_failed_response_shape_matches_kio1_validator(client):
    """planner.py:318-342: failed needs error.code/message (str) and retryable (bool)."""
    j = post(client, payload(data={}, task="no code here")).json()
    assert j["status"] == "failed"
    e = j["error"]
    assert isinstance(e["code"], str) and isinstance(e["message"], str) and isinstance(e["retryable"], bool)
    assert "result" not in j
