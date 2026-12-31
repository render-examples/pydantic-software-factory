from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError
from pydantic_ai import Agent, UsageLimits
from pydantic_ai.exceptions import RunTimedOut, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.models import Model
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef
from pydantic_ai_harness import SpendLimits
from pydantic_ai_harness.spend_limits import SpendLimitExceeded

from factory.agents.backends import SandboxBackend, backend_for
from factory.agents.definition import AgentDefinition
from factory.agents.errors import SPEND_REFUSED, AgentError
from factory.agents.grants import SandboxGrant
from factory.agents.registry import get_agent
from factory.agents.tools import AgentDeps
from factory.agents.workspace import sandbox_ref
from factory.events import EventIds, FactoryEvent, emit
from factory.sandbox import Sandbox

DEFAULT_TIMEOUT_SECONDS = 30 * 60


class DurableAgents(Protocol):
    """Agents built once at import with `RenderWorkflows` (the workflows runtime), supplied by `factory.workflows`."""

    def agent(self, agent_id: str) -> Agent[AgentDeps, BaseModel]: ...

    def grant(self, *, agent_id: str, repo: str, sandbox_id: str, run_id: str) -> SandboxGrant: ...


async def run_agent(
    agent: AgentDefinition | str,
    message: str,
    *,
    event_ids: EventIds,
    sandbox: Sandbox,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    model: Model | str | None = None,
    spend: SpendLimits[AgentDeps] | None = None,
    backend: SandboxBackend | None = None,
    durable: DurableAgents | None = None,
) -> BaseModel:
    definition = get_agent(agent) if isinstance(agent, str) else agent
    if not message:
        raise ValueError("agent message must not be empty")
    prepared = (
        _durable_run(definition, event_ids, sandbox, durable, model=model, spend=spend, backend=backend)
        if durable is not None
        else _inprocess_run(definition, event_ids, sandbox, model=model, spend=spend, backend=backend)
    )
    try:
        result = await prepared.agent.run(
            message,
            deps=prepared.deps,
            usage_limits=UsageLimits(request_limit=definition.max_turns),
            timeout=timeout_seconds,
            workspace=prepared.workspace,
            metadata=prepared.metadata,
        )
        output = definition.output_type.model_validate(result.output.model_dump(mode="json", by_alias=True))
    except SpendLimitExceeded as error:
        raise AgentError(definition.id, "spend_limit", str(error)) from error
    except UsageLimitExceeded as error:
        # A guard's spend refusal inside a chained model request crosses the task boundary as this base class.
        code = "spend_limit" if SPEND_REFUSED in str(error) else "max_turns"
        raise AgentError(definition.id, code, str(error)) from error
    except RunTimedOut as error:
        raise AgentError(definition.id, "timeout", str(error)) from error
    except UnexpectedModelBehavior as error:
        raise AgentError(definition.id, "invalid_submission", str(error)) from error
    except ValidationError as error:
        raise AgentError(definition.id, "output_invalid", str(error)) from error
    usage = result.usage
    emit(
        FactoryEvent(
            trace_id=event_ids.trace_id,
            type="agent.finished",
            payload={
                "agent_id": definition.id,
                "requests": usage.requests,
                "tool_calls": usage.tool_calls,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cost_usd": float(usage.cost) if usage.cost is not None else None,
            },
            run_id=event_ids.run_id,
            repo=event_ids.repo,
            subject=event_ids.subject,
        )
    )
    return output


@dataclass(frozen=True)
class _PreparedRun:
    agent: Agent[AgentDeps, BaseModel]
    deps: AgentDeps
    workspace: WorkspaceBackend | WorkspaceRef
    metadata: dict[str, Any] | None = None


def _inprocess_run(
    definition: AgentDefinition,
    event_ids: EventIds,
    sandbox: Sandbox,
    *,
    model: Model | str | None,
    spend: SpendLimits[AgentDeps] | None,
    backend: SandboxBackend | None,
) -> _PreparedRun:
    chosen = backend or backend_for()
    agent = definition.build(model=model, extra=(*chosen.capabilities(), *((spend,) if spend else ())))
    return _PreparedRun(agent, AgentDeps(repo=event_ids.repo), chosen.workspace_for(sandbox))


def _durable_run(
    definition: AgentDefinition,
    event_ids: EventIds,
    sandbox: Sandbox,
    durable: DurableAgents,
    *,
    model: Model | str | None,
    spend: SpendLimits[AgentDeps] | None,
    backend: SandboxBackend | None,
) -> _PreparedRun:
    if model is not None or spend is not None or backend is not None:
        raise ValueError("durable agents are built at import with their model, spend limits and sandbox")
    grant = durable.grant(agent_id=definition.id, repo=event_ids.repo, sandbox_id=sandbox.id, run_id=event_ids.run_id)
    return _PreparedRun(
        durable.agent(definition.id),
        AgentDeps(repo=event_ids.repo, grant=grant),
        sandbox_ref(sandbox),
        _run_metadata(event_ids),
    )


def _run_metadata(event_ids: EventIds) -> dict[str, Any]:
    """Crosses into every chained task: chained spans land in separate traces, joined on these IDs."""
    from factory.tracing import carrier

    metadata: dict[str, Any] = {
        "factory.run_id": event_ids.run_id,
        "factory.trace_id": event_ids.trace_id,
        "factory.repo": event_ids.repo,
    }
    if (context := carrier()) is not None:
        metadata["trace_context"] = context
    return metadata
