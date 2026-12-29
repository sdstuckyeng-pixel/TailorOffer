import asyncio
from pathlib import Path

import pytest

from aihawk import company


def test_research_uses_role_specific_sources_and_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://target.example/engineering/settlement"
    prior = "https://previous.example/blog/payments"
    latest = "https://recent.example/docs/cloud"
    searches = []

    async def gather(employer, title, technologies, *, prior=False, products=()):
        searches.append((employer, title, technologies, prior, products))
        link = {"Target": target, "Previous": "https://previous.example/blog/payments", "Recent": latest}[employer]
        return [(link, "We did not use Azure. This public page does not document Hadoop.")]

    async def structured(_client, _model, _system, user, _name, _schema):
        assert all(f"SOURCE {url}" in user for url in (target, prior, latest))
        assert "RESUME EMPLOYER (Previous), PRODUCTS (Payments)" in user
        supported = {"name": "Settlement", "evidence": "The payments team documented its batch pipeline.", "source": target}
        return {
            "projects": [supported, {**supported, "source": "https://target.example/unread"}],
            "past_projects": [
                {**supported, "source": target, "employer": "Previous"},
                {**supported, "source": prior, "employer": "Recent"},
                {**supported, "source": prior, "employer": "Previous"},
            ],
            "exclusions": [
                {"employer": "Previous", "project": "Payments", "technology": "Azure", "quote": "We did not use Azure.", "source": prior},
                {"employer": "Previous", "project": "Payments", "technology": "Hadoop", "quote": "This public page does not document Hadoop.", "source": prior},
                {"employer": "Previous", "project": "Payments", "technology": "Java", "quote": "We did not use Java.", "source": prior},
                {"employer": "Previous", "project": "Another project", "technology": "Azure", "quote": "We did not use Azure.", "source": prior},
            ],
            "sources": [target, prior, latest, "https://target.example/unread"],
        }

    async def research(posting):
        return await company.research(
            None, "model", "Target", posting, tmp_path, title="Data Engineer", technologies=["Azure"],
            employers={"Recent": ["Cloud"], "Previous": ["Payments"]},
        )

    monkeypatch.setattr(company, "gather", gather)
    monkeypatch.setattr(company, "structured", structured)
    result = asyncio.run(research("Build settlement pipelines"))
    assert result == asyncio.run(research("Build settlement pipelines"))
    assert searches == [
        ("Target", "Data Engineer", ["Azure"], False, ()),
        ("Recent", "Data Engineer", ["Azure"], True, ("Cloud",)),
        ("Previous", "Data Engineer", ["Azure"], True, ("Payments",)),
    ]
    assert [project["source"] for project in result["projects"]] == [target]
    assert [project["source"] for project in result["past_projects"]] == [prior]
    assert result["sources"] == [target, prior, latest]
    assert [row["technology"] for row in result["exclusions"]] == ["Azure"]
    assert "omitted tools are unknown" in company.research_text(result)
    assert target in company.research_text(result)
    asyncio.run(research("Build payroll pipelines"))
    assert len(searches) == 6
