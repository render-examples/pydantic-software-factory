from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic_ai import RunContext
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import Authority
from pydantic_ai.workspaces import (
    AuthorityWorkspace,
    CommandResult,
    Workspace,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceError,
    WorkspaceRef,
)
from pydantic_ai_harness.render_sandbox import RenderSandbox, RenderSandboxBackend

from factory.agents.tools import AgentDeps
from factory.agents.workspace import KILL_GRACE_SECONDS, limited_command
from factory.sandbox import APP_DIR, REPO_DIR

AS_RUNNER = f"{APP_DIR}/as-runner.sh"
# The harness supervisor's own deadline sits past `timeout --kill-after`, so the in-sandbox limit fires first and
# reports exit 124 the way the legacy backend does.
SUPERVISOR_SLACK_SECONDS = 10
_NO_HOST_FILES = "factory sandboxes don't copy files through the host: file tools use sandbox/fileops.py as the runner"


class RunnerSandboxBackend(RenderSandboxBackend):
    """Harness `RenderSandboxBackend` that runs every agent command as the unprivileged runner.

    Each command is wrapped exactly as the legacy backend wraps it (`timeout --kill-after`, 30-minute cap) and
    launched through `as-runner.sh`, which drops to the `factory` user under `env -i`. The harness's own supervisor
    and working-directory probe still run as the exec user; they carry no agent input.
    """

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        limited, seconds = limited_command(command, shell=shell, env=env, timeout=timeout)
        return await self.launch(
            ["bash", AS_RUNNER, "bash", "-c", limited],
            timeout=seconds + KILL_GRACE_SECONDS + SUPERVISOR_SLACK_SECONDS,
        )

    async def launch(self, argv: list[str], *, timeout: float) -> CommandResult:  # noqa: ASYNC109
        """Send the wrapped argv through the harness (no env: nothing from the host enters the sandbox)."""
        return await super().run(argv, timeout=timeout)

    async def read_bytes(self, path: str) -> bytes:
        raise WorkspaceError(_NO_HOST_FILES)

    async def write_bytes(self, path: str, data: bytes) -> None:
        raise WorkspaceError(_NO_HOST_FILES)


@dataclass(kw_only=True)
class FactorySandbox(RenderSandbox[AgentDeps]):
    """Attach-only `RenderSandbox`: a run without a factory-opened sandbox ref gets no workspace and fails closed.

    The factory creates every sandbox itself (snapshot, egress allow-list, sandbox group, credential scrub), so this
    capability never creates one. Repository files carry `authority='none'`: nobody on the factory's side wrote them.
    """

    allow_internet_access: bool = False
    working_dir: str | None = REPO_DIR
    authority: Authority = "none"

    def __post_init__(self) -> None:
        if self.allow_internet_access or self.env or self.desktop or self.working_dir != REPO_DIR:
            raise UserError("FactorySandbox only attaches to factory sandboxes: no internet, env or desktop options")
        super().__post_init__()

    def get_workspace(self, ctx: RunContext[AgentDeps], *, ref: WorkspaceRef | None) -> WorkspaceBackend | None:
        if ref is None or ref.provider != "render":
            return None
        backend = self.attach(ctx, ref)
        return AuthorityWorkspace(Workspace(backend), authority=self.authority, path_authority=self.path_authority)

    def attach(self, ctx: RunContext[AgentDeps], ref: WorkspaceRef) -> RunnerSandboxBackend:
        del ctx
        return RunnerSandboxBackend(client=self.client, ref=ref, allow_internet_access=False, working_dir=REPO_DIR)

    def backend(self, ref: WorkspaceRef) -> RenderSandboxBackend:
        return RunnerSandboxBackend(client=self.client, ref=ref, allow_internet_access=False, working_dir=REPO_DIR)
