from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from importlib import import_module
from typing import TYPE_CHECKING

from render import Retry, TaskContext, Workflows

from factory import tracing
from factory.config import get_config
from factory.execution import startup_settings

if TYPE_CHECKING:
    from factory.workflows.durable_agents import RenderWorkflowsAgents

# Fail the worker at startup, before any task registers, when FACTORY_EXECUTION is invalid or a mode's
# requirements (the sandbox grant key for harness-workflows) are missing.
EXECUTION = startup_settings()

tracing.configure("py-factory-workflows")
tracing.instrument_workflows(include_content=get_config().telemetry.include_content)

app = Workflows(default_retry=Retry(max_retries=0, wait_duration_ms=5_000, backoff_scaling=1))
durable_agents: RenderWorkflowsAgents | None = None


def activate(ctx: TaskContext) -> AbstractContextManager[None]:
    """Let agent runs inside this entry task chain their operations (a no-op unless harness-workflows)."""
    return durable_agents.activate(ctx) if durable_agents is not None else nullcontext()


for _module in ("triage", "spec_to_pr", "pr_review", "cancel", "refresh_snapshot", "autopilot"):
    import_module(f"factory.workflows.{_module}")

if EXECUTION.agent_runtime == "workflows":
    # Built at import so the generated <agent>__* tasks register before the worker starts; every instance of one
    # deploy imports this module with the same environment, so they all register the same tasks.
    durable_agents = import_module("factory.workflows.durable_agents").production(app)
