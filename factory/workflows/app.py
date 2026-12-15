from importlib import import_module

from render import Retry, Workflows

from factory import tracing
from factory.config import get_config
from factory.execution import execution_settings

# Fail the worker at startup, before any task registers, when FACTORY_EXECUTION is invalid.
EXECUTION = execution_settings()

tracing.configure("py-factory-workflows")
tracing.instrument_workflows(include_content=get_config().telemetry.include_content)

app = Workflows(default_retry=Retry(max_retries=0, wait_duration_ms=5_000, backoff_scaling=1))

for _module in ("triage", "spec_to_pr", "pr_review", "cancel", "refresh_snapshot", "autopilot"):
    import_module(f"factory.workflows.{_module}")
