from __future__ import annotations

import re
import subprocess
import sys

import pytest

from factory.execution import ENV_VAR, EXECUTIONS, ExecutionSettings, execution_settings, parse_execution


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unset_or_blank_is_the_legacy_default(value: str | None) -> None:
    assert parse_execution(value) == ExecutionSettings(execution="legacy")
    assert parse_execution(value).sandbox_backend == "legacy"


def test_harness_sandbox_selects_the_harness_backend() -> None:
    settings = execution_settings({ENV_VAR: " harness-sandbox "})
    assert settings.execution == "harness-sandbox"
    assert settings.sandbox_backend == "harness"
    assert "RenderSandbox" in settings.consequence


@pytest.mark.parametrize("value", ["harness", "LEGACY", "workflows", "legacy,harness-sandbox"])
def test_unknown_values_fail_fast_naming_the_variable_and_choices(value: str) -> None:
    choices = re.escape("|".join(EXECUTIONS))
    with pytest.raises(ValueError, match=rf"{ENV_VAR}=.*is not one of {choices}"):
        parse_execution(value)


def test_the_settings_module_loads_no_other_factory_modules() -> None:
    code = "import sys, factory.execution; print(sorted(m for m in sys.modules if m.startswith('factory')))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "['factory', 'factory.execution']"


def test_the_workflow_worker_refuses_to_start_with_an_unknown_mode() -> None:
    import os

    env = {**os.environ, ENV_VAR: "harness"}
    result = subprocess.run(
        [sys.executable, "-c", "import factory.workflows.app"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "FACTORY_EXECUTION='harness' is not one of" in result.stderr
