import asyncio
from pathlib import Path

import pytest

from aihawk import company


def test_research_uses_role_specific_sources_and_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = "https://target.example/engineering/settlement"
    prior = "https://previous.example/blog/payments"
    searches = []

    async def gather(employer, title, technologies, *, prior=False):
        searches.append((employer, title, technologies, prior))
        return [("https://previous.example/blog/payments" if prior else target, "Public engineering article")]

    async def structured(_client, _model, _system, user, _name, _schema):
        assert f"SOURCE {target}" in user and f"SOURCE {prior}" in user
        supported = {"name": "Settlement", "evidence": "The payments team documented its batch pipeline.", "source": target}
        return {
            "projects": [supported, {**supported, "source": "https://target.example/unread"}],
            "past_projects": [supported, {**supported, "source": prior}],
            "sources": [target, prior, "https://target.example/unread"],
        }

    async def research(posting):
        return await company.research(
            None, "model", "Target", posting, tmp_path, title="Data Engineer", technologies=["Azure"], prior_employer="Previous",
        )

    monkeypatch.setattr(company, "gather", gather)
    monkeypatch.setattr(company, "structured", structured)
    result = asyncio.run(research("Build settlement pipelines"))
    assert result == asyncio.run(research("Build settlement pipelines"))
    assert searches == [("Target", "Data Engineer", ["Azure"], False), ("Previous", "Data Engineer", ["Azure"], True)]
    assert [project["source"] for project in result["projects"]] == [target]
    assert [project["source"] for project in result["past_projects"]] == [prior]
    assert result["sources"] == [target, prior]
    assert target in company.research_text(result)
    asyncio.run(research("Build payroll pipelines"))
    assert len(searches) == 4
