from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

ENV_VAR = "FACTORY_EXECUTION"
Execution = Literal["legacy", "harness-sandbox", "harness-workflows"]
EXECUTIONS: tuple[Execution, ...] = get_args(Execution)
DEFAULT_EXECUTION: Execution = "legacy"
DOCS = "docs/execution-modes.md"
SIGNING_KEY_ENV = "FACTORY_SANDBOX_SIGNING_KEY"
MIN_SIGNING_KEY_BYTES = 32

_CONSEQUENCES: Mapping[Execution, str] = {
    "legacy": "agent commands go through the factory's own Sandbox client (the default)",
    "harness-sandbox": (
        f"agent commands go through Pydantic AI Harness RenderSandbox, attached to the factory's sandbox; see {DOCS}"
    ),
    "harness-workflows": (
        "each model request, shell command and file write runs as a chained Render Workflows task; task state "
        "(prompts, tool I/O, repository text) is kept by Render for 30 days and chained spans land in separate "
        f"traces. Drain runs before changing the mode or deploying; see {DOCS}"
    ),
}


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    execution: Execution = DEFAULT_EXECUTION

    @property
    def sandbox_backend(self) -> Literal["legacy", "harness"]:
        return "legacy" if self.execution == "legacy" else "harness"

    @property
    def agent_runtime(self) -> Literal["inprocess", "workflows"]:
        return "workflows" if self.execution == "harness-workflows" else "inprocess"

    @property
    def consequence(self) -> str:
        return _CONSEQUENCES[self.execution]


def parse_execution(value: str | None) -> ExecutionSettings:
    """Parse `FACTORY_EXECUTION`; unset or blank is the default, and anything unknown fails fast."""
    text = (value or "").strip()
    if not text:
        return ExecutionSettings()
    if text not in EXECUTIONS:
        allowed = "|".join(EXECUTIONS)
        raise ValueError(f"{ENV_VAR}={text!r} is not one of {allowed} (see {DOCS})")
    return ExecutionSettings.model_validate({"execution": text})


def execution_settings(environment: Mapping[str, str] | None = None) -> ExecutionSettings:
    return parse_execution((os.environ if environment is None else environment).get(ENV_VAR))


def signing_key_problem(environment: Mapping[str, str] | None = None) -> str | None:
    """Why `FACTORY_SANDBOX_SIGNING_KEY` can't sign sandbox grants, or `None` when it can."""
    value = (os.environ if environment is None else environment).get(SIGNING_KEY_ENV, "")
    if len(value.strip().encode()) < MIN_SIGNING_KEY_BYTES:
        return (
            f"{SIGNING_KEY_ENV} must be set to at least {MIN_SIGNING_KEY_BYTES} random bytes on the workflow service "
            f"only (for example `openssl rand -hex 32`) when {ENV_VAR}=harness-workflows; see {DOCS}"
        )
    return None


def startup_settings(environment: Mapping[str, str] | None = None) -> ExecutionSettings:
    """The worker's settings, refusing to start a mode whose requirements are missing."""
    settings = execution_settings(environment)
    if settings.agent_runtime == "workflows" and (problem := signing_key_problem(environment)):
        raise ValueError(problem)
    return settings
