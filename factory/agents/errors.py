from __future__ import annotations

from typing import Literal

# Starts the message of a spend refusal raised by the request guard inside a chained model request. That error comes
# back to the entry task as a plain `UsageLimitExceeded` with its message intact, and `run_agent` maps one carrying
# this marker to `spend_limit` instead of `max_turns`.
SPEND_REFUSED = "factory: spend budget exhausted"

AgentErrorCode = Literal["timeout", "max_turns", "spend_limit", "invalid_submission", "output_invalid", "agent_error"]


class AgentError(Exception):
    def __init__(self, agent_id: str, code: AgentErrorCode, message: str) -> None:
        super().__init__(message)
        self.agent_id = agent_id
        self.code: AgentErrorCode = code
