"""Provider contract and subprocess lifecycle tests."""

import asyncio
import sys
from contextlib import aclosing
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from autonomous_maintenance.providers import (
    AgentEvent,
    AgentProvider,
    AgentRequest,
    AuthenticationError,
    Completed,
    ExecutionTimeout,
    Progress,
    ProviderError,
    Usage,
)
from autonomous_maintenance.providers.codex import CodexProvider
from autonomous_maintenance.providers.mock import MockProvider


class Output(BaseModel):
    """Use a minimal response schema to test the provider boundary."""

    model_config = ConfigDict(extra="forbid")
    label: str


@pytest.fixture
def request_data(tmp_path: Path) -> AgentRequest[Output]:
    """Build a request that uses an isolated working directory."""
    return AgentRequest(
        prompt="Read the fixture label", working_directory=tmp_path, output_model=Output
    )


@pytest.fixture
def fake_cli(tmp_path: Path) -> CodexProvider:
    """Create a real child process that simulates Codex without model access."""
    cli = tmp_path / "fake-codex"
    cli.write_text(
        f"#!{sys.executable}\n"
        """import json
import os
import sys
import time
from pathlib import Path

mode = Path("mode").read_text() if Path("mode").exists() else "success"
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using API key" if mode == "api" else "Logged in using ChatGPT")
    sys.exit(0)

args = sys.argv[1:]
assert "--sandbox=read-only" in args
assert "--ask-for-approval=never" in args
assert '--config=forced_login_method="chatgpt"' in args
assert "OPENAI_API_KEY" not in os.environ and "CODEX_API_KEY" not in os.environ
assert sys.stdin.read() == "Read the fixture label"
schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
assert schema["required"] == ["label"]
Path("pid").write_text(str(os.getpid()))
print(json.dumps({"type": "turn.started"}), flush=True)
if mode == "slow":
    time.sleep(60)
if mode == "bad-jsonl":
    print("{")
if mode == "nonzero":
    sys.exit(7)
if mode != "incomplete":
    print(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 10, "output_tokens": 3, "cached_input_tokens": 2
    }}))
output = Path(args[args.index("--output-last-message") + 1])
output.write_text('{}' if mode == "bad-output" else '{"label": "maple"}')
""",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    return CodexProvider(str(cli))


async def collect(
    provider: AgentProvider, request_data: AgentRequest[Output]
) -> list[AgentEvent[Output]]:
    """Collect all events and close the generator if validation fails."""
    async with aclosing(provider.stream(request_data)) as events:
        return [event async for event in events]


def test_mock_replays_progress_and_validates(
    request_data: AgentRequest[Output],
) -> None:
    """Exercise the common provider contract using deterministic output."""
    provider = MockProvider('{"label":"maple"}', (Progress("turn.started"),))
    assert asyncio.run(collect(provider, request_data)) == [
        Progress("turn.started"),
        Completed(Output(label="maple")),
    ]


def test_codex_streams_progress_and_usage(
    fake_cli: CodexProvider,
    request_data: AgentRequest[Output],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check that streaming preserves usage and the child receives no API keys."""
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("CODEX_API_KEY", "fake")
    assert asyncio.run(collect(fake_cli, request_data)) == [
        Progress("turn.started"),
        Completed(Output(label="maple"), Usage(10, 3, 2)),
    ]


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("bad-jsonl", "invalid JSONL"),
        ("bad-output", "output validation"),
        ("incomplete", "without completing"),
        ("nonzero", "status 7"),
    ],
)
def test_codex_rejects_bad_runs(
    fake_cli: CodexProvider, request_data: AgentRequest[Output], mode: str, message: str
) -> None:
    """Ensure malformed or unsuccessful runs cannot produce a completed result."""
    (request_data.working_directory / "mode").write_text(mode)
    with pytest.raises(ProviderError, match=message):
        asyncio.run(collect(fake_cli, request_data))


def test_api_login_never_starts_inference(
    fake_cli: CodexProvider, request_data: AgentRequest[Output]
) -> None:
    """Verify that an API-key login stops before the inference subprocess starts."""
    (request_data.working_directory / "mode").write_text("api")
    with pytest.raises(AuthenticationError):
        asyncio.run(collect(fake_cli, request_data))
    assert not (request_data.working_directory / "pid").exists()


def test_timeout_stops_process(
    fake_cli: CodexProvider, request_data: AgentRequest[Output]
) -> None:
    """Verify a stalled CLI is reaped when the shared deadline expires."""
    (request_data.working_directory / "mode").write_text("slow")
    request_with_timeout = request_data.model_copy(update={"timeout_seconds": 1})
    with pytest.raises(ExecutionTimeout):
        asyncio.run(collect(fake_cli, request_with_timeout))
    assert_process_stopped(request_data.working_directory)


def test_cancel_stops_process(
    fake_cli: CodexProvider, request_data: AgentRequest[Output]
) -> None:
    """Verify task cancellation propagates after the subprocess is reaped."""
    (request_data.working_directory / "mode").write_text("slow")

    async def cancel_after_progress() -> None:
        """Cancel while the provider waits for its next event."""
        async with aclosing(fake_cli.stream(request_data)) as events:
            assert await anext(events) == Progress("turn.started")
            pending = asyncio.create_task(anext(events))
            await asyncio.sleep(0)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending

    asyncio.run(cancel_after_progress())
    assert_process_stopped(request_data.working_directory)


def test_close_stops_process(
    fake_cli: CodexProvider, request_data: AgentRequest[Output]
) -> None:
    """Verify consumers can stop reading before a run completes."""
    (request_data.working_directory / "mode").write_text("slow")

    async def close_after_progress() -> None:
        """Leave the stream early so aclosing triggers subprocess cleanup."""
        async with aclosing(fake_cli.stream(request_data)) as events:
            assert await anext(events) == Progress("turn.started")

    asyncio.run(close_after_progress())
    assert_process_stopped(request_data.working_directory)


def assert_process_stopped(directory: Path) -> None:
    """Check that the fake CLI PID is gone after cleanup returns."""
    import os

    pid = int((directory / "pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
