from decimal import Decimal

from factory.config_model import (
    FactoryConfig,
    Labels,
    Limits,
    RepoConfig,
    SandboxSettings,
    SpendSettings,
    TelemetrySettings,
)

PROJECT_VENV = "/opt/factory/scratch/home/project-venv"

CONFIG = FactoryConfig(
    repos={
        # The factory's own repository, so a deployment of it works on itself. A fork renames this to its OWNER/NAME.
        # The install and verify commands mirror `make check`, minus shellcheck (not in the sandbox snapshot).
        # Pyright's PyPI wrapper fetches Node.js from nodejs.org on first use; install warms it into the snapshot.
        "render-examples/pydantic-software-factory": RepoConfig(
            base_branch="main",
            install=(
                f"UV_PROJECT_ENVIRONMENT={PROJECT_VENV} UV_PYTHON_DOWNLOADS=never "
                f"uv sync --frozen --no-install-project --python /opt/factory/venv/bin/python && "
                f"{PROJECT_VENV}/bin/pyright --version"
            ),
            verify=(
                f"{PROJECT_VENV}/bin/ruff check .",
                f"{PROJECT_VENV}/bin/ruff format --check .",
                f"{PROJECT_VENV}/bin/pyright --pythonpath {PROJECT_VENV}/bin/python",
                f"{PROJECT_VENV}/bin/python -m pytest -q",
            ),
            egress=("pypi.org", "files.pythonhosted.org", "nodejs.org"),
        ),
    },
    labels=Labels(
        triage="factory:triage",
        spec_approved="factory:spec-approved",
        pr_review="factory:pr-review",
        autopilot="factory:autopilot",
    ),
    command_prefix="/factory",
    minimum_permission="write",
    limits=Limits(
        repair_rounds=2,
        max_changed_files=200,
        max_file_bytes=1_000_000,
    ),
    sandbox=SandboxSettings(timeout_seconds=4 * 60 * 60),
    spend=SpendSettings(agent_run_usd=Decimal(20), repo_day_usd=Decimal(100), day_usd=Decimal(250)),
    telemetry=TelemetrySettings(include_content=False),
)
