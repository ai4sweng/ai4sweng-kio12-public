"""UC2 /api/chat pass-through."""
from kio12.backend import ModelTimeout, ModelUnavailable

AUTH = {"Authorization": "Bearer uc2-test-token"}
BODY = {"model": "kio12-v3-gemma4-12b-ft-q4km", "stream": True, "think": False,
        "messages": [{"role": "user", "content": "hi"}], "options": {"temperature": 0, "num_ctx": 2048}}


def test_requires_token(uc2):
    assert uc2.post("/api/chat", json=BODY).status_code == 401
    assert uc2.post("/api/chat", json=BODY, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_token_without_bearer_prefix_accepted(uc2):
    assert uc2.post("/api/chat", json=BODY, headers={"Authorization": "uc2-test-token"}).status_code == 200


def test_no_token_configured_500(uc2, state):
    state.settings.gateway_token = ""
    assert uc2.post("/api/chat", json=BODY, headers=AUTH).status_code == 500


def test_model_not_allowed_400(uc2):
    assert uc2.post("/api/chat", json=dict(BODY, model="llama3"), headers=AUTH).status_code == 400


def test_forwarded_unchanged_except_stream(uc2, state):
    r = uc2.post("/api/chat", json=BODY, headers=AUTH)
    assert r.status_code == 200 and r.json()["done"] is True
    sent = state.backend.calls[-1]["passthrough"]
    assert sent == dict(BODY, stream=False)


def test_upstream_status_passed_through(uc2, state):
    state.backend.passthrough_reply = (404, {"error": "model not found"})
    r = uc2.post("/api/chat", json=BODY, headers=AUTH)
    assert r.status_code == 404 and r.json() == {"error": "model not found"}


def test_timeout_504_and_unreachable_502(uc2, state):
    async def slow(body):
        raise ModelTimeout("ollama timeout")

    async def down(body):
        raise ModelUnavailable("ollama unreachable")
    state.backend.chat_passthrough = slow
    assert uc2.post("/api/chat", json=BODY, headers=AUTH).status_code == 504
    state.backend.chat_passthrough = down
    assert uc2.post("/api/chat", json=BODY, headers=AUTH).status_code == 502


def test_path_prefix_and_health(uc2):
    assert uc2.post("/ai4sweng/kio12/api/chat", json=BODY, headers=AUTH).status_code == 200
    h = uc2.get("/health").json()
    assert h["ok"] is True and h["models_ready"] == ["kio12-v3-gemma4-12b-ft-q4km"]


def test_extra_allowed_models(uc2, state):
    state.settings.extra_allowed_models = "kio12-gemma4"
    assert uc2.post("/api/chat", json=dict(BODY, model="kio12-gemma4"), headers=AUTH).status_code == 200
