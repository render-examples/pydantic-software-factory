"""The workflows runtime in-process: a fake Render TaskContext runs each chained task's registered function locally,
with its arguments and result round-tripped through JSON as Render would."""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai import RunContext
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import Workspace, WorkspaceRef
from pydantic_ai_harness.spend_limits import InMemorySpendStore
from render.workflows import TaskDefinition
from render.workflows.context import TaskRunMetadata

from factory.agents.errors import AgentError
from factory.agents.grants import GrantSigner, SandboxGrantError
from factory.agents.harness_sandbox import FactorySandbox
from factory.agents.registry import IMPLEMENTER, TRIAGE
from factory.agents.run import run_agent
from factory.agents.tools import AgentDeps
from factory.config_model import SpendSettings
from factory.events import EventIds
from factory.workflows.durable_agents import RenderWorkflowsAgents
from tests.fakes import RecordingWorkflows
from tests.test_agents import IMPLEMENTATION, OUTPUTS, TRIAGE_OUTPUT, LocalFactorySandbox, LocalSandbox

KEY = b"k" * 32
pytestmark = pytest.mark.filterwarnings("ignore:No price for model")
EVENT_IDS = EventIds("trace-1", "trn-root", "acme/repo", "issue#1")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeTaskContext:
    """Runs a chained task's registered function in-process, JSON round-tripping its input and result.

    `before`, when set, is awaited with each chained task's name just before that task runs.
    """

    def __init__(
        self,
        log: list[tuple[str, list[Any]]],
        run_id: str = "trn-root",
        before: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._log = log
        self._metadata = TaskRunMetadata(task_run_id=run_id, root_task_run_id="trn-root")
        self.before = before

    @property
    def metadata(self) -> TaskRunMetadata:
        return self._metadata

    async def run(self, task: TaskDefinition[..., Any], *args: Any, **kwargs: Any) -> Any:
        assert not kwargs
        wire = json.loads(json.dumps(list(args)))
        self._log.append((task.name, copy.deepcopy(wire)))
        if self.before is not None:
            await self.before(task.name)
        child = FakeTaskContext(self._log, run_id=f"trn-{len(self._log)}", before=self.before)
        return json.loads(json.dumps(await task.func(child, *wire)))  # type: ignore[arg-type]


def registered(app: RecordingWorkflows, name: str) -> Callable[..., Any]:
    """The function Render would run for a direct start of task `name`."""
    return cast(Callable[..., Any], app.registered[name].definition.func)


class Harness:
    def __init__(self, tmp_path: Path, script: dict[str, Callable[[list[ModelMessage], AgentInfo], ModelResponse]]):
        (tmp_path / "repo" / "src").mkdir(parents=True)
        (tmp_path / "repo" / "src" / "app.py").write_text("def greet():\n    return 'hello'\n")
        self.local = LocalSandbox(tmp_path / "repo")
        self.app = RecordingWorkflows()
        self.clock = Clock()
        self.signer = GrantSigner(KEY, clock=self.clock)
        self.store = InMemorySpendStore()
        self.model_calls: list[str] = []
        self.sandboxes: list[LocalFactorySandbox] = []

        def counted(agent_id: str) -> FunctionModel:
            def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                self.model_calls.append(agent_id)
                return script[agent_id](messages, info)

            return FunctionModel(respond)

        def sandbox(signer: GrantSigner, agent_id: str) -> LocalFactorySandbox:
            made = LocalFactorySandbox(self.local, signer, agent_id)
            self.sandboxes.append(made)
            return made

        self.durable = RenderWorkflowsAgents(
            self.app,
            signer=self.signer,
            spend=SpendSettings(agent_run_usd=None, repo_day_usd=None, day_usd=Decimal(1000)),
            store=self.store,
            grant_ttl_seconds=3600,
            models={agent_id: counted(agent_id) for agent_id in script},
            definitions=(TRIAGE, IMPLEMENTER),
            sandbox=sandbox,
        )
        self.log: list[tuple[str, list[Any]]] = []
        self.root = FakeTaskContext(self.log)

    async def run(self, agent: Any, message: str) -> Any:
        with self.durable.activate(self.root):  # type: ignore[arg-type]
            return await run_agent(agent, message, event_ids=EVENT_IDS, sandbox=self.local, durable=self.durable)

    def chained(self, suffix: str) -> list[list[Any]]:
        return [args for name, args in self.log if name.endswith(suffix)]


def scripted(calls: list[tuple[str, dict[str, Any]]], output: dict[str, Any]) -> Any:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step = sum(isinstance(message, ModelResponse) for message in messages)
        if step < len(calls):
            name, args = calls[step]
            return ModelResponse(parts=[ToolCallPart(name, args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    return respond


IMPLEMENT = [
    ("read_file", {"path": "src/app.py"}),
    ("edit_file", {"path": "src/app.py", "edits": [{"old_text": "'hello'", "new_text": "'hi'"}]}),
    ("run_command", {"command": "cat src/app.py"}),
]


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    OUTPUTS["submit"] = IMPLEMENTATION
    return Harness(
        tmp_path, {"implementer": scripted(IMPLEMENT, IMPLEMENTATION), "triage": scripted([], TRIAGE_OUTPUT)}
    )


async def test_model_requests_shell_and_file_writes_chain_while_reads_stay_in_the_parent(harness: Harness) -> None:
    result = await harness.run(IMPLEMENTER, "implement")
    assert result.model_dump(by_alias=True)["summary"] == IMPLEMENTATION["summary"]
    assert (harness.local.repo / "src" / "app.py").read_text() == "def greet():\n    return 'hi'\n"
    names = {name for name, _ in harness.log}
    assert "implementer__model.request" in names
    assert "implementer__function_toolset__shell.call_tool" in names
    assert "implementer__capability__spend_limits.accrue" in names
    file_calls = harness.chained("__function_toolset__files.call_tool")
    assert [call[0]["payload"]["name"] for call in file_calls] == ["edit_file"]
    assert len(harness.chained("__model.request")) == 4
    deps = harness.chained("__model.request")[0][0]["payload"]["run_context"]["deps"]
    assert deps["repo"] == "acme/repo"
    assert deps["grant"]["agent_id"] == "implementer"
    assert deps["grant"]["sandbox_id"] == harness.local.id
    assert deps["grant"]["run_id"] == "trn-root"
    metadata = harness.chained("__model.request")[0][0]["payload"]["run_context"]["context"]["metadata"]
    assert metadata["factory.run_id"] == "trn-root"


def _replayable(harness: Harness, suffix: str, agent_id: str = "implementer") -> list[Any]:
    """A copy of the first recorded arguments of `<agent_id><suffix>`, ready to start that task directly.

    The agents never count tokens, so `__model.count_tokens` replays a model request's arguments, which it shares.
    """
    source = "__model.request" if suffix == "__model.count_tokens" else suffix
    [args, *_] = [args for name, args in harness.log if name == f"{agent_id}{source}"]
    replay = copy.deepcopy(args)
    replay[0]["operation"] = f"{agent_id}{suffix}"
    return replay


def _tampered(harness: Harness, suffix: str, change: Callable[[dict[str, Any]], None]) -> list[Any]:
    forged = _replayable(harness, suffix)
    change(forged[0]["payload"]["run_context"]["deps"])
    return forged


def _sign_other_sandbox(deps: dict[str, Any]) -> None:
    deps["grant"]["sandbox_id"] = "sbx-someone-else"


def _drop(deps: dict[str, Any]) -> None:
    deps["grant"] = None


def _bad_signature(deps: dict[str, Any]) -> None:
    deps["grant"]["signature"] = "0" * 64


def _other_repo(deps: dict[str, Any]) -> None:
    deps["repo"] = "acme/other"


def _relabel(deps: dict[str, Any]) -> None:
    deps["grant"]["agent_id"] = "triage"


CHAINED = [
    "__model.request",
    "__model.count_tokens",
    "__function_toolset__shell.call_tool",
    "__function_toolset__files.call_tool",
]


@pytest.mark.parametrize("change", [_drop, _bad_signature, _sign_other_sandbox, _other_repo, _relabel])
@pytest.mark.parametrize("suffix", CHAINED)
async def test_a_directly_started_task_with_a_forged_grant_is_refused(
    harness: Harness, suffix: str, change: Callable[[dict[str, Any]], None]
) -> None:
    await harness.run(IMPLEMENTER, "implement")
    forged = _tampered(harness, suffix, change)
    models, commands = len(harness.model_calls), len(harness.local.calls)
    outcome = await registered(harness.app, f"implementer{suffix}")(harness.root, *forged)
    assert outcome["status"] == "error"
    assert outcome["error"]["kind"] in {"invalid-request", "non-retryable"}
    assert len(harness.model_calls) == models
    assert len(harness.local.calls) == commands


def _relabelled_as_implementer(deps: dict[str, Any]) -> dict[str, Any]:
    deps["grant"]["agent_id"] = "implementer"
    return deps


@pytest.mark.parametrize("relabel", [False, True])
@pytest.mark.parametrize("suffix", [*CHAINED, "__capability__workspace.call", "__capability__spend_limits.accrue"])
async def test_a_read_only_agents_grant_is_refused_by_the_implementers_tasks(
    harness: Harness, suffix: str, relabel: bool
) -> None:
    await harness.run(TRIAGE, "triage")
    [triage_request, *_] = harness.chained("triage__model.request")
    triage_deps = triage_request[0]["payload"]["run_context"]["deps"]
    assert triage_deps["grant"]["agent_id"] == "triage"
    await harness.run(IMPLEMENTER, "implement")
    replay = _replayable(harness, suffix)
    replay[0]["payload"]["run_context"]["deps"] = (
        _relabelled_as_implementer(copy.deepcopy(triage_deps)) if relabel else copy.deepcopy(triage_deps)
    )
    models, commands = len(harness.model_calls), len(harness.local.calls)
    outcome = await registered(harness.app, f"implementer{suffix}")(harness.root, *replay)
    assert outcome["status"] == "error"
    assert ("signature is invalid" if relabel else "for another agent") in json.dumps(outcome)
    assert (len(harness.model_calls), len(harness.local.calls)) == (models, commands)


@pytest.mark.parametrize("suffix", CHAINED)
async def test_a_replayed_task_is_refused_once_its_grant_expires(harness: Harness, suffix: str) -> None:
    await harness.run(IMPLEMENTER, "implement")
    args = _replayable(harness, suffix)
    harness.clock.now += 3601
    models, commands = len(harness.model_calls), len(harness.local.calls)
    outcome = await registered(harness.app, f"implementer{suffix}")(harness.root, *args)
    assert outcome["status"] == "error"
    assert "expired" in json.dumps(outcome)
    assert (len(harness.model_calls), len(harness.local.calls)) == (models, commands)


async def test_a_replayed_model_request_is_refused_once_a_budget_is_spent(harness: Harness) -> None:
    await harness.run(IMPLEMENTER, "implement")
    [args, *_] = harness.chained("__model.request")
    from pydantic_ai_harness.spend_limits import SpendEntry

    # Exhaust the deployment's day budget directly in the store, then replay a valid request.
    [accrued, *_] = harness.chained("__capability__spend_limits.accrue")
    entry = accrued[0]["payload"]["arguments"]["entries"][0]
    await harness.store.add_many([SpendEntry(key=entry["key"], usd=Decimal(10_000), tokens=0)])
    models = len(harness.model_calls)
    outcome = await registered(harness.app, "implementer__model.request")(harness.root, *copy.deepcopy(args))
    assert outcome["status"] == "error"
    assert "exhausted" in json.dumps(outcome)
    assert len(harness.model_calls) == models


def _compaction(request: list[Any], model_id: str | None) -> list[Any]:
    """`<agent>__model.compact_messages` arguments built from a recorded model request's, as a direct start could."""
    [envelope] = copy.deepcopy(request)
    payload = {key: value for key, value in envelope["payload"].items() if key != "attempt"}
    payload.update(streaming=False, instructions=None, model_id=model_id)
    return [{**envelope, "operation": "implementer__model.compact_messages", "payload": payload}]


@pytest.mark.parametrize("model_id", [None, "test"])
@pytest.mark.parametrize("suffix", ["__model.count_tokens", "__model.compact_messages"])
async def test_a_replayed_token_count_or_compaction_is_refused_once_a_budget_is_spent(
    harness: Harness, suffix: str, model_id: str | None
) -> None:
    await harness.run(IMPLEMENTER, "implement")
    from pydantic_ai_harness.spend_limits import SpendEntry

    [accrued, *_] = harness.chained("__capability__spend_limits.accrue")
    entry = accrued[0]["payload"]["arguments"]["entries"][0]
    await harness.store.add_many([SpendEntry(key=entry["key"], usd=Decimal(10_000), tokens=0)])
    if suffix == "__model.compact_messages":
        args = _compaction(harness.chained("__model.request")[0], model_id)
    else:
        args = _replayable(harness, suffix)
        # A model string makes the chained task rebuild the model instead of using the registered instance.
        args[0]["payload"]["model_id"] = model_id
    models = len(harness.model_calls)
    outcome = await registered(harness.app, f"implementer{suffix}")(harness.root, *args)
    assert outcome["status"] == "error"
    assert "exhausted" in json.dumps(outcome)
    assert len(harness.model_calls) == models


async def test_the_sandbox_workspace_rechecks_the_grant_before_every_operation(harness: Harness) -> None:
    await harness.run(IMPLEMENTER, "implement")
    sandbox = harness.sandboxes[-1]
    grant = harness.durable.grant(
        agent_id=IMPLEMENTER.id, repo=EVENT_IDS.repo, sandbox_id=harness.local.id, run_id=EVENT_IDS.run_id
    )
    ctx = RunContext(deps=AgentDeps(repo=EVENT_IDS.repo, grant=grant), model=FunctionModel(_unused), usage=RunUsage())
    workspace = sandbox.get_workspace(ctx, ref=WorkspaceRef(provider="render", id=harness.local.id))
    assert isinstance(workspace, Workspace)
    assert (await workspace.run(["true"])).exit_code == 0
    harness.clock.now += 3601
    with pytest.raises(SandboxGrantError, match="expired"):
        await workspace.run(["true"])
    with pytest.raises(SandboxGrantError, match="expired"):
        await workspace.working_dir()
    with pytest.raises(SandboxGrantError, match="expired"):
        sandbox.get_workspace(ctx, ref=WorkspaceRef(provider="render", id=harness.local.id))


def _unused(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
    raise AssertionError("no model request expected")


async def test_a_spend_limit_in_the_parent_still_maps_to_the_agent_error(tmp_path: Path) -> None:
    OUTPUTS["submit"] = TRIAGE_OUTPUT
    harness = Harness(tmp_path, {"triage": scripted([("list_files", {"path": "src"})], TRIAGE_OUTPUT)})
    from pydantic_ai_harness.spend_limits import SpendEntry

    await harness.run(TRIAGE, "triage")
    [accrued, *_] = harness.chained("__capability__spend_limits.accrue")
    entry = accrued[0]["payload"]["arguments"]["entries"][0]
    await harness.store.add_many([SpendEntry(key=entry["key"], usd=Decimal(10_000), tokens=0)])
    with pytest.raises(AgentError) as raised:
        await harness.run(TRIAGE, "triage")
    assert raised.value.code == "spend_limit"


async def test_a_spend_refusal_inside_a_chained_model_request_maps_to_the_agent_error(tmp_path: Path) -> None:
    OUTPUTS["submit"] = TRIAGE_OUTPUT
    harness = Harness(tmp_path, {"triage": scripted([("list_files", {"path": "src"})], TRIAGE_OUTPUT)})
    from pydantic_ai_harness.spend_limits import SpendEntry

    await harness.run(TRIAGE, "triage")
    [accrued, *_] = harness.chained("__capability__spend_limits.accrue")
    entry = accrued[0]["payload"]["arguments"]["entries"][0]

    # The budget runs out after the entry task's own check and before the chained request's guard reads it.
    async def spend_it(name: str) -> None:
        if name.endswith("__model.request"):
            await harness.store.add_many([SpendEntry(key=entry["key"], usd=Decimal(10_000), tokens=0)])

    harness.root.before = spend_it
    models = len(harness.model_calls)
    with pytest.raises(AgentError) as raised:
        await harness.run(TRIAGE, "triage")
    assert raised.value.code == "spend_limit"
    assert len(harness.model_calls) == models


def test_grants_bind_repository_agent_sandbox_run_and_expiry() -> None:
    clock = Clock()
    signer = GrantSigner(KEY, clock=clock)
    grant = signer.sign(repo="acme/repo", agent_id="triage", sandbox_id="sbx-1", run_id="trn-1", ttl_seconds=60)
    assert signer.verify(grant, repo="acme/repo", agent_id="triage", sandbox_id="sbx-1") == grant
    for forged in (
        replace(grant, agent_id="implementer"),
        replace(grant, sandbox_id="sbx-2"),
        replace(grant, run_id="trn-2"),
        replace(grant, expires_at=grant.expires_at + 3600),
        replace(grant, signature=grant.signature.upper()),
    ):
        with pytest.raises(SandboxGrantError, match="signature"):
            signer.verify(forged, repo="acme/repo", agent_id=forged.agent_id)
    with pytest.raises(SandboxGrantError, match="signature"):
        signer.verify(grant, repo="acme/other", agent_id="triage")
    with pytest.raises(SandboxGrantError, match="another agent"):
        signer.verify(grant, repo="acme/repo", agent_id="implementer")
    with pytest.raises(SandboxGrantError, match="another agent"):
        signer.verify(grant, repo="acme/repo", agent_id="")
    with pytest.raises(SandboxGrantError, match="another sandbox"):
        signer.verify(grant, repo="acme/repo", agent_id="triage", sandbox_id="sbx-2")
    with pytest.raises(SandboxGrantError, match="no sandbox grant"):
        signer.verify(None, repo="acme/repo", agent_id="triage")
    with pytest.raises(SandboxGrantError, match="signature"):
        GrantSigner(b"x" * 32, clock=clock).verify(grant, repo="acme/repo", agent_id="triage")
    clock.now += 60
    with pytest.raises(SandboxGrantError, match="expired"):
        signer.verify(grant, repo="acme/repo", agent_id="triage")
    with pytest.raises(ValueError, match="32 bytes"):
        GrantSigner(b"short")
    with pytest.raises(ValueError, match="agent ID"):
        signer.sign(repo="acme/repo", agent_id="", sandbox_id="sbx-1", run_id="trn-1", ttl_seconds=60)


def test_a_grant_checking_sandbox_needs_an_agent() -> None:
    with pytest.raises(UserError, match="agent_id"):
        FactorySandbox(signer=GrantSigner(KEY))


def test_the_signing_key_comes_from_the_workflow_environment_only() -> None:
    with pytest.raises(SandboxGrantError, match="FACTORY_SANDBOX_SIGNING_KEY"):
        GrantSigner.from_environment({})
    with pytest.raises(SandboxGrantError, match="at least 32"):
        GrantSigner.from_environment({"FACTORY_SANDBOX_SIGNING_KEY": "short"})
    assert isinstance(GrantSigner.from_environment({"FACTORY_SANDBOX_SIGNING_KEY": "z" * 64}), GrantSigner)
    assert AgentDeps(repo="acme/repo").grant is None
