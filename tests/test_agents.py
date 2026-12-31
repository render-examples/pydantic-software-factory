from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast, get_args, get_origin

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.anthropic import AnthropicModelName
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai.workspaces import CommandResult, Workspace, WorkspaceCommand, WorkspaceRef
from pydantic_ai_harness.render_sandbox import RenderSandboxBackend
from render.sandbox.types import SandboxExecEvent, SandboxExecExit, SandboxExecOutput

from factory.agents.backends import HarnessBackend, LegacyBackend, SandboxBackend
from factory.agents.errors import AgentError
from factory.agents.files import FILEOPS, INLINE_ARGV_BYTES, FileOpRefused, SandboxFiles
from factory.agents.grants import GrantSigner
from factory.agents.harness_sandbox import AS_RUNNER as HARNESS_AS_RUNNER
from factory.agents.harness_sandbox import FactorySandbox, RunnerWorkspace
from factory.agents.registry import AGENTS, IMPLEMENTER, PR_REVIEWER, SPEC_WRITER, TRIAGE
from factory.agents.run import run_agent
from factory.agents.tools import COMPACT_AFTER_TOKENS
from factory.agents.workspace import (
    DEFAULT_COMMAND_SECONDS,
    KILL_GRACE_SECONDS,
    MAX_COMMAND_SECONDS,
    SandboxWorkspace,
)
from factory.events import EventIds
from factory.sandbox import APP_DIR, REPO_DIR, RUN_AS, SANDBOX_PYTHON, SCRATCH_DIR, ExecResult, shq
from factory.sandbox.client import MAX_COMMAND_BYTES, RenderSandbox, SandboxApi, SandboxClient

ROOT = Path(__file__).resolve().parents[1]
EVENT_IDS = EventIds("trace-1", "run-1", "acme/repo", "issue#1")
AS_RUNNER = f"bash {shq(f'{APP_DIR}/as-runner.sh')} "
TIMEOUT_SHIM = """#!PYTHON
import subprocess, sys
args = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
try:
    sys.exit(subprocess.run(args[1:], timeout=float(args[0])).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)
"""


class LocalSandbox:
    id = "sandbox-1"

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.scratch = repo.parent / f"{repo.name}-scratch"
        self.calls: list[tuple[str, float | None, bool]] = []
        self.uploads: dict[str, bytes] = {}
        self.path = os.environ["PATH"]
        if shutil.which("timeout") is None:
            tools = self.scratch / "bin"
            tools.mkdir(parents=True, exist_ok=True)
            (tools / "timeout").write_text(TIMEOUT_SHIM.replace("PYTHON", sys.executable))
            (tools / "timeout").chmod(0o755)
            self.path = f"{tools}{os.pathsep}{self.path}"

    def _local(self, command: str) -> str:
        local = (
            command.replace(SANDBOX_PYTHON, shq(sys.executable))
            .replace(FILEOPS, str(ROOT / "sandbox" / "fileops.py"))
            .replace(REPO_DIR, str(self.repo))
            .replace(SCRATCH_DIR, str(self.scratch))
            .replace(AS_RUNNER, "")
        )
        return re.sub(rf"^chown {re.escape(shq(RUN_AS))}: \S+ && ", "", local)

    async def exec(self, command: str, *, timeout_seconds: float | None = None, as_runner: bool = False) -> ExecResult:
        self.calls.append((command, timeout_seconds, as_runner))
        result = subprocess.run(
            ["bash", "-c", self._local(command)],
            cwd=self.repo,
            env={**os.environ, "PATH": self.path},
            capture_output=True,
            text=True,
            check=False,
        )
        return ExecResult(result.returncode, result.stdout, result.stderr)

    async def upload(self, path: str, data: bytes) -> None:
        self.uploads[path] = data
        local = Path(self._local(path))
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)

    async def download(self, path: str) -> bytes:
        raise AssertionError("agents never download files")

    async def close(self) -> None:
        return None


class LocalRenderBackend(RenderSandboxBackend):
    """The harness's Render backend with its Render calls replaced by a local exec of the argv it is given."""

    def __init__(self, local: LocalSandbox, ref: WorkspaceRef) -> None:
        super().__init__(ref=ref, allow_internet_access=False, working_dir=REPO_DIR)
        self.local = local
        self.launches: list[tuple[list[str], float | None]] = []

    async def working_dir(self) -> str:
        return REPO_DIR

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        assert isinstance(command, list)
        assert (shell, env) == (False, None)
        self.launches.append((command, timeout))
        assert command[:4] == ["bash", HARNESS_AS_RUNNER, "bash", "-c"]
        result = await self.local.exec(command[4], timeout_seconds=timeout, as_runner=True)
        return CommandResult(exit_code=result.exit_code, stdout=result.stdout, stderr=result.stderr)


class LocalFactorySandbox(FactorySandbox):
    def __init__(self, local: LocalSandbox, signer: GrantSigner | None = None, agent_id: str | None = None) -> None:
        super().__init__(signer=signer, agent_id=agent_id)
        self.local = local
        self.attached: list[LocalRenderBackend] = []

    def backend(self, ref: WorkspaceRef) -> RenderSandboxBackend:
        assert ref == WorkspaceRef(provider="render", id=self.local.id)
        backend = LocalRenderBackend(self.local, ref)
        self.attached.append(backend)
        return backend


BACKENDS = ("legacy", "harness")


def make_backend(kind: str, sandbox: LocalSandbox) -> SandboxBackend:
    return LegacyBackend() if kind == "legacy" else HarnessBackend(LocalFactorySandbox(sandbox))


Step = Callable[[list[ModelMessage], AgentInfo], ModelResponse]


def scripted(*calls: tuple[str, dict[str, Any]]) -> tuple[FunctionModel, list[str]]:
    seen: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        last = messages[-1]
        if isinstance(last, ModelRequest):
            seen.extend(str(part.content) for part in last.parts if isinstance(part, ToolReturnPart))
        step = sum(isinstance(message, ModelResponse) for message in messages)
        if step < len(calls):
            name, args = calls[step]
            return ModelResponse(parts=[ToolCallPart(name, args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, OUTPUTS[info.output_tools[0].name])])

    return FunctionModel(respond), seen


OUTPUTS: dict[str, dict[str, Any]] = {}


def submits(output: dict[str, Any]) -> None:
    OUTPUTS["submit"] = output


TRIAGE_OUTPUT = {
    "decision": "draft",
    "questions": [],
    "rationale": "ready",
    "findings": "found it",
    "relevantPaths": ["src/app.py"],
}
IMPLEMENTATION = {
    "summary": "changed it",
    "filesChanged": ["src/app.py"],
    "verification": [],
    "followUps": [],
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def greet():\n    return 'hello'\n")
    return tmp_path


def test_registry_uses_explicit_supported_anthropic_models() -> None:
    literal = next(item for item in get_args(AnthropicModelName) if get_origin(item) is Literal)
    configured = {agent.model.partition(":")[2] for agent in AGENTS}
    assert configured == {"claude-sonnet-5-5", "claude-opus-5-5"}
    assert configured <= set(get_args(literal))


def compaction_run(reported_tokens: int) -> tuple[FunctionModel, list[list[str]]]:
    """A model that runs ten large distinct commands, reporting `reported_tokens` of input on the last one, and records
    the tool results each request carries."""
    calls = 10
    sent: list[list[str]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        sent.append(
            [
                str(part.content)
                for message in messages
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, ToolReturnPart)
            ]
        )
        step = sum(isinstance(message, ModelResponse) for message in messages)
        if step < calls:
            usage = RequestUsage(input_tokens=reported_tokens if step == calls - 1 else 1_000, output_tokens=10)
            command = f"head -c 40000 big.txt; echo call-{step}"
            return ModelResponse(parts=[ToolCallPart("run_command", {"command": command})], usage=usage)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, IMPLEMENTATION)])

    return FunctionModel(respond), sent


@pytest.mark.parametrize(("reported_tokens", "cleared"), [(COMPACT_AFTER_TOKENS + 5_000, 4), (50_000, 0)])
@pytest.mark.parametrize("kind", BACKENDS)
async def test_old_tool_results_are_cleared_once_the_history_passes_the_compaction_threshold(
    kind: str, repo: Path, reported_tokens: int, cleared: int
) -> None:
    submits(IMPLEMENTATION)
    (repo / "big.txt").write_text("x" * 40_000)
    model, sent = compaction_run(reported_tokens)
    sandbox = LocalSandbox(repo)
    await run_agent(
        IMPLEMENTER, "implement", event_ids=EVENT_IDS, sandbox=sandbox, backend=make_backend(kind, sandbox), model=model
    )

    final = sent[-1]
    assert len(final) == 10
    kept = [result for result in final if "call-" in result]
    assert len(final) - len(kept) == cleared
    # The newest results are the ones kept.
    assert [result.rsplit("call-", 1)[1].strip() for result in kept] == [str(n) for n in range(cleared, 10)]


def test_only_the_implementer_writes() -> None:
    assert [agent.id for agent in AGENTS if agent.writes] == [IMPLEMENTER.id]


@pytest.mark.parametrize(
    ("agent", "tools"),
    [
        (TRIAGE, {"read_file", "list_files", "grep", "run_command"}),
        (SPEC_WRITER, {"read_file", "list_files", "grep", "run_command"}),
        (PR_REVIEWER, {"read_file", "list_files", "grep", "run_command"}),
        (IMPLEMENTER, {"read_file", "list_files", "grep", "run_command", "edit_file", "write_file"}),
    ],
)
@pytest.mark.parametrize("kind", BACKENDS)
async def test_each_agent_gets_exactly_its_tools(kind: str, agent: Any, tools: set[str], repo: Path) -> None:
    offered: list[set[str]] = []

    def respond(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append({tool.name for tool in info.function_tools})
        raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        await run_agent(
            agent,
            "go",
            event_ids=EVENT_IDS,
            sandbox=(local := LocalSandbox(repo)),
            backend=make_backend(kind, local),
            model=FunctionModel(respond),
        )
    assert offered == [tools]


@pytest.mark.parametrize("kind", BACKENDS)
async def test_run_returns_validated_output_and_emits_usage(
    kind: str, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    submits(TRIAGE_OUTPUT)
    model, _ = scripted()
    result = await run_agent(
        TRIAGE,
        "triage this",
        event_ids=EVENT_IDS,
        sandbox=(local := LocalSandbox(repo)),
        backend=make_backend(kind, local),
        model=model,
    )
    assert result.model_dump(by_alias=True)["decision"] == "draft"
    event = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert {key: event[key] for key in ("event", "trace_id", "run_id", "repo", "subject", "agent_id", "requests")} == {
        "event": "agent.finished",
        "trace_id": "trace-1",
        "run_id": "run-1",
        "repo": "acme/repo",
        "subject": "issue#1",
        "agent_id": "triage",
        "requests": 1,
    }


@pytest.mark.parametrize("kind", BACKENDS)
async def test_implementer_edits_files_inside_the_sandbox(kind: str, repo: Path) -> None:
    submits(IMPLEMENTATION)
    model, seen = scripted(
        ("read_file", {"path": "src/app.py"}),
        ("edit_file", {"path": "src/app.py", "edits": [{"old_text": "'hello'", "new_text": "'hi'"}]}),
        ("write_file", {"path": "src/new/module.py", "content": "VALUE = 1\n"}),
        ("grep", {"pattern": "hi", "path": "src"}),
    )
    sandbox = LocalSandbox(repo)
    await run_agent(
        IMPLEMENTER, "implement", event_ids=EVENT_IDS, sandbox=sandbox, backend=make_backend(kind, sandbox), model=model
    )

    assert (repo / "src" / "app.py").read_text() == "def greet():\n    return 'hi'\n"
    assert (repo / "src" / "new" / "module.py").read_text() == "VALUE = 1\n"
    assert "     2\t    return 'hello'" in seen[0]
    assert seen[1] == "Edited src/app.py (1 replacement)."
    assert seen[2] == "Created src/new/module.py (10 bytes)."
    if shutil.which("rg"):
        assert "src/app.py:2:    return 'hi'" in seen[3]
    file_calls = [call for call in sandbox.calls if FILEOPS in call[0]]
    assert len(file_calls) == 4
    assert all(as_runner for _, _, as_runner in file_calls)


@pytest.mark.parametrize("kind", BACKENDS)
async def test_a_refused_edit_is_reported_to_the_model_and_changes_nothing(kind: str, repo: Path) -> None:
    submits(IMPLEMENTATION)
    model, seen = scripted(
        (
            "edit_file",
            {
                "path": "src/app.py",
                "edits": [{"old_text": "def", "new_text": "async def"}, {"old_text": "nope", "new_text": "x"}],
            },
        ),
        ("write_file", {"path": "../escape.txt", "content": "x"}),
    )
    await run_agent(
        IMPLEMENTER,
        "implement",
        event_ids=EVENT_IDS,
        sandbox=(local := LocalSandbox(repo)),
        backend=make_backend(kind, local),
        model=model,
    )
    assert seen[0] == "Error: edit 2: old_text was not found in src/app.py. No edits were applied."
    assert seen[1] == "Error: ../escape.txt is outside the repository"
    assert (repo / "src" / "app.py").read_text().startswith("def greet")
    assert not (repo.parent / "escape.txt").exists()


@pytest.mark.parametrize("kind", BACKENDS)
async def test_read_only_agents_cannot_redirect_or_run_unlisted_commands(kind: str, repo: Path) -> None:
    submits(TRIAGE_OUTPUT)
    model, seen = scripted(
        ("run_command", {"command": "echo hi > src/written.txt"}),
        ("run_command", {"command": 'python3 -c \'open("src/written.txt", "w")\''}),
        ("run_command", {"command": "git --version"}),
    )
    await run_agent(
        TRIAGE,
        "triage",
        event_ids=EVENT_IDS,
        sandbox=(local := LocalSandbox(repo)),
        backend=make_backend(kind, local),
        model=model,
    )
    assert not (repo / "src" / "written.txt").exists()
    assert "git version" in seen[-1]


@pytest.mark.parametrize("kind", BACKENDS)
async def test_turn_limit_maps_to_max_turns(kind: str, repo: Path) -> None:
    def loop(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("list_files", {"path": "src"})])

    limited = replace(TRIAGE, max_turns=2)
    with pytest.raises(AgentError) as raised:
        await run_agent(
            limited,
            "go",
            event_ids=EVENT_IDS,
            sandbox=(local := LocalSandbox(repo)),
            backend=make_backend(kind, local),
            model=FunctionModel(loop),
        )
    assert raised.value.code == "max_turns"


async def test_workspace_runs_commands_as_the_runner_with_bounded_timeouts(repo: Path) -> None:
    sandbox = LocalSandbox(repo)
    workspace = SandboxWorkspace(sandbox)
    assert await workspace.working_dir() == REPO_DIR
    result = await workspace.run(  # noqa: S604
        "echo $GREETING",
        shell=True,
        env={"GREETING": "hello world"},
        timeout=99_999,
    )
    assert result.stdout == "hello world\n"
    await workspace.run(["printf", "%s", "a b"])
    assert [(timeout, as_runner) for _, timeout, as_runner in sandbox.calls] == [
        (MAX_COMMAND_SECONDS + KILL_GRACE_SECONDS, True),
        (DEFAULT_COMMAND_SECONDS + KILL_GRACE_SECONDS, True),
    ]
    assert shlex.split(sandbox.calls[1][0]) == [
        "timeout",
        f"--kill-after={KILL_GRACE_SECONDS}s",
        str(DEFAULT_COMMAND_SECONDS),
        "bash",
        "-c",
        "'printf' '%s' 'a b'",
    ]


async def test_a_command_that_runs_over_its_limit_reports_exit_124(repo: Path) -> None:
    result = await SandboxWorkspace(LocalSandbox(repo)).run(["sleep", "5"], timeout=0.2)
    assert result.exit_code == 124


def file_workspace(kind: str, sandbox: LocalSandbox) -> Workspace:
    ref = WorkspaceRef(provider="render", id=sandbox.id)
    if kind == "legacy":
        return Workspace(SandboxWorkspace(sandbox))
    return Workspace(RunnerWorkspace(LocalRenderBackend(sandbox, ref)))


@pytest.mark.parametrize("kind", BACKENDS)
async def test_large_requests_are_staged_by_the_runner_in_chunks(kind: str, repo: Path) -> None:
    sandbox = LocalSandbox(repo)
    files = SandboxFiles(file_workspace(kind, sandbox), str(repo))
    content = "x = '''" + "q'" * 70_000 + "'''\n"
    result = await files.request("write", path="big.py", content=content)
    assert result["bytes"] == len(content)
    assert (repo / "big.py").read_text() == content
    assert sandbox.uploads == {}
    assert all(as_runner for _, _, as_runner in sandbox.calls)
    appends = [command for command, _, _ in sandbox.calls if "base64 -d" in command]
    assert len(appends) >= 3
    final = sandbox.calls[-1][0]
    assert "--request-file" in final
    staged = re.search(r"(/[^' ]*fileops-[0-9a-f]+\.json)", final)
    assert staged is not None
    assert not Path(sandbox._local(staged.group(1))).exists()


async def test_a_backend_that_refuses_a_long_argument_falls_back_to_staging(repo: Path) -> None:
    sandbox = LocalSandbox(repo)
    harness = LocalRenderBackend(sandbox, WorkspaceRef(provider="render", id=sandbox.id))
    original = harness.run
    refused: list[int] = []

    async def launch(argv: list[str], *, timeout: float | None = None) -> CommandResult:  # noqa: ASYNC109
        if len(argv[4]) > 52 * 1024:
            refused.append(len(argv[4]))
            raise ValueError("Command and environment exceed the remote exec argument limit")
        return await original(argv, timeout=timeout)

    harness.run = launch  # type: ignore[method-assign]
    content = "y" * 58_000
    assert len(content) < INLINE_ARGV_BYTES
    await SandboxFiles(Workspace(RunnerWorkspace(harness)), str(repo)).request("write", path="mid.txt", content=content)
    assert refused
    assert (repo / "mid.txt").read_text() == content
    assert "--request-file" in sandbox.calls[-1][0]


async def test_a_cancelled_staging_does_not_wait_on_a_cleanup_command() -> None:
    commands: list[list[str]] = []
    started = asyncio.Event()

    class HangingWorkspace:
        async def run(self, command: list[str], *, timeout: float | None = None) -> CommandResult:  # noqa: ASYNC109
            commands.append(command)
            if command[0] == "bash":
                started.set()
                await asyncio.Event().wait()
            return CommandResult(exit_code=0, stdout="", stderr="")

    files = SandboxFiles(cast(Workspace, HangingWorkspace()), "/repo")
    task = asyncio.create_task(files.request("write", path="big.txt", content="z" * (INLINE_ARGV_BYTES + 1)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [command[0] for command in commands] == ["bash"]


class ArgLimitedApi:
    """Render's exec API reduced to what matters here: it runs the command as one argument, which Linux refuses past
    128 KiB (MAX_ARG_STRLEN), and otherwise runs it on the local sandbox."""

    def __init__(self, local: LocalSandbox) -> None:
        self.local = local
        self.sizes: list[int] = []

    def exec(self, sandbox_id: str, command: str) -> AsyncIterator[SandboxExecEvent]:
        self.sizes.append(len(command.encode()))

        async def stream() -> AsyncIterator[SandboxExecEvent]:
            if len(command.encode()) > 128 * 1024:
                yield SandboxExecOutput("stderr", "bash: Argument list too long")
                yield SandboxExecExit(126)
                return
            result = await self.local.exec(command)
            yield SandboxExecOutput("stdout", result.stdout)
            yield SandboxExecOutput("stderr", result.stderr)
            yield SandboxExecExit(result.exit_code)

        return stream()


async def test_a_quoted_legacy_command_over_the_argument_limit_is_staged(repo: Path) -> None:
    api = ArgLimitedApi(LocalSandbox(repo))
    sandbox = RenderSandbox(LocalSandbox.id, SandboxClient(cast(SandboxApi, api)))
    # Quotes grow ~40x through the legacy path's three layers of shell quoting, so this ~43 KB argv is ~300 KB once
    # RenderSandbox has wrapped it.
    content = "print('hello', 'world')\n" * 1_700
    assert len(json.dumps([SANDBOX_PYTHON, "-I", FILEOPS, content])) < INLINE_ARGV_BYTES
    await SandboxFiles(Workspace(SandboxWorkspace(sandbox)), str(repo)).request("write", path="big.py", content=content)
    assert (repo / "big.py").read_text() == content
    assert max(api.sizes) <= MAX_COMMAND_BYTES


@pytest.mark.parametrize("kind", BACKENDS)
async def test_small_requests_travel_inline(kind: str, repo: Path) -> None:
    sandbox = LocalSandbox(repo)
    await SandboxFiles(file_workspace(kind, sandbox), str(repo)).request("read", path="src/app.py")
    assert sandbox.uploads == {}
    assert len(sandbox.calls) == 1
    assert sandbox.calls[0][2]


@pytest.mark.parametrize("kind", BACKENDS)
async def test_refusals_and_failures_are_distinguished(kind: str, repo: Path) -> None:
    files = SandboxFiles(file_workspace(kind, LocalSandbox(repo)), str(repo))
    with pytest.raises(FileOpRefused, match="does not exist"):
        await files.request("read", path="missing.py")
    with pytest.raises(RuntimeError, match="malformed request"):
        await files.request("unknown-op")
