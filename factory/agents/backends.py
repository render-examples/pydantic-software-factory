from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.workspaces import WorkspaceBackend, WorkspaceRef

from factory.agents.harness_sandbox import FactorySandbox
from factory.agents.tools import AgentDeps
from factory.agents.workspace import SandboxWorkspace
from factory.execution import ExecutionSettings, execution_settings
from factory.sandbox import Sandbox


class SandboxBackend(Protocol):
    """How an agent run reaches the sandbox the factory opened for it."""

    def capabilities(self) -> Sequence[AbstractCapability[AgentDeps]]: ...

    def workspace_for(self, sandbox: Sandbox) -> WorkspaceBackend | WorkspaceRef: ...


class LegacyBackend:
    """`SandboxWorkspace` over the factory's own Sandbox client (the default)."""

    def capabilities(self) -> Sequence[AbstractCapability[AgentDeps]]:
        return ()

    def workspace_for(self, sandbox: Sandbox) -> WorkspaceBackend | WorkspaceRef:
        return SandboxWorkspace(sandbox)


class HarnessBackend:
    """Pydantic AI Harness `RenderSandbox`, attached by ref to the sandbox the factory opened."""

    def __init__(self, sandbox: FactorySandbox | None = None) -> None:
        self.sandbox = sandbox if sandbox is not None else FactorySandbox()

    def capabilities(self) -> Sequence[AbstractCapability[AgentDeps]]:
        return (self.sandbox,)

    def workspace_for(self, sandbox: Sandbox) -> WorkspaceBackend | WorkspaceRef:
        return WorkspaceRef(provider="render", id=sandbox.id)


def backend_for(settings: ExecutionSettings | None = None) -> SandboxBackend:
    resolved = settings or execution_settings()
    return HarnessBackend() if resolved.sandbox_backend == "harness" else LegacyBackend()
