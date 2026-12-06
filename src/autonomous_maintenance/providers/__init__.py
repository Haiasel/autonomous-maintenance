"""Interfaces for running agents independently of workflow policy."""

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from autonomous_maintenance.domain import NonEmptyText


class WorkspaceAccess(StrEnum):
    """Describe the filesystem access an agent request needs."""

    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"


class AgentRequest[Output: BaseModel](BaseModel):
    """Describe one execution and the model used to validate its output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt: NonEmptyText
    working_directory: Path
    output_model: type[Output]
    workspace_access: WorkspaceAccess = WorkspaceAccess.READ_ONLY
    timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)


@dataclass(frozen=True)
class Progress:
    """Signal progress without forwarding raw provider payloads."""

    kind: str


@dataclass(frozen=True)
class Usage:
    """Report token counts when the provider supplies them."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int | None = None


@dataclass(frozen=True)
class Completed[Output: BaseModel]:
    """Deliver the validated response at the end of the stream."""

    output: Output
    usage: Usage | None = None


type AgentEvent[Output: BaseModel] = Progress | Completed[Output]


class ProviderError(RuntimeError):
    """The provider could not produce a validated result."""


class AuthenticationError(ProviderError):
    """ChatGPT authentication was unavailable."""


class ExecutionTimeout(ProviderError):
    """The execution exceeded its deadline."""


class AgentProvider(Protocol):
    """Describe the method a provider must implement for callers to use it."""

    def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Yield progress and one final result. Use aclosing for early exit."""
        ...
