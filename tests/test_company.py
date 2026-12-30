import asyncio
from collections import Counter
from pathlib import Path

import pytest

from aihawk import company


def test_research_reuses_employer_notes_across_parallel_jobs_and_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://target.example/engineering/settlement"
    prior = "https://previous.example/blog/payments"
    latest = "https://recent.example/docs/cloud"
    links = {"Target": target, "Previous": prior, "Recent": latest}
    searches = []
    prompts = []

    async def gather(employer, title, technologies, *, prior=False, products=()):
        searches.append((employer, title, technologies, prior, products))
        await asyncio.sleep(0)
        return [(links[employer], "We did not use Azure. This public page does not document Hadoop.")]

    async def structured(_client, _model, _system, user, name, _schema):
        prompts.append(user)
        supported = {"name": "Settlement", "evidence": "The payments team documented its batch pipeline.", "source": target}
        if name == "company_research":
            assert f"SOURCE {target}" in user and prior not in user and latest not in user
            return {"projects": [supported, {**supported, "source": f"{target}/unread"}], "sources": [target]}
        if "RESUME EMPLOYER (Recent)" in user:
            assert f"SOURCE {latest}" in user and prior not in user
            return {"projects": [], "exclusions": [], "sources": [latest]}
        assert "RESUME EMPLOYER (Previous), PRODUCTS (Payments)" in user
        assert f"SOURCE {prior}" in user and target not in user and "Build " not in user
        return {
            "projects": [supported, {**supported, "source": prior}],
            "exclusions": [
                {"employer": "Previous", "project": "Payments", "technology": "Azure", "quote": "We did not use Azure.", "source": prior},
                {"employer": "Previous", "project": "Payments", "technology": "Hadoop", "quote": "This public page does not document Hadoop.", "source": prior},
                {"employer": "Previous", "project": "Payments", "technology": "Java", "quote": "We did not use Java.", "source": prior},
                {"employer": "Previous", "project": "Another project", "technology": "Azure", "quote": "We did not use Azure.", "source": prior},
            ],
            "sources": [prior, f"{prior}/unread"],
        }

    async def research(posting, employer_research=None):
        return await company.research(
            None, "model", "Target", posting, tmp_path, title="Data Engineer", technologies=["Azure"],
            employers={"Recent": ["Cloud"], "Previous": ["Payments"]}, employer_research=employer_research,
        )

    async def parallel_jobs():
        shared = company.EmployerResearch()
        return await asyncio.gather(research("Build settlement pipelines", shared), research("Build payroll pipelines", shared))

    monkeypatch.setattr(company, "gather", gather)
    monkeypatch.setattr(company, "structured", structured)
    result, other = asyncio.run(parallel_jobs())
    assert result == other == asyncio.run(research("Build settlement pipelines"))
    assert Counter(employer for employer, *_ in searches) == {"Target": 2, "Recent": 1, "Previous": 1}
    assert ("Previous", "", [], True, ("Payments",)) in searches
    assert len(prompts) == 4
    assert [project["source"] for project in result["projects"]] == [target]
    assert [(project["employer"], project["source"]) for project in result["past_projects"]] == [("Previous", prior)]
    assert result["sources"] == [target, latest, prior]
    assert [row["technology"] for row in result["exclusions"]] == ["Azure"]
    assert "omitted tools are unknown" in company.research_text(result)
    assert target in company.research_text(result)
    assert len(list((tmp_path / "employers").glob("*.json"))) == 2

    asyncio.run(research("Build invoice pipelines"))
    assert Counter(employer for employer, *_ in searches) == {"Target": 3, "Recent": 1, "Previous": 1}
    assert len(prompts) == 5


def test_employer_cache_refreshes_after_project_edit_or_temporary_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempted = []
    now = 1000

    async def gather(_employer, _title, _tech, *, prior=False, products=()):
        assert prior
        attempted.append(products)
        return []

    monkeypatch.setattr(company, "gather", gather)
    monkeypatch.setattr(company.time, "time", lambda: now)
    cache = company.EmployerResearch()

    async def get(*projects):
        return await cache.get(None, "model", tmp_path, "Previous", list(projects))

    assert asyncio.run(get("Platform", "Cloud")) == {}
    assert asyncio.run(get("Cloud", "Platform")) == {}
    assert asyncio.run(get("Cloud", "Payments")) == {}
    assert attempted == [("Cloud", "Platform"), ("Cloud", "Payments")]
    now += company.MISS_SECONDS + 1
    assert asyncio.run(get("Platform", "Cloud")) == {}
    assert attempted[-1] == ("Cloud", "Platform") and len(attempted) == 3
