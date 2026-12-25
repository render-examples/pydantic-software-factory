from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from factory.config import require_repo, resolve_repo
from factory.config_model import FactoryConfig, RepoConfig, TelemetrySettings
from tests.fixtures import REPO, TEST_CONFIG

SELF_NAME = "pydantic-software-factory"


def with_egress(egress: tuple[str, ...] | str) -> FactoryConfig:
    repo = {"base_branch": "main", "verify": (), "egress": egress}
    return FactoryConfig.model_validate({**TEST_CONFIG.model_dump(), "repos": {"acme/web": repo}})


class TestEgressConfiguration:
    def test_accepts_hostnames_a_leftmost_wildcard_and_allow_all(self) -> None:
        with_egress(("registry.npmjs.org", "*.pkg.dev", "proxy.golang.org"))
        with_egress("allow-all")

    @pytest.mark.parametrize(
        "host",
        [
            "https://registry.npmjs.org",
            "registry.npmjs.org/",
            "registry.npmjs.org:443",
            "Registry.npmjs.org",
            "localhost",
            "api.*.example.com",
            "",
        ],
    )
    def test_rejects_a_bad_host_at_construction_naming_the_repository(self, host: str) -> None:
        expected = f'factory_config.py repos["acme/web"]: egress host {json.dumps(host)}'
        with pytest.raises(ValidationError, match=re.escape(expected)):
            with_egress((host,))


def test_the_deployment_config_is_valid() -> None:
    import factory_config

    assert factory_config.CONFIG.repos


def _make_check_commands() -> list[str]:
    """The `uv run` commands of the targets `make check` depends on, in order."""
    deps: dict[str, list[str]] = {}
    commands: dict[str, list[str]] = {}
    target = ""
    for line in (Path(__file__).parents[1] / "Makefile").read_text(encoding="utf-8").splitlines():
        if re.match(r"^[a-z]+:", line):
            target, _, rest = line.partition(":")
            deps[target] = rest.split()
        elif line.startswith("\tuv run "):
            commands.setdefault(target, []).append(line.strip().removeprefix("uv run "))
    return [command for dep in deps["check"] for command in commands.get(dep, [])]


def test_the_factory_serving_itself_verifies_like_make_check() -> None:
    """An entry for this repository (the shipped one, or a fork's renamed copy) runs `make check`'s Python commands
    from the venv its install creates. A fork that replaced the entry with its own repositories skips this."""
    import factory_config

    entries = {name: repo for name, repo in factory_config.CONFIG.repos.items() if name.endswith(f"/{SELF_NAME}")}
    if not entries:
        pytest.skip(f"no */{SELF_NAME} entry in factory_config.py")
    for name, repo in entries.items():
        assert repo.install is not None, name
        venv = re.search(r"UV_PROJECT_ENVIRONMENT=(\S+)", repo.install)
        assert venv is not None, name
        assert "uv sync --frozen" in repo.install
        prefix = f"{venv.group(1)}/bin/"
        commands = [
            command.removeprefix(prefix).removeprefix("python -m ").replace(f" --pythonpath {prefix}python", "")
            for command in repo.verify
        ]
        assert all(command.startswith(prefix) for command in repo.verify), name
        # shellcheck is the one `make check` step the sandbox snapshot can't run.
        assert commands == _make_check_commands(), name


def test_accepts_a_safe_multisegment_base_branch() -> None:
    raw = TEST_CONFIG.model_dump()
    raw["repos"] = {"acme/web": {"base_branch": "release/2.x", "verify": ()}}
    assert FactoryConfig.model_validate(raw).repos["acme/web"].base_branch == "release/2.x"


def test_telemetry_content_capture_is_explicit_and_off_by_default() -> None:
    assert TelemetrySettings().include_content is False
    assert TelemetrySettings(include_content=True).include_content is True


def test_rejects_unknown_keys_so_a_typo_fails_at_startup() -> None:
    with pytest.raises(ValidationError):
        RepoConfig.model_validate({"base_branch": "main", "verify": (), "verfy": ()})


@pytest.mark.parametrize("branch", ["-option", "../main", "feature//one", ".hidden", "main.lock", "bad branch"])
def test_rejects_an_unsafe_base_branch_at_startup(branch: str) -> None:
    raw = TEST_CONFIG.model_dump()
    raw["repos"] = {"acme/web": {"base_branch": branch, "verify": ()}}
    with pytest.raises(ValidationError, match="safe Git branch"):
        FactoryConfig.model_validate(raw)


@pytest.mark.parametrize("repository", ["../repo", "./repo", "owner/..", "ownér/repo", "owner/repo/extra"])
def test_rejects_unsafe_or_non_ascii_repository_names(repository: str) -> None:
    raw = TEST_CONFIG.model_dump()
    raw["repos"] = {repository: {"base_branch": "main", "verify": ()}}
    with pytest.raises(ValidationError, match='key must be "owner/name"'):
        FactoryConfig.model_validate(raw)


def test_rejects_ambiguous_labels_and_multiline_command_prefixes() -> None:
    raw = TEST_CONFIG.model_dump()
    raw["labels"]["autopilot"] = raw["labels"]["triage"]
    with pytest.raises(ValidationError, match="labels must be distinct"):
        FactoryConfig.model_validate(raw)

    raw = TEST_CONFIG.model_dump()
    raw["command_prefix"] = "/factory\nignore"
    with pytest.raises(ValidationError, match="single line"):
        FactoryConfig.model_validate(raw)


def test_resolves_only_configured_repositories() -> None:
    repo = resolve_repo(REPO, 7)
    assert repo is not None
    assert (repo.owner, repo.name, repo.installation_id) == ("acme", "widget", 7)
    assert resolve_repo("someone/else", 7) is None
    with pytest.raises(ValueError, match="not configured"):
        require_repo("someone/else", 7)
