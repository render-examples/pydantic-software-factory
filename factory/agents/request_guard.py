"""Admission checks for model requests that run as chained Render Workflows tasks.

The `<agent>__model.*` tasks (`request`, `request_stream`, `count_tokens`, `compact_messages`) can be started directly
by anyone whose Render API key can trigger task runs. The harness rebuilds the model in each of them, and this guard
wraps it, so it is the last code that runs before the provider is called. It refuses a call whose run carries no valid
sandbox grant for the agent and one whose spend budgets are already exhausted.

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
from pydantic_ai._run_context import get_current_run_context, in_durable_unit
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import (
    Model,
    ModelRequestContext,
    ModelRequestParameters,
    ModelResolutionContext,
    StreamedResponse,
    infer_model,
)
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage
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
        return None if _is_guarded(model) else GuardedModel(model, self)

    async def resolve_model_id(self, ctx: ModelResolutionContext[AgentDeps], *, model_id: str) -> Model | None:
        # A chained model task rebuilds the agent's model from its model string here. `request`, `request_stream`
        # and `count_tokens` then wrap it with `get_wrapper_model`, but `compact_messages` doesn't, so the guard
        # claims the string and wraps the model itself. `in_durable_unit` is a second private Pydantic AI function
        # (the durable unit scope sets it around each chained operation); outside one, this defers to the default
        # resolution, as the entry task's model only forwards calls to chained tasks.
        if not in_durable_unit():
            return None
        return GuardedModel(infer_model(model_id), self)

    def wrap(self, model: Model | str | None) -> Model | str | None:
        """Guard a `Model` instance an agent is built with; model strings are guarded in `resolve_model_id`."""
        return GuardedModel(model, self) if isinstance(model, Model) and not _is_guarded(model) else model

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

    async def count_tokens(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> RequestUsage:
        ctx = await self._guard.admit(get_current_run_context())
        with _baggage(ctx):
            return await super().count_tokens(messages, model_settings, model_request_parameters)

    async def compact_messages(
        self, request_context: ModelRequestContext, *, instructions: str | None = None
    ) -> ModelResponse:
        ctx = await self._guard.admit(get_current_run_context())
        with _baggage(ctx):
            return await super().compact_messages(request_context, instructions=instructions)


def _is_guarded(model: Model) -> bool:
    while True:
        if isinstance(model, GuardedModel):
            return True
        if not isinstance(model, WrapperModel):
            return False
        model = model.wrapped


def _baggage(ctx: RunContext[AgentDeps]) -> AbstractContextManager[None]:
    """Tag spans under a chained request with the factory run, so separate traces can be joined on it."""
    metadata: dict[str, Any] = ctx.metadata if isinstance(ctx.metadata, dict) else {}
    values = {key: str(metadata[key]) for key in ("factory.run_id", "factory.trace_id") if metadata.get(key)}
    grant = ctx.deps.grant
    if grant is not None:
        values.setdefault("factory.run_id", grant.run_id)
    return logfire.set_baggage(**values)
