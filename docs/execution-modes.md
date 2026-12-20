# Execution modes

`FACTORY_EXECUTION` on the `py-factory-workflows` service selects how agent runs reach the sandbox the factory opened
for them. The gateway never reads it: it only starts the six entry tasks, whose names don't change.

| `FACTORY_EXECUTION` | Agent commands and file tools | Status |
|---|---|---|
| unset, blank or `legacy` | `SandboxWorkspace` over the factory's own Sandbox client | default |
| `harness-sandbox` | Pydantic AI Harness `RenderSandbox`, attached to the factory's sandbox | opt-in |

Any other value fails fast: the worker refuses to start, `preflight` and `doctor` report it.

## Opting in

1. Set `FACTORY_EXECUTION` in the `py-factory-workflows` environment group (or in `.env` and run
   `uv run setup-render --env-groups --apply`, which copies it to that group only). Never put it in the gateway's
   group; `doctor --remote` flags it there.
2. Redeploy `py-factory-workflows`. The mode is read when the worker starts.
3. Run `uv run preflight` (or `doctor`) locally with the same value to see the mode it validated.

Switching between `legacy` and `harness-sandbox` is safe with runs in flight: each run picks its backend when its
agent starts, and both backends attach to the same factory-created sandboxes and snapshots.

## What stays the same in every mode

- The factory creates every sandbox itself, from the per-repository snapshot, with the repository's egress allow-list
  and in `FACTORY_SANDBOX_GROUP_ID`. Clone credentials are staged for host-controlled fetches and scrubbed before
  agents run. Verify, publishing, cancellation (sandbox termination) and spend budgets are unchanged.
- Agent commands run as the unprivileged `factory` user through `as-runner.sh` (`env -i`), wrapped in
  `timeout --kill-after` and capped at 30 minutes.
- File tools (`read_file`, `list_files`, `grep`, `edit_file`, `write_file`) send requests to `sandbox/fileops.py`
  through the run's workspace. Large requests are staged by the runner in chunks, never uploaded as root.
- Agent dependencies are JSON (`AgentDeps(repo)`); nothing live crosses into the agent run.

## `harness-sandbox`

`factory/agents/harness_sandbox.py` holds two classes:

- `FactorySandbox`, the harness `RenderSandbox` capability in attach-only mode. It overrides only `get_workspace`: a
  run without a factory sandbox ref gets no workspace, so a tool call fails closed with `WorkspaceUnavailableError`
  and no sandbox is created. A ref attaches through `RenderSandbox.backend(ref)`. It allows no internet access, sends
  no environment, and marks repository files `authority='none'` (nobody on the factory's side wrote them).
- `RunnerWorkspace`, a commands-only workspace around that harness `RenderSandboxBackend`. It wraps every command
  exactly as the legacy backend does and launches it through `as-runner.sh`. Being commands-only (like
  `SandboxWorkspace`), any file operation Pydantic AI builds runs as runner commands too; the harness's own file
  transfer, which runs as root, is never reached.

Consequences of opting in:

- The harness's command supervisor and its working-directory probe run as the exec user (root). They are
  harness-owned and carry no agent input; agent commands still drop to the runner. Every snapshot has `python3` on
  the exec user's `PATH` for the supervisor (`install-tools.sh`, checked by `verify.sh`).
- The harness doesn't retry Render API rate limits (429), and adds a status poll and a probe command per backend
  instance.
- A long command keeps one exec stream open for its whole duration; the legacy backend runs commands longer than 40
  seconds detached. Whether a quiet stream survives several minutes has to be checked on a live workspace.
