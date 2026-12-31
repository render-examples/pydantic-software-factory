from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from pydantic_ai import RunContext
from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import Authority
from pydantic_ai.workspaces import (
    AuthorityWorkspace,
    CommandResult,
    Workspace,
    WorkspaceBackend,
    WorkspaceCommand,
    WorkspaceRef,
)
from pydantic_ai_harness.render_sandbox import RenderSandbox, RenderSandboxBackend

from factory.agents.grants import GrantSigner
from factory.agents.tools import AgentDeps
from factory.agents.workspace import KILL_GRACE_SECONDS, limited_command
from factory.sandbox import APP_DIR, REPO_DIR

AS_RUNNER = f"{APP_DIR}/as-runner.sh"
# The harness supervisor's own deadline sits past `timeout --kill-after`, so the in-sandbox limit fires first and
# reports exit 124 the way the legacy backend does.
SUPERVISOR_SLACK_SECONDS = 10

Guard = Callable[[], None]


def _allow() -> None:
    return None


class RunnerWorkspace:
    """A commands-only workspace that runs every command as the runner through the harness's Render backend.

    Commands are wrapped exactly as the legacy `SandboxWorkspace` wraps them and launched through `as-runner.sh`,
    which drops to the `factory` user under `env -i`. Commands-only on purpose: Pydantic AI builds any file
    operation from `run`, so none reaches the harness's own file transfer, which runs as the exec user (root).

    `guard` runs before every operation and raises to refuse it. The workflows runtime re-verifies the run's signed
    sandbox grant there, so a grant that expires mid-run stops the next operation.
    """

    def __init__(self, sandbox: RenderSandboxBackend, *, guard: Guard = _allow) -> None:
        self._sandbox = sandbox
        self.guard = guard

    @property
    def ref(self) -> WorkspaceRef | None:
        return self._sandbox.ref

    async def working_dir(self) -> str:
        self.guard()
        return await self._sandbox.working_dir()

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        self.guard()
        limited, seconds = limited_command(command, shell=shell, env=env, timeout=timeout)
        # `env` is already in `limited`; the harness gets none, so nothing from the host enters the sandbox.
        return await self._sandbox.run(
            ["bash", AS_RUNNER, "bash", "-c", limited],
            timeout=seconds + KILL_GRACE_SECONDS + SUPERVISOR_SLACK_SECONDS,
        )


@dataclass(kw_only=True)
class FactorySandbox(RenderSandbox[AgentDeps]):
    """Attach-only `RenderSandbox`: a run without a factory-opened sandbox ref gets no workspace and fails closed.

    The factory creates every sandbox itself (snapshot, egress allow-list, sandbox group, credential scrub), which
    `RenderSandbox` can't, so this capability never creates one. Repository files carry `authority='none'`: nobody
    on the factory's side wrote them.
    """

    allow_internet_access: bool = False
    working_dir: str | None = REPO_DIR
    authority: Authority = "none"
    signer: GrantSigner | None = field(default=None, repr=False)
    """Set under the workflows runtime: every attach and operation needs a grant signed for this agent and sandbox."""
    agent_id: str | None = None
    """The agent whose grants this capability accepts; required with `signer`."""

    def __post_init__(self) -> None:
        if self.allow_internet_access or self.env or self.desktop or self.working_dir != REPO_DIR:
            raise UserError(
                "FactorySandbox only attaches to factory sandboxes: no internet access, env, desktop or working_dir "
                "options"
            )
        if self.signer is not None and not self.agent_id:
            raise UserError("a FactorySandbox that checks grants needs the agent_id they must be signed for")
        super().__post_init__()

    def get_workspace(self, ctx: RunContext[AgentDeps], *, ref: WorkspaceRef | None) -> WorkspaceBackend | None:
        # Without a ref the base class would create a sandbox; with one it would run commands as the exec user.
        if ref is None or ref.provider != "render":
            return None
        guard = self._grant_guard(ctx.deps, ref.id)
        guard()
        workspace = Workspace(RunnerWorkspace(self.backend(ref), guard=guard))
        return AuthorityWorkspace(workspace, authority=self.authority, path_authority=self.path_authority)

    def _grant_guard(self, deps: AgentDeps, sandbox_id: str) -> Guard:
        signer, agent_id = self.signer, self.agent_id
        if signer is None:
            return _allow
        assert agent_id is not None  # checked in __post_init__

        def guard() -> None:
            signer.verify(deps.grant, repo=deps.repo, agent_id=agent_id, sandbox_id=sandbox_id)

        return guard
