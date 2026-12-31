from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

ENV_VAR = "FACTORY_EXECUTION"
Execution = Literal["legacy", "harness-sandbox"]
EXECUTIONS: tuple[Execution, ...] = get_args(Execution)
DEFAULT_EXECUTION: Execution = "legacy"
DOCS = "docs/execution-modes.md"

_CONSEQUENCES: Mapping[Execution, str] = {
    "legacy": "agent commands go through the factory's own Sandbox client (the default)",
    "harness-sandbox": (
        f"agent commands go through Pydantic AI Harness RenderSandbox, attached to the factory's sandbox; see {DOCS}"
    ),
}


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    execution: Execution = DEFAULT_EXECUTION

    @property
    def sandbox_backend(self) -> Literal["legacy", "harness"]:
        return "legacy" if self.execution == "legacy" else "harness"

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
