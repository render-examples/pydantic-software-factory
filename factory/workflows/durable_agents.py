"""The four agents with `RenderWorkflows`, built at import under `FACTORY_EXECUTION=harness-workflows` only.

`factory/workflows/app.py` imports this module only in that mode, so the generated `<agent>__*` tasks register only
there. Each agent's model requests, shell commands and file writes run as chained task runs under the entry task;
the read-only file tools are `durable=False` and run in the entry task itself.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from typing import Annotated, Any, cast

from pydantic import AfterValidator, BaseModel
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai_harness import RenderWorkflows
from pydantic_ai_harness.spend_limits import BatchSpendStore
from render import Options, Retry, TaskContext, Workflows

from factory.agents.definition import AgentDefinition
from factory.agents.grants import GrantSigner, SandboxGrant
from factory.agents.harness_sandbox import FactorySandbox
from factory.agents.registry import AGENTS
from factory.agents.request_guard import RequestGuard
from factory.agents.spend import spend_limits
from factory.agents.tools import AgentDeps
from factory.agents.workspace import MAX_COMMAND_SECONDS
from factory.config_model import SpendSettings

MODEL_OPTIONS = Options(retry=Retry(max_retries=2, wait_duration_ms=5_000), timeout_seconds=600)
# Tools never retry at the task level: a command may already have changed the sandbox.
TOOL_OPTIONS = Options(retry=Retry(max_retries=0, wait_duration_ms=1_000), timeout_seconds=MAX_COMMAND_SECONDS + 60)
CAPABILITY_OPTIONS = Options(retry=Retry(max_retries=1, wait_duration_ms=2_000), timeout_seconds=120)


def verified_deps_type(signer: GrantSigner, agent_id: str) -> Any:
    """`AgentDeps` that only validate with a grant signed for their repository and for agent `agent_id`.

    Every chained task of that agent (model request, tool call, workspace call, spend operation) decodes the run's
    deps with this type before it runs, so one started directly without a valid grant for that agent, such as a
    read-only agent's grant replayed into the Implementer's shell task, fails as an invalid request.
    """

    def verified(deps: AgentDeps) -> AgentDeps:
        signer.verify(deps.grant, repo=deps.repo, agent_id=agent_id)
        return deps

    return Annotated[AgentDeps, AfterValidator(verified)]


class RenderWorkflowsAgents:
    """The agents, each with its own `RenderWorkflows` on the worker's app, and the grants their runs carry."""

    def __init__(
        self,
        app: Workflows,
        *,
        signer: GrantSigner,
        spend: SpendSettings,
        store: BatchSpendStore,
        grant_ttl_seconds: int,
        models: Mapping[str, Model | str] | None = None,
        definitions: tuple[AgentDefinition, ...] = AGENTS,
        sandbox: Callable[[GrantSigner, str], FactorySandbox] | None = None,
    ) -> None:
        self._signer = signer
        self._ttl = grant_ttl_seconds
        self.workflows: dict[str, RenderWorkflows[AgentDeps]] = {}
        self.agents: dict[str, Agent[AgentDeps, BaseModel]] = {}
        for definition in definitions:
            limits = spend_limits(spend, store)
            deps_type = cast(type[AgentDeps], verified_deps_type(signer, definition.id))
            workflows = RenderWorkflows[AgentDeps](
                app,
                name=definition.id,
                deps_type=deps_type,
                model_options=MODEL_OPTIONS,
                tool_options=TOOL_OPTIONS,
                capability_options=CAPABILITY_OPTIONS,
            )
            guard = RequestGuard(signer=signer, agent_id=definition.id, spend=limits)
            extra = (
                (
                    sandbox(signer, definition.id)
                    if sandbox is not None
                    else FactorySandbox(signer=signer, agent_id=definition.id)
                ),
                *((limits,) if limits is not None else ()),
                guard,
                workflows,
            )
            model = guard.wrap((models or {}).get(definition.id))
            self.agents[definition.id] = definition.build(model=model, extra=extra)
            self.workflows[definition.id] = workflows

    def agent(self, agent_id: str) -> Agent[AgentDeps, BaseModel]:
        return self.agents[agent_id]

    def grant(self, *, agent_id: str, repo: str, sandbox_id: str, run_id: str) -> SandboxGrant:
        """A grant for one run of agent `agent_id`; only that agent's chained tasks accept it."""
        if agent_id not in self.agents:
            raise ValueError(f"no durable agent {agent_id!r}")
        return self._signer.sign(
            repo=repo, agent_id=agent_id, sandbox_id=sandbox_id, run_id=run_id, ttl_seconds=self._ttl
        )

    @contextmanager
    def activate(self, ctx: TaskContext) -> Generator[None]:
        """Let agent runs inside the entry task `ctx` chain their operations.

        Entry tasks register with `app.task` in every mode, so they activate the context through
        `RenderWorkflows.activate`, the integration's adapter hook, for each agent the task may run.
        """
        with ExitStack() as stack:
            for workflows in self.workflows.values():
                stack.enter_context(workflows.activate(ctx))
            yield


def production(app: Workflows) -> RenderWorkflowsAgents:
    from factory.config import get_config
    from factory.workflows.spend_store import LazyPostgresSpendStore

    config = get_config()
    return RenderWorkflowsAgents(
        app,
        signer=GrantSigner.from_environment(),
        spend=config.spend,
        store=LazyPostgresSpendStore(),
        grant_ttl_seconds=config.sandbox.timeout_seconds,
    )
