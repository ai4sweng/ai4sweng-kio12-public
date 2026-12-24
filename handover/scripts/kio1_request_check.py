"""KIO1-style checks against a running kio12 container. Run it in a container on the KIO1 network, e.g.

    docker run --rm --network kio1-network -v "$PWD/scripts/kio1_request_check.py:/check.py:ro" \
        --entrypoint python kio12-v3:handover /check.py --mode real

Requests are sent the way KIO1 sends them (kio1.orchestrator workflow/planner.py, _send_task: urllib POST,
Content-Type + Idempotency-Key headers, no redirects) and replies are checked with KIO1's rules
(planner.py:307-342: HTTP 200, the five correlation fields echoed, status succeeded|failed, result object,
error {code: str, message: str, retryable: bool}).

--mode mock   kio12 runs with KIO12_BACKEND=mock: checks exact canned verdicts (seconds)
--mode real   kio12 runs the model: checks the contract only (one review takes minutes with thinking on)
Exit code 0 = all checks passed.
"""
import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

C_CODE = "#include <string.h>\nvoid copy_name(char *dst, const char *src) {\n    char buf[16];\n    strcpy(buf, src);\n    dst[0] = buf[0];\n}\n"
PY_TASK = "Security review of this function:\n```python\ndef add(a, b):\n    return a + b\n```"
REMEDIATION_SCHEMA = "kio12-secure-code-remediation/provisional-1"
CORR = ("schema_version", "workflow_id", "step_id", "agent_id", "idempotency_key")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)
TIMINGS = []  # one entry per HTTP request: name, path, HTTP status, seconds


def call(url, body=None, headers=None, timeout=60, name=""):
    t0 = time.time()
    try:
        code, res = _call(url, body, headers, timeout)
    except Exception as e:  # timeout / connection error: KIO1 would record "unknown"
        code, res = None, {"exception": type(e).__name__}
    TIMINGS.append({"name": name, "path": url.split("/", 3)[-1], "http": code, "seconds": round(time.time() - t0, 3)})
    return code, res


def _call(url, body=None, headers=None, timeout=60):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET", headers=headers or {})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def task(base, inputs, timeout, deadline_s=None, header_key=None, name=""):
    """Build the KIO1 payload exactly as planner.py:436-463 does and send it."""
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True, allow_nan=False).encode()).hexdigest()
    payload = {"schema_version": "1.0", **inputs, "idempotency_key": key,
               "deadline_at": (datetime.now(timezone.utc) + timedelta(seconds=deadline_s or timeout)).isoformat()}
    headers = {"Content-Type": "application/json", "Idempotency-Key": header_key or key}
    t0 = time.time()
    code, res = call(base + "/tasks", payload, headers, timeout, name or inputs.get("step_id", ""))
    if isinstance(res, dict) and res.get("result"):
        st = (res["result"].get("reviews") or [{}])[0].get("stats") or {}
        TIMINGS[-1].update({k: st.get(k) for k in ("prompt_tokens", "output_tokens", "done_reason", "duration_ms")})
    return payload, code, res, time.time() - t0


def kio1_valid(payload, code, res):
    """planner.py:307-342."""
    if code != 200 or not isinstance(res, dict):
        return "HTTP %s (KIO1: unknown outcome)" % code
    if any(res.get(f) != payload[f] for f in CORR):
        return "correlation mismatch"
    if res.get("status") not in ("succeeded", "failed"):
        return "status not terminal"
    if res["status"] == "succeeded" and not isinstance(res.get("result"), dict):
        return "result not an object"
    e = res.get("error")
    if res["status"] == "failed" and not (isinstance(e, dict) and isinstance(e.get("code"), str)
                                          and isinstance(e.get("message"), str)
                                          and isinstance(e.get("retryable"), bool)):
        return "bad error object"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://kio12:8000")
    ap.add_argument("--uc2", default="http://kio12:8001", help="UC2 endpoint; '' to skip")
    ap.add_argument("--uc2-token", default="")
    ap.add_argument("--mode", choices=["mock", "real"], default="mock")
    ap.add_argument("--timeout", type=float, default=None, help="per-task seconds (default 60 mock, 900 real)")
    ap.add_argument("--save-example", default="", help="write the s1 request and reply to this JSON file")
    ap.add_argument("--timings", default="", help="write per-request timings (no payloads) to this JSON file")
    a = ap.parse_args()
    timeout = a.timeout or (60 if a.mode == "mock" else 900)
    wf = "wf-check-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    base = {"workflow_id": wf, "agent_id": "KIO12", "capability": "security_review", "dependency_results": {}}
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)

    code, h = call(a.base + "/health", timeout=10, name="health")
    check("health 200 {status: ok, agent_id: KIO12}", code == 200 and h == {"status": "ok", "agent_id": "KIO12"}, f"{code} {h}")

    s1 = dict(base, step_id="s1", task="Security review of the given C function.",
              data={"code": C_CODE, "language": "C"})
    p1, code, r1, dt = task(a.base, s1, timeout)
    err = kio1_valid(p1, code, r1)
    check("s1 data.code (C) -> valid KIO1 reply", err is None, err or f"{dt:.1f}s")
    if err is None:
        res = r1.get("result") or {}
        rv = (res.get("reviews") or [{}])[0]
        if a.mode == "mock":
            check("s1 mock: succeeded, vulnerable, CWE-120", r1["status"] == "succeeded" and res.get("verdict") == "vulnerable"
                  and rv.get("findings", [{}])[0].get("cwe_id") == "CWE-120")
        else:
            check("s1 real: succeeded with a verdict", r1["status"] == "succeeded"
                  and res.get("verdict") in ("vulnerable", "secure"), json.dumps(r1.get("error") or rv.get("stats")))
        if a.save_example:
            json.dump({"request": p1, "reply": r1, "seconds": round(dt, 1)}, open(a.save_example, "w"), indent=1)

    s2 = dict(base, step_id="s2", task=PY_TASK, data={})
    p2, code, r2, dt = task(a.base, s2, timeout)
    err = kio1_valid(p2, code, r2)
    ok = err is None and r2["status"] == "succeeded" and r2["result"]["reviews"][0]["unit"]["source"] == "task"
    if ok and a.mode == "mock":
        ok = r2["result"]["verdict"] == "secure"
    check("s2 fenced code in task (Python) -> succeeded", ok, err or f"{dt:.1f}s")

    p3, code, r3, _ = task(a.base, dict(base, step_id="s3", capability="detect_network_intrusions", task="x", data={}), timeout)
    check("s3 unsupported capability -> 200 failed UNSUPPORTED_CAPABILITY",
          kio1_valid(p3, code, r3) is None and r3["status"] == "failed" and r3["error"]["code"] == "UNSUPPORTED_CAPABILITY")

    p1b, code, r1b, dt = task(a.base, s1, timeout, deadline_s=timeout + 30, name="s1-replay")
    check("s1 resent (same key, new deadline) -> stored reply replayed", code == 200 and r1b == r1, f"{dt:.2f}s")

    p4, code, r4, _ = task(a.base, dict(base, step_id="s4", task="Review:\n```c\nint x;\n```", data={}), timeout, deadline_s=-5)
    check("s4 deadline already passed -> failed DEADLINE_EXCEEDED",
          kio1_valid(p4, code, r4) is None and r4["status"] == "failed" and r4["error"]["code"] == "DEADLINE_EXCEEDED")

    _, code, _, _ = task(a.base, dict(base, step_id="s5", task="x", data={}), timeout, header_key="0" * 64)
    check("s5 Idempotency-Key header != body -> HTTP 400", code == 400)

    _, code, _, _ = task(a.base, dict(base, step_id="s6", agent_id="KIO3", task="x", data={}), timeout)
    check("s6 wrong agent_id -> HTTP 400", code == 400)

    # secure_code_remediation: same model call as security_review, remediation result (one more review in real mode)
    s7 = dict(base, step_id="s7", capability="secure_code_remediation",
              task="Propose a secure version of the given C function.", data={"code": C_CODE, "language": "C"})
    p7, code, r7, _ = task(a.base, s7, timeout)
    err = kio1_valid(p7, code, r7)
    res = {} if err else r7.get("result") or {}
    rv = (res.get("reviews") or [{}])[0]
    fixed = (res.get("result_schema") == REMEDIATION_SCHEMA and rv.get("verdict") == "vulnerable"
             and bool((rv.get("secure_code") or "").strip()))
    if a.mode == "mock":
        check("s7 mock: secure_code_remediation -> vulnerable, CWE-120, secure_code",
              fixed and rv["findings"][0]["cwe_id"] == "CWE-120", err or "")
    else:  # the model decides: a fix, a secure verdict without code, or no usable fix
        unchanged = (res.get("result_schema") == REMEDIATION_SCHEMA and rv.get("verdict") == "secure"
                     and rv.get("secure_code") is None and bool(rv.get("note")))
        no_fix = err is None and r7["status"] == "failed" and r7["error"]["code"] == "REMEDIATION_UNAVAILABLE"
        check("s7 real: secure_code_remediation -> fix, no change, or REMEDIATION_UNAVAILABLE",
              fixed or unchanged or no_fix, err or json.dumps(r7.get("error") or rv.get("stats")))

    if a.mode == "mock":
        p8, code, r8, _ = task(a.base, dict(s7, step_id="s8", task=PY_TASK, data={}), timeout)
        err = kio1_valid(p8, code, r8)
        rv = {} if err or r8["status"] != "succeeded" else r8["result"]["reviews"][0]
        check("s8 mock: remediation of secure code -> succeeded, secure_code null, note",
              rv.get("verdict") == "secure" and "secure_code" in rv and rv["secure_code"] is None
              and bool(rv.get("note")), err or "")
        p9, code, r9, _ = task(a.base, dict(s7, step_id="s9", capability="security_review",
                                            capabilities=["security_review", "secure_code_remediation"]), timeout)
        err = kio1_valid(p9, code, r9)
        check("s9 mock: both capabilities -> one remediation result with the review fields",
              err is None and r9["status"] == "succeeded" and r9["result"]["result_schema"] == REMEDIATION_SCHEMA
              and len(r9["result"]["reviews"]) == 1 and bool(r9["result"]["reviews"][0]["findings"]), err or "")

    if a.uc2:
        body = {"model": "not-allowed", "messages": [{"role": "user", "content": "hi"}]}
        code, _ = call(a.uc2 + "/api/chat", body, {"Content-Type": "application/json"}, 30, "uc2-no-token")
        check("UC2 /api/chat without token -> 401 (or 500 if no token configured)", code in (401, 500), str(code))
        if a.uc2_token:
            auth = {"Content-Type": "application/json", "Authorization": f"Bearer {a.uc2_token}"}
            code, _ = call(a.uc2 + "/api/chat", body, auth, 30, "uc2-model-not-allowed")
            check("UC2 /api/chat model not allowed -> 400", code == 400, str(code))
            code, h = call(a.uc2 + "/health", timeout=10, name="uc2-health")
            model = (h or {}).get("models_ready", [None])[0]
            # short request with think off and a small output cap, like the UC2 runtime's calls
            short = dict(body, model=model, think=False, options={"num_predict": 32})
            code, r = call(a.uc2 + "/api/chat", short, auth, 300, "uc2-chat")
            check("UC2 /api/chat with token + allowed model -> 200", code == 200 and isinstance(r, dict), str(code))

    if a.timings:
        json.dump(TIMINGS, open(a.timings, "w"), indent=1)
    failed = [n for n, ok, _ in results if not ok]
    print(json.dumps({"checks": len(results), "passed": len(results) - len(failed), "failed": failed}))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
