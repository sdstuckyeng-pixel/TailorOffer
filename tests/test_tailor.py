"""The resume's bullets found and reworded in place, with their formatting kept, and rewrites that break a rule refused."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Pt
from httpx import Request
from openai import APIConnectionError

from aihawk import tailor as tailor_module
from aihawk.config import ConfigError
from aihawk.tailor import Rewrite, _set_text, bullets_of, find_resume, match_score, new_terms, plain_text, why_not

LIST_BULLET = "Built REST services in Java and Spring Boot for the telehealth platform, serving 2M patients"
TYPED_WORDS = "Migrated the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%"
LABEL_WORDS = "Led a team of 5 engineers delivering the scheduling product end to end"
TABLE_WORDS = "Designed React dashboards used by clinicians across 40 hospitals daily"


def make_resume(path: Path) -> None:
    document = Document()
    document.add_heading("Alex Example", level=1)
    document.add_paragraph("Staff Software Engineer, Amazon, 2021 - now")
    # A bullet drawn by Word's list style.
    styled = document.add_paragraph(style="List Bullet")
    run = styled.add_run(LIST_BULLET)
    run.font.size = Pt(10.5)
    run.font.name = "Calibri"
    # A bullet typed into the text, its symbol in a run of its own.
    typed = document.add_paragraph()
    typed.add_run("• ").font.name = "Symbol"
    typed.add_run(TYPED_WORDS).font.size = Pt(10.5)
    # A bold label, then the words.
    labelled = document.add_paragraph(style="List Bullet")
    label = labelled.add_run("Leadership: ")
    label.bold = True
    labelled.add_run(LABEL_WORDS)
    # A short skills line: not reworded.
    document.add_paragraph("Java, Python, AWS", style="List Bullet")
    # A bullet inside a table, as resume templates do.
    cell = document.add_table(rows=1, cols=1).cell(0, 0)
    cell.paragraphs[0].style = document.styles["List Bullet"]
    cell.paragraphs[0].add_run(TABLE_WORDS)
    # A bullet holding a link: left alone.
    linked = document.add_paragraph(style="List Bullet")
    linked.add_run("Wrote the open source library described at ")
    link = OxmlElement("w:hyperlink")
    inner = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "github.com/example"
    inner.append(text)
    link.append(inner)
    linked._p.append(link)
    document.add_paragraph("A plain paragraph that is not a bullet and is long enough to be one if it were.")
    document.save(str(path))


def fake_pdf(docx: Path) -> Path:
    pdf = docx.with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-1.4")
    return pdf


@pytest.fixture
def resume(tmp_path: Path) -> Path:
    path = tmp_path / "resume" / "Alex Example.docx"
    path.parent.mkdir()
    make_resume(path)
    return path


def test_finds_the_bullets_and_only_them(resume: Path) -> None:
    found = bullets_of(Document(str(resume)))
    assert [bullet.text for bullet in found] == [LIST_BULLET, TYPED_WORDS, "Leadership: " + LABEL_WORDS, TABLE_WORDS]
    assert found[1].prefix == "• "


def test_rewording_keeps_formatting(resume: Path, tmp_path: Path) -> None:
    document = Document(str(resume))
    found = bullets_of(document)
    _set_text(found[0], "Built Spring Boot REST services in Java for the telehealth platform, serving 2M patients")
    _set_text(found[1], "Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%")
    _set_text(found[2], "**Leadership:** Led 5 engineers to deliver the scheduling product from design to launch")
    _set_text(found[3], "Built React dashboards that clinicians across 40 hospitals use daily")
    saved = tmp_path / "out.docx"
    document.save(str(saved))

    again = Document(str(saved))
    paragraphs = {p.text: p for p in again.paragraphs}
    styled = paragraphs["Built Spring Boot REST services in Java for the telehealth platform, serving 2M patients"]
    assert styled.style.name == "List Bullet"
    assert styled.runs[0].font.size == Pt(10.5) and styled.runs[0].font.name == "Calibri"

    typed = paragraphs["• Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%"]
    assert typed.runs[0].text == "• " and typed.runs[0].font.name == "Symbol"
    assert typed.runs[1].font.size == Pt(10.5)

    labelled = paragraphs["Leadership: Led 5 engineers to deliver the scheduling product from design to launch"]
    assert labelled.runs[0].text == "Leadership:" and labelled.runs[0].bold
    assert not labelled.runs[1].bold

    cell = again.tables[0].cell(0, 0).paragraphs[0]
    assert cell.text == "Built React dashboards that clinicians across 40 hospitals use daily"
    assert cell.style.name == "List Bullet"
    # Nothing else moved.
    assert "Java, Python, AWS" in paragraphs and "Staff Software Engineer, Amazon, 2021 - now" in paragraphs


def test_a_typed_symbol_sharing_its_run_with_the_words_stays(tmp_path: Path) -> None:
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("• " + TYPED_WORDS)
    (bullet,) = bullets_of(document)
    _set_text(bullet, "Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%")
    assert paragraph.text == "• Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%"


@pytest.mark.parametrize(
    ("after", "refused"),
    [
        ("Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%", ""),
        ("Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 45%", "numbers"),
        ("Moved billing to AWS", "too short"),
        (TYPED_WORDS + " while mentoring engineers and leading architecture reviews across teams", "too long"),
        ("Moved the billing backend\nto AWS Lambda and DynamoDB, cutting costs by 30%", "line break"),
        ("", "empty"),
    ],
)
def test_rewrites_that_break_a_rule_are_refused(after: str, refused: str) -> None:
    resume_text = "Migrated the billing backend to AWS Lambda and DynamoDB, cutting costs by 30%. Team of 5."
    why = why_not(TYPED_WORDS, after, resume_text)
    assert (refused in why) if refused else why == ""


def test_tailor_uses_good_rewrites_and_keeps_the_rest(resume: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_rewrite(*_: object) -> Rewrite:
        return Rewrite(["Spring Boot"], [], {
            1: "Built Spring Boot REST services in Java for the telehealth platform, serving 2M patients",
            2: "Moved the billing backend to AWS Lambda and DynamoDB, cutting costs by 75%",  # an invented number
        })

    async def no_fix(*_: object) -> dict[int, str]:
        return {}

    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "repair", no_fix)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", resume, "A Java job", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]
    assert [after for _, after in result.changed] == ["Built Spring Boot REST services in Java for the telehealth platform, serving 2M patients"]
    assert len(result.kept) == 1 and "numbers" in result.kept[0][1]
    assert result.file == result.pdf == tmp_path / "out" / "Alex Example.pdf"
    assert TYPED_WORDS in plain_text(Document(str(result.docx)))


def test_no_description_sends_the_original(resume: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", resume, "", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]
    assert result.changed == [] and plain_text(Document(str(result.docx))) == plain_text(Document(str(resume)))


@pytest.mark.parametrize("reply", ["empty", "invalid", "unavailable"])
def test_tailors_skills_from_experience_when_the_model_supplies_no_groups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Work Experience", level=1)
    document.add_paragraph("Built database services using PostgreSQL and SQL.")
    document.add_paragraph("Wrote reusable Python scripts for parsing application logs.")
    document.add_heading("Skills", level=1)
    skills = document.add_paragraph()
    skills.add_run("Backend:").bold = True
    skills.add_run(" Docker, Python, PostgreSQL, SQL")
    document.save(str(source))

    async def fake_structured(*_: object) -> dict[str, object]:
        if reply == "unavailable":
            raise APIConnectionError(request=Request("POST", "https://example.com/v1/chat/completions"))
        if reply == "invalid":
            return {"groups": None}
        return {"groups": []}

    monkeypatch.setenv("AIHAWK_TAILOR", "strict")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "PostgreSQL and SQL development", "Engineer", "Acme", tmp_path / "out"))
    output = Document(str(result.docx)).paragraphs[-2:]
    assert [paragraph.text for paragraph in output] == ["Databases: PostgreSQL, SQL", "Programming & Scripting: Python"]
    assert all(paragraph.runs[0].bold for paragraph in output)
    assert Document(str(source)).paragraphs[-1].text == "Backend: Docker, Python, PostgreSQL, SQL"
    report = result.docx.with_name("changes.md")
    tailor_module.write_changes(report, "Engineer", "Acme", "https://example.com/job", True, result)
    text = report.read_text(encoding="utf-8-sig")
    assert "## Skills lines changed: 2" in text
    assert "Grouped supported skills by technical use" in text


def test_skills_follow_the_saved_experience_rewrites_in_strict_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_paragraph("Backend engineer with FastAPI experience.")
    document.add_heading("Professional Experience", level=1)
    document.add_heading("Acme", level=2)
    original = "Built billing APIs in Django for a production reporting platform."
    rewritten = "Built billing APIs in FastAPI for a production reporting platform."
    document.add_paragraph(original, style="List Bullet")
    document.add_heading("Education", level=1)
    document.add_paragraph("Kubernetes course")
    document.add_heading("Skills", level=1)
    document.add_paragraph("Backend: Django, Docker")
    document.add_paragraph("Infrastructure: Kubernetes, Terraform")
    document.save(str(source))

    async def fake_rewrite(*_: object) -> Rewrite:
        return Rewrite(["FastAPI", "Kubernetes"], [], {1: rewritten})

    async def fake_structured(_client, _model, _system, user, _name, _schema, _tokens) -> dict[str, object]:
        evidence, vocabulary = user.split("THE FINAL WORK EXPERIENCE:\n", 1)[1].split("\n\nEXISTING SKILL NAMES:\n", 1)
        assert rewritten in evidence
        assert original not in evidence and "Kubernetes course" not in evidence
        assert vocabulary == "Django, Docker, Kubernetes, Terraform"
        return {"groups": [{"label": "API Engineering", "items": ["FastAPI", "Django"]}, {"label": "Cloud", "items": ["Kubernetes"]}]}

    monkeypatch.setenv("AIHAWK_TAILOR", "strict")
    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "FastAPI and Kubernetes", "Engineer", "Acme", tmp_path / "out"))

    assert result.changed == [(original, rewritten)]
    assert result.skills[0] == ("Backend: Django, Docker", "API Engineering: FastAPI")
    output = plain_text(Document(str(result.docx)))
    assert "API Engineering: FastAPI" in output
    assert "Infrastructure:" not in output
    assert "Kubernetes course" in output


def test_skills_can_create_more_formatted_groups_than_the_original_section(monkeypatch: pytest.MonkeyPatch) -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    row = document.add_paragraph(style="List Bullet")
    row.add_run("Tools:").bold = True
    row.add_run(" Python, SQL, PostgreSQL")
    document.add_heading("Education", level=1)

    async def fake_structured(*_: object) -> dict[str, object]:
        return {"groups": [
            {"label": "Application Development", "items": ["Python"]},
            {"label": "Data Modeling", "items": ["SQL", "PostgreSQL"]},
        ]}

    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    asyncio.run(tailor_module.tailor_skills(None, "model", document, "Python and SQL role", [], ["Used Python, SQL and PostgreSQL."]))

    assert [p.text for p in document.paragraphs] == ["Skills", "Application Development: Python", "Data Modeling: SQL, PostgreSQL", "Education"]
    for paragraph in document.paragraphs[1:3]:
        assert paragraph.style.name == "List Bullet"
        assert paragraph.runs[0].bold and not paragraph.runs[1].bold


def test_skills_split_a_single_catch_all_model_group_by_technical_use(monkeypatch: pytest.MonkeyPatch) -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    document.add_paragraph("Languages: Java, SQL, Python")
    experience = [
        "Developed REST APIs using Java and Spring Boot.",
        "Maintained PostgreSQL and Redis for persistence and caching.",
        "Shipped Docker containers to Kubernetes on AWS.",
    ]

    async def fake_structured(*_: object) -> dict[str, object]:
        return {"groups": [{"label": "Tools", "items": [
            "REST APIs", "Java", "Spring Boot", "PostgreSQL", "Redis", "Docker", "Kubernetes", "AWS",
        ]}]}

    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    _, report = asyncio.run(tailor_module.tailor_skills(None, "model", document, "Build REST APIs", [], experience))

    assert [p.text for p in document.paragraphs] == [
        "Skills", "APIs & Service Frameworks: REST APIs, Spring Boot, Java",
        "Databases & Caching: PostgreSQL, Redis, SQL", "Containers & Cloud: Docker, Kubernetes, AWS", "Programming & Scripting: Python",
    ]
    assert "Separated the model's single group" in report


@pytest.mark.parametrize("model_available", [True, False])
def test_skills_keep_technologies_omitted_from_model_groups(monkeypatch: pytest.MonkeyPatch, model_available: bool) -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    document.add_paragraph("Old categories: LangChain, Docker, on-call")
    experience = [
        "Built AI agents with LangChain, Amazon Bedrock, LiteLLM and n8n.",
        "Built RAG workflows using pgvector and OpenSearch.",
        "Evaluated results with Arize AI, LangSmith and Helicone.",
        "Integrated Shopify, Square and Shopventory using REST APIs and JSON.",
        "Deployed Docker with GitHub Actions and Terraform, and handled on-call incident response.",
    ]

    async def fake_structured(*_: object) -> dict[str, object]:
        if not model_available:
            raise APIConnectionError(request=Request("POST", "https://example.com/v1/chat/completions"))
        return {
            "inventory": ["Helicone", "Kubernetes", "on-call"],
            "groups": [{"label": "Agent Platforms", "items": ["LangChain"]}, {"label": "Deployment", "items": ["Docker"]}],
        }

    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    _, report = asyncio.run(tailor_module.tailor_skills(None, "model", document, "AI engineering with Kubernetes", [], experience))
    items = [item for line in tailor_module.skill_lines_of(document) for item in line.items]
    assert set(items) == {
        "AI agents", "LangChain", "Amazon Bedrock", "LiteLLM", "n8n", "RAG", "pgvector", "OpenSearch", "Arize AI", "LangSmith",
        "Shopify", "Square", "Shopventory", "REST APIs", "JSON", "Docker", "GitHub Actions", "Terraform", "incident response",
    } | ({"Helicone"} if model_available else set())
    assert len(items) == len(set(items))
    assert all("on-call" not in paragraph.text.lower() for paragraph in document.paragraphs)
    assert f"Included {len(items)} distinct technical skills" in report


def test_experience_scan_preserves_complete_technology_names() -> None:
    names = tailor_module.scan_experience_skills(["Deployed Spring Boot with AWS Lambda and GitHub Actions. Ready to go live."])
    assert set(names) == {"Spring Boot", "AWS Lambda", "GitHub Actions"}


def test_skills_section_stops_at_unstyled_experience_heading() -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    document.add_paragraph("Backend: Python, PostgreSQL, Docker")
    document.add_paragraph("Professional Experience")
    document.add_paragraph("Built APIs, improved monitoring, and automated production deployments.", style="List Bullet")

    assert len(tailor_module.skill_lines_of(document)) == 1
    assert len(bullets_of(document)) == 1


@pytest.mark.parametrize("space", [" ", "\u2009", "\u00a0"])
def test_tailors_skills_above_experience_with_letter_spaced_headings(monkeypatch: pytest.MonkeyPatch, space: str) -> None:
    document = Document()
    skills = space.join("SKILLS")
    experience = space.join("EXPERIENCE")
    document.add_paragraph(skills)
    document.add_paragraph("Languages: Python, JavaScript")
    document.add_paragraph("AI/ML: Amazon Bedrock, RAG")
    document.add_paragraph(experience)
    role = "Role: Shipped agent workflows using Amazon Bedrock."
    bullet = "Built and operated REST APIs for production integrations."
    document.add_paragraph(role)
    document.add_paragraph(bullet, style="List Bullet")
    document.add_paragraph(space.join("EDUCATION"))
    document.add_paragraph("Completed a Kubernetes course.")

    work = tailor_module.work_experience_of(document, bullets_of(document))
    assert work == [role, bullet]

    async def fake_structured(*_: object) -> dict[str, object]:
        return {"groups": [
            {"label": "Agent Platforms", "items": ["Amazon Bedrock"]},
            {"label": "API Integrations", "items": ["REST APIs"]},
        ]}

    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    changed, _ = asyncio.run(tailor_module.tailor_skills(None, "model", document, "Agent integration role", [], work))

    assert document.paragraphs[0].text == skills and role in [p.text for p in document.paragraphs]
    assert {item for line in tailor_module.skill_lines_of(document) for item in line.items} == {
        "Python", "JavaScript", "Amazon Bedrock", "RAG", "REST APIs",
    }
    assert changed


def test_skills_validation_requires_a_complete_technology_name() -> None:
    proposed = [tailor_module.SkillGroup("Programming", ["Go", "customer-facing products"])]
    revised, rejected = tailor_module.check_skills(proposed, [], ["Built customer-facing products with Django."])
    assert not revised and rejected == ["Go", "customer-facing products"]
    revised, rejected = tailor_module.check_skills(proposed, [], ["Built services in Go."])
    assert revised == [tailor_module.SkillGroup("Programming", ["Go"])] and rejected == ["customer-facing products"]


def test_find_resume(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no .docx"):
        find_resume(tmp_path)
    (tmp_path / "~$lock.docx").write_bytes(b"")
    (tmp_path / "cv.docx").write_bytes(b"")
    assert find_resume(tmp_path).name == "cv.docx"
    (tmp_path / "other.docx").write_bytes(b"")
    with pytest.raises(ConfigError, match="keep only"):
        find_resume(tmp_path)


def test_no_pdf_is_an_error_not_a_docx_sent(resume: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tailor_module, "to_pdf", lambda docx: None)
    with pytest.raises(RuntimeError, match="PDF"):
        asyncio.run(tailor_module.tailor(None, "model", resume, "", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]


def test_bullets_are_reordered_within_their_job_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    document = Document()
    document.add_paragraph("Amazon")
    for words in ("First Amazon bullet about frontend React work", "Second Amazon bullet about Kafka streaming backends"):
        document.add_paragraph(words, style="List Bullet")
    document.add_paragraph("Walmart")
    document.add_paragraph("Only Walmart bullet about payments and checkout", style="List Bullet")
    source = tmp_path / "cv.docx"
    document.save(str(source))

    async def fake_rewrite(*_: object) -> Rewrite:
        return Rewrite(["Kafka"], [3, 2, 1], {})

    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "A Kafka job", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]
    texts = [p.text for p in Document(str(result.docx)).paragraphs]
    assert texts == [
        "Amazon",
        "Second Amazon bullet about Kafka streaming backends",
        "First Amazon bullet about frontend React work",
        "Walmart",
        "Only Walmart bullet about payments and checkout",
    ]
    assert result.reordered == 2
    assert all(Document(str(result.docx)).paragraphs[at].style.name == "List Bullet" for at in (1, 2, 4))


def test_match_score() -> None:
    assert match_score(["Kafka", "distributed systems", "Rust"], "Built distributed systems on kafka") == 2
    assert match_score(["Go", "SQL"], "Ongoing PostgreSQL work") == 0


def test_inline_bold_words_keep_their_font(tmp_path: Path) -> None:
    document = Document()
    paragraph = document.add_paragraph(style="List Bullet")
    for text, bold in (("Designed the telehealth backend with ", False), ("Java", True), (" and ", False), ("Spring Boot", True), (" on AWS", False)):
        run = paragraph.add_run(text)
        run.bold = bold or None
        run.font.size = Pt(10.5)
        run.font.name = "Garamond"
    (bullet,) = bullets_of(document)
    assert bullet.marked == "Designed the telehealth backend with **Java** and **Spring Boot** on AWS"
    _set_text(bullet, "Built scalable **Spring Boot** microservices in **Java** on **AWS**")
    assert paragraph.text == "Built scalable Spring Boot microservices in Java on AWS"
    assert [(run.text, bool(run.bold)) for run in paragraph.runs] == [
        ("Built scalable ", False), ("Spring Boot", True), (" microservices in ", False), ("Java", True), (" on ", False), ("AWS", True),
    ]
    assert all(run.font.name == "Garamond" and run.font.size == Pt(10.5) for run in paragraph.runs)


def test_a_rewrite_that_drops_all_bold_is_refused() -> None:
    assert "bold" in why_not("Built **Java** services for 2M patients", "Built Java services for 2M patients", "2M")


def test_a_rewrite_may_use_the_whole_resume_and_the_posting_but_nothing_else() -> None:
    resume = "Skills: Kafka, Docker, MySQL\nAmazon\nIntegrated **Restful** **APIs** with MySQL and built a streaming system"
    posting = "We build scalable, event-driven services."
    assert new_terms("Built event-driven order services on Kafka and MySQL that stay scalable", resume, posting) == []
    assert new_terms("Built HTTP services on Kafka with Rust in real-time pipelines", resume, posting) == ["HTTP", "Rust", "pipeline", "real-time"]
    assert new_terms("Leveraged Kafka for robust services", resume, posting) == ["leverag", "robust"]
    assert "Rust" in why_not("Integrated Restful APIs with MySQL", "Integrated Restful APIs in Rust", resume, posting)


def test_a_broken_rewrite_is_corrected_not_dropped(resume: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_rewrite(*_: object) -> Rewrite:
        return Rewrite([], [], {2: "Moved the billing backend to AWS Lambda and Kafka, cutting costs by 30%"})

    asked: list[str] = []

    async def fake_repair(_client: object, _model: object, _description: object, problems: list) -> dict[int, str]:
        asked.extend(problem for *_, problem in problems)
        return {2: "Moved the billing backend onto AWS Lambda and DynamoDB, which cut costs by 30%"}

    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "repair", fake_repair)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", resume, "A job", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]
    assert "Kafka" in asked[0]
    assert [after for _, after in result.changed] == ["Moved the billing backend onto AWS Lambda and DynamoDB, which cut costs by 30%"]
    assert result.kept == []


# -- the product method: the role lines, the posting's names and versions ---------------------------------------------------


def role_resume(path: Path) -> None:
    document = Document()
    document.add_paragraph("Amazon")
    first = document.add_paragraph()
    label = first.add_run("Role")
    label.bold = True
    first.add_run(": Led the Telehealth backend team and owned system design, collaborating ")
    document.add_paragraph("closely with platform teams on reliability.")
    document.add_paragraph("Built REST services in Java and Spring Boot for the telehealth platform", style="List Bullet")
    document.save(str(path))


def test_a_role_line_is_found_with_the_line_it_runs_on_into(tmp_path: Path) -> None:
    path = tmp_path / "cv.docx"
    role_resume(path)
    document = Document(str(path))
    roles = tailor_module.roles_of(document)
    assert len(roles) == 1
    assert roles[0].marked == "**Role**: Led the Telehealth backend team and owned system design, collaborating closely with platform teams on reliability."
    text = tailor_module.marked_text(document, bullets_of(document), roles)
    assert "[R1] **Role**: Led" in text and "\nclosely" not in text


def test_a_rewritten_role_line_keeps_its_label_and_drops_the_carried_line(tmp_path: Path) -> None:
    path = tmp_path / "cv.docx"
    role_resume(path)
    document = Document(str(path))
    role = tailor_module.roles_of(document)[0]
    words = tailor_module._role_text(role, "Role: Led the payments backend team and owned system design for the account platform.")
    assert words.startswith("**Role**: Led the payments")
    tailor_module._set_role(role, words)
    texts = [p.text for p in document.paragraphs]
    assert "Role: Led the payments backend team and owned system design for the account platform." in texts
    assert not any(text.startswith("closely") for text in texts)
    assert document.paragraphs[1].runs[0].bold and document.paragraphs[1].runs[0].text == "Role"


def test_a_broken_role_line_is_corrected_with_the_bullets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIHAWK_TAILOR", raising=False)
    source = tmp_path / "cv.docx"
    role_resume(source)

    async def fake_rewrite(*_: object) -> Rewrite:
        return Rewrite([], [], {}, roles={1: "Role: Led the payments backend team, owning SOX-aware system design for 300 banks."})

    asked: list[int] = []

    async def fake_repair(_client: object, _model: object, _description: object, problems: list) -> dict[int, str]:
        asked.extend(number for number, *_ in problems)
        return {2: "Role: Led the payments backend team and owned system design for the account platform."}

    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "repair", fake_repair)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "A payments job", "Engineer", "Acme", tmp_path / "out"))  # type: ignore[arg-type]
    assert asked == [2]  # one bullet, so the role line is number 2
    assert [after for _, after in result.changed] == ["**Role**: Led the payments backend team and owned system design for the account platform."]
    assert result.kept == []


@pytest.mark.parametrize("mode", ["product", "strict"])
def test_tailor_updates_summary_and_each_role_and_preserves_header_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_paragraph("S U M M A R Y")
    summary = document.add_paragraph("Data engineer with experience in cloud platforms, billing systems, and analytics.")
    summary.runs[0].font.size = Pt(11)
    document.add_heading("Professional Experience", level=1)
    header = document.add_paragraph()
    header.add_run("Example Bank • Staff Data ").bold = True
    header.add_run("Engineer").bold = True
    header.add_run("\tAustin, TX | Apr 2022 - Jul 2026")
    document.add_paragraph("Technical lead for data platform services that power transaction analytics.")
    document.add_paragraph("Built the transaction analytics datasets for monitoring and reporting.", style="List Bullet")
    document.add_paragraph("Example Retail • Senior Data Engineer Dallas, TX | Oct 2019 - Mar 2022")
    role = document.add_paragraph()
    role.add_run("Role:").bold = True
    role.add_run(" Senior data engineer responsible for inventory pipeline reliability.")
    document.add_paragraph("Example Payments • Backend Engineer\tRemote | Aug 2016 - Sep 2019")
    document.add_paragraph("Backend engineer for billing systems, data modeling, and transaction processing.")
    document.add_heading("Education", level=1)
    document.add_paragraph("Example University • Computer Science")
    document.save(source)

    new_summary = "Data engineer focused on cloud data platforms and analytics for billing systems."
    new_roles = [
        "Technical lead for transaction analytics and data platform services.",
        "Improved reliability of data pipelines for inventory analytics.",
        "Focused on transaction processing and data modeling for billing systems.",
    ]
    new_titles = ["Staff Data Platform Engineer", "Senior Data Pipeline Engineer", "Backend Billing Engineer"]

    async def fake_structured(_client, _model, system, user, name, schema, _tokens) -> dict[str, object]:
        assert name == "tailored_bullets"
        assert {"summaries", "roles", "titles"} <= set(schema["required"])
        assert "Keep its seniority and function accurate" in system
        assert "[S1] Data engineer" in user
        assert "[T1] Staff Data Engineer\n[R1] Technical lead" in user
        assert "[T2] Senior Data Engineer\n[R2] **Role:**" in user
        assert "[T3] Backend Engineer\n[R3] Backend engineer" in user
        assert "[B1] Built the transaction analytics datasets" in user
        assert "[T4]" not in user
        return {
            "summaries": [{"id": 1, "text": new_summary}],
            "roles": [{"id": i, "text": text} for i, text in enumerate(new_roles, 1)],
            "titles": [{"id": i, "text": text} for i, text in enumerate(new_titles, 1)],
        }

    monkeypatch.setenv("AIHAWK_TAILOR", mode)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "Build a payments data platform", "Engineer", "Acme", tmp_path / "out"))
    output = Document(result.docx)
    assert output.paragraphs[1].text == new_summary and output.paragraphs[1].runs[0].font.size == Pt(11)
    assert output.paragraphs[3].text == "Example Bank • Staff Data Platform Engineer\tAustin, TX | Apr 2022 - Jul 2026"
    assert output.paragraphs[3].runs[0].bold and output.paragraphs[3].runs[-1].text == "\tAustin, TX | Apr 2022 - Jul 2026"
    assert output.paragraphs[6].text == "Example Retail • Senior Data Pipeline Engineer Dallas, TX | Oct 2019 - Mar 2022"
    assert output.paragraphs[7].text == f"Role: {new_roles[1]}" and output.paragraphs[7].runs[0].bold
    assert output.paragraphs[8].text == "Example Payments • Backend Billing Engineer\tRemote | Aug 2016 - Sep 2019"
    assert [tailor_module.unmark(after) for _, after in result.roles] == [new_roles[0], f"Role: {new_roles[1]}", new_roles[2]]
    assert [after for _, after in result.titles] == new_titles
    assert output.paragraphs[-1].text == "Example University • Computer Science"
    assert Document(source).paragraphs[3].text.startswith("Example Bank • Staff Data Engineer\t")

    changes = tmp_path / "changes.md"
    tailor_module.write_changes(changes, "Engineer", "Acme", "https://example.com/job", True, result)
    report = changes.read_text(encoding="utf-8-sig")
    for line in ("Summary paragraphs changed: 1", "Role titles changed: 3", "Role descriptions changed: 3", "Bullets changed: 0"):
        assert line in report


def test_tailor_without_bullets_repairs_summary_and_keeps_promoted_title(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Professional Summary", level=1)
    document.add_paragraph("Data engineer working on billing platforms.")
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Bank • Data Engineer\tRemote | 2022 - 2026")
    document.save(source)

    async def fake_rewrite(_client, _model, marked, *_args) -> Rewrite:
        assert "[S1] Data engineer" in marked and "[T1] Data Engineer" in marked
        return Rewrite([], [], {}, summaries={1: "Data engineer with 10 years in billing."}, titles={1: "Staff Data Engineer"})

    async def fake_repair(_client, _model, _description, problems) -> dict[int, str]:
        assert [number for number, *_ in problems] == [1, 2]
        return {1: "Data engineer focused on billing platforms.", 2: "Senior Data Engineer"}

    monkeypatch.setattr(tailor_module, "rewrite", fake_rewrite)
    monkeypatch.setattr(tailor_module, "repair", fake_repair)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "10 years of experience", "Engineer", "Acme", tmp_path / "out"))
    assert result.summaries == [("Data engineer working on billing platforms.", "Data engineer focused on billing platforms.")]
    assert result.titles == []
    assert "Example Bank • Data Engineer\tRemote | 2022 - 2026" in result.text
    assert result.kept == [("Data Engineer", "the rewrite changed the role's seniority or level")]


@pytest.mark.parametrize("mode", ["product", "research", "deep", "strict"])
def test_the_prompt_considers_all_roles_and_preserves_their_industries(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("AIHAWK_TAILOR", mode)
    prompt = tailor_module.system_prompt()
    assert "Compare projects across every role" in prompt
    assert "Keep each employer's actual industry, product and users" in " ".join(prompt.split())
    assert "Make the action unmistakable" in prompt
    assert "follow it immediately with what the candidate actually did" in prompt
    assert "can carry a bullet without a metric" in prompt


def test_the_default_method_rejects_technologies_and_versions_from_the_posting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIHAWK_TAILOR", raising=False)
    assert tailor_module.mode() == "product"
    resume_text = "Built REST services in Java for the telehealth platform"
    posting = "We use Kafka, Azure and Java 17 for our payments platform, serving 300 banks"
    assert "Kafka" in why_not(resume_text, "Built REST services on Kafka in Java", resume_text, posting)
    assert "Azure" in why_not(resume_text, "Built REST services in Java on azure", resume_text, posting)
    assert "numbers" in why_not(resume_text, "Built REST services in Java 17 for the telehealth platform", resume_text, posting)
    assert "numbers" in why_not(resume_text, "Built REST services in Java serving 300 banks", resume_text, posting)


def test_plausible_project_tools_can_be_added_despite_public_silence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Analytics | Staff Data Engineer\tRemote | May 2018 - Apr 2020")
    document.add_paragraph().add_run("Telemetry Processing").italic = True
    document.add_paragraph("Built distributed batch pipelines on Apache Kafka for security telemetry.", style="List Bullet")
    document.add_paragraph("Prepared cloud workers to ingest nightly files and review processing results.", style="List Bullet")
    document.add_paragraph("Validated processing results and ran reporting checks before release.", style="List Bullet")
    document.add_paragraph("Ran ingestion checks without YARN.", style="List Bullet")
    document.add_paragraph("Technology Stack: Apache Kafka, AWS.")
    document.add_paragraph("Example Messaging | Software Engineer\tRemote | May 2020 - Present")
    document.add_paragraph("Developed REST APIs for message routing and supported customer integrations.", style="List Bullet")
    document.add_heading("Technology Skills", level=1)
    document.add_paragraph("Tools: Apache Kafka, AWS, REST APIs")
    document.save(source)

    required = ["Hadoop", "MapReduce", "HDFS", "OpenSearch", "YARN"]
    job = "Batch analytics with Hadoop, MapReduce, HDFS, OpenSearch and YARN."
    research = {
        "past_projects": [{"employer": "Example Analytics", "name": "Telemetry Processing", "evidence": "Public pages describe analytics customers.",
                           "source": "https://analytics.example/"}],
        "exclusions": [{"employer": "Example Analytics", "project": "Telemetry Processing", "technology": "HDFS",
                        "quote": "This project did not use HDFS.", "source": "https://analytics.example/project"}],
    }

    async def fake_structured(_client, _model, system, user, name, schema, _tokens):
        if name == "tailored_skills":
            return {"groups": [], "inventory": [], "related": []}
        if name == "fixed_bullets":
            assert "Accepted inferred tools for this project: Hadoop, MapReduce." in user
            return {"bullets": []}
        assert name == "tailored_bullets" and "a plausible implementation" in system and "omitted tools are unknown" in user
        assert "inferred_tools" in schema["properties"]["experience_plan"]["items"]["required"]
        return {
            "requirements": required, "must_have": required,
            "experience_plan": [{"role_id": 1, "project_id": 1, "focus": "Batch telemetry processing", "heading": "Telemetry Processing",
                                 "skills": required, "use_additional": False,
                                 "inferred_tools": [
                                     {"name": tool, "basis": "Built distributed batch pipelines on Apache Kafka",
                                      "reason": "Could support an offline analytics stage for ingested telemetry.",
                                      "available_from": 2021 if tool == "OpenSearch" else 0} for tool in required
                                 ]}],
            "bullets": [
                {"id": 1, "text": "Built Hadoop and MapReduce jobs for batch processing of Apache Kafka telemetry."},
                {"id": 2, "text": "Prepared HDFS workers to ingest nightly files and review processing results."},
                {"id": 3, "text": "Validated OpenSearch results and ran reporting checks before release."},
                {"id": 4, "text": "Ran ingestion checks using YARN for distributed processing."},
                {"id": 5, "text": "Developed Hadoop jobs for message routing and supported customer integrations."},
            ],
        }

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, job, "Engineer", "Target", tmp_path / "out", research))
    analytics, rest = result.text.split("\nExample Messaging |")
    messaging, final_skills = rest.split("\nTechnology Skills\n")
    assert "Built Hadoop and MapReduce jobs" in analytics
    assert all(term in next(line for line in analytics.splitlines() if line.startswith("Technology Stack:")) for term in required[:2])
    assert "Hadoop" not in messaging and "MapReduce" not in messaging
    assert "HDFS" not in result.text and "OpenSearch" not in result.text and "using YARN" not in result.text
    assert all(term in final_skills for term in required[:2])
    assert "YARN" not in final_skills
    report = tmp_path / "changes.md"
    tailor_module.write_changes(report, "Engineer", "Target", "https://example.invalid/job", True, result)
    changes = report.read_text(encoding="utf-8-sig")
    assert "Plausible technologies added" in changes and "Example Analytics — Hadoop" in changes
    assert "This project did not use HDFS." in changes


def test_draft_materializes_planned_tools_and_reports_only_final_technical_gaps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Platform | Data Engineer\tRemote | May 2020 - Present")
    document.add_paragraph().add_run("Event Processing").italic = True
    document.add_paragraph("Built distributed Kafka batch pipelines to process telemetry and aggregate daily records.", style="List Bullet")
    document.add_paragraph("Tested Kafka broker failover and checked cluster coordination logs before rollout.", style="List Bullet")
    document.add_heading("Education", level=1)
    document.add_paragraph("Education history")
    document.add_heading("Skills", level=1)
    document.add_paragraph("Data: Kafka, SQL")
    document.save(source)

    required = ["Hadoop", "MapReduce", "HDFS", "ZooKeeper", "YARN", "HBase", "TS Clearance", "U.S. citizenship", "Twelve years of software engineering experience"]
    hdfs = "Hadoop Distributed File System (HDFS)"
    confirmed_batch = "Scheduled Hadoop MapReduce jobs with YARN to aggregate HDFS batches for daily telemetry reports."
    confirmed_coordination = "Tested Kafka broker failover and reviewed ZooKeeper logs to check cluster coordination before rollout."
    draft_batch = "Built Hadoop batch jobs to aggregate telemetry from Kafka for daily reporting."
    repair_requests = []
    supplemental_requests = []

    async def fake_structured(_client, _model, system, user, name, schema, _tokens):
        if name == "tailored_skills":
            assert confirmed_batch in user and confirmed_coordination in user
            assert f"Technology Stack: ZooKeeper, Hadoop, MapReduce, {hdfs}, YARN, HBase" in user
            assert "TS Clearance" not in user.split("ITS MUST-HAVE SKILLS:")[1]
            return {"groups": [], "inventory": [], "related": []}
        if name == "fixed_bullets":
            assert "Describe a concrete action using the missing project tools" in user
            assert "Project basis: Kafka broker failover and cluster coordination logs" in user
            repair_requests.append(user)
            return {"bullets": [{"id": 1, "text": draft_batch}, {"id": 2, "text": "Technology Stack: Kafka, ZooKeeper."}]}
        if name == "additional_work_bullets":
            assert draft_batch in user and "[B1] ZooKeeper" in user and "[B2] MapReduce" in user and "[B4] YARN" in user
            supplemental_requests.append(user)
            return {"bullets": [
                {"id": 1, "text": confirmed_coordination},
                {"id": 2, "text": confirmed_batch},
                {"id": 5, "text": "Built HBase lookup tables that saved 500 hours across daily telemetry reporting."},
            ]}
        assert name == "tailored_bullets" and "what the candidate did with it" in system and "gaps" not in schema["required"]
        return {
            "requirements": required, "must_have": required, "gaps": ["Hadoop is absent from the original resume."],
            "experience_plan": [{"role_id": 1, "project_id": 1, "focus": "Telemetry analytics", "heading": "Event Processing",
                                 "skills": required, "use_additional": False,
                                 "inferred_tools": [
                                     {"name": "ZooKeeper", "basis": "Kafka broker failover and cluster coordination logs",
                                      "reason": "Inspect coordination logs when testing broker failover."},
                                     *[{"name": tool, "basis": "Built distributed Kafka batch pipelines to process telemetry and aggregate daily records",
                                        "reason": "Supports batch aggregation."} for tool in ["Hadoop", "MapReduce", hdfs, "YARN", "HBase", "TS Clearance"]],
                                 ]}],
            "bullets": [{"id": 1, "text": draft_batch}, {"id": 2, "text": "Held a TS Clearance while testing Kafka broker failover."}],
        }

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    posting = ("Batch analytics with Hadoop, MapReduce, HDFS, ZooKeeper, YARN and HBase. "
               "TS Clearance and U.S. citizenship required. Twelve years of software engineering experience.")
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Engineer", "Target", tmp_path / "out"))
    resume, skills = result.text.split("\nSkills\n")
    expected = ["ZooKeeper", "Hadoop", "MapReduce", hdfs, "YARN"]
    assert len(repair_requests) == len(supplemental_requests) == 1
    prose, stack_and_education = resume.split("\nTechnology Stack:")
    assert all(text in prose for text in (draft_batch, confirmed_batch, confirmed_coordination))
    assert all(tool in stack_and_education.splitlines()[0] for tool in [*expected, "HBase"])
    assert "HBase" not in prose and "500" not in result.text
    assert all(tool in skills for tool in required[:5])
    assert not any(term in result.text for term in required[6:])
    saved_bullets = [p.text for p in Document(result.docx).paragraphs if p.style.name == "List Bullet"]
    assert saved_bullets[-2:] == [confirmed_coordination, confirmed_batch]
    assert result.report["gaps"] == []
    assert [tool.name for _, tool in result.report["inferred_tools"]] == expected
    report = tmp_path / "changes.md"
    tailor_module.write_changes(report, "Engineer", "Target", "https://example.invalid/job", True, result)
    changes = report.read_text(encoding="utf-8-sig")
    assert f"Added: {confirmed_coordination}" in changes and "Hadoop is absent from the original resume" not in changes
    assert "Example Platform — HBase" not in changes
    assert not any(term in changes for term in required[6:])


@pytest.mark.parametrize("complete", [True, False])
def test_rebuilds_complementary_roles_and_replaces_a_project_from_candidate_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, complete: bool,
) -> None:
    source = tmp_path / "Resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Payments | Senior Backend Engineer\tRemote | May 2022 - Present")
    document.add_paragraph("Developed REST APIs that handled partner account requests and OAuth application authorization.", style="List Bullet")
    document.add_paragraph("Implemented OAuth token refresh and validated access on partner accounts.", style="List Bullet")
    document.add_paragraph("Technology Stack: Python, REST APIs, OAuth.")
    document.add_paragraph("Example Infrastructure | Senior Platform Engineer\tRemote | May 2019 - Apr 2022")
    document.add_paragraph().add_run("Jenkins Build Services").italic = True
    document.add_paragraph("Maintained Jenkins build workers to compile internal Java services across release branches.", style="List Bullet")
    document.add_paragraph("Resolved build failures and added configuration checks for Jenkins workers.", style="List Bullet")
    document.add_paragraph("Technology Stack: Java, Jenkins.")
    document.save(source)
    source.with_suffix(".experience.md").write_text(
        "## Example Infrastructure | Senior Platform Engineer\n"
        "Title: Principal Platform Engineer\n"
        "Project: Cluster Release Automation\n"
        "- Built Terraform modules for Kubernetes rollout environments.\n"
        "- Packaged services with Docker and reduced deployment time from 40 minutes to 12 minutes.\n",
        encoding="utf-8",
    )

    async def fake_structured(_client, _model, system, user, name, schema, _tokens):
        if name == "tailored_skills":
            return {"groups": [], "inventory": [], "related": []}
        assert name == "tailored_bullets"
        assert "experience_plan" in schema["required"] and "assign each group" in system
        assert "Finish the draft from the material provided" in system
        assert 'Use "problems" only for the employer\'s engineering problems' in system
        assert "review_project" not in schema["properties"]["experience_plan"]["items"]["properties"]
        assert "[T2]\nTitle: Principal Platform Engineer\nProject: Cluster Release Automation" in user
        reply = {
            "requirements": ["Terraform", "Kubernetes", "Docker", "REST APIs", "OAuth"],
            "must_have": ["Terraform", "OAuth", "GraphQL"],
            "problems": ["Automate releases and secure partner API access."],
            "projects": [{"id": 1, "text": "Cluster Release Automation"}],
            "experience_plan": [
                {"role_id": 1, "project_id": 0, "focus": "Partner API authorization", "heading": "Partner API Authorization",
                 "skills": ["REST APIs", "OAuth"], "use_additional": False},
                {"role_id": 2, "project_id": 1, "focus": "Cluster release automation", "heading": "Cluster Release Automation",
                 "skills": ["Terraform", "Kubernetes", "Docker"], "use_additional": True},
            ],
            "bullets": [
                {"id": 1, "text": "Built REST APIs for partner accounts and enforced OAuth authorization on application requests."},
                {"id": 2, "text": "Added OAuth token refresh and checked partner access before processing account requests."},
                {"id": 3, "text": "Built Terraform modules for Kubernetes rollout environments to prepare services for release."},
                {"id": 4, "text": "Packaged services with Docker and cut deployment time from 40 minutes to 12 minutes."},
            ],
        }
        if not complete:
            reply["bullets"].pop()
        return reply

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    posting = "Use Terraform, Kubernetes, Docker, REST APIs, OAuth, and GraphQL for environment rollout and partner authorization."
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Engineer", "Target", tmp_path / "out"))
    backend, infrastructure = result.text.split("\nExample Infrastructure |")
    assert "Partner API Authorization" in backend and "OAuth token refresh" in backend and "Terraform" not in backend
    if complete:
        assert "Principal Platform Engineer\tRemote | May 2019 - Apr 2022" in infrastructure
        assert "Cluster Release Automation" in infrastructure and "from 40 minutes to 12 minutes" in infrastructure
        assert "Jenkins" not in infrastructure and "OAuth" not in infrastructure
        assert "Technology Stack: Terraform, Kubernetes, Docker." in infrastructure
    else:
        assert "Senior Platform Engineer\tRemote | May 2019 - Apr 2022" in infrastructure
        assert "Jenkins Build Services" in infrastructure and "Terraform" not in infrastructure
    assert "GraphQL" not in result.text
    report = tmp_path / "changes.md"
    tailor_module.write_changes(report, "Engineer", "Target", "https://example.invalid/job", True, result)
    changes = report.read_text(encoding="utf-8-sig")
    assert "Example Payments** Partner API authorization (REST APIs, OAuth)" in changes
    assert ("Example Infrastructure** Cluster release automation (Terraform, Kubernetes, Docker)" in changes) == complete
    assert "**Problems this role solves:** Automate releases and secure partner API access." in changes
    assert "- GraphQL\n" in changes.split("## Remaining technical gaps\n", 1)[1]
    assert "confirm" not in changes.casefold()


def test_older_project_leads_its_role_and_tech_stays_with_its_employer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Health • Data Engineer\tRemote | 2022 - 2026")
    current = "Ran appointment processing on AWS for the patient scheduling service."
    document.add_paragraph(current, style="List Bullet")
    document.add_paragraph("Example Payments • Data Engineer\tRemote | 2018 - 2022")
    supporting = "Refined billing alerts for the finance operations team."
    document.add_paragraph(supporting, style="List Bullet")
    headline = "Built Azure settlement pipelines for payment reconciliation."
    document.add_paragraph(headline, style="List Bullet")
    document.add_heading("Education", level=1)
    education = "Master of Science program in Computer Science and distributed computing."
    document.add_paragraph(education, style="List Bullet")
    document.save(source)

    async def fake_structured(_client, _model, _system, user, name, _schema, _tokens):
        if name == "fixed_bullets":
            return {"bullets": []}
        assert name == "tailored_bullets"
        assert education in user and "[B4]" not in user
        return {
            "bullets": [{"id": 1, "text": current.replace("AWS", "Azure")}],
            "requirements": ["Azure", "Java"], "order": [1, 2, 3], "headline": 3,
            "headline_why": "The payment reconciliation project built the same kind of pipeline.",
        }

    posting = "Data engineer needed for Azure settlement pipelines and Java development"
    assert tailor_module.research_context(source, posting)[1] == {"Example Health": [], "Example Payments": []}
    monkeypatch.delenv("AIHAWK_TAILOR", raising=False)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Data Engineer", "Target Bank", tmp_path / "out"))
    assert result.text.index(current) < result.text.index(headline) < result.text.index(supporting)
    assert education in result.text
    assert result.kept[0][0] == current and "Azure" in result.kept[0][1]


def test_tailor_rewrites_italic_project_headings_and_moves_whole_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_heading("Example Compute", level=1)
    document.add_paragraph("Staff Software Engineer\tSan Francisco, CA | Oct 2025 - Present")
    document.add_paragraph().add_run("Compute Services - Scheduling").italic = True
    document.add_paragraph("Maintained Python services for job scheduling.", style="List Bullet")
    document.add_paragraph("Example Systems • Senior Systems Engineer\tRemote | 2018 - 2025")
    document.add_paragraph().add_run("Storage Services - Backup Automation").italic = True
    backup = "Built recovery checks for backup automation."
    document.add_paragraph(backup, style="List Bullet")
    document.add_paragraph().add_run("Accelerator Platform - Host Infrastructure").italic = True
    virtualization = "Designed KVM virtualization for GPU workers with host memory isolation."
    document.add_paragraph(virtualization, style="List Bullet")
    document.save(source)

    async def fake_structured(_client, _model, _system, user, name, _schema, _tokens):
        if name == "fixed_bullets":
            return {"bullets": []}
        assert "[T1] Staff Software Engineer\n[P1] Compute Services" in user
        assert "[P3] Accelerator Platform - Host Infrastructure\n[B3] Designed KVM" in user
        return {
            "order": [3, 2, 1], "headline": 3,
            "projects": [{"id": 1, "text": "Unrelated Product - Scheduling"}, {"id": 3, "text": "Accelerator Platform - KVM Virtualization"}],
        }

    posting = "Build KVM-based compute virtualization infrastructure"
    assert tailor_module.research_context(source, posting)[1] == {
        "Example Compute": ["Compute Services"], "Example Systems": ["Storage Services", "Accelerator Platform"],
    }
    monkeypatch.delenv("AIHAWK_TAILOR", raising=False)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Systems Engineer", "Target", tmp_path / "out"))
    paragraphs = Document(result.docx).paragraphs
    assert paragraphs[3].text == "Compute Services - Scheduling"
    assert paragraphs[5].text.startswith("Example Systems • Senior Systems Engineer")
    assert paragraphs[6].text == "Accelerator Platform - KVM Virtualization" and paragraphs[6].runs[0].italic
    assert [p.text for p in paragraphs[7:]] == [virtualization, "Storage Services - Backup Automation", backup]
    assert result.projects_moved == 1 and len(result.projects) == 1 and len(result.kept) == 1


@pytest.mark.parametrize("layout", ["body", "header", "combined"])
def test_tailor_updates_a_kernel_resume_headline_summary_and_role_stacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    top = document.sections[0].header if layout == "header" else document
    name = top.add_paragraph("Example Candidate")
    title = name if layout == "combined" else top.add_paragraph()
    if layout == "combined":
        name.add_run().add_break()
    title.add_run("Staff Software Engineer | Linux Kernel Memory Management").bold = True
    if layout == "combined":
        name.add_run("\ncontact@example.invalid")
    else:
        top.add_paragraph("contact@example.invalid")
    document.add_heading("S U M M A R Y", level=1)
    summary = document.add_paragraph(style="Heading 3")
    summary.add_run("Staff Software Engineer focused on ")
    summary.add_run("Linux kernel").bold = True
    summary.add_run(" memory management and virtualization. Experienced with KVM, KUnit and patch backports.")
    document.add_heading("Experience", level=1)
    document.add_heading("Example Compute", level=1)
    if layout == "combined":
        cells = document.add_table(rows=1, cols=2).rows[0].cells
        cells[0].text = "Staff Software Engineer"
        cells[1].text = "Austin, TX | Oct 2025 - Present"
    else:
        document.add_paragraph("Staff Software Engineer\tAustin, TX | Oct 2025 - Present")
    document.add_paragraph().add_run("Compute Cloud - Linux Kernel Memory").italic = True
    document.add_paragraph("Maintain Linux kernel security through CVE triage and patch backports.", style="List Bullet")
    document.add_paragraph("Profile Linux kernel memory pressure with eBPF and perf for KVM guests.", style="List Bullet")
    document.add_paragraph("Validate host memory changes with KUnit and QEMU before release.", style="List Bullet")
    stack = document.add_paragraph(style="List Bullet")
    stack.add_run("Technology Stack:").bold = True
    stack.add_run(" C, QEMU, perf, Linux Kernel, CXL, KUnit, KVM, eBPF, DMA, Git, Kconfig, RCU.")
    document.add_paragraph("Example Health • Backend Engineer\tRemote | 2018 - 2025")
    document.add_paragraph("Built Python and Django services for patient scheduling.", style="List Bullet")
    document.add_paragraph("Technology Stack: Python, Django.")
    document.save(source)

    new_headline = "Staff Software Engineer | Linux Kernel Security & Virtualization"
    new_summary = "Staff Software Engineer specializing in Linux kernel security and virtualization. Focuses on patch backports and validation with KUnit."
    new_bullets = [
        "Triage CVEs and backport patches to maintain Linux kernel security.",
        "Use eBPF and perf to profile memory pressure on KVM guests.",
        "Run KUnit and QEMU release checks for host memory changes.",
    ]

    async def fake_structured(_client, _model, _system, user, name, schema, _tokens):
        assert name == "tailored_bullets", f"Unexpected extra model request: {name}"
        assert "headlines" in schema["required"] and "[H1] Staff Software Engineer" in user
        assert "[S1] Staff Software Engineer focused on" in user
        assert "[T1] Staff Software Engineer" in user and "[P1] Compute Cloud" in user
        assert "[R1] Austin" not in user
        assert "Technology Stack: C" in user and "[B4] Built Python and Django" in user
        return {
            "headlines": [{"id": 1, "text": new_headline}],
            "summaries": [{"id": 1, "text": new_summary}],
            "titles": [{"id": 1, "text": "Staff Software Engineer, Kernel Security"}],
            "projects": [{"id": 1, "text": "Compute Cloud - Linux Kernel Security"}],
            "bullets": [{"id": i, "text": text} for i, text in enumerate(new_bullets, 1)],
            "must_have": ["Linux Kernel", "KUnit", "KVM", "eBPF", "Python"],
        }

    monkeypatch.delenv("AIHAWK_TAILOR", raising=False)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    result = asyncio.run(tailor_module.tailor(None, "model", source, "Linux Kernel security, KUnit, KVM, eBPF and Python", "Kernel Engineer", "Target", tmp_path / "out"))
    output = Document(result.docx)
    top = output.sections[0].header if layout == "header" else output
    headline = next(p for p in top.paragraphs if new_headline in p.text)
    assert any(run.text == new_headline and run.bold for run in headline.runs)
    if layout == "combined":
        assert headline.text == f"Example Candidate\n{new_headline}\ncontact@example.invalid"
        assert output.tables[0].cell(0, 1).text == "Austin, TX | Oct 2025 - Present"
    updated_summary = next(p for p in output.paragraphs if p.text == new_summary)
    assert any(run.text == "Linux kernel" and run.bold for run in updated_summary.runs)
    delimiter = "\n" if layout == "combined" else "\t"
    assert f"Staff Software Engineer, Kernel Security{delimiter}Austin, TX | Oct 2025 - Present" in result.text
    assert "Compute Cloud - Linux Kernel Security" in result.text
    assert all(text in result.text for text in new_bullets)
    stack = next(p for p in output.paragraphs if p.text.startswith("Technology Stack: Linux Kernel"))
    assert stack.runs[0].bold and "Python" not in stack.text
    assert "Technology Stack: Python, Django." in result.text
    assert len(result.headlines) == len(result.summaries) == len(result.titles) == len(result.projects) == len(result.role_stacks) == 1
    assert result.kept == []


def test_a_heading_can_reframe_documented_security_work_but_cannot_invent_it() -> None:
    old = "Linux Kernel Memory"
    new = "Linux Kernel Security"
    assert why_not(old, new, "Worked on Linux kernel memory and CVE triage.", longer=1.4, heading=True) == ""
    assert "security focus" in why_not(old, new, "Worked on Linux kernel memory profiling.", longer=1.4, heading=True)


def test_required_skills_use_equivalent_work_and_candidate_listed_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Experience", level=1)
    document.add_paragraph("Example Health • Software Engineer\tRemote | 2024 - Present")
    current_work = "Maintained Python reporting scripts for hospital operations."
    document.add_paragraph(current_work, style="List Bullet")
    document.add_paragraph("Example Payments • Software Engineer\tRemote | 2020 - 2024")
    document.add_paragraph("Automated builds and deployments for Postgres services running on Amazon EKS.", style="List Bullet")
    document.add_paragraph("Extracted partner files, transformed records, and loaded the results with AWS Glue.", style="List Bullet")
    document.add_paragraph("Technology Stack: Postgres, Amazon EKS, AWS Glue.")
    document.add_heading("Skills", level=1)
    document.add_paragraph("Tools: RabbitMQ, Terraform")
    document.save(source)

    required = ["PostgreSQL", "Kubernetes", "CI/CD", "ETL", "RabbitMQ", "Azure Data Factory"]
    older_work = "Automated CI/CD for PostgreSQL services on Kubernetes (Amazon EKS)."

    async def fake_structured(_client, _model, _system, _user, name, _schema, _tokens):
        if name == "tailored_bullets":
            return {
                "requirements": required, "must_have": required,
                "bullets": [
                    {"id": 1, "text": "Maintained RabbitMQ and Azure Data Factory workflows for hospital operations."},
                    {"id": 2, "text": older_work},
                ],
            }
        if name == "fixed_bullets":
            return {"bullets": []}
        assert name == "tailored_skills"
        return {"inventory": [], "groups": []}

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    posting = "Required technical skills: " + ", ".join(required)
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Engineer", "Target", tmp_path / "out"))
    experience, skills = result.text.split("\nSkills\n")
    assert current_work in experience and older_work in experience
    assert "RabbitMQ" not in experience and "Terraform" in skills and "Azure Data Factory" not in result.text
    stack = next(line for line in experience.splitlines() if line.startswith("Technology Stack:"))
    assert all(skill in stack for skill in ["PostgreSQL", "Kubernetes", "CI/CD", "ETL", "Amazon EKS", "AWS Glue"])
    assert all(skill in skills for skill in required[:-1])
    assert "original Skills section:" in result.skills_review and "RabbitMQ" in result.skills_review
    assert "Azure Data Factory" in result.kept[0][1] and "RabbitMQ" in result.kept[0][1]


def test_adjacent_technical_work_does_not_establish_distinct_tools_or_workflows() -> None:
    assert new_terms("Ran K8s workloads on Amazon EKS.", "Ran managed workloads on Amazon EKS.") == []
    assert "Kubernetes" in new_terms("Deployed Kubernetes workers.", "Deployed Docker containers on EC2.")
    assert "CI/CD" in new_terms("Built CI/CD pipelines.", "Ran manual deployment and release checklists.")
    assert "ETL" in new_terms("Built ETL with AWS Glue.", "Loaded and then transformed data using AWS Glue.")


def test_technology_skills_and_pipe_roles_surface_supported_cloud_requirements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Professional Experience", level=1)
    document.add_paragraph("Example Security | Staff Software Engineer\tDenver, CO | May 2021 - Present")
    document.add_paragraph().add_run("Threat Detection Platform").italic = True
    ingest = "Built Apache Kafka pipelines that processed about 1 PB of telemetry daily."
    document.add_paragraph(ingest, style="List Bullet")
    document.add_paragraph("Built distributed backend services and automated AWS deployments with GitHub Actions.", style="List Bullet")
    document.add_paragraph("Technology Stack: Ruby, Apache Kafka, AWS, GitHub Actions.")
    document.add_paragraph("Example Content | Senior Software Engineer\tBoulder, CO | Aug 2019 - Apr 2021")
    document.add_paragraph().add_run("Content Management Platform").italic = True
    search = "Built content search and indexing features with Elasticsearch and MongoDB."
    document.add_paragraph(search, style="List Bullet")
    document.add_paragraph("Technology Stack: Ruby, Elasticsearch, MongoDB.")
    document.add_paragraph("TECHNOLOGY SKILLS")
    document.add_paragraph("Languages: Ruby, Python, JRuby", style="List Bullet")
    document.add_paragraph("Data: Apache Kafka, Elasticsearch, MongoDB", style="List Bullet")
    document.add_paragraph("EDUCATION")
    document.add_paragraph("Computer Science degree")
    document.save(source)

    required = ["Big Data", "DevOps", "Distributed Computing", "Cloud Computing", "Information Retrieval", "MongoDB", "HDFS", "Java"]
    job = "Wyetech-style cloud role: " + ", ".join(required[:-3]) + ". Information retrieval with MongoDB or HDFS. Java preferred."
    improved_search = "Built information retrieval features with Elasticsearch search indexes and MongoDB."

    async def fake_structured(_client, _model, _system, user, name, _schema, _tokens):
        if name == "tailored_bullets":
            assert "[T1] Staff Software Engineer" in user and "[T2] Senior Software Engineer" in user
            assert "[P1] Threat Detection Platform" in user and "[P2] Content Management Platform" in user
            assert "\nTECHNOLOGY SKILLS\nLanguages: Ruby" in user and "[B4]" not in user
            return {
                "requirements": required, "must_have": required,
                "bullets": [
                    {"id": 1, "text": "Built Apache Kafka and MongoDB pipelines that processed about 1 PB of telemetry daily."},
                    {"id": 3, "text": improved_search},
                ],
            }
        if name == "fixed_bullets":
            return {"bullets": []}
        assert name == "tailored_skills"
        return {"inventory": [], "groups": [], "related": []}

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    researched = tailor_module.research_context(source, job)[1]
    assert researched == {"Example Security": ["Threat Detection Platform"], "Example Content": ["Content Management Platform"]}
    result = asyncio.run(tailor_module.tailor(None, "model", source, job, "Cloud Engineer", "Target", tmp_path / "out"))
    experience, skills = result.text.split("\nTECHNOLOGY SKILLS\n")
    first_role, second_role = experience.split("\nExample Content |")
    assert ingest in first_role and "MongoDB" not in first_role
    assert improved_search in second_role
    assert all(skill in skills for skill in required[:6])
    assert not any(tailor_module._literal_skill(skills, skill) for skill in required[-2:])
    assert "MongoDB" in result.kept[0][1] and result.skills


@pytest.mark.parametrize("mode", ["product", "strict"])
def test_skills_retain_career_breadth_and_qualify_related_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    source = tmp_path / "resume.docx"
    document = Document()
    document.add_heading("Work Experience", level=1)
    document.add_paragraph("Example Systems • Software Engineer\tRemote | 2020 - Present")
    original = "Wrote KUnit tests for Linux kernel memory allocation and release regressions."
    revised = "Wrote regression tests for Linux kernel memory allocation before every release."
    document.add_paragraph(original, style="List Bullet")
    document.add_heading("Technical Competencies", level=1)
    document.add_paragraph("SQL")
    document.add_paragraph("Tools: Terraform, Rust")
    document.add_paragraph("Familiarity: Bash")
    document.add_heading("Education", level=1)
    document.add_paragraph("Engineering degree")
    document.save(source)

    async def fake_structured(_client, _model, _system, user, name, schema, _tokens):
        if name == "tailored_bullets":
            return {"requirements": ["Linux Kernel", "kselftest"], "bullets": [{"id": 1, "text": revised}]}
        assert name == "tailored_skills" and "related" in schema["required"]
        assert ("EARLIER WORK DETAILS" in user) == (mode == "product")
        return {
            "groups": [], "inventory": [],
            "related": [
                {"name": "kselftest", "basis": "Wrote KUnit tests", "reason": "Related Linux kernel regression-test workflow."},
                {"name": "Azure Data Factory", "basis": "Wrote KUnit tests", "reason": "The posting asks for it."},
                {"name": "Spark", "basis": "Ran Scala batch jobs", "reason": "Related batch processing."},
            ],
        }

    monkeypatch.setenv("AIHAWK_TAILOR", mode)
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    monkeypatch.setattr(tailor_module, "to_pdf", fake_pdf)
    posting = "Linux kernel, kselftest and Azure Data Factory"
    result = asyncio.run(tailor_module.tailor(None, "model", source, posting, "Engineer", "Target", tmp_path / "out"))
    experience, remaining = result.text.split("\nTechnical Competencies\n")
    skills, education = remaining.split("\nEducation\n")
    assert revised in experience and "KUnit" not in experience and "kselftest" not in experience
    assert education == "Engineering degree"
    assert "Azure Data Factory" not in skills and "Spark" not in skills
    if mode == "product":
        assert all(skill in skills for skill in ["SQL", "Terraform", "Rust", "KUnit", "Familiarity: Bash, kselftest"])
        assert "kselftest (Wrote KUnit tests)" in result.skills_review
    else:
        assert skills.endswith("Familiarity: Bash")
        assert not any(skill in skills for skill in ["SQL", "Terraform", "Rust", "KUnit", "kselftest"])


def test_crowded_skills_keep_key_terms_in_fewer_evenly_spaced_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    templates = []
    for heading, skills in (("Systems", "AWS EC2, Linux Kernel, NUMA"), ("Languages", "C, Rust"), ("Tools", "KVM, Git")):
        row = document.add_paragraph(style="List Bullet")
        row.add_run(f"{heading}:").bold = True
        row.add_run(f" {skills}")
        templates.append(row.paragraph_format)
    templates[0].space_before = Pt(12)
    templates[0].line_spacing = 1.0
    templates[1].space_before = Pt(0)
    templates[1].space_after = Pt(2)
    templates[1].line_spacing = 1.2
    templates[2].space_after = Pt(12)
    templates[2].line_spacing = 1.5
    document.add_heading("Education", level=1)
    overloaded = [
        "CI/CD", "Git", "Linux Kernel", "Amazon Linux", "RHEL", "DAMON", "DAMOS", "NUMA", "CXL", "HugeTLB", "THP", "CMA",
        "zswap", "Virtual Memory", "KVM", "QEMU", "Cloud Hypervisor", "EPT", "VFIO", "IOMMU", "DMA", "eBPF", "perf", "ftrace",
        "Memory Profiling", "Page Migration", "RCU", "Synchronization", "Concurrent Programming", "Kconfig", "KUnit", "kselftest",
    ]
    experience = ["Worked with " + ", ".join(overloaded) + ".", "Ran workloads on AWS EC2 and administered EC2 instances in AWS.",
                  "Used C and Rust for Linux."]

    async def fake_structured(*_args):
        return {"groups": [
            {"label": "Systems Tooling & Release Automation", "items": overloaded},
            {"label": "Cloud", "items": ["AWS EC2", "AWS", "EC2"]},
            {"label": "Programming & Scripting", "items": ["C"]},
            {"label": "Languages", "items": ["Rust"]},
        ]}

    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    required = ["AWS EC2", "KVM", "Git", "C", "Rust", "Memory Profiling"]
    _, report = asyncio.run(tailor_module.tailor_skills(None, "model", document, "KVM and AWS EC2", required, experience))
    rows = tailor_module.skill_lines_of(document)
    items = [item for line in rows for item in line.items]
    assert {"Amazon EC2", "KVM", "Git", "C", "Rust", "Memory Profiling"} <= set(items)
    assert {"AWS", "EC2", "AWS EC2", "Linux"}.isdisjoint(items)
    assert len(items) == len(set(items)) <= tailor_module.SKILL_DISPLAY_LIMIT
    assert len(templates) < len(rows) <= tailor_module.SKILL_GROUP_LIMIT
    assert "Prioritized " in report
    assert all(len(line.items) <= tailor_module.SKILL_ROW_ITEMS and len(line.bullet.text) <= tailor_module.SKILL_ROW_CHARS for line in rows)
    labels = [line.lead.strip("* :") for line in rows]
    assert {"Memory Management", "Virtualization & Device I/O", "Languages & Tooling", "Linux & Kernels"} <= set(labels)
    assert len(labels) == len(set(labels))
    assert {"C", "Rust"} <= set(rows[labels.index("Languages & Tooling")].items)
    assert all(line.bullet.paragraph.style.name == "List Bullet" and line.bullet.paragraph.runs[0].bold for line in rows)
    formats = [line.bullet.paragraph.paragraph_format for line in rows]
    assert [fmt.space_before for fmt in formats] == [Pt(12), *([Pt(0)] * (len(rows) - 1))]
    assert [fmt.space_after for fmt in formats] == [*([Pt(2)] * (len(rows) - 1)), Pt(12)]
    assert all(fmt.line_spacing == 1.2 for fmt in formats)
    assert document.paragraphs[-1].text == "Education"
    fallback = tailor_module.experience_skill_groups(["Amazon EC2", "CI/CD", "Git"], experience)
    assert {group.label for group in fallback} == {"Cloud", "Release Automation"}


def test_broad_base_skills_are_not_cut_to_the_standard_item_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    document = Document()
    document.add_heading("Skills", level=1)
    groups = {
        "Languages": ["C", "Go", "Rust", "Python", "Java", "Bash"],
        "Databases": ["PostgreSQL", "MySQL", "SQLite", "MongoDB", "Redis", "DynamoDB"],
        "Infrastructure": ["Kubernetes", "Docker", "Helm", "Terraform", "Ansible", "Google Cloud"],
        "Web Development": ["React", "TypeScript", "HTML", "CSS", "Next.js", "Node.js"],
        "Operations": ["Git", "Jenkins", "Prometheus", "Grafana", "Datadog", "PagerDuty"],
        "Testing": ["Pytest", "JUnit", "Jest", "Cypress", "Playwright", "KUnit"],
        "Messaging and APIs": ["Kafka", "RabbitMQ", "REST APIs", "gRPC", "GraphQL", "WebSockets"],
    }
    before = {name for names in groups.values() for name in names}
    for label, names in groups.items():
        document.add_paragraph(f"{label}: {', '.join(names)}")

    async def fake_structured(*_args):
        return {"groups": [{"label": label, "items": names} for label, names in groups.items()]}

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(tailor_module, "structured", fake_structured)
    asyncio.run(tailor_module.tailor_skills(None, "mock", document, "Python and Terraform", [], ["Wrote Python infrastructure code."]))

    rows = tailor_module.skill_lines_of(document)
    assert len(rows) == len(groups)
    assert len(before) > tailor_module.SKILL_DISPLAY_LIMIT
    assert {name for row in rows for name in row.items} == before
