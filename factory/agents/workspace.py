from __future__ import annotations

from collections.abc import Mapping

from pydantic_ai.workspaces import CommandResult, WorkspaceCommand, WorkspaceRef

from factory.sandbox import REPO_DIR, Sandbox, shq

DEFAULT_COMMAND_SECONDS = 30
MAX_COMMAND_SECONDS = 30 * 60
KILL_GRACE_SECONDS = 5


def sandbox_ref(sandbox: Sandbox) -> WorkspaceRef:
    """The workspace ref for the sandbox the factory opened for a run, the same in every execution mode."""
    return WorkspaceRef(provider="render", id=sandbox.id)


def limited_command(
    command: WorkspaceCommand, *, shell: bool, env: Mapping[str, str] | None, timeout: float | None
) -> tuple[str, float]:
    """The shell text that runs `command` under `timeout --kill-after`, and its limit in seconds.

    Both sandbox backends run this text as the runner, so commands behave the same in every execution mode.
    """
    text = _command_text(command, shell=shell)
    if env:
        text = f"export {' '.join(f'{key}={shq(value)}' for key, value in sorted(env.items()))}\n{text}"
    seconds = min(timeout or DEFAULT_COMMAND_SECONDS, MAX_COMMAND_SECONDS)
    return f"timeout --kill-after={KILL_GRACE_SECONDS}s {seconds:g} bash -c {shq(text)}", seconds


def _command_text(command: WorkspaceCommand, *, shell: bool) -> str:
    if not isinstance(command, str):
        return " ".join(shq(part) for part in command)
    return command if shell else shq(command)


class SandboxWorkspace:
    """The legacy backend: a commands-only workspace over the factory's own Sandbox client."""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox
        self.ref = sandbox_ref(sandbox)

    async def working_dir(self) -> str:
        return REPO_DIR

    async def run(
        self,
        command: WorkspaceCommand,
        *,
        shell: bool = False,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> CommandResult:
        limited, seconds = limited_command(command, shell=shell, env=env, timeout=timeout)
        result = await self.sandbox.exec(limited, timeout_seconds=seconds + KILL_GRACE_SECONDS, as_runner=True)
        return CommandResult(exit_code=result.exit_code, stdout=result.stdout, stderr=result.stderr)
