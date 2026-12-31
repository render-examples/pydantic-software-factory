from __future__ import annotations

import shlex
from typing import Any

import pytest
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.workspaces import (
    AuthorityWorkspace,
    CommandResult,
    Workspace,
    WorkspaceRef,
    WorkspaceUnavailableError,
)
from pydantic_ai_harness.render_sandbox import RenderSandboxBackend

from factory.agents.backends import HarnessBackend, LegacyBackend, backend_for
from factory.agents.harness_sandbox import AS_RUNNER, SUPERVISOR_SLACK_SECONDS, FactorySandbox, RunnerWorkspace
from factory.agents.tools import AgentDeps, file_tools
from factory.agents.workspace import (
    DEFAULT_COMMAND_SECONDS,
    KILL_GRACE_SECONDS,
    MAX_COMMAND_SECONDS,
    SandboxWorkspace,
    limited_command,
)
from factory.execution import ExecutionSettings
from factory.sandbox import APP_DIR, REPO_DIR

REF = WorkspaceRef(provider="render", id="sbx-123")


class NoCreateClient:
    """A stand-in `RenderAsync` that fails the test if anything touches the API."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the harness must not call Render ({name})")


async def test_commands_run_as_the_runner_with_the_legacy_timeout_wrapping(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[list[str], dict[str, Any]]] = []

    async def fake_run(self: RenderSandboxBackend, command: list[str], **kwargs: Any) -> CommandResult:
        sent.append((command, kwargs))
        return CommandResult(exit_code=0, stdout="ok", stderr="")

    monkeypatch.setattr(RenderSandboxBackend, "run", fake_run)
    workspace = RunnerWorkspace(FactorySandbox().backend(REF))
    await workspace.run("echo $GREETING", shell=True, env={"GREETING": "hi there"}, timeout=99_999)  # noqa: S604
    await workspace.run(["printf", "%s", "a b"])

    (first, first_kwargs), (second, second_kwargs) = sent
    assert first[:4] == ["bash", f"{APP_DIR}/as-runner.sh", "bash", "-c"] == second[:4]
    assert f"{APP_DIR}/as-runner.sh" == AS_RUNNER
    expected, seconds = limited_command("echo $GREETING", shell=True, env={"GREETING": "hi there"}, timeout=99_999)  # noqa: S604
    assert first[4] == expected
    assert seconds == MAX_COMMAND_SECONDS
    assert first_kwargs == {"timeout": MAX_COMMAND_SECONDS + KILL_GRACE_SECONDS + SUPERVISOR_SLACK_SECONDS}
    assert "env" not in second_kwargs
    assert shlex.split(second[4]) == [
        "timeout",
        f"--kill-after={KILL_GRACE_SECONDS}s",
        str(DEFAULT_COMMAND_SECONDS),
        "bash",
        "-c",
        "'printf' '%s' 'a b'",
    ]


async def test_both_backends_send_the_same_command_text() -> None:
    class Recorder:
        id = "sbx-123"

        def __init__(self) -> None:
            self.commands: list[str] = []

        async def exec(self, command: str, *, timeout_seconds: float | None = None, as_runner: bool = False) -> Any:
            assert as_runner
            self.commands.append(command)
            return CommandResult(exit_code=0, stdout="", stderr="")

        async def upload(self, path: str, data: bytes) -> None:
            raise AssertionError

        async def download(self, path: str) -> bytes:
            raise AssertionError

        async def close(self) -> None:
            return None

    recorder = Recorder()
    await SandboxWorkspace(recorder).run(["ls", "-la"], timeout=12)
    assert recorder.commands == [limited_command(["ls", "-la"], shell=False, env=None, timeout=12)[0]]


async def test_file_operations_are_built_from_runner_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    async def fake_run(self: RenderSandboxBackend, command: list[str], **kwargs: Any) -> CommandResult:
        sent.append(command)
        return CommandResult(exit_code=1, stdout="", stderr="")

    async def no_transfer(self: RenderSandboxBackend, *args: Any) -> Any:
        raise AssertionError("the harness's root file transfer must not be used")

    monkeypatch.setattr(RenderSandboxBackend, "run", fake_run)
    monkeypatch.setattr(RenderSandboxBackend, "read_bytes", no_transfer)
    monkeypatch.setattr(RenderSandboxBackend, "write_bytes", no_transfer)
    workspace = Workspace(RunnerWorkspace(FactorySandbox().backend(REF)))
    assert not await workspace.exists(f"{REPO_DIR}/README.md")
    assert sent
    assert all(command[:2] == ["bash", AS_RUNNER] for command in sent)


def test_the_capability_is_attach_only_without_internet_or_env() -> None:
    sandbox = FactorySandbox()
    assert (sandbox.allow_internet_access, sandbox.working_dir, sandbox.env, sandbox.authority) == (
        False,
        REPO_DIR,
        None,
        "none",
    )
    with pytest.raises(UserError):
        FactorySandbox(allow_internet_access=True)
    with pytest.raises(UserError):
        FactorySandbox(env={"GITHUB_TOKEN": "x"})
    with pytest.raises(UserError, match="working_dir"):
        FactorySandbox(working_dir="/tmp")


def test_a_ref_attaches_a_runner_backend_behind_authority_none() -> None:
    sandbox = FactorySandbox()
    ctx: RunContext[AgentDeps] = RunContext(deps=AgentDeps(repo="acme/web"), model=FunctionModel(_done), usage=_usage())
    assert sandbox.get_workspace(ctx, ref=None) is None
    assert sandbox.get_workspace(ctx, ref=WorkspaceRef(provider="local", id="/tmp")) is None
    workspace = sandbox.get_workspace(ctx, ref=REF)
    assert isinstance(workspace, AuthorityWorkspace)
    assert isinstance(workspace.backend, RunnerWorkspace)
    assert workspace.backend.ref == REF


async def test_a_run_without_a_factory_sandbox_fails_closed_and_creates_nothing() -> None:
    def list_then_finish(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("list_files", {"path": "."})])
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(
        FunctionModel(list_then_finish),
        deps_type=AgentDeps,
        toolsets=[file_tools(writes=False)],
        capabilities=[FactorySandbox(client=NoCreateClient())],  # type: ignore[arg-type]
    )
    with pytest.raises(WorkspaceUnavailableError):
        await agent.run("go", deps=AgentDeps(repo="acme/web"))


def test_the_execution_setting_selects_the_backend() -> None:
    assert isinstance(backend_for(ExecutionSettings()), LegacyBackend)
    harness = backend_for(ExecutionSettings(execution="harness-sandbox"))
    assert isinstance(harness, HarnessBackend)
    assert isinstance(harness.capabilities()[0], FactorySandbox)

    class Opened:
        id = "sbx-9"

    assert harness.workspace_for(Opened()) == WorkspaceRef(provider="render", id="sbx-9")  # type: ignore[arg-type]
    assert LegacyBackend().capabilities() == ()


def _done(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart("done")])


def _usage() -> Any:
    from pydantic_ai.usage import RunUsage

    return RunUsage()
