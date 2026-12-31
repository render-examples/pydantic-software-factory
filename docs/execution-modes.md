# Execution modes

`FACTORY_EXECUTION` on the `py-factory-workflows` service selects how agent runs reach the sandbox the factory opened
for them. The gateway never reads it: it only starts the six entry tasks, whose names don't change.

| `FACTORY_EXECUTION` | Agent commands and file tools | Status |
|---|---|---|
| unset, blank or `legacy` | `SandboxWorkspace` over the factory's own Sandbox client | default |
| `harness-sandbox` | Pydantic AI Harness `RenderSandbox`, attached to the factory's sandbox | opt-in |
| `harness-workflows` | the same, with each model request, shell command and file write as a chained Render Workflows task (`RenderWorkflows`) | opt-in |

Any other value fails fast: the worker refuses to start, `preflight` and `doctor` report it.

## Opting in

1. Set `FACTORY_EXECUTION` in the `py-factory-workflows` environment group (or in `.env` and run
   `uv run setup-render --env-groups --apply`, which copies it to that group only). Never put it in the gateway's
   group; `doctor --remote` flags it there.
2. Redeploy `py-factory-workflows`. The mode is read when the worker starts.
3. Run `uv run preflight` (or `doctor`) locally with the same value to see the mode it validated.

Switching between `legacy` and `harness-sandbox` is safe with runs in flight: each run picks its backend when its
agent starts, and both backends attach to the same factory-created sandboxes and snapshots.

**Switching to or from `harness-workflows` is not.** A run started in that mode keeps starting `<agent>__*` tasks,
which fail on a deploy that doesn't register them. Drain first: wait until no run is in flight (`uv run doctor`
reports "runs in flight" from `py-factory-db`), or `/factory cancel` the open ones, then change the variable and
redeploy. While `harness-workflows` is on, deploy only when no runs are in flight, for the same reason: how Render
routes a chained run started by an older deploy is unverified.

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

## `harness-workflows`

Requires `FACTORY_SANDBOX_SIGNING_KEY` (at least 32 random bytes, e.g. `openssl rand -hex 32`) in the
`py-factory-workflows` group only; the worker refuses to start without it, and `setup-render --env-groups` never copies
it to the gateway.

`factory/workflows/durable_agents.py` builds the four agents at import with `RenderWorkflows`, so the worker registers
66 tasks instead of 6: the six entry tasks plus 15 generated `<agent>__*` tasks per agent. Agent runs still start in
the entry tasks, which keep 0 retries; `with_run`, the event log, run ownership, verify and publishing are unchanged.

| Operation | Where it runs | Render task options |
|---|---|---|
| Model requests | `<agent>__model.request` | 2 retries, 600 s |
| `run_command`, `edit_file`, `write_file` | `<agent>__function_toolset__{shell,files}.call_tool` | 0 retries, 31 min |
| `read_file`, `list_files`, `grep` | the entry task (`durable=False`) | n/a |
| Workspace commands from the entry task (including those three tools' fileops calls) | `<agent>__capability__workspace.call` | 1 retry, 120 s |
| Spend budget reads and accruals | `<agent>__capability__spend_limits.{now,read,accrue}` | 1 retry, 120 s |

The read-only file tools skip their own `call_tool` task, but their sandbox command still runs as a
`workspace.call` task: core sends every workspace call made from the entry task through the durable capability.

### Direct task access and what is enforced

Anyone whose Render API key can trigger task runs in the workspace can start the generated tasks directly with
arguments of their choosing. Render's scoped API keys grant "Run workflow tasks" per workspace; they can't be limited to
a workflow or a task (see [Render API keys](configuration.md#render-api-keys)). So the factory enforces this in code:

- **Signed sandbox grants.** Each agent run gets a grant in its JSON deps: an HMAC-SHA256 over the repository, agent
  ID, sandbox ID, run ID and expiry (the sandbox lifetime, `sandbox.timeout_seconds`) keyed with
  `FACTORY_SANDBOX_SIGNING_KEY`. Each agent's chained tasks decode the deps through a type that verifies the grant was
  signed for that agent, so a task started without a valid one, or with another agent's (a read-only agent's grant
  replayed into `implementer__function_toolset__shell.call_tool`), fails as an invalid request before it runs.
  `FactorySandbox` checks the grant against the agent and the sandbox ref at attach, and `RunnerWorkspace` again before
  every command, which every file operation is built from (constant-time compare, expiry), failing closed.
- **Model calls.** A guard wraps the model inside every `<agent>__model.*` task (`request`, `request_stream`,
  `count_tokens`, `compact_messages`): without a valid grant for that agent, or with a spend budget already exhausted,
  the provider is never called.
- **Least-privilege gateway key.** Give the gateway its own key (`RENDER_GATEWAY_API_KEY` in `.env`) with only "Run
  workflow tasks", so it can't read task-run inputs, which is where grants live. `doctor --remote` checks this.

Not enforced:

- A caller who can read task-run inputs (a key with Workflows Read, such as the workflow service's own key) can replay a
  grant until it expires. Its model requests are refused once a budget is spent, but their cost is not accrued, because
  `SpendLimits` accrues in the entry task after the chained request returns.
- Any key that can trigger task runs can still start the entry tasks, as before this mode.

### Consequences

- **Retention.** Render keeps task state, including prompts, model output, tool arguments and results (issue text and
  repository content), for 30 days, whatever `telemetry.include_content` says. See
  [Observability](configuration.md#observability-logfire).
- **Tracing.** Spans from chained tasks land in separate Logfire traces. Agent runs carry `factory.run_id`,
  `factory.trace_id` and the `trace_context` in their metadata, and chained model requests set `factory.run_id` and
  `factory.trace_id` as baggage, so you can join the traces on them. Restoring the parent trace in chained tasks is a
  follow-up.
- **Latency and cost.** One task run (and instance) per model request, tool call, workspace call and spend operation.
  Each chained task builds a fresh harness sandbox backend, so every command in a chained `shell.call_tool` or
  `workspace.call` costs a sandbox status read, a working-directory probe (run as root) and the exec itself, on top
  of the task run's own start-up. Render limits chained runs to 1000 per minute per workspace, and the harness doesn't
  retry Render API 429s, so a burst over a Render API rate limit fails the command instead of waiting. Each chained
  spend operation and model task opens its own Postgres pool (see
  [Connection budget](configuration.md#database)).
- **Errors.** An error inside a chained task comes back with its class only when it is one of Pydantic AI's
  non-retryable errors. A spend refusal raised inside a chained model request returns as `UsageLimitExceeded`; its
  message starts with a fixed marker (`SPEND_REFUSED` in `factory/agents/errors.py`), so the run still fails with
  `spend_limit`.
- **Task size.** Each model request carries the message history, limited by Render to 4 MB of arguments.
  `ClearToolResults` keeps it well below that.
