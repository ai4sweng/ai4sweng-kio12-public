"""
############################################################################################################
#  PROVISIONAL MAPPING  -  KIO1 task  ->  v3 model input  ->  KIO1 result
#
#  KIO1's contract does not define the input `data` schema or the `result` object for any capability
#  ("Agree each capability's input/output schema before integration", kio1.orchestrator
#  docs/workflow-contract.md:28). Everything in this module is OUR PROPOSAL until KIO1 agrees
#  on a schema. It is the only place that has to change when that happens: `provisional_review()` is the
#  single entry point; the helpers below exist only for it. The assumptions are listed in
#  README.md ("Input and output mapping").
#
#  Fixed (not provisional): the prompt is the v3 training format (system prompt + one of the 8 neutral
#  user prompts + fenced code, prompt_v3.json), and the answer is read with the strict parser parse() of
#  p7_parse.py plus a lenient reading of the VERDICT line.
############################################################################################################
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as C
from .backend import Generation, ModelTimeout, ModelUnavailable
from .p7_parse import parse as p7_parse
from .schemas import Kio1TaskError, Kio1TaskRequest

RESULT_SCHEMA = "kio12-security-review/provisional-1"
# KIO1 can call both. Same model call, prompt and settings; only the result differs.
REMEDIATION = "secure_code_remediation"
REMEDIATION_RESULT_SCHEMA = "kio12-secure-code-remediation/provisional-1"
NO_CHANGE_NOTE = "No vulnerability was found, so no change is proposed."
SUPPORTED_CAPABILITIES = frozenset({"security_review", REMEDIATION})

_PROMPT = json.loads((Path(__file__).with_name("prompt_v3.json")).read_text(encoding="utf-8"))
SYSTEM_PROMPT: str = _PROMPT["system_prompt"]
USER_PROMPTS: list[str] = _PROMPT["user_prompts"]

# The 8 languages of the v3 dataset (see the system prompt) and their fences (prompt_v3.json
# fence_by_language). RISC-V uses "c" or "asm" per sample.
_FENCE = {k: v for k, v in _PROMPT["fence_by_language"].items() if k != "RISC-V"}
_ALIASES = {
    "python": "Python", "py": "Python", "python3": "Python",
    "c": "C", "h": "C",
    "c++": "C++", "cpp": "C++", "cxx": "C++", "cc": "C++", "hpp": "C++",
    "systemc": "SystemC",
    "verilog": "Verilog", "v": "Verilog",
    "systemverilog": "SystemVerilog", "sv": "SystemVerilog", "svh": "SystemVerilog",
    "vhdl": "VHDL", "vhd": "VHDL",
    "risc-v": "RISC-V", "riscv": "RISC-V", "asm": "RISC-V", "s": "RISC-V",
}
_EXT = {
    ".py": "Python", ".c": "C", ".h": "C",
    ".cpp": "C++", ".cc": "C++", ".cxx": "C++", ".hpp": "C++", ".hh": "C++", ".hxx": "C++",
    ".v": "Verilog", ".vh": "Verilog", ".sv": "SystemVerilog", ".svh": "SystemVerilog",
    ".vhd": "VHDL", ".vhdl": "VHDL", ".s": "RISC-V", ".S": "RISC-V",
}
_FENCED = re.compile(r"```([\w+#.-]*)[ \t]*\n(.*?)\n?```", re.S)
_LENIENT = re.compile(r"(?m)^\s*VERDICT:\s*(VULNERABLE|NO_VULNERABILITY_FOUND)\b")


@dataclass
class CodeUnit:
    code: str
    language: str        # one of the 8 dataset languages
    fence: str
    source: str          # where it came from, e.g. "data.code", "data.files[1]", "task", "dependency_results.s3"
    path: Optional[str] = None


class MappingError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.error = Kio1TaskError(code=code, message=message, retryable=retryable)


# --------------------------------------------------------------------------- #
# Request -> code units
# --------------------------------------------------------------------------- #
def _resolve_language(language: Any, fence_info: Optional[str], path: Optional[str],
                      fence_hint: Any = None) -> tuple[str, str]:
    lang = None
    for cand in (language, fence_info):
        if isinstance(cand, str) and cand.strip():
            key = cand.strip().lower()
            lang = _ALIASES.get(key) or next((k for k in _FENCE if k.lower() == key), None)
            if lang is None and key in ("risc-v", "riscv"):
                lang = "RISC-V"
            if lang:
                break
            if cand is language:  # an explicit but unknown language is an error, not a fallback
                raise MappingError("UNSUPPORTED_LANGUAGE",
                                   f"Language '{cand}' is not one of the 8 languages KIO12 v3 was trained on.")
    if lang is None and path:
        suffix = Path(path).suffix
        lang = _EXT.get(suffix) or _EXT.get(suffix.lower())
    if lang is None:
        raise MappingError("UNSUPPORTED_LANGUAGE",
                           "Could not determine the code language; give data.language (Python, C, C++, SystemC, "
                           "Verilog, SystemVerilog, VHDL or RISC-V).")
    if lang == "RISC-V":
        hint = fence_hint if isinstance(fence_hint, str) and fence_hint else (fence_info or "")
        is_asm = hint.strip().lower() in ("asm", "s") or (path or "").endswith((".s", ".S"))
        return lang, "asm" if is_asm else "c"
    return lang, _FENCE[lang]


def _unit(code: Any, language: Any, path: Any, source: str, fence_info: Optional[str] = None,
          fence_hint: Any = None) -> Optional[CodeUnit]:
    if not isinstance(code, str) or not code.strip():
        return None
    path = path if isinstance(path, str) and path else None
    lang, fence = _resolve_language(language, fence_info, path, fence_hint)
    return CodeUnit(code=code, language=lang, fence=fence, source=source, path=path)


def _fenced_units(text: str, source: str) -> list[CodeUnit]:
    out = []
    for info, body in _FENCED.findall(text):
        try:  # fenced blocks without a recognisable language (```json, ```text, ```) are not code to review
            u = _unit(body, None, None, source, fence_info=info or None)
        except MappingError:
            continue
        if u:
            out.append(u)
    return out


def _walk_dependencies(obj: Any, source: str, depth: int = 0) -> list[CodeUnit]:
    if depth > 6:
        return []
    if isinstance(obj, str):
        return _fenced_units(obj, source)
    if isinstance(obj, list):
        return [u for i, v in enumerate(obj) for u in _walk_dependencies(v, f"{source}[{i}]", depth + 1)]
    if isinstance(obj, dict):
        for key in ("content", "code"):
            if isinstance(obj.get(key), str) and (obj.get("path") or obj.get("language") or obj.get("filename")):
                u = _unit(obj[key], obj.get("language"), obj.get("path") or obj.get("filename"), source,
                          fence_hint=obj.get("fence"))
                return [u] if u else []
        return [u for k, v in obj.items() for u in _walk_dependencies(v, f"{source}.{k}", depth + 1)]
    return []


def extract_code_units(req: Kio1TaskRequest) -> list[CodeUnit]:
    """Priority: data.code > data.files > fenced code in task > code found in dependency_results."""
    d = req.data or {}
    units: list[CodeUnit] = []
    if isinstance(d.get("code"), str):
        u = _unit(d["code"], d.get("language"), d.get("path"), "data.code", fence_hint=d.get("fence"))
        units = [u] if u else []
    elif isinstance(d.get("files"), list):
        for i, f in enumerate(d["files"]):
            if not isinstance(f, dict):
                raise MappingError("INVALID_INPUT", f"data.files[{i}] must be an object with path/content.")
            u = _unit(f.get("content"), f.get("language"), f.get("path"), f"data.files[{i}]",
                      fence_hint=f.get("fence"))
            if u:
                units.append(u)
    if not units:
        units = _fenced_units(req.task, "task")
    if not units:
        units = _walk_dependencies(req.dependency_results, "dependency_results")
    return units


# --------------------------------------------------------------------------- #
# Code unit -> messages + options (v3 training format)
# --------------------------------------------------------------------------- #
def prompt_variant(code: str) -> int:
    """Pick one of the 8 user prompts by the sha256 of the code: the same code always gets the same prompt."""
    return int(hashlib.sha256(code.encode()).hexdigest(), 16) % len(USER_PROMPTS)


def build_messages(unit: CodeUnit, variant: Optional[int] = None) -> tuple[list[dict[str, str]], int]:
    k = prompt_variant(unit.code) if variant is None else variant
    user = (USER_PROMPTS[k].replace("{language}", unit.language).replace("{fence}", unit.fence)
            .replace("{code}", unit.code.rstrip("\n")))
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}], k


def build_options(prompt_tokens: int) -> dict[str, Any]:
    num_predict = max(1, min(C.MAX_OUTPUT_TOKENS, C.NUM_CTX - prompt_tokens))
    return dict(C.SAMPLING, num_ctx=C.NUM_CTX, num_predict=num_predict, seed=C.SEED)


# --------------------------------------------------------------------------- #
# Model answer -> review
# --------------------------------------------------------------------------- #
def _final_answer(content: str) -> str:
    for tok in ("<turn|>", "<eos>"):  # Gemma end markers
        content = content.replace(tok, "")
    return content.strip()


def _truncation_message(gen: Generation, unit: CodeUnit, answer: str, stats: dict[str, Any]) -> str:
    out, prompt = stats["output_tokens"], stats["prompt_tokens"]
    if gen.done_reason == "length":
        limit = (f"the {C.NUM_CTX}-token context limit" if out is not None and prompt is not None
                 and prompt + out >= C.NUM_CTX else f"the {C.MAX_OUTPUT_TOKENS}-token output limit")
    else:
        limit = f"an unexpected stop (done_reason={gen.done_reason!r})"
    where = "in the middle of its answer" if answer else "while reasoning, before any answer"
    return (f"{unit.source}: the model stopped at {limit} {where} ({prompt} prompt + {out} output tokens). "
            "The answer is incomplete and was not accepted.")


def map_answer(gen: Generation, unit: CodeUnit, variant: int, prompt_tokens: int,
               include_thinking: bool) -> dict[str, Any]:
    answer = _final_answer(gen.content)
    stats = {"prompt_tokens": gen.prompt_eval_count if gen.prompt_eval_count is not None else prompt_tokens,
             "prompt_tokens_counted": prompt_tokens, "output_tokens": gen.eval_count,
             "done_reason": gen.done_reason, "duration_ms": gen.duration_ms, "prompt_variant": variant}
    if gen.done_reason == "repeat_limit":
        raise MappingError("MODEL_REPEAT_LIMIT", f"{unit.source}: the model repeated itself and Ollama aborted it.")
    if gen.done_reason != "stop":
        # An answer cut off by the output or context limit is never accepted, even
        # if a VERDICT line was already written. The KIO1 contract has no status for an interrupted task (only
        # succeeded|failed; workflow-contract.md:35-51, planner.py:329), so it is a failed task. Not retryable:
        # the same input with the same seed and settings gives the same output.
        raise MappingError("OUTPUT_TRUNCATED", _truncation_message(gen, unit, answer, stats))
    if not answer:
        raise MappingError("MODEL_OUTPUT_UNPARSEABLE", f"{unit.source}: the model gave no answer text.")
    try:
        parsed = p7_parse(answer)
    except Exception:  # noqa: BLE001 - parse() raises ValueError on any format deviation
        parsed = None
    m = _LENIENT.search(answer)
    lenient = None if not m else ("vulnerable" if m.group(1) == "VULNERABLE" else "secure")
    if parsed is None and lenient is None:
        raise MappingError("MODEL_OUTPUT_UNPARSEABLE", f"{unit.source}: the answer has no VERDICT line.")
    review: dict[str, Any] = {
        "unit": {"source": unit.source, "path": unit.path, "language": unit.language,
                 "code_sha256": hashlib.sha256(unit.code.encode()).hexdigest()},
        "verdict": parsed["verdict"] if parsed else lenient,
        "format_ok": parsed is not None,
        "findings": [{k: f[k] for k in ("cwe_id", "cwe_name", "lines", "severity", "explanation")}
                     for f in (parsed or {}).get("findings", [])],
        "secure_code": (parsed or {}).get("code"),
        "rationale": (parsed or {}).get("rationale"),
        "stats": stats,
    }
    if parsed is None:
        review["answer"] = answer  # only when the strict template was not followed
    if include_thinking:
        review["thinking"] = gen.thinking
    return review


def to_remediation(review: dict[str, Any], unit: CodeUnit) -> dict[str, Any]:
    """secure_code_remediation view of one review: secure -> note; vulnerable -> the model's code is required."""
    if review["verdict"] == "secure":
        return dict(review, secure_code=None, note=NO_CHANGE_NOTE)
    code = review["secure_code"]
    # Not usable: missing (e.g. the strict template was not followed), blank, or the input returned unchanged.
    if not code or not code.strip() or code.strip() == unit.code.strip():
        raise MappingError("REMEDIATION_UNAVAILABLE",
                           f"{unit.source}: the verdict is vulnerable, but the model's answer has no usable corrected "
                           "code, so no fix is returned.")
    return review


# --------------------------------------------------------------------------- #
# THE PROVISIONAL FUNCTION
# --------------------------------------------------------------------------- #
async def provisional_review(req: Kio1TaskRequest, backend: Any, settings: C.Settings,
                             seconds_left: Callable[[], float]) -> tuple[Optional[dict[str, Any]],
                                                                         Optional[Kio1TaskError]]:
    """Map one KIO1 security_review / secure_code_remediation task to v3 model calls and the result object.

    One model call per code unit in every case. If remediation is requested, alone or together with
    security_review, the remediation result is returned; it also contains the review fields.
    Returns (result, None) for "succeeded" or (None, error) for "failed".
    """
    remediation = REMEDIATION in req.resolved_capabilities()
    try:
        units = extract_code_units(req)
        if not units:
            raise MappingError("INVALID_INPUT",
                               "No code found. Give data.code (+ data.language), data.files, a fenced code block "
                               "in task, or code in dependency_results.")
        if len(units) > settings.max_code_units:
            raise MappingError("INVALID_INPUT",
                               f"{len(units)} code units; at most {settings.max_code_units} per task.")
        reviews = []
        for unit in units:
            messages, variant = build_messages(unit)
            prompt_tokens = backend.count_tokens(messages)
            if prompt_tokens >= C.NUM_CTX:
                raise MappingError("INPUT_TOO_LONG",
                                   f"{unit.source}: prompt is {prompt_tokens} tokens; the context is {C.NUM_CTX}.")
            left = seconds_left() - settings.deadline_margin_s
            if left <= 0:
                raise MappingError("DEADLINE_EXCEEDED", f"Task exceeded deadline_at before reviewing {unit.source}.",
                                   retryable=True)
            gen = await backend.generate(messages, build_options(prompt_tokens), timeout=left)
            review = map_answer(gen, unit, variant, prompt_tokens, settings.include_thinking)
            reviews.append(to_remediation(review, unit) if remediation else review)
    except MappingError as exc:
        return None, exc.error
    except ModelTimeout as exc:
        return None, Kio1TaskError(code="DEADLINE_EXCEEDED", message=f"Task exceeded deadline_at: {exc}",
                                   retryable=True)
    except ModelUnavailable as exc:
        return None, Kio1TaskError(code="MODEL_UNAVAILABLE", message=str(exc)[:300], retryable=True)

    result = {
        "result_schema": REMEDIATION_RESULT_SCHEMA if remediation else RESULT_SCHEMA,
        "verdict": "vulnerable" if any(r["verdict"] == "vulnerable" for r in reviews) else "secure",
        "reviews": reviews,
        "model": {"name": settings.model_name, "variant": settings.variant, "gguf_sha256": settings.gguf_sha256,
                  "thinking": C.THINK, "sampling": C.SAMPLING, "seed": C.SEED, "num_ctx": C.NUM_CTX,
                  "max_output_tokens": C.MAX_OUTPUT_TOKENS, "backend": settings.backend},
    }
    return result, None
