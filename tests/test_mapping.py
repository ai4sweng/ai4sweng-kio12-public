"""Provisional request/response mapping (kio12/mapping.py)."""
import hashlib

import pytest

from conftest import C_VULN, PY_SAFE, payload, post
from kio12 import config as C
from kio12.backend import Generation, _mock_answer
from kio12.mapping import (SYSTEM_PROMPT, USER_PROMPTS, CodeUnit, MappingError, build_messages, build_options,
                           extract_code_units, prompt_variant)
from kio12.schemas import Kio1TaskRequest


def req(**over):
    return Kio1TaskRequest.model_validate(payload(**over))


# ---- request -> code units ------------------------------------------------------------------
def test_data_code_with_language():
    [u] = extract_code_units(req(data={"code": PY_SAFE, "language": "python"}))
    assert (u.language, u.fence, u.source) == ("Python", "python", "data.code")


def test_data_files_language_from_extension():
    units = extract_code_units(req(data={"files": [{"path": "src/a.c", "content": C_VULN},
                                                   {"path": "rtl/top.sv", "content": "module top; endmodule"}]}))
    assert [(u.language, u.fence, u.path) for u in units] == [("C", "c", "src/a.c"),
                                                             ("SystemVerilog", "systemverilog", "rtl/top.sv")]


def test_fenced_code_in_task():
    t = "Please review:\n```cpp\nint main() { return 0; }\n```\nand\n```json\n{\"a\": 1}\n```"
    [u] = extract_code_units(req(data={}, task=t))
    assert (u.language, u.fence, u.source, u.code) == ("C++", "cpp", "task", "int main() { return 0; }")


def test_dependency_results_artifact_and_fenced():
    dep = {"s3": {"files": [{"path": "app.py", "content": PY_SAFE}]},
           "s2": {"summary": "generated\n```vhdl\nentity e is end e;\n```"}}
    units = extract_code_units(req(data={}, task="Review the generated code.", dependency_results=dep))
    assert sorted((u.language, u.source.split(".")[1]) for u in units) == [("Python", "s3"), ("VHDL", "s2")]


def test_data_takes_priority_over_task():
    [u] = extract_code_units(req(data={"code": PY_SAFE, "language": "Python"}, task="```c\nint x;\n```"))
    assert u.source == "data.code"


def test_riscv_fence():
    [u] = extract_code_units(req(data={"code": "li a0, 1", "language": "RISC-V", "fence": "asm"}))
    assert (u.language, u.fence) == ("RISC-V", "asm")
    [u] = extract_code_units(req(data={"files": [{"path": "boot.S", "content": "li a0, 1"}]}))
    assert (u.language, u.fence) == ("RISC-V", "asm")
    [u] = extract_code_units(req(data={"code": "int x;", "language": "riscv"}))
    assert u.fence == "c"


def test_unsupported_language():
    with pytest.raises(MappingError) as e:
        extract_code_units(req(data={"code": "fn main() {}", "language": "Rust"}))
    assert e.value.error.code == "UNSUPPORTED_LANGUAGE"


# ---- code unit -> prompt ----------------------------------------------------------------------
def test_messages_are_v3_training_format():
    u = CodeUnit(code=C_VULN, language="C", fence="c", source="data.code")
    msgs, k = build_messages(u)
    assert k == int(hashlib.sha256(C_VULN.encode()).hexdigest(), 16) % 8 == prompt_variant(C_VULN)
    assert msgs[0] == {"role": "system", "content": SYSTEM_PROMPT}
    expected = USER_PROMPTS[k].replace("{language}", "C").replace("{fence}", "c").replace("{code}", C_VULN.rstrip("\n"))
    assert msgs[1] == {"role": "user", "content": expected}
    assert len(msgs) == 2


def test_options_match_eval_settings():
    o = build_options(1000)
    assert o == {"temperature": 1.0, "top_p": 0.95, "top_k": 64, "num_ctx": 32768, "num_predict": 24576, "seed": 0}
    assert build_options(30000)["num_predict"] == 32768 - 30000


def test_request_sent_to_backend(client, state):
    post(client, payload())
    call = state.backend.calls[-1]
    assert call["messages"][0]["content"] == SYSTEM_PROMPT
    assert call["options"]["seed"] == C.SEED and call["options"]["num_ctx"] == C.NUM_CTX


# ---- model answer -> result -------------------------------------------------------------------
def test_vulnerable_result(client):
    j = post(client, payload()).json()
    res = j["result"]
    assert res["result_schema"] == "kio12-security-review/provisional-1"
    assert res["verdict"] == "vulnerable"
    [rv] = res["reviews"]
    assert rv["format_ok"] is True and rv["verdict"] == "vulnerable"
    assert rv["findings"][0]["cwe_id"] == "CWE-120" and rv["findings"][0]["lines"] == [1, 1]
    assert rv["secure_code"] == "/* mock fix */" and "answer" not in rv and "thinking" not in rv
    assert res["model"]["name"] == "kio12-v3-gemma4-12b-ft-q4km" and res["model"]["thinking"] is True


def test_secure_result(client):
    j = post(client, payload(data={"code": PY_SAFE, "language": "Python"})).json()
    rv = j["result"]["reviews"][0]
    assert j["result"]["verdict"] == "secure" and rv["rationale"] == "Mock rationale." and rv["findings"] == []


def _script(state, gen):
    state.backend.script = lambda m, o: gen


def test_lenient_verdict_when_template_broken(client, state):
    _script(state, Generation(content="Some text\nVERDICT: VULNERABLE\nIt overflows.<turn|>", done_reason="stop"))
    j = post(client, payload()).json()
    rv = j["result"]["reviews"][0]
    assert j["status"] == "succeeded" and rv["format_ok"] is False and rv["verdict"] == "vulnerable"
    assert rv["answer"].endswith("It overflows.")  # eos marker stripped


def test_unparseable_answer_fails(client, state):
    _script(state, Generation(content="I think it is fine.", done_reason="stop"))
    assert post(client, payload()).json()["error"]["code"] == "MODEL_OUTPUT_UNPARSEABLE"


FULL_ANSWER = _mock_answer("```c\nstrcpy(buf, src);\n```")  # the mock backend's well-formed answer (strict parse OK)


def _truncated(state, client, content, prompt, out, reason="length"):
    _script(state, Generation(content=content, thinking="...", done_reason=reason, prompt_eval_count=prompt,
                              eval_count=out))
    j = post(client, payload()).json()
    assert j["status"] == "failed" and "result" not in j
    assert j["error"]["code"] == "OUTPUT_TRUNCATED" and j["error"]["retryable"] is False
    return j["error"]["message"]


def test_output_limit_without_answer_is_truncated(client, state):
    msg = _truncated(state, client, "", 900, 24576)
    assert "24576-token output limit while reasoning, before any answer" in msg


def test_cut_off_answer_with_verdict_is_not_accepted(client, state):
    msg = _truncated(state, client, "VERDICT: VULNERABLE\nFINDING 1\nCWE: CW", 6000, 24576)
    assert "output limit in the middle of its answer" in msg and "not accepted" in msg


def test_context_limit_is_truncated(client, state):
    # 10,000 prompt + 22,768 output tokens = the 32,768 context
    msg = _truncated(state, client, "VERDICT: VULNERABLE\nFIND", 10000, 22768)
    assert "32768-token context limit" in msg


def test_strictly_parseable_answer_at_limit_is_still_truncated(client, state):
    _truncated(state, client, FULL_ANSWER, 900, 24576)


def test_unknown_stop_reason_is_not_accepted(client, state):
    assert "done_reason=None" in _truncated(state, client, FULL_ANSWER, 900, 100, reason=None)


def test_complete_answer_with_stop_succeeds(client, state):
    _script(state, Generation(content=FULL_ANSWER, done_reason="stop", eval_count=100))
    j = post(client, payload()).json()
    assert j["status"] == "succeeded" and j["result"]["reviews"][0]["format_ok"] is True


def test_truncated_reply_is_stored_and_replayed(client, state):
    _truncated(state, client, "VERDICT: VULNERABLE", 900, 24576)
    state.backend.script = lambda m, o: (_ for _ in ()).throw(AssertionError("model called again"))
    j = post(client, payload()).json()
    assert j["error"]["code"] == "OUTPUT_TRUNCATED"


def test_repeat_limit_fails(client, state):
    _script(state, Generation(content="", done_reason="repeat_limit"))
    assert post(client, payload()).json()["error"]["code"] == "MODEL_REPEAT_LIMIT"


def test_thinking_included_only_when_enabled(client, state):
    state.settings.include_thinking = True
    rv = post(client, payload()).json()["result"]["reviews"][0]
    assert rv["thinking"] == "mock reasoning"


def test_no_code_and_too_many_units(client, state):
    assert post(client, payload(data={}, task="no code")).json()["error"]["code"] == "INVALID_INPUT"
    files = [{"path": f"f{i}.py", "content": PY_SAFE + f"# {i}\n"} for i in range(5)]
    j = post(client, payload(data={"files": files}, idempotency_key="m" * 64)).json()
    assert j["error"]["code"] == "INVALID_INPUT"


def test_multiple_units_overall_verdict(client):
    files = [{"path": "a.py", "content": PY_SAFE}, {"path": "b.c", "content": C_VULN}]
    res = post(client, payload(data={"files": files})).json()["result"]
    assert [r["verdict"] for r in res["reviews"]] == ["secure", "vulnerable"] and res["verdict"] == "vulnerable"


def test_prompt_too_long(client, state):
    state.backend.count_tokens = lambda msgs: 40000
    assert post(client, payload()).json()["error"]["code"] == "INPUT_TOO_LONG"


def test_response_over_1mib_fails(client, state):
    big = "x" * (1100 * 1024)
    _script(state, Generation(content=f"VERDICT: NO_VULNERABILITY_FOUND\nRATIONALE: {big}", done_reason="stop"))
    assert post(client, payload()).json()["error"]["code"] == "RESPONSE_TOO_LARGE"


# ---- secure_code_remediation ----------------------------------------------
REM = "secure_code_remediation"
REVIEW_KEYS = {"unit", "verdict", "format_ok", "findings", "secure_code", "rationale", "stats"}


def test_remediation_vulnerable_has_review_fields_and_code(client):
    j = post(client, payload(capability=REM)).json()
    res = j["result"]
    assert j["status"] == "succeeded" and res["verdict"] == "vulnerable"
    assert res["result_schema"] == "kio12-secure-code-remediation/provisional-1"
    [rv] = res["reviews"]
    assert set(rv) == REVIEW_KEYS
    assert rv["findings"][0]["cwe_id"] == "CWE-120" and rv["secure_code"] == "/* mock fix */"


def test_remediation_secure_has_null_code_and_note(client):
    j = post(client, payload(capability=REM, data={"code": PY_SAFE, "language": "Python"})).json()
    [rv] = j["result"]["reviews"]
    assert j["status"] == "succeeded" and j["result"]["verdict"] == rv["verdict"] == "secure"
    assert set(rv) == REVIEW_KEYS | {"note"} and rv["secure_code"] is None and "no change" in rv["note"]


def test_same_model_call_for_every_capability(client, state):
    for i, over in enumerate(({}, {"capability": REM}, {"capabilities": ["security_review", REM]})):
        post(client, payload(idempotency_key=str(i) * 64, **over))
    calls = [(c["messages"], c["options"]) for c in state.backend.calls]
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]


@pytest.mark.parametrize("capability", ["security_review", REM])
def test_both_capabilities_one_call_remediation_result(client, state, capability):
    j = post(client, payload(capability=capability, capabilities=["security_review", REM])).json()
    assert len(state.backend.calls) == 1
    assert j["result"]["result_schema"] == "kio12-secure-code-remediation/provisional-1"
    rv = j["result"]["reviews"][0]
    assert rv["findings"] and rv["secure_code"] == "/* mock fix */"


@pytest.mark.parametrize("content", [
    "VERDICT: VULNERABLE\nIt overflows.",                         # lenient verdict, no code block
    FULL_ANSWER.replace("/* mock fix */", "  "),                  # empty code block
    FULL_ANSWER.replace("/* mock fix */", C_VULN.rstrip("\n")),   # input returned unchanged
])
def test_remediation_without_usable_code_fails(client, state, content):
    _script(state, Generation(content=content, done_reason="stop"))
    j = post(client, payload(capability=REM)).json()
    assert j["status"] == "failed" and "result" not in j
    assert j["error"]["code"] == "REMEDIATION_UNAVAILABLE" and j["error"]["retryable"] is False
    # the same answer is still a successful security_review
    j = post(client, payload(idempotency_key="r" * 64)).json()
    assert j["status"] == "succeeded" and j["result"]["verdict"] == "vulnerable"


def test_remediation_unavailable_is_stored_and_replayed(client, state):
    _script(state, Generation(content="VERDICT: VULNERABLE", done_reason="stop"))
    first = post(client, payload(capability=REM)).json()
    assert post(client, payload(capability=REM)).json() == first and len(state.backend.calls) == 1


def test_remediation_keeps_existing_error_codes(client, state):
    _script(state, Generation(content=FULL_ANSWER, done_reason="length"))
    assert post(client, payload(capability=REM)).json()["error"]["code"] == "OUTPUT_TRUNCATED"
    _script(state, Generation(content="No idea.", done_reason="stop"))
    j = post(client, payload(capability=REM, idempotency_key="u" * 64)).json()
    assert j["error"]["code"] == "MODEL_OUTPUT_UNPARSEABLE"


def test_remediation_multiple_units(client):
    files = [{"path": "a.py", "content": PY_SAFE}, {"path": "b.c", "content": C_VULN}]
    res = post(client, payload(capability=REM, data={"files": files})).json()["result"]
    assert res["verdict"] == "vulnerable"
    assert [r["secure_code"] for r in res["reviews"]] == [None, "/* mock fix */"]
    assert ["note" in r for r in res["reviews"]] == [True, False]
