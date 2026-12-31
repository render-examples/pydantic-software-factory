from __future__ import annotations

import base64
import contextlib
import json
from typing import Any, cast
from uuid import uuid4

from pydantic_ai.workspaces import CommandResult, Workspace

from factory.sandbox import APP_DIR, RUNNER_TMP, SANDBOX_PYTHON

FILEOPS = f"{APP_DIR}/fileops.py"
# A cheap pre-check, not the real limit: each backend quotes and wraps the argv further (the legacy path shell-quotes
# it three times) and raises ValueError when the final command is too long, and then the request is staged.
INLINE_ARGV_BYTES = 64 * 1024
STAGE_CHUNK_BYTES = 48 * 1024
TIMEOUT_SECONDS = 30
_APPEND = 'umask 077 && mkdir -p -- "${2%/*}" && printf %s "$1" | base64 -d >> "$2"'


class FileOpRefused(Exception): ...


class SandboxFiles:
    """Sends requests to `sandbox/fileops.py` through the run's workspace, so every backend runs it as the runner.

    Small requests travel as one argument. Larger ones (or ones a backend refuses to send with `ValueError`) are
    staged into the runner's tmp directory with chunked base64 appends and passed with `--request-file`.
    """

    def __init__(self, workspace: Workspace, root: str) -> None:
        self._workspace = workspace
        self._root = root

    async def request(self, op: str, **fields: object) -> dict[str, Any]:
        payload = json.dumps({"op": op, "root": self._root, **fields}, separators=(",", ":"))
        argv = [SANDBOX_PYTHON, "-I", FILEOPS, payload]
        result: CommandResult | None = None
        if len(json.dumps(argv, ensure_ascii=True)) <= INLINE_ARGV_BYTES:
            try:
                result = await self._workspace.run(argv, timeout=TIMEOUT_SECONDS)
            except ValueError:
                result = None
        if result is None:
            result = await self._staged(payload)
        try:
            response: object = json.loads(result.stdout)
        except ValueError:
            response = None
        if result.exit_code != 0 or not isinstance(response, dict):
            detail = (result.stdout or result.stderr).strip()[-500:]
            raise RuntimeError(f"fileops {op} exited {result.exit_code}: {detail}")
        body = cast(dict[str, Any], response)
        if "error" in body:
            raise FileOpRefused(str(body["error"]))
        return body

    async def _staged(self, payload: str) -> CommandResult:
        staged = f"{RUNNER_TMP}/fileops-{uuid4().hex}.json"
        encoded = base64.b64encode(payload.encode()).decode("ascii")
        try:
            for start in range(0, len(encoded), STAGE_CHUNK_BYTES):
                chunk = encoded[start : start + STAGE_CHUNK_BYTES]
                appended = await self._workspace.run(
                    ["bash", "-c", _APPEND, "stage", chunk, staged], timeout=TIMEOUT_SECONDS
                )
                if appended.exit_code != 0:
                    raise RuntimeError(f"could not stage a fileops request: {appended.stderr.strip()[-500:]}")
            # fileops.py deletes the request file once it has read it.
            return await self._workspace.run(
                [SANDBOX_PYTHON, "-I", FILEOPS, "--request-file", staged], timeout=TIMEOUT_SECONDS
            )
        except Exception:
            # Not on cancellation: the cleanup command would then hold the cancelled task for up to its timeout.
            with contextlib.suppress(Exception):
                await self._workspace.run(["rm", "-f", "--", staged], timeout=TIMEOUT_SECONDS)
            raise
