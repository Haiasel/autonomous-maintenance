"""Read-only adapter for the non-interactive Codex CLI."""

import asyncio
import json
import os
import signal
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from pydantic import BaseModel, ValidationError

from autonomous_maintenance.providers import (
    AgentEvent,
    AgentRequest,
    AuthenticationError,
    Completed,
    ExecutionTimeout,
    Progress,
    ProviderError,
    Usage,
    WorkspaceAccess,
)
from autonomous_maintenance.worktrees import WorktreeSpec

_OUTPUT_LIMIT = 1024 * 1024
# Keep the environment needed to locate Codex and reuse its local login.
_ENV_KEYS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "TMPDIR",
    "TEMP",
    "TMP",
    "CODEX_HOME",
)
_PROGRESS_KINDS = frozenset(
    {"thread.started", "turn.started", "item.started", "item.updated", "item.completed"}
)


class CodexProvider:
    """Translate a provider request into one read-only Codex CLI run."""

    def __init__(
        self, executable: str = "codex", *, worktree: WorktreeSpec | None = None
    ) -> None:
        """Allow tests to substitute a fake executable."""
        self._executable = executable
        self._worktree = worktree

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Stream progress and return a validated result under one deadline."""
        cwd = request.working_directory.resolve()
        sandbox = "--sandbox=read-only"
        workspace_settings: tuple[str, ...] = ()
        if request.workspace_access != WorkspaceAccess.READ_ONLY:
            if self._worktree is None or cwd != self._worktree.path:
                raise ProviderError(
                    "Codex requires an approved worktree for write requests (default is read-only)"
                )
            self._worktree.verify()
            sandbox = "--sandbox=workspace-write"
            # Limit writes to the registered workspace and disable sandbox networking.
            workspace_settings = (
                "--config=sandbox_workspace_write.network_access=false",
                "--config=sandbox_workspace_write.exclude_slash_tmp=true",
                "--config=sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "--config=sandbox_workspace_write.writable_roots=[]",
            )
        # Authentication and execution share the same time budget.
        deadline = asyncio.get_running_loop().time() + request.timeout_seconds
        try:
            await self._check_login(cwd, deadline)
            with TemporaryDirectory(prefix="automaintainer-") as directory:
                temp = Path(directory).resolve()
                schema = temp / "schema.json"
                result = temp / "output.json"
                prompt = temp / "prompt.txt"
                # Keep the prompt out of the process argument list and pass it on stdin.
                schema.write_text(json.dumps(request.output_model.model_json_schema()))
                prompt.write_text(request.prompt, encoding="utf-8")
                with prompt.open("rb") as stdin:
                    async with self._process(
                        (
                            '--config=forced_login_method="chatgpt"',
                            '--config=web_search="disabled"',
                            "--ask-for-approval=never",
                            "exec",
                            "--ignore-user-config",
                            sandbox,
                            *workspace_settings,
                            "--ephemeral",
                            "--json",
                            "--output-schema",
                            str(schema),
                            "--output-last-message",
                            str(result),
                            "-",
                        ),
                        cwd,
                        stdin,
                    ) as (process, stdout):
                        # Stream progress as it arrives, then verify the terminal event and exit.
                        turn_completed = False
                        usage = None
                        while line := await self._readline(stdout, deadline):
                            kind, event = _parse_event(line)
                            if kind in {"error", "turn.failed"}:
                                raise ProviderError(
                                    "Codex reported an execution failure"
                                )
                            if kind == "turn.completed":
                                turn_completed = True
                                usage = _parse_usage(event.get("usage"))
                            if kind in _PROGRESS_KINDS:
                                yield Progress(kind)
                        async with asyncio.timeout_at(deadline):
                            exit_code = await process.wait()
                        if exit_code:
                            raise ProviderError(f"Codex exited with status {exit_code}")
                        if not turn_completed:
                            raise ProviderError(
                                "Codex exited without completing the turn"
                            )
                # Validate the final response separately from the progress stream.
                try:
                    with result.open("rb") as response:
                        payload = response.read(_OUTPUT_LIMIT + 1)
                    if len(payload) > _OUTPUT_LIMIT:
                        raise ProviderError("Codex response exceeded the size limit")
                    output = request.output_model.model_validate_json(payload)
                except (OSError, ValidationError):
                    raise ProviderError(
                        "Codex response was missing or failed output validation"
                    ) from None
            yield Completed(output, usage)
        except TimeoutError:
            raise ExecutionTimeout("Codex execution exceeded its deadline") from None

    async def _check_login(self, cwd: Path, deadline: float) -> None:
        """Require the local CLI to report an active ChatGPT login."""
        async with self._process(("login", "status"), cwd, merge_stderr=True) as (
            process,
            stdout,
        ):
            chatgpt = False
            while line := await self._readline(stdout, deadline):
                if line.strip() == b"Logged in using ChatGPT":
                    chatgpt = True
            async with asyncio.timeout_at(deadline):
                status = await process.wait()
            if status or not chatgpt:
                raise AuthenticationError(
                    "Sign in to Codex with ChatGPT before running this provider"
                )

    @staticmethod
    async def _readline(stdout: asyncio.StreamReader, deadline: float) -> bytes:
        """Read a single bounded progress record within the shared deadline."""
        try:
            # End the timeout scope before yielding progress to the caller.
            async with asyncio.timeout_at(deadline):
                return await stdout.readline()
        except ValueError:
            raise ProviderError(
                "Codex emitted a line larger than the size limit"
            ) from None

    @asynccontextmanager
    async def _process(
        self,
        args: tuple[str, ...],
        cwd: Path,
        stdin: BinaryIO | int = asyncio.subprocess.DEVNULL,
        *,
        merge_stderr: bool = False,
    ) -> AsyncIterator[tuple[asyncio.subprocess.Process, asyncio.StreamReader]]:
        """Own the subprocess lifetime through success, failure, and cancellation."""
        env = {key: os.environ[key] for key in _ENV_KEYS if key in os.environ}
        try:
            process = await asyncio.create_subprocess_exec(
                self._executable,
                *args,
                cwd=cwd,
                env=env,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT
                if merge_stderr
                else asyncio.subprocess.DEVNULL,
                limit=_OUTPUT_LIMIT,
                start_new_session=os.name == "posix",
            )
        except OSError:
            raise ProviderError(
                "Could not start Codex in the requested working directory"
            ) from None

        assert process.stdout is not None
        try:
            yield process, process.stdout
        finally:
            # A descendant can keep stdout open after the CLI has exited.
            if process.returncode is None or not process.stdout.at_eof():
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    elif process.returncode is None:
                        process.kill()
                except ProcessLookupError:
                    pass
                # Drain the remaining pipe data and reap the child before returning.
                await process.communicate()


def _parse_event(line: bytes) -> tuple[str, dict[str, object]]:
    """Validate the event envelope without exposing its contents in errors."""
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        raise ProviderError("Codex emitted invalid JSONL") from None
    if not isinstance(event, dict) or not isinstance(kind := event.get("type"), str):
        raise ProviderError("Codex emitted an event without a type")
    return kind, event


def _parse_usage(value: object) -> Usage | None:
    """Extract optional token counts from a completed turn."""
    if not isinstance(value, dict):
        return None
    input_tokens = value.get("input_tokens")
    output_tokens = value.get("output_tokens")
    cached_tokens = value.get("cached_input_tokens")
    if type(input_tokens) is int and type(output_tokens) is int:
        return Usage(
            input_tokens,
            output_tokens,
            cached_tokens if type(cached_tokens) is int else None,
        )
    return None
