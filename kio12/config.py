"""Service configuration. The model/serving values are those the model was evaluated with.

The only switch between Q4_K_M and Q8_0 is KIO12_MODEL_VARIANT (one value, "q4km" or "q8").
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# Model variants (GGUF files, provided separately)
# --------------------------------------------------------------------------- #
VARIANTS: dict[str, dict[str, str]] = {
    "q4km": {
        "model_name": "kio12-v3-gemma4-12b-ft-q4km",
        "gguf_file": "kio12-v3-gemma4-12b-ft-plain-e3-Q4_K_M.gguf",
        "gguf_sha256": "16887038c42974ed5d9c7e9eb90899fc4aeaf04b1dbf20f84f117a7c3f40d222",
    },
    "q8": {
        "model_name": "kio12-v3-gemma4-12b-ft-q8",
        "gguf_file": "kio12-v3-gemma4-12b-ft-plain-e3-Q8_0.gguf",
        "gguf_sha256": "95955d663f7cedc682fbc4ac1549c632716f54b9234e1b2acf86496daccd52bc",
    },
}

# --------------------------------------------------------------------------- #
# Generation settings for POST /tasks (thinking on)
# --------------------------------------------------------------------------- #
# Sampling: the values recommended for Gemma 4; same as MODELFILE_LINES below.
SAMPLING = {"temperature": 1.0, "top_p": 0.95, "top_k": 64}
# Fixed seed, as in our evaluation.
SEED = 0
# Context: 32,768 tokens.
NUM_CTX = 32768
# Thinking-on output limit: 24,576 tokens.
MAX_OUTPUT_TOKENS = 24576
# Per-request limit = min(24,576, 32,768 - prompt tokens).
# Prompt tokens are counted with Google's tokenizer + chat template, enable_thinking=True.
THINK = True
# The fine-tuned model is not used with thinking off.

# Modelfile lines (besides FROM) of both variants.
MODELFILE_LINES = [
    "RENDERER gemma4",
    "PARSER gemma4",
    "PARAMETER num_ctx 32768",
    "PARAMETER temperature 1.0",
    "PARAMETER top_p 0.95",
    "PARAMETER top_k 64",
    "PARAMETER stop <turn|>",
]


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    """Runtime settings from environment variables (see .env.example)."""

    variant: str = field(default_factory=lambda: os.getenv("KIO12_MODEL_VARIANT", "q4km"))
    backend: str = field(default_factory=lambda: os.getenv("KIO12_BACKEND", "ollama"))  # ollama | mock
    agent_id: str = "KIO12"
    ollama_url: str = field(default_factory=lambda: os.getenv("KIO12_OLLAMA_URL", "http://127.0.0.1:11444").rstrip("/"))
    tokenizer_dir: str = field(default_factory=lambda: os.getenv("KIO12_TOKENIZER_DIR", "/tokenizer"))
    state_db: str = field(default_factory=lambda: os.getenv("KIO12_STATE_DB", "/state/kio12_tasks.sqlite3"))
    # Optional Bearer token KIO1 sends when agents.json has "token_env" (workflow-contract.md:55).
    kio1_token: str = field(default_factory=lambda: os.getenv("KIO12_KIO1_TOKEN", ""))
    # Safety margin so a terminal response reaches KIO1 before its own deadline (seconds).
    deadline_margin_s: float = field(default_factory=lambda: float(os.getenv("KIO12_DEADLINE_MARGIN_S", "2")))
    # Provisional mapping limits (see mapping.py).
    max_code_units: int = field(default_factory=lambda: int(os.getenv("KIO12_MAX_CODE_UNITS", "4")))
    include_thinking: bool = field(default_factory=lambda: _env_bool("KIO12_INCLUDE_THINKING", False))
    # UC2 pass-through.
    gateway_token: str = field(default_factory=lambda: os.getenv("KIO12_GATEWAY_TOKEN", ""))
    extra_allowed_models: str = field(default_factory=lambda: os.getenv("KIO12_ALLOWED_MODELS", ""))
    upstream_timeout_s: float = field(default_factory=lambda: float(os.getenv("KIO12_UPSTREAM_TIMEOUT_S", "120")))
    # The UC2 routes also answer under this prefix (for a reverse proxy).
    path_prefix: str = field(default_factory=lambda: os.getenv("KIO12_PATH_PREFIX", "/ai4sweng/kio12").rstrip("/"))
    # Mock backend (tests): delay in seconds per model call.
    mock_delay_s: float = field(default_factory=lambda: float(os.getenv("KIO12_MOCK_DELAY_S", "0")))

    def __post_init__(self) -> None:
        if self.variant not in VARIANTS:
            raise ValueError(f"KIO12_MODEL_VARIANT must be one of {sorted(VARIANTS)}, got {self.variant!r}")
        if self.backend not in {"ollama", "mock"}:
            raise ValueError("KIO12_BACKEND must be 'ollama' or 'mock'")

    @property
    def model_name(self) -> str:
        return VARIANTS[self.variant]["model_name"]

    @property
    def gguf_sha256(self) -> str:
        return VARIANTS[self.variant]["gguf_sha256"]

    @property
    def gguf_file(self) -> str:
        return VARIANTS[self.variant]["gguf_file"]

    @property
    def allowed_models(self) -> set[str]:
        extra = {m.strip() for m in self.extra_allowed_models.split(",") if m.strip()}
        return {self.model_name} | extra
