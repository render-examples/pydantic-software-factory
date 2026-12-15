from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel
from pydantic_ai import FunctionToolset, RunContext
from pydantic_ai.capabilities import AbstractCapability, CompactionThreshold
from pydantic_ai_harness import ClearToolResults, DetectLoops, Shell
from pydantic_ai_harness.repair_tool_arguments import RepairToolArguments

from factory.agents.files import FileOpRefused, SandboxFiles
from factory.agents.grants import SandboxGrant
from factory.sandbox import REPO_DIR

READ_ONLY_COMMANDS = (
    "git",
    "rg",
    "grep",
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "find",
    "sort",
    "uniq",
    "cut",
    "diff",
    "file",
    "stat",
    "tree",
    "jq",
)
SHELL_TIMEOUT_SECONDS = 30
SHELL_OUTPUT_CHARS = 30_000
TOOL_RETRIES = 3
COMPACT_AFTER_TOKENS = 120_000


@dataclass(frozen=True)
class AgentDeps:
    """JSON-serializable run dependencies: tools reach the sandbox through `ctx.workspace`, never through deps."""

    repo: str
    grant: SandboxGrant | None = None
    """Set only under the workflows runtime, where chained tasks must prove which sandbox they may use."""


def _files(ctx: RunContext[AgentDeps]) -> SandboxFiles:
    return SandboxFiles(ctx.workspace, REPO_DIR)


class TextEdit(BaseModel):
    old_text: str
    new_text: str


async def read_file(ctx: RunContext[AgentDeps], path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file with line numbers. `offset` is the first line (1-based); `limit` caps the lines shown."""
    try:
        result = await _files(ctx).request("read", path=path, offset=offset, limit=limit)
    except FileOpRefused as error:
        return f"Error: {error}"
    if result.get("binary"):
        return f"{result['path']} is a binary file ({result['size']} bytes)."
    total, end = int(result["total"]), int(result["end"])
    if total == 0:
        return f"{result['path']} is empty."
    text = str(result["text"])
    if end < total:
        text += f"\n[lines {result['start']}-{end} of {total}; continue with offset={end + 1}]"
    return text


async def list_files(ctx: RunContext[AgentDeps], path: str = ".", glob: str = "") -> str:
    """List files under a directory, recursively, honoring .gitignore. `glob` filters names, such as `*.py`."""
    try:
        result = await _files(ctx).request("list", path=path, glob=glob)
    except FileOpRefused as error:
        return f"Error: {error}"
    files = [str(name) for name in result["files"]]
    return _listing(files, bool(result["truncated"]), "No files.")


async def grep(
    ctx: RunContext[AgentDeps],
    pattern: str,
    path: str = ".",
    glob: str = "",
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
) -> str:
    """Search file contents with ripgrep, reporting `path:line:text`. `pattern` is a regex unless `literal`."""
    try:
        result = await _files(ctx).request(
            "grep", pattern=pattern, path=path, glob=glob, ignore_case=ignore_case, literal=literal, context=context
        )
    except FileOpRefused as error:
        return f"Error: {error}"
    matches = [str(line) for line in result["matches"]]
    return _listing(matches, bool(result["truncated"]), "No matches.")


async def edit_file(ctx: RunContext[AgentDeps], path: str, edits: list[TextEdit]) -> str:
    """Replace text in a file. Each `old_text` must occur exactly once when its edit applies; edits apply in order,
    and none apply unless all do."""
    try:
        result = await _files(ctx).request("edit", path=path, edits=[edit.model_dump() for edit in edits])
    except FileOpRefused as error:
        return f"Error: {error}"
    return f"Edited {result['path']} ({result['edits']} replacement{'s' if result['edits'] != 1 else ''})."


async def write_file(ctx: RunContext[AgentDeps], path: str, content: str) -> str:
    """Create or overwrite a UTF-8 text file, creating missing directories."""
    try:
        result = await _files(ctx).request("write", path=path, content=content)
    except FileOpRefused as error:
        return f"Error: {error}"
    return f"{'Created' if result['created'] else 'Wrote'} {result['path']} ({result['bytes']} bytes)."


def _listing(lines: list[str], truncated: bool, empty: str) -> str:
    if not lines:
        return empty
    text = "\n".join(lines)
    return f"{text}\n[results truncated; narrow the path or pattern]" if truncated else text


READ_ONLY_FILE_TOOLS = ("read_file", "list_files", "grep")


def file_tools(*, writes: bool) -> FunctionToolset[AgentDeps]:
    """The fileops tools. Read-only ones are `durable=False`: under the workflows runtime they run in the agent's
    own task instead of each starting a chained task (elsewhere the flag has no effect)."""
    toolset = FunctionToolset[AgentDeps](max_retries=TOOL_RETRIES, id="files")
    toolset.add_function(read_file, durable=False)
    toolset.add_function(list_files, durable=False)
    toolset.add_function(grep, durable=False)
    if writes:
        toolset.add_function(edit_file)
        toolset.add_function(write_file)
    return toolset


def capabilities(*, writes: bool) -> list[AbstractCapability[AgentDeps]]:
    if writes:
        shell = Shell[AgentDeps](
            denied_commands=[],
            default_timeout=SHELL_TIMEOUT_SECONDS,
            max_output_chars=SHELL_OUTPUT_CHARS,
            tools=["run_command"],
        )
    else:
        shell = Shell[AgentDeps](
            allowed_commands=READ_ONLY_COMMANDS,
            denied_operators=[">", ">>"],
            default_timeout=SHELL_TIMEOUT_SECONDS,
            max_output_chars=SHELL_OUTPUT_CHARS,
            tools=["run_command"],
        )
    return [
        shell,
        CompactionThreshold(tokens=COMPACT_AFTER_TOKENS),
        ClearToolResults[AgentDeps](keep_pairs=6, min_clear_tokens=20_000),
        DetectLoops[AgentDeps](),
        RepairToolArguments[AgentDeps](),
    ]
