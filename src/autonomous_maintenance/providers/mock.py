"""A deterministic provider for local workflow development."""

from collections.abc import AsyncGenerator

from pydantic import BaseModel, ValidationError

from autonomous_maintenance.providers import (
    AgentEvent,
    AgentRequest,
    Completed,
    Progress,
    ProviderError,
)


class MockProvider:
    """Replay a predictable response while enforcing the request schema."""

    def __init__(self, output_json: str, progress: tuple[Progress, ...] = ()) -> None:
        """Keep canned data in wire format so tests exercise runtime validation."""
        self._output_json = output_json
        self._progress = progress

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Replay the configured events before validating the canned response."""
        for event in self._progress:
            yield event
        try:
            output = request.output_model.model_validate_json(self._output_json)
        except ValidationError:
            raise ProviderError("Mock response failed output validation") from None
        yield Completed(output)
