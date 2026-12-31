"""Admission checks for model requests that run as chained Render Workflows tasks.

A `<agent>__model.request` task can be started directly by anyone whose Render API key can trigger task runs. The
harness rebuilds the model in that task and wraps it with each capability's `get_wrapper_model`, so this wrapper is
the last code that runs before the provider is called. It refuses a request whose run carries no valid sandbox grant
and one whose spend budgets are already exhausted.

What it does not do: accrue the cost of a request that bypassed the parent agent run. `SpendLimits` accrues in the
parent, after the chained request returns; a request started directly (with a grant read from task state before it
expired) is refused once a budget is spent, but its own cost is not counted.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import logfire
from pydantic_ai import RunContext
from pydantic_ai._run_context import get_current_run_context
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai_harness import SpendLimits
from pydantic_ai_harness.spend_limits import SpendLimitExceeded

from factory.agents.errors import SPEND_REFUSED
from factory.agents.grants import GrantSigner, SandboxGrantError
from factory.agents.tools import AgentDeps


@dataclass
class RequestGuard(AbstractCapability[AgentDeps]):
    """Refuses a chained model call whose run carries no valid grant for `agent_id`, or whose budgets are spent."""

    signer: GrantSigner = field(repr=False)
    agent_id: str
    """The agent whose grants this guard accepts."""
    spend: SpendLimits[AgentDeps] | None = None

    def get_wrapper_model(self, model: Model) -> Model | None:
        return GuardedModel(model, self)

    async def admit(self, ctx: RunContext[Any] | None) -> RunContext[AgentDeps]:
        if ctx is None or not isinstance(ctx.deps, AgentDeps):
            raise SandboxGrantError("a model request needs the factory run's context")
        deps = ctx.deps
        grant = self.signer.verify(deps.grant, repo=deps.repo, agent_id=self.agent_id)
        typed: RunContext[AgentDeps] = ctx
        if self.spend is not None and await self.spend.exhausted(typed):
            raise SpendLimitExceeded(f"{SPEND_REFUSED}: a spend budget for run {grant.run_id} is exhausted")
        return typed


class GuardedModel(WrapperModel):
    def __init__(self, wrapped: Model, guard: RequestGuard) -> None:
        super().__init__(wrapped)
        self._guard = guard

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        # `Model.request` takes no run context and `get_wrapper_model` gets none either, so the only way to reach
        # the deps here is Pydantic AI's private accessor, which its own Temporal model uses the same way. The durable
        # unit sets it before the wrapper runs; a missing context fails closed in `admit`.
        ctx = await self._guard.admit(get_current_run_context())
        with _baggage(ctx):
            return await super().request(messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        ctx = await self._guard.admit(run_context or get_current_run_context())
        with _baggage(ctx):
            async with super().request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response:
                yield response


def _baggage(ctx: RunContext[AgentDeps]) -> AbstractContextManager[None]:
    """Tag spans under a chained request with the factory run, so separate traces can be joined on it."""
    metadata: dict[str, Any] = ctx.metadata if isinstance(ctx.metadata, dict) else {}
    values = {key: str(metadata[key]) for key in ("factory.run_id", "factory.trace_id") if metadata.get(key)}
    grant = ctx.deps.grant
    if grant is not None:
        values.setdefault("factory.run_id", grant.run_id)
    return logfire.set_baggage(**values)
