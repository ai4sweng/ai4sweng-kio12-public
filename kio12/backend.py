"""Model backends: Ollama (inside the container) and a mock for tests.

One asyncio.Semaphore(1) guards the GPU for both POST /tasks and the UC2 pass-through, because
there is a single GPU: requests run one at a time.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from .config import Settings


class ModelUnavailable(Exception):
    """Backend unreachable or answered with an error (retryable)."""


class ModelTimeout(Exception):
    """No answer within the time left before deadline_at."""


@dataclass
class Generation:
    content: str
    thinking: str = ""
    done_reason: Optional[str] = None
    prompt_eval_count: Optional[int] = None
    eval_count: Optional[int] = None
    duration_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


class GpuLock:
    """Process-wide lock; waiting for it counts against the caller's deadline."""

    def __init__(self) -> None:
        self._sem = asyncio.Semaphore(1)

    async def acquire(self, timeout: Optional[float]) -> None:
        if timeout is None:
            await self._sem.acquire()
            return
        if timeout <= 0:
            raise ModelTimeout("deadline reached while waiting for the GPU")
        try:
            await asyncio.wait_for(self._sem.acquire(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise ModelTimeout("deadline reached while waiting for the GPU") from exc

    def release(self) -> None:
        self._sem.release()


# --------------------------------------------------------------------------- #
# Prompt token counting
# --------------------------------------------------------------------------- #
class HFTokenCounter:
    """Counts prompt tokens with Google's tokenizer and chat template, thinking enabled."""

    def __init__(self, tokenizer_dir: str) -> None:
        from transformers import AutoTokenizer  # heavy import, only when the real backend is used

        self.tok = AutoTokenizer.from_pretrained(tokenizer_dir)

    def __call__(self, messages: list[dict[str, str]]) -> int:
        text = self.tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True,
                                            enable_thinking=True)
        return len(self.tok(text, add_special_tokens=False)["input_ids"])


def approx_token_counter(messages: list[dict[str, str]]) -> int:
    """Mock backend only: about 4 characters per token. Never used with the real model."""
    return sum(len(m["content"]) for m in messages) // 4 + 16


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #
class OllamaBackend:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.lock = GpuLock()
        self.count_tokens: Callable[[list[dict[str, str]]], int] = HFTokenCounter(settings.tokenizer_dir)

    async def ready(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{self.s.ollama_url}/api/tags")
        names = {m["name"] for m in r.json().get("models", [])}
        names |= {n.split(":")[0] for n in names}
        return {"ok": self.s.model_name in names, "models": sorted(n for n in names if ":" not in n)}

    async def generate(self, messages: list[dict[str, str]], options: dict[str, Any], timeout: float) -> Generation:
        body = {"model": self.s.model_name, "messages": messages, "think": True, "stream": False,
                "options": options, "keep_alive": -1}
        started = time.monotonic()
        await self.lock.acquire(timeout)
        try:
            left = timeout - (time.monotonic() - started)
            if left <= 0:
                raise ModelTimeout("deadline reached while waiting for the GPU")
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(left, connect=5)) as c:
                    # hard wall-clock bound: httpx timeouts are per phase, not total
                    r = await asyncio.wait_for(c.post(f"{self.s.ollama_url}/api/chat", json=body), timeout=left)
            except (httpx.TimeoutException, asyncio.TimeoutError) as exc:
                raise ModelTimeout("model did not finish before deadline_at") from exc
            except httpx.HTTPError as exc:
                raise ModelUnavailable(f"ollama unreachable: {type(exc).__name__}") from exc
        finally:
            self.lock.release()
        if r.status_code >= 400:
            text = r.text[:300]
            if "repeat limit" in text:
                # Ollama aborted a model that repeats one token; this is a model answer.
                return Generation(content="", done_reason="repeat_limit",
                                  duration_ms=int((time.monotonic() - started) * 1000))
            raise ModelUnavailable(f"ollama {r.status_code}: {text}")
        data = r.json()
        msg = data.get("message") or {}
        return Generation(content=msg.get("content") or "", thinking=msg.get("thinking") or "",
                          done_reason=data.get("done_reason"), prompt_eval_count=data.get("prompt_eval_count"),
                          eval_count=data.get("eval_count"),
                          duration_ms=int((time.monotonic() - started) * 1000), raw=data)

    async def chat_passthrough(self, body: dict[str, Any]) -> tuple[int, Any]:
        """Forward unchanged (stream forced false), return Ollama's JSON + status."""
        await self.lock.acquire(None)
        try:
            try:
                async with httpx.AsyncClient(timeout=self.s.upstream_timeout_s) as c:
                    r = await c.post(f"{self.s.ollama_url}/api/chat", json=body)
            except httpx.TimeoutException as exc:
                raise ModelTimeout("ollama timeout") from exc
            except httpx.HTTPError as exc:
                raise ModelUnavailable(f"ollama unreachable: {exc}") from exc
        finally:
            self.lock.release()
        try:
            return r.status_code, r.json()
        except json.JSONDecodeError:
            return r.status_code, {"error": r.text[:300]}


class MockBackend:
    """Deterministic stand-in for tests and plumbing checks (no model, no GPU).

    The answer is chosen from the code in the user message: code containing "strcpy(" or "eval(" gets a
    VULNERABLE answer in the v3 template, anything else NO_VULNERABILITY_FOUND. Tests replace `script`
    to return any Generation they need.
    """

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.lock = GpuLock()
        self.count_tokens: Callable[[list[dict[str, str]]], int] = approx_token_counter
        self.calls: list[dict[str, Any]] = []
        self.script: Optional[Callable[[list[dict[str, str]], dict[str, Any]], Generation]] = None
        self.delay_s = settings.mock_delay_s
        self.passthrough_reply: tuple[int, Any] = (200, {"model": settings.model_name, "done": True,
                                                         "message": {"role": "assistant", "content": "{}"}})

    async def ready(self) -> dict[str, Any]:
        return {"ok": True, "models": [self.s.model_name], "mock": True}

    async def generate(self, messages: list[dict[str, str]], options: dict[str, Any], timeout: float) -> Generation:
        started = time.monotonic()
        await self.lock.acquire(timeout)
        try:
            self.calls.append({"messages": messages, "options": options, "timeout": timeout})
            if self.delay_s:
                left = timeout - (time.monotonic() - started)
                if self.delay_s >= left:
                    await asyncio.sleep(max(left, 0))
                    raise ModelTimeout("model did not finish before deadline_at")
                await asyncio.sleep(self.delay_s)
            if self.script is not None:
                gen = self.script(messages, options)
            else:
                gen = Generation(content=_mock_answer(messages[-1]["content"]), thinking="mock reasoning",
                                 done_reason="stop", prompt_eval_count=self.count_tokens(messages), eval_count=42)
        finally:
            self.lock.release()
        gen.duration_ms = int((time.monotonic() - started) * 1000)
        return gen

    async def chat_passthrough(self, body: dict[str, Any]) -> tuple[int, Any]:
        self.calls.append({"passthrough": body})
        return self.passthrough_reply


def _mock_answer(user_text: str) -> str:
    if "strcpy(" in user_text or "eval(" in user_text:
        return ("VERDICT: VULNERABLE\nFINDING 1\nCWE: CWE-120 (Buffer Copy without Checking Size of Input "
                "('Classic Buffer Overflow'))\nLINES: 1-1\nSEVERITY: High\nEXPLANATION: Mock finding.\n"
                "SECURE_CODE:\n```c\n/* mock fix */\n```")
    return "VERDICT: NO_VULNERABILITY_FOUND\nRATIONALE: Mock rationale."


def make_backend(settings: Settings):
    return MockBackend(settings) if settings.backend == "mock" else OllamaBackend(settings)
