"""KIO1 contract v1 request/response models.

Adapted from AI4SWENG-KIO3 (branch feat/kio1-integration, commit f6ea34a)
src/features/kio1_task/schemas.py:7-95. Changes: KIO3's capability allow-list lives in mapping.py here.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SUPPORTED_SCHEMA_VERSION = "1.0"          # workflow-contract.md:25; KIO3 schemas.py:7
MAX_PAYLOAD_BYTES = 1024 * 1024           # workflow-contract.md:31; KIO3 schemas.py:8

CORRELATION_FIELDS = (                    # workflow-contract.md:35; KIO3 schemas.py:10-16
    "schema_version",
    "workflow_id",
    "step_id",
    "agent_id",
    "idempotency_key",
)


class Kio1TaskRequest(BaseModel):
    """Incoming synchronous task request defined by KIO Agent Contract v1 (KIO3 schemas.py:34-73)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str
    workflow_id: str = Field(min_length=1, max_length=128)
    step_id: str = Field(min_length=1, max_length=128)
    agent_id: str = Field(min_length=1, max_length=64)
    capability: str = Field(min_length=1, max_length=128)
    capabilities: list[str] | None = None
    task: str = Field(min_length=1, max_length=16000)
    data: dict[str, Any] = Field(default_factory=dict)
    dependency_results: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=1, max_length=128)
    deadline_at: str = Field(min_length=1)

    def resolved_capabilities(self) -> list[str]:
        return list(self.capabilities) if self.capabilities is not None else [self.capability]

    def semantic_hash(self) -> str:
        """Hash semantic task inputs excluding the changing deadline_at (workflow-contract.md:53)."""
        semantic_inputs: dict[str, Any] = {
            "workflow_id": self.workflow_id,
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "capability": self.capability,
            "task": self.task,
            "data": self.data,
            "dependency_results": self.dependency_results,
        }
        if self.capabilities is not None:
            semantic_inputs["capabilities"] = self.capabilities
        encoded = json.dumps(semantic_inputs, sort_keys=True, allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


class Kio1TaskError(BaseModel):
    code: str
    message: str
    retryable: bool


class Kio1TaskResponse(BaseModel):
    """Synchronous terminal task response (workflow-contract.md:35-49; KIO3 schemas.py:82-95)."""

    schema_version: str
    workflow_id: str
    step_id: str
    agent_id: str
    idempotency_key: str
    status: Literal["succeeded", "failed"]
    result: dict[str, Any] | None = None
    error: Kio1TaskError | None = None

    def to_contract_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)
