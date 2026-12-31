"""Diagnose local configuration and optional read-only deployed dependencies."""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import cast

import httpx
from render import Render

from scripts.common import Check, load_environment, normalize_gateway_url, print_checks
from scripts.database import database_checks
from scripts.preflight import local_checks
from scripts.setup_github import validate_or_apply
from scripts.setup_render import (
    GATEWAY_GROUP,
    GATEWAY_KEY_SOURCE,
    WORKFLOWS_GROUP,
    WORKFLOWS_ONLY_KEYS,
    GeneratedRenderApi,
    RenderEnvApi,
)

LINK_DATABASE_HINT = (
    f"run `uv run setup-render --link-database --apply`, then redeploy {WORKFLOWS_GROUP} "
    "(see docs/configuration.md#database)"
)
LOCAL_DATABASE_HINT = (
    "locally, use py-factory-db's external URL with ?sslmode=verify-full&sslrootcert=system "
    "and allow your IP on py-factory-db"
)


async def _gateway_checks(url: str) -> list[Check]:
    checks: list[Check] = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        for path in ("/health", "/ready"):
            try:
                response = await client.get(f"{url}{path}")
                body = response.json()
                ok = response.status_code == 200 and body.get("status") in {"ok", "ready"}
                checks.append(Check(f"gateway {path}", ok, f"HTTP {response.status_code}"))
            except Exception as error:
                checks.append(Check(f"gateway {path}", False, str(error)))
    return checks


def _render_group_check(environment: dict[str, str]) -> Check:
    api_key = environment.get("RENDER_API_KEY", "")
    workspace = environment.get("RENDER_WORKSPACE_ID", "")
    group_id = environment.get("FACTORY_SANDBOX_GROUP_ID", "")
    if not (api_key and workspace and group_id):
        return Check("sandbox group", False, "RENDER_API_KEY, RENDER_WORKSPACE_ID, or FACTORY_SANDBOX_GROUP_ID missing")
    try:
        group = Render(token=api_key, owner_id=workspace).sandboxes.get_group(group_id)
    except Exception as error:
        return Check("sandbox group", False, str(error))
    return Check("sandbox group", group.id == group_id, f"{group.name} ({group.region})")


def _database_section(environment: dict[str, str]) -> list[Check]:
    checks = database_checks(environment)
    return [
        Check(check.name, check.ok, f"{check.detail}; {LOCAL_DATABASE_HINT}", check.required)
        if check.name == "database connects" and not check.ok
        else check
        for check in checks
    ]


def _workflows_database_check(environment: dict[str, str], api: RenderEnvApi | None = None) -> Check:
    name = "workflows DATABASE_URL"
    try:
        if api is None:
            api = GeneratedRenderApi.from_environment(environment)
        group_id = api.env_group_id(WORKFLOWS_GROUP)
        if group_id is None:
            return Check(name, False, f"env group {WORKFLOWS_GROUP} not found; apply the Blueprint first")
        keys = api.env_group_keys(group_id)
    except Exception as error:
        return Check(name, False, str(error))
    if "DATABASE_URL" not in keys:
        return Check(name, False, f"missing from env group {WORKFLOWS_GROUP}; {LINK_DATABASE_HINT}")
    return Check(name, True, f"set in env group {WORKFLOWS_GROUP}")


def _workflows_only_keys_check(environment: dict[str, str], api: RenderEnvApi | None = None) -> Check:
    name = "workflow-only settings"
    try:
        api = api or GeneratedRenderApi(environment["RENDER_API_KEY"], environment["RENDER_WORKSPACE_ID"])
        group_id = api.env_group_id(GATEWAY_GROUP)
        leaked = sorted(set(WORKFLOWS_ONLY_KEYS) & api.env_group_keys(group_id)) if group_id else []
    except Exception as error:
        return Check(name, False, str(error))
    if leaked:
        names = ", ".join(leaked)
        return Check(name, False, f"remove {names} from env group {GATEWAY_GROUP}; only Workflows reads them")
    return Check(name, True, f"none in env group {GATEWAY_GROUP}")


def _gateway_key_scope_check(environment: dict[str, str], probe: Callable[[str, str], int] | None = None) -> Check:
    """Whether the gateway's key can read task-run inputs, where a live sandbox grant could be found."""
    name = "gateway key scope"
    key = environment.get(GATEWAY_KEY_SOURCE, "").strip()
    if not key:
        return Check(
            name,
            False,
            f"couldn't check: {GATEWAY_KEY_SOURCE} isn't set in .env or the environment, and doctor only probes a "
            "key it holds. If the gateway uses the Workflows key, it can read task state; see "
            "docs/configuration.md#render-api-keys",
            required=False,
        )
    try:
        status = (probe or _task_run_listing_status)(key, environment.get("RENDER_WORKSPACE_ID", ""))
    except Exception as error:
        return Check(name, False, f"could not probe the key: {type(error).__name__}", required=False)
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return Check(name, True, f"cannot list task runs (HTTP {status}), so it can't read task inputs")
    return Check(
        name,
        False,
        f"listing task runs returned HTTP {status}: remove Workflows Read from the gateway's key",
        required=False,
    )


def _task_run_listing_status(key: str, workspace: str) -> int:
    from render.public_api.api.workflow_tasks import list_task_runs
    from render.public_api.client import AuthenticatedClient

    client = cast(AuthenticatedClient, Render(token=key, owner_id=workspace).client.internal)
    return int(list_task_runs.sync_detailed(client=client, limit=1).status_code)


def _logfire_checks(environment: dict[str, str], api: RenderEnvApi | None = None) -> list[Check]:
    try:
        if api is None:
            api = GeneratedRenderApi.from_environment(environment)
        checks: list[Check] = []
        for group in (GATEWAY_GROUP, WORKFLOWS_GROUP):
            group_id = api.env_group_id(group)
            has_token = group_id is not None and "LOGFIRE_TOKEN" in api.env_group_keys(group_id)
            detail = "set" if has_token else "not set; this service sends no traces"
            checks.append(Check(f"{group} LOGFIRE_TOKEN", has_token, detail, required=False))
        return checks
    except Exception as error:
        return [Check("LOGFIRE_TOKEN", False, str(error), required=False)]


async def _remote_checks(args: argparse.Namespace, environment: dict[str, str]) -> list[Check]:
    checks = [
        _render_group_check(environment),
        _workflows_database_check(environment),
        *_logfire_checks(environment),
        _workflows_only_keys_check(environment),
        _gateway_key_scope_check(environment),
    ]
    if args.gateway_url:
        try:
            gateway_url = normalize_gateway_url(args.gateway_url)
            checks.extend(await _gateway_checks(gateway_url))
        except ValueError as error:
            checks.append(Check("gateway URL", False, str(error)))
    else:
        checks.append(Check("gateway URL", False, "--gateway-url is required with --remote"))

    if args.repository:
        try:
            await validate_or_apply(args.repository, apply_labels=False)
        except Exception as error:
            checks.append(Check("GitHub App", False, str(error)))
        else:
            checks.append(Check("GitHub App", True, f"installed on {args.repository}"))
    else:
        checks.append(Check("GitHub App", False, "--repository is required with --remote"))
    return checks


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--env-file", type=Path, default=Path(".env"))
    result.add_argument("--remote", action="store_true", help="make read-only Render, GitHub, and gateway checks")
    result.add_argument("--gateway-url")
    result.add_argument("--repository", help="OWNER/NAME for the App installation check")
    result.add_argument("--json", action="store_true", dest="json_output")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    environment = load_environment(args.env_file)
    checks = local_checks(environment, require_secrets=args.remote, database=False)
    checks.extend(_database_section(environment))
    if args.remote:
        os.environ.update(environment)
        checks.extend(asyncio.run(_remote_checks(args, environment)))
    return print_checks(checks, json_output=args.json_output)


if __name__ == "__main__":
    raise SystemExit(main())
