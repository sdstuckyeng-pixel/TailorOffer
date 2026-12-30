"""The CSV run's applications side by side: one job cancelled while the others go on, and never one being sent."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aihawk import apply as apply_module
from aihawk import csvrun
from aihawk.apply import Outcome
from aihawk.csvrun import Ready, Runner, browser_slots
from aihawk.database import Job


def job(name: str) -> Job:
    url = f"https://{name}.example/apply"
    return Job(url, name, "Engineer", "", url, url, "")


class Recorder:
    def __init__(self) -> None:
        self.states: dict[int, str] = {}
        self.lines: list[str] = []

    def line(self, number: int | None, text: str) -> None:
        self.lines.append(f"[{number}] {text}")

    def state(self, number: int, status: str, score: str | None = None) -> None:
        self.states[number] = status


class Store:
    def __init__(self, jobs: list[Job]) -> None:
        self.status = {each.id: "new" for each in jobs}
        self.jobs = {each.id: each for each in jobs}

    def get(self, job_id: str) -> Any:
        return SimpleNamespace(job=self.jobs[job_id], status=self.status[job_id])

    def set_status(self, job_id: str, status: str, note: str = "", reason: str = "") -> None:
        self.status[job_id] = status


class Session:
    """Applications that take as long as each job's `takes` says; `sends` jobs reach their send control first."""

    def __init__(self, jobs: list[Job], tmp: Path, takes: dict[str, float], sends: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.store = Store(jobs)
        self.config = SimpleNamespace(browser_profile=tmp / "profile")
        self.takes = takes
        self.sends = sends

    async def apply(self, item: Any, log: Any, note: Any, file: Any, text: Any, profile: Any, contact: Any = None) -> Outcome:
        self.contact = contact
        if item.job.company in self.sends and (hook := apply_module.ON_SEND.get()):
            hook()
        await asyncio.sleep(self.takes.get(item.job.company, 0))
        self.store.set_status(item.job.id, "submitted")
        return Outcome("submitted", "sent")


def runner(tmp_path: Path, jobs: list[Job], session: Session) -> tuple[Runner, Recorder]:
    report = Recorder()
    made = Runner(tmp_path, session, tmp_path / "cv.docx", jobs, report)

    async def prepared(number: int, each: Job) -> Ready:
        return Ready(tmp_path / "cv.pdf", "cv")

    made.prepare = prepared  # type: ignore[method-assign]
    return made, report


def test_first_download_preserves_the_requested_parallel_slots() -> None:
    present = False
    started = False
    told: list[str] = []

    def bring() -> None:
        nonlocal started
        started = True

    async def coming(note: Any) -> None:
        nonlocal present
        assert started
        note("Getting the browser")
        note("")
        present = True

    session = SimpleNamespace(engine_here=lambda: present, bring_engine=bring, engine_coming=coming)
    assert asyncio.run(browser_slots(session, 10, told.append)) == 10
    assert told == ["Getting the browser"]


def test_automatic_mode_reports_when_one_site_limits_concurrency(tmp_path: Path) -> None:
    url = "https://same.example"
    jobs = [Job(name, name, "Engineer", "", f"{url}/{name}", f"{url}/{name}", "") for name in ("a", "b")]
    session = Session(jobs, tmp_path, {})
    made, report = runner(tmp_path, jobs, session)
    asyncio.run(made.apply_all(list(enumerate(jobs, 1)), parallel=2))
    assert any("This queue can use up to 1 window." in line for line in report.lines)
    assert all(status == "submitted" for status in session.store.status.values())


def test_automatic_run_keeps_its_jobs_when_a_second_browser_profile_cannot_be_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [job("first"), job("second")]
    session = Session(jobs, tmp_path, {})
    made, report = runner(tmp_path, jobs, session)

    def copy_profile(source: Path, slot: int) -> Path:
        if slot:
            raise OSError("profile was busy")
        return source

    monkeypatch.setattr(csvrun, "slot_profile", copy_profile)
    asyncio.run(made.apply_all(list(enumerate(jobs, 1)), parallel=2))
    assert all(status == "submitted" for status in session.store.status.values())
    assert any("Window 2: could not prepare the browser profile" in line for line in report.lines)


def test_one_job_is_cancelled_while_the_others_go_on(tmp_path: Path) -> None:
    jobs = [job("slow"), job("quick"), job("later")]
    session = Session(jobs, tmp_path, {"slow": 30, "quick": 0.05, "later": 30})
    made, report = runner(tmp_path, jobs, session)

    async def scenario() -> list[str]:
        run = asyncio.ensure_future(made.apply_all([(n, each) for n, each in enumerate(jobs, 1)], parallel=2))
        await asyncio.sleep(0.01)
        said = [made.cancel(1)]  # being filled: stopped
        await asyncio.sleep(0.2)
        said.append(made.cancel(3))  # took the free slot after "quick": stopped too
        await asyncio.wait_for(run, 5)
        return said

    said = asyncio.run(scenario())
    assert "Cancelling job #1" in said[0] and "Cancelling job #3" in said[1]
    assert session.store.status == {jobs[0].id: "blocked", jobs[1].id: "submitted", jobs[2].id: "blocked"}
    assert report.states[1] == report.states[3] == "✗ Cancelled"
    assert made.outcomes["cancelled"] == 2


def test_a_waiting_job_is_taken_out_of_the_line(tmp_path: Path) -> None:
    jobs = [job("first"), job("second")]
    session = Session(jobs, tmp_path, {"first": 0.1})
    made, _ = runner(tmp_path, jobs, session)

    async def scenario() -> str:
        run = asyncio.ensure_future(made.apply_all([(n, each) for n, each in enumerate(jobs, 1)], parallel=1))
        await asyncio.sleep(0.01)
        said = made.cancel(2)
        await asyncio.wait_for(run, 5)
        return said

    assert "taken out of this run" in asyncio.run(scenario())
    assert session.store.status == {jobs[0].id: "submitted", jobs[1].id: "blocked"}


def test_a_job_being_sent_is_never_cancelled(tmp_path: Path) -> None:
    jobs = [job("sending")]
    session = Session(jobs, tmp_path, {"sending": 0.1}, sends={"sending"})
    made, _ = runner(tmp_path, jobs, session)

    async def scenario() -> str:
        run = asyncio.ensure_future(made.apply_all([(1, jobs[0])], parallel=1))
        await asyncio.sleep(0.02)
        said = made.cancel(1)
        await asyncio.wait_for(run, 5)
        return said

    assert "being sent right now" in asyncio.run(scenario())
    assert session.store.status[jobs[0].id] == "submitted"


def test_tailoring_falls_back_to_the_main_model_when_the_tailoring_model_fails(tmp_path: Path, monkeypatch: Any) -> None:
    import httpx
    from openai import InternalServerError

    from aihawk import csvrun

    asked: list[str] = []

    async def tailor(client: Any, model: str, *rest: Any) -> str:
        asked.append(model)
        if model == "sonnet":
            raise InternalServerError("down", response=httpx.Response(503, request=httpx.Request("POST", "https://x")), body=None)
        return "tailored"

    monkeypatch.setattr(csvrun, "tailor", tailor)
    session = Session([job("acme")], tmp_path, {})
    session.config = SimpleNamespace(browser_profile=tmp_path / "profile", model="deepseek", tailor_model="sonnet")
    session.client = None  # type: ignore[attr-defined]
    made, report = runner(tmp_path, [job("acme")], session)
    assert asyncio.run(made.tailor_with_fallback(1, job("acme"), "posting", tmp_path, {})) == "tailored"
    assert asked == ["sonnet", "deepseek"]
    assert "tailoring with deepseek" in report.lines[0]


def test_research_and_tailoring_model_overrides_are_read_from_settings(tmp_path: Path) -> None:
    from aihawk.config import load_config

    (tmp_path / "aihawk.yaml").write_text("research_model: custom/research\ntailor_model: custom/tailor\n", encoding="utf-8")
    config = load_config(tmp_path)
    assert config.research_model == "custom/research"
    assert config.tailor_model == "custom/tailor"


def test_tailoring_defaults_to_deepseek_1017_with_separate_research_and_forms_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.config import load_config

    (tmp_path / "aihawk.yaml").write_text("model: custom/forms\n", encoding="utf-8")
    session = Session([job("acme")], tmp_path, {})
    session.config = load_config(tmp_path)
    session.client = None  # type: ignore[attr-defined]
    listing = job("acme")
    made, _ = runner(tmp_path, [listing], session)
    researched = {"industry": "Payments"}
    tailored = object()

    async def research(_client, model, *_args, **_kwargs):
        assert model == "deepseek/deepseek-v4.1-flash"
        return researched

    async def tailor(_client, model, *_args):
        assert model == "deepseek/deepseek-v4.1-flash-1017"
        assert _args[-1] is researched
        return tailored

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    monkeypatch.setattr(csvrun, "company_research", research)
    monkeypatch.setattr(csvrun, "tailor", tailor)
    found = asyncio.run(made.research(listing, "Build a payments platform"))
    assert found is researched
    assert asyncio.run(made.tailor_with_fallback(1, listing, "Build a payments platform", tmp_path, found)) is tailored
    assert session.config.model == "custom/forms"


def tailored_folder(tmp_path: Path, name: str) -> Path:
    """A resume and, after it, a finished tailoring in tailored\\<name>."""
    import os

    from docx import Document

    resume = tmp_path / "cv.docx"
    Document().save(str(resume))
    os.utime(resume, (1_000_000, 1_000_000))
    folder = tmp_path / "tailored" / name
    folder.mkdir(parents=True)
    Document().save(str(folder / "cv.docx"))
    (folder / "cv.pdf").write_bytes(b"%PDF")
    (folder / "changes.md").write_text("done", encoding="utf-8")
    return folder


def test_a_job_tailored_before_opens_at_once_even_under_another_number(tmp_path: Path, monkeypatch: Any) -> None:
    from aihawk import csvrun

    folder = tailored_folder(tmp_path, "005 acme - Engineer")  # tailored when acme was row 5; it is row 2 now

    async def never(*_: object) -> bool:
        raise AssertionError("the posting is not checked again")

    monkeypatch.setattr(csvrun, "posting_is_closed", never)
    jobs = [job("other"), job("acme")]
    made = Runner(tmp_path, Session(jobs, tmp_path, {}), tmp_path / "cv.docx", jobs, Recorder(), tailor_only=True)
    made.tailoring = asyncio.Semaphore(0)  # every tailoring slot taken: a reused job does not wait for one

    ready = asyncio.run(asyncio.wait_for(made.prepare(2, jobs[1]), 5))
    assert ready.file == folder / "cv.pdf" and not ready.skip


def test_cached_resume_is_refreshed_when_experience_notes_change(tmp_path: Path, monkeypatch: Any) -> None:
    import os

    from aihawk.tailor import EXPERIENCE_NOTES_PRESENT

    monkeypatch.setenv("AIHAWK_TAILOR", "product")
    folder = tailored_folder(tmp_path, "001 acme - Engineer")
    base = tmp_path / "cv.docx"
    runner = Runner(tmp_path, Session([], tmp_path, {}), base, [], Recorder(), tailor_only=True)
    assert runner.tailored_before(folder)

    notes = base.with_suffix(".experience.md")
    notes.write_text("## Acme\nProject: API migration\n", encoding="utf-8")
    assert not runner.tailored_before(folder)
    (folder / "changes.md").write_text(EXPERIENCE_NOTES_PRESENT, encoding="utf-8")
    os.utime(notes, (1_000_001, 1_000_001))
    assert runner.tailored_before(folder)
    notes.unlink()
    assert not runner.tailored_before(folder)


def test_a_job_never_tailored_gets_a_folder_with_its_number_now(tmp_path: Path) -> None:
    tailored_folder(tmp_path, "005 other - Engineer")
    jobs = [job("acme")]
    made = Runner(tmp_path, Session(jobs, tmp_path, {}), tmp_path / "cv.docx", jobs, Recorder())
    assert made.folder(1, jobs[0]).name == "001 acme - Engineer"


def text_pdf(text: str) -> bytes:
    """A one-page PDF that says `text`, with its cross-reference table: what a PDF resume's text is read from."""
    stream = f"BT /F1 12 Tf 10 50 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 100]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1) + b"".join(b"%010d 00000 n \n" % at for at in offsets)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, table)


TEXT_PDF = text_pdf("Alex Lee Java Engineer")


def test_a_pdf_resume_is_sent_as_it_is_never_tailored(tmp_path: Path, monkeypatch: Any) -> None:
    from aihawk import csvrun

    resume = tmp_path / "resume" / "Alex Lee (Backend).pdf"
    resume.parent.mkdir()
    resume.write_bytes(TEXT_PDF)
    checked: list[str] = []

    async def closed(url: str) -> bool:
        checked.append(url)
        return False

    async def no_tailoring(*_: object, **__: object) -> Any:
        raise AssertionError("a PDF resume is never tailored")

    monkeypatch.setattr(csvrun, "posting_is_closed", closed)
    monkeypatch.setattr(csvrun, "tailor", no_tailoring)
    monkeypatch.setattr(csvrun, "company_research", no_tailoring)
    jobs = [Job("https://acme.example/apply", "acme", "Engineer", "", "https://acme.example/apply", "https://acme.example/apply", "Build things.")]
    report = Recorder()
    made = Runner(tmp_path, Session(jobs, tmp_path, {}), resume, jobs, report, tailor_only=True)
    assert made.as_is

    ready = asyncio.run(made.prepare(1, jobs[0]))
    folder = tmp_path / "tailored" / "001 acme - Engineer"
    assert ready.file == folder / resume.name and ready.file.read_bytes() == TEXT_PDF and not ready.skip  # uploaded from tailored\
    assert "Alex Lee Java Engineer" in ready.text  # for the form's written questions
    assert "Not tailored" in (folder / "changes.md").read_text(encoding="utf-8")
    assert report.states[1] == "Ready (not tailored)" and any("sent as it is" in line for line in report.lines)
    assert checked == ["https://acme.example/apply"]  # a closed posting is still caught

    again = asyncio.run(made.prepare(1, jobs[0]))  # the next time: reused, the posting not checked again
    assert again.file == ready.file and checked == ["https://acme.example/apply"]


def test_a_profiles_own_contact_details_go_with_each_application(tmp_path: Path) -> None:
    from aihawk.copilot import Copilot

    jobs = [job("acme")]
    session = Session(jobs, tmp_path, {})
    made, _ = runner(tmp_path, jobs, session)
    made.contact = {"email": "oliver@example.com"}
    asyncio.run(made.apply_all([(1, jobs[0])], parallel=1))
    assert session.contact == {"email": "oliver@example.com"}

    window = Copilot(SimpleNamespace(store=SimpleNamespace(answers=lambda: {"email": "alex@example.com", "phone": "1"})), tmp_path, print, print)
    window.contact = {"email": "oliver@example.com"}
    assert window.answers() == {"email": "oliver@example.com", "phone": "1"}  # what the form is filled from
