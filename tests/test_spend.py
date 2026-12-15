from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai_harness import SpendLimits
from pydantic_ai_harness.spend_limits import Budget, InMemorySpendStore, PostgresSpendStore

from factory.agents.errors import AgentError
from factory.agents.registry import TRIAGE
from factory.agents.run import run_agent
from factory.agents.spend import spend_limits
from factory.agents.tools import AgentDeps
from factory.config_model import SpendSettings
from factory.db import Db
from factory.events import EventIds
from tests.test_agents import BACKENDS, TRIAGE_OUTPUT, LocalSandbox, make_backend

EVENT_IDS = EventIds("trace-1", "run-1", "acme/repo", "issue#1")


def listing_then_submit(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    if len(_messages) == 1:
        return ModelResponse(parts=[ToolCallPart("list_files", {"path": "."})])
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, TRIAGE_OUTPUT)])


def submit(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, TRIAGE_OUTPUT)])


def test_budgets_follow_the_configuration() -> None:
    assert spend_limits(SpendSettings(), InMemorySpendStore()) is None
    limits = spend_limits(
        SpendSettings(agent_run_usd=Decimal(5), repo_day_usd=Decimal(50), day_usd=Decimal(80)), InMemorySpendStore()
    )
    assert limits is not None
    assert [(budget.name, budget.window, budget.usd, budget.scope is not None) for budget in limits.budgets] == [
        ("agent_run", "run", Decimal(5), False),
        ("repository", "day", Decimal(50), True),
        ("deployment", "day", Decimal(80), False),
    ]


def test_spend_settings_reject_non_positive_ceilings() -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        SpendSettings(day_usd=Decimal(0))


@pytest.mark.parametrize("kind", BACKENDS)
async def test_an_exhausted_budget_stops_the_agent_as_a_spend_limit(kind: str, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    limits = SpendLimits[AgentDeps](budgets=[Budget(tokens=1, window="run")], store=InMemorySpendStore())
    with pytest.raises(AgentError) as raised:
        await run_agent(
            TRIAGE,
            "triage",
            event_ids=EVENT_IDS,
            sandbox=(local := LocalSandbox(tmp_path / "repo")),
            backend=make_backend(kind, local),
            model=FunctionModel(listing_then_submit),
            spend=limits,
        )
    assert raised.value.code == "spend_limit"


@pytest.mark.postgres
async def test_runs_share_a_daily_budget_counted_in_factory_db(db: Db, tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    store = PostgresSpendStore(cast(Any, await db.pool()), table="spend_test")
    budget = Budget[AgentDeps](tokens=1, window="day", scope=lambda ctx: ctx.deps.repo, name="repository")

    async def triage(repo: str) -> None:
        await run_agent(
            TRIAGE,
            "triage",
            event_ids=EventIds("trace-1", "run-1", repo, "issue#1"),
            sandbox=LocalSandbox(tmp_path / "repo"),
            model=FunctionModel(submit),
            spend=SpendLimits[AgentDeps](budgets=[budget], store=store),
        )

    await triage("acme/repo")
    with pytest.raises(AgentError) as raised:
        await triage("acme/repo")
    assert raised.value.code == "spend_limit"
    await triage("acme/other")
    counters = await db.query("select count(*) as rows from spend_test_counters")
    assert counters[0]["rows"] == 2


@pytest.mark.postgres
async def test_the_lazy_store_connects_on_first_use_and_shares_counters(db: Db) -> None:
    from pydantic_ai_harness.spend_limits import SpendEntry

    from factory.workflows.spend_store import LazyPostgresSpendStore

    opened: list[int] = []

    async def pool() -> Any:
        opened.append(1)
        return await db.pool()

    first = LazyPostgresSpendStore(pool, table="spend_lazy")
    second = LazyPostgresSpendStore(pool, table="spend_lazy")
    assert opened == []
    await first.add_many([SpendEntry(key="deployment|day|*|x", usd=Decimal(2), tokens=5)])
    totals = await second.get_many(["deployment|day|*|x"])
    assert (totals["deployment|day|*|x"].usd, totals["deployment|day|*|x"].tokens) == (Decimal(2), 5)
    assert len(opened) == 2
