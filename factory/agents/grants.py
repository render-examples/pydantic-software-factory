"""Signed sandbox grants for the workflows runtime.

Under `FACTORY_EXECUTION=harness-workflows`, model requests and tool calls run as chained Render Workflows tasks, and
anyone with a Render API key that can trigger task runs can start those tasks directly with arguments of their
choosing. A grant ties a run's dependencies to the one agent and the one sandbox the factory opened for it: an
HMAC-SHA256 over the repository, agent ID, sandbox ID, run ID and expiry, keyed with `FACTORY_SANDBOX_SIGNING_KEY`,
which only the workflow service holds. Each agent's chained tasks refuse to load dependencies without a valid grant
for that agent, and the sandbox backend and the request guard re-check it before every command, file operation or
model call, so a forged task, one replayed after expiry, or one replayed into another agent's tasks (a read-only
agent's grant into the Implementer's unrestricted shell) can neither reach a sandbox nor send a model request.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pydantic_ai.workspaces import WorkspaceUnavailableError

from factory.execution import SIGNING_KEY_ENV, signing_key_problem

_CONTEXT = b"factory-sandbox-grant:v2"


class SandboxGrantError(WorkspaceUnavailableError):
    """A missing, tampered, mismatched or expired sandbox grant. Durable engines never retry it."""


@dataclass(frozen=True)
class SandboxGrant:
    agent_id: str
    sandbox_id: str
    run_id: str
    expires_at: int
    signature: str


Clock = Callable[[], float]


class GrantSigner:
    def __init__(self, key: bytes, *, clock: Clock = time.time) -> None:
        if len(key) < 32:
            raise ValueError("the sandbox grant key must be at least 32 bytes")
        self._key = key
        self._clock = clock

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> GrantSigner:
        env = os.environ if environment is None else environment
        if problem := signing_key_problem(env):
            raise SandboxGrantError(problem)
        return cls(env[SIGNING_KEY_ENV].strip().encode())

    def _mac(self, repo: str, agent_id: str, sandbox_id: str, run_id: str, expires_at: int) -> str:
        fields = (repo, agent_id, sandbox_id, run_id, str(expires_at))
        if any("\n" in field for field in fields):
            raise SandboxGrantError("grant fields must be single-line")
        message = b"\n".join((_CONTEXT, *(field.encode() for field in fields)))
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def sign(self, *, repo: str, agent_id: str, sandbox_id: str, run_id: str, ttl_seconds: int) -> SandboxGrant:
        if not (repo and agent_id and sandbox_id and run_id) or ttl_seconds <= 0:
            raise ValueError("a grant needs a repository, agent ID, sandbox ID, run ID and a positive lifetime")
        expires_at = int(self._clock()) + ttl_seconds
        signature = self._mac(repo, agent_id, sandbox_id, run_id, expires_at)
        return SandboxGrant(agent_id, sandbox_id, run_id, expires_at, signature)

    def verify(
        self, grant: SandboxGrant | None, *, repo: str, agent_id: str, sandbox_id: str | None = None
    ) -> SandboxGrant:
        """Return `grant` if it is authentic, unexpired, for `agent_id` and (when given) for `sandbox_id`; raise
        otherwise."""
        if grant is None:
            raise SandboxGrantError("this run carries no sandbox grant")
        expected = self._mac(repo, grant.agent_id, grant.sandbox_id, grant.run_id, grant.expires_at)
        if not hmac.compare_digest(expected.encode(), grant.signature.encode()):
            raise SandboxGrantError("the sandbox grant signature is invalid")
        if self._clock() >= grant.expires_at:
            raise SandboxGrantError("the sandbox grant has expired")
        if not agent_id or not hmac.compare_digest(grant.agent_id.encode(), agent_id.encode()):
            raise SandboxGrantError("the sandbox grant is for another agent")
        if sandbox_id is not None and not hmac.compare_digest(grant.sandbox_id.encode(), sandbox_id.encode()):
            raise SandboxGrantError("the sandbox grant is for another sandbox")
        return grant
