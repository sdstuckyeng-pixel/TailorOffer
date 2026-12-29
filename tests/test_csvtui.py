"""The CSV screen's keys, pressed as the person presses them: every one does what its footer says, in manual mode."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.widgets import DataTable, Input

from aihawk import csvtui
from aihawk.csvtui import CsvApp
from aihawk.database import Job
from aihawk.screens import PickProfiles, Settings, TextPrompt
from aihawk.store import Store


def job(name: str) -> Job:
    url = f"https://{name}.example/apply"
    return Job(url, name, "Engineer", "", url, url, "")


class Config:
    def __init__(self, tmp: Path) -> None:
        self.workspace = tmp
        self.data_dir = tmp / "data"
        self.key = "sk-orca-old-key-0000000000"
        self.model = "model"
        self.browser_profile = tmp / "browser-profile"

    def api_key(self) -> str:
        return self.key

    def key_from_environment(self) -> bool:
        return False


class Session:
    def __init__(self, tmp: Path) -> None:
        self.config = Config(tmp)
        self.store = Store(tmp / "aihawk.db")
        self.client = "old client"
        self.good_keys = {"sk-orca-new-key-1111111111"}

    def mail(self) -> tuple[str, str]:
        return "me@example.com", "gmail"

    async def key_accepted(self, key: str) -> bool:
        return key in self.good_keys

    def save_key(self, key: str) -> None:
        self.config.key = key
        self.client = "new client"

    def close(self) -> None:
        pass

    @staticmethod
    def engine_here() -> bool:
        return True


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CsvApp:
    jobs = [job("acme"), job("globex"), job("initech")]
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "mine.csv").write_text(
        "company,title,link\n" + "".join(f"{each.company},{each.title},{each.url}\n" for each in jobs), encoding="utf-8"
    )
    session = Session(tmp_path)
    resume = tmp_path / "resume" / "cv.docx"
    monkeypatch.setattr(csvtui, "open_session", lambda _project, jobs_required=True: (session, resume, [], "LibreOffice"))
    monkeypatch.setattr(csvtui, "open_discord", lambda _workspace: None)
    made = CsvApp(tmp_path)
    made.told = []  # type: ignore[attr-defined]
    shown = made.say
    made.say = lambda text: (made.told.append(text), shown(text))[1]  # type: ignore[method-assign,attr-defined]
    return made


def said(app: CsvApp) -> str:
    return "\n".join(app.told)  # type: ignore[attr-defined]


def shown_keys(app: CsvApp) -> set[str]:
    return {key for key, active in app.active_bindings.items() if active.binding.show and active.enabled}


async def loaded(pilot: Any) -> None:
    for _ in range(50):
        await pilot.pause()
        if pilot.app.jobs:
            return
    raise AssertionError("the jobs did not load")


def test_manual_mode_shows_its_keys_and_hides_the_automatic_ones(app: CsvApp) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            keys = shown_keys(app)
            assert {"o", "n", "z", "s", "space", "t", "m", "r", "c", "p", "e", "q"} <= keys
            assert not {"d", "a", "k", "w"} & keys  # auto mode's keys, and the browser's (none open)
            await pilot.press("m")
            assert app.auto and {"d", "a", "k"} <= shown_keys(app)
            await pilot.press("m")
            assert not app.auto

    asyncio.run(scenario())


def test_space_selects_and_s_and_z_mark_the_job(app: CsvApp) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("space")
            assert app.selected == {1}
            assert app.query_one(DataTable).cursor_row == 1  # moved on to the next row
            await pilot.press("space")
            assert app.selected == {1, 2}
            await pilot.press("s")  # both selected: marked sent
            assert app.statuses[1].startswith("✓ Sent") and app.statuses[2].startswith("✓ Sent")
            assert app.selected == set()
            app.query_one(DataTable).move_cursor(row=2)
            await pilot.press("z")
            assert app.statuses[3] == "✗ Closed"
            await pilot.press("z")  # again: undone
            assert app.statuses[3] == ""

    asyncio.run(scenario())


def test_c_and_p_find_a_job_tailored_under_its_old_number(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "tailored" / "007 globex - Engineer"  # tailored when globex was row 7; it is row 2 now
    folder.mkdir(parents=True)
    (folder / "changes.md").write_text("done", encoding="utf-8")
    (folder / "cv.pdf").write_bytes(b"%PDF")
    opened: list[Path] = []
    monkeypatch.setattr(csvtui.os, "startfile", opened.append, raising=False)

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            assert app.statuses.get(2) == "Tailored"
            app.query_one(DataTable).move_cursor(row=1)
            await pilot.press("c")
            await pilot.press("p")
            app.query_one(DataTable).move_cursor(row=0)
            await pilot.press("p")
            await pilot.pause()

    asyncio.run(scenario())
    assert opened == [folder / "changes.md", folder / "cv.pdf"]
    assert "[1] Not tailored yet" in said(app)


def test_e_opens_settings_where_a_refused_key_is_asked_again_and_a_good_one_saved(app: CsvApp) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("e")
            await pilot.pause()
            assert isinstance(app.screen, Settings)
            assert "sk-orca-…0000" in str(app.screen.query_one(DataTable).get_row_at(0)[1])  # never the whole key
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, TextPrompt) and app.screen.query_one(Input).password
            app.screen.query_one(Input).value = "sk-orca-dead-key-2222222222"
            await pilot.press("enter")
            for _ in range(10):
                await pilot.pause()
            assert isinstance(app.screen, TextPrompt)
            assert "refused" in str(app.screen.query_one("#problem").render())
            app.screen.query_one(Input).value = "sk-orca-new-key-1111111111"
            await pilot.press("enter")
            for _ in range(10):
                await pilot.pause()
            assert isinstance(app.screen, Settings)  # back on the settings, showing the new key
            assert "sk-orca-…1111" in str(app.screen.query_one(DataTable).get_row_at(0)[1])
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, Settings)

    asyncio.run(scenario())
    assert app.session.config.key == "sk-orca-new-key-1111111111"
    assert app.session.client == "new client"
    assert "API key saved (sk-orca-…1111)" in said(app)


def test_a_refused_key_says_to_press_e(app: CsvApp) -> None:
    from openai import AuthenticationError

    error = AuthenticationError("Invalid API key", response=SimpleNamespace(status_code=401, request=None, headers={}), body=None)  # type: ignore[arg-type]

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            app.key_refused(error)
            await pilot.pause()

    asyncio.run(scenario())
    assert "press e (Settings)" in said(app)


def test_r_in_manual_mode_tailors_again_the_jobs_whose_tailoring_failed(app: CsvApp, monkeypatch: pytest.MonkeyPatch) -> None:
    launched: list[tuple[set[int], bool]] = []
    monkeypatch.setattr(CsvApp, "launch", lambda self, tailor_only, dry, fresh=False: launched.append((set(self.selected), tailor_only)))

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("r")
            assert "No job's tailoring failed" in said(app)
            app.statuses[2] = "✗ Tailoring failed"
            app.untailored.add(3)  # opened with the original resume: its row says "In browser"
            await pilot.press("r")

    asyncio.run(scenario())
    assert launched == [({2, 3}, True)]


def test_o_opens_a_tailored_job_at_once_with_its_own_resume(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from docx import Document

    from aihawk import csvrun

    async def never(*_: object) -> bool:
        raise AssertionError("nothing is fetched for a job tailored before")

    monkeypatch.setattr(csvrun, "posting_is_closed", never)
    monkeypatch.setattr(csvrun, "describe", never)
    resume = tmp_path / "resume" / "cv.docx"
    resume.parent.mkdir()
    Document().save(str(resume))
    os.utime(resume, (1_000_000, 1_000_000))
    folder = tmp_path / "tailored" / "009 initech - Engineer"  # tailored under an older number
    folder.mkdir(parents=True)
    Document().save(str(folder / "cv.docx"))
    (folder / "cv.pdf").write_bytes(b"%PDF")
    (folder / "changes.md").write_text("done", encoding="utf-8")
    (folder / "job-description.txt").write_text("The posting", encoding="utf-8")
    shown: list[tuple[int, Path]] = []

    async def show(number: int, _job: Job, pdf: Path, _text: str) -> None:
        shown.append((number, pdf))

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            app.copilot.show = show
            app.query_one(DataTable).move_cursor(row=2)
            await pilot.press("o")
            for _ in range(20):
                await pilot.pause()
                if shown:
                    break
            assert app.statuses[3].startswith("In browser")

    asyncio.run(scenario())
    assert shown == [(3, folder / "cv.pdf")]
    assert "Tailored before, reused" in said(app)


def test_f_switches_to_a_jobright_platform_list_tailored_from_its_profiles_resume(app: CsvApp, tmp_path: Path) -> None:
    from datetime import date

    from tests.test_jobright import item

    from aihawk.jobright import Output, Profile, found_from

    de_resume = tmp_path / "de.docx"
    de_resume.write_bytes(b"docx")
    output = Output.start(tmp_path / "jobs", Profile("Data Engineer", str(de_resume)), date(2026, 12, 2))
    output.add(found_from(item("Pipeline Engineer", "Umbrella", "https://jobs.lever.co/umbrella/1")))  # type: ignore[arg-type]

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            assert [job.company for job in app.jobs] == ["acme", "globex", "initech"]
            await pilot.press("f")
            await pilot.pause()
            assert isinstance(app.screen, Settings)
            table = app.screen.query_one(DataTable)
            listed = [(str(table.get_row_at(at)[0]), str(table.get_row_at(at)[1])) for at in range(table.row_count)]
            assert listed[0] == ("My CSV files", "every CSV file in jobs\\ · resume from resume\\  ← shown now")
            assert listed[1] == ("onepage.csv (1)", "Data Engineer 2026-12-02 · resume de.docx")  # the file first, not cut off
            await pilot.press("down", "enter")
            for _ in range(5):
                await pilot.pause()
            assert [job.company for job in app.jobs] == ["Umbrella"]
            assert app.resume == de_resume
            assert "Run Kafka" in app.jobs[0].description

    asyncio.run(scenario())
    assert "1 jobs: Data Engineer 2026-12-02 · onepage (1), tailored from de.docx" in said(app)


def test_j_makes_a_profile_and_scrapes_with_it(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.jobright import Found, Output, Tally

    resume = tmp_path / "fs.docx"
    resume.write_bytes(b"docx")
    asked: dict[str, Any] = {}

    async def fake_scrape(profile: Any, root: Path, jobs_folder: Path, known: set[str], home: Path, *, status: Any, added: Any, stopped: Any, **_: Any) -> Any:
        asked.update(profile=profile, known=known)
        status("Sign in to Jobright (Full Stack) in the browser window: the scrape starts by itself once you are in.")
        status("Sign in to Jobright (Full Stack) in the browser window: the scrape starts by itself once you are in.")
        output = Output.start(jobs_folder, profile)
        job = Found("Hooli", "Engineer", "https://boards.greenhouse.io/hooli/1", 90)
        output.add(job)
        added(job)
        return output, Tally(saved=1)

    monkeypatch.setattr(csvtui, "scrape", fake_scrape)

    async def answer(pilot: Any, text: str) -> None:
        for _ in range(5):
            await pilot.pause()
        assert isinstance(app.screen, TextPrompt)
        app.screen.query_one(Input).value = text
        await pilot.press("enter")

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("j")
            await pilot.pause()
            assert isinstance(app.screen, PickProfiles)
            await pilot.press("enter")  # the only row: New profile
            await answer(pilot, "Full Stack")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, Settings)  # the files in resume\ (none here), then Another file…
            await pilot.press("enter")
            await answer(pilot, str(resume))
            await answer(pilot, "30")
            await answer(pilot, 'Python, ("Ruby on Rails" OR "Rails")')
            for _ in range(20):
                await pilot.pause()
                if not app.scraping and asked:
                    break

    asyncio.run(scenario())
    profile = asked["profile"]
    assert (profile.name, Path(profile.resume), profile.min_score) == ("Full Stack", resume.resolve(), 30)
    assert profile.keywords == 'Python, ("Ruby on Rails" OR "Rails")'
    assert "https://acme.example/apply" in asked["known"]  # the jobs AIHawk has are not scraped again
    assert (tmp_path / "jobright-profiles" / "Full Stack" / "profile.json").is_file()
    text = said(app)
    assert text.count("Sign in to Jobright (Full Stack)") == 1  # said once, not at every look
    assert "[Jobright] Hooli · Engineer · greenhouse · score 90" in text
    assert "By platform: onepage 1 (greenhouse 1)" in text and "f shows them" in text


def test_j_scrapes_the_ticked_profiles_together(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.jobright import Found, Output, Profile, Tally, save_profile

    root = tmp_path / "jobright-profiles"
    for name in ("Backend", "Data Engineer", "Full Stack"):
        save_profile(root, Profile(name, str(tmp_path / f"{name}.docx"), 40))
    running: list[str] = []
    most_at_once = 0
    turns: set[int] = set()
    knowns: set[int] = set()

    async def fake_scrape(profile: Any, root: Path, jobs_folder: Path, known: set[str], home: Path, *, status: Any, added: Any,
                          stopped: Any, sign_in_turn: Any = None, companies: Any = None) -> Any:
        nonlocal most_at_once
        running.append(profile.name)
        most_at_once = max(most_at_once, len(running))
        turns.add(id(sign_in_turn))
        knowns.add(id(known))
        await asyncio.sleep(0.05)  # both going at once
        output = Output.start(jobs_folder, profile)
        job = Found(f"{profile.name} Co", "Engineer", f"https://jobs.lever.co/{len(profile.name)}/1", 90)
        output.add(job)
        added(job)
        status(f"Scraping {profile.name}: 1 saved")
        running.remove(profile.name)
        return output, Tally(saved=1)

    monkeypatch.setattr(csvtui, "scrape", fake_scrape)

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("j")
            await pilot.pause()
            assert isinstance(app.screen, PickProfiles)
            await pilot.press("space", "down", "down", "space")  # Backend and Full Stack, not Data Engineer
            await pilot.press("enter")
            for _ in range(40):
                await pilot.pause(0.02)
                if not app.scraping and "Full Stack done" in said(app):
                    break

    asyncio.run(scenario())
    text = said(app)
    assert "Scraping Jobright with Backend, Full Stack together" in text
    assert "[Jobright Backend] Backend Co · Engineer" in text and "[Jobright Full Stack] Full Stack Co · Engineer" in text
    assert "Jobright Backend done" in text and "Jobright Full Stack done" in text and "Data Engineer" not in text
    assert most_at_once == 2  # together, not one after another
    assert len(turns) == 1 and id(None) not in turns and len(knowns) == 1  # one sign-in turn, one list of links had


def test_discord_scrapes_a_number_of_jobs_with_profile_1(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.jobright import Found, Output, Profile, Tally, save_profile

    root = tmp_path / "jobright-profiles"
    for name in ("Backend", "Full Stack"):
        save_profile(root, Profile(name, str(tmp_path / f"{name}.docx"), 40))
    asked: dict[str, Any] = {}

    async def fake_scrape(profile: Any, root: Path, jobs_folder: Path, known: set[str], home: Path, *, status: Any, added: Any,
                          stopped: Any, **_: Any) -> Any:
        asked["profile"] = profile.name
        output = Output.start(jobs_folder, profile)
        saved = 0
        for at in range(80):  # a long list: the scrape stops at the count asked
            if stopped():
                break
            job = Found(f"Co {at}", "Engineer", f"https://jobs.lever.co/co{at}/1", 90)
            output.add(job)
            added(job)
            saved += 1
        return output, Tally(saved=saved)

    monkeypatch.setattr(csvtui, "scrape", fake_scrape)
    answers: list[str] = []

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            assert "1. Backend" in app.list_profiles() and "2. Full Stack" in app.list_profiles()
            assert "No profile" in app.start_scrape(["profile 9"], 50)
            answers.append(app.start_scrape(["profile 1"], 50))
            for _ in range(60):
                await pilot.pause(0.02)
                if not app.scraping and "Backend done" in said(app):
                    break
            first = said(app)
            assert "Co 49 · Engineer" in first and "Co 50 · Engineer" not in first and "up to 50 jobs" in first
            answers.append(app.start_scrape(["full stack"], 0))
            await pilot.pause(0.1)

    asyncio.run(scenario())
    assert answers[0].startswith("Scraping Jobright with Backend, up to 50 jobs")
    assert answers[1].startswith("Scraping Jobright with Full Stack, the whole list") and asked["profile"] == "Full Stack"


def test_a_new_profile_picks_a_pdf_from_resume_and_its_jobs_are_not_tailored(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.jobright import Found, Output, Tally

    (tmp_path / "resume").mkdir()
    (tmp_path / "resume" / "cv.docx").write_bytes(b"docx")
    pdf = tmp_path / "resume" / "Alex Lee (Backend).pdf"
    pdf.write_bytes(b"%PDF")
    asked: dict[str, Any] = {}

    async def fake_scrape(profile: Any, root: Path, jobs_folder: Path, known: set[str], home: Path, *, status: Any, added: Any, stopped: Any, **_: Any) -> Any:
        asked["profile"] = profile
        output = Output.start(jobs_folder, profile)
        job = Found("Hooli", "Engineer", "https://boards.greenhouse.io/hooli/1", 90)
        output.add(job)
        added(job)
        return output, Tally(saved=1)

    monkeypatch.setattr(csvtui, "scrape", fake_scrape)

    async def answer(pilot: Any, text: str) -> None:
        for _ in range(5):
            await pilot.pause()
        assert isinstance(app.screen, TextPrompt)
        app.screen.query_one(Input).value = text
        await pilot.press("enter")

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("j")
            await pilot.pause()
            await pilot.press("enter")  # New profile
            await answer(pilot, "Backend")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, Settings)
            listed = [str(app.screen.query_one(DataTable).get_row_at(at)[0]) for at in range(app.screen.query_one(DataTable).row_count)]
            assert listed == ["Alex Lee (Backend).pdf", "cv.docx", "Another file…"]  # the PDFs first
            await pilot.press("enter")
            await answer(pilot, "40")
            await answer(pilot, "")  # the keyword filter is optional
            for _ in range(20):
                await pilot.pause()
                if not app.scraping and asked:
                    break
            await pilot.press("f")
            for _ in range(5):
                await pilot.pause()
            await pilot.press("down", "enter")  # the scrape's onepage list
            for _ in range(5):
                await pilot.pause()
            assert app.resume == pdf.resolve() and app.as_is

    asyncio.run(scenario())
    assert Path(asked["profile"].resume) == pdf.resolve()
    assert "sent as it is (a PDF, not tailored): Alex Lee (Backend).pdf" in said(app)


@pytest.mark.parametrize(("key", "startup_failure"), [("b", ""), ("o", ""), ("b", "once"), ("b", "always")])
def test_b_fills_the_one_page_forms_in_several_windows_and_each_takes_the_next_once_sent(
    app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, startup_failure: str,
) -> None:
    from aihawk.csvrun import Ready
    from aihawk.quickfill import Filled

    links = {
        "acme": "https://job-boards.greenhouse.io/acme/jobs/1", "globex": "https://jobs.lever.co/globex/2",
        "initech": "https://initech.wd5.myworkdayjobs.com/x/job/3", "hooli": "https://jobs.ashbyhq.com/hooli/4",
    }  # fmt: skip
    rows = "".join(f"{name},Engineer,{url}\n" for name, url in links.items())
    (tmp_path / "jobs" / "mine.csv").write_text("company,title,link\n" + rows, encoding="utf-8")
    windows: list[Any] = []
    attempts: list[str] = []

    class Window:
        def __init__(self, session: Any, root: Path, say: Any, applied: Any, advance: Any, profile: Path | None = None) -> None:
            self.applied, self.advance, self.profile = applied, advance, profile
            self.shown: list[str] = []
            self.is_open, self.busy = False, False
            windows.append(self)

        async def show(self, number: int, job: Job, pdf: Any, text: str) -> None:
            attempts.append(job.company)
            if startup_failure == "always" and job.company in ("acme", "globex"):
                raise RuntimeError("Firefox did not open")
            if startup_failure == "once" and job.company == "acme" and attempts.count("acme") == 1:
                raise RuntimeError("Firefox did not open")
            self.current = (number, job)
            self.is_open = True
            self.shown.append(job.company)

        async def quick_fill(self, go_to_form: bool = False) -> Filled:
            number, job = self.current
            # The person sends Acme's form (the page confirms), skips Globex's (Alt+N), and marks Hooli's sent with s on the
            # AIHawk screen: that window moves on too, and the batch ends.
            ends = {
                "globex": lambda: self.advance(),
                "hooli": lambda: app.mark_applied(number, "marked as sent with s"),
            }.get(job.company, lambda: self.applied(number, "the page said so"))
            asyncio.get_running_loop().call_later(0.05, ends)
            return Filled(by_rule=7, resume=True, missing=["Reference"] if job.company == "acme" else [])

        async def close(self) -> None:
            self.is_open = False

    monkeypatch.setattr(csvtui, "Copilot", Window)
    monkeypatch.setattr(csvtui, "BATCH_WINDOWS", 2)
    monkeypatch.setattr(csvtui, "slot_profile", lambda source, slot, fresh=True: tmp_path / f"slot{slot}")
    monkeypatch.setattr(csvtui, "windows_that_fit", lambda: 10)
    monkeypatch.setattr(csvtui.asyncio, "sleep", _quick_sleep(asyncio.sleep))

    def ready_at_once(self: CsvApp, numbers: list[int]) -> None:
        for number in numbers:
            done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            done.set_result(Ready(tmp_path / "cv.pdf", "Alex"))
            self.prepared[number] = done

    monkeypatch.setattr(CsvApp, "prepare_ahead", ready_at_once)

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            if key == "o":
                app.selected = {1, 2, 3, 4}
            await pilot.press(key)
            for _ in range(100):
                await pilot.pause(0.02)
                if not app.batching:
                    break
            assert not app.batching

    asyncio.run(scenario())
    windows = [window for window in windows if window.profile in {tmp_path / "slot0", tmp_path / "slot1"}]
    assert len(windows) == 2 and {window.profile for window in windows} == {tmp_path / "slot0", tmp_path / "slot1"}
    expected = ["hooli"] if startup_failure == "always" else ["acme", "globex", "hooli"]
    assert sorted(name for window in windows for name in window.shown) == expected  # Workday is not one page
    assert attempts.count("acme") == (2 if startup_failure else 1)
    statuses = {app.jobs[number - 1].company: status for number, status in app.statuses.items()}
    assert statuses["acme"].startswith("✗ The form could not be filled" if startup_failure == "always" else "✓ Sent")
    assert statuses["globex"] == ("✗ The form could not be filled" if startup_failure == "always" else "Skipped")
    assert statuses["hooli"].startswith("✓ Sent")
    assert "Left out, on workday (needs an account or several pages: o or a): #3" in said(app)


def _quick_sleep(real: Any) -> Any:
    async def sleep(seconds: float, *rest: Any) -> Any:
        return await real(min(seconds, 0.01), *rest)

    return sleep


def test_e_in_the_j_list_gives_a_profile_its_own_email_and_its_list_is_sent_with_it(app: CsvApp, tmp_path: Path) -> None:
    from datetime import date

    from tests.test_jobright import item

    from aihawk.jobright import Output, Profile, found_from, profile_named, save_profile

    root = tmp_path / "jobright-profiles"
    resume = tmp_path / "of.docx"
    resume.write_bytes(b"docx")
    save_profile(root, Profile("Founding", str(resume)))
    output = Output.start(tmp_path / "jobs", Profile("Founding", str(resume)), date(2026, 12, 3))
    output.add(found_from(item("Engineer", "Umbrella", "https://jobs.lever.co/umbrella/1")))  # type: ignore[arg-type]
    output.add(found_from(item("Java Engineer", "Other", "https://jobs.lever.co/other/1", description="Build Python services")))  # type: ignore[arg-type]

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("j")
            await pilot.pause()
            assert isinstance(app.screen, PickProfiles)
            await pilot.press("e")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, Settings)
            table = app.screen.query_one(DataTable)
            assert [str(table.get_row_at(at)[0]) for at in range(table.row_count)] == [
                "Full name", "Email", "Phone", "LinkedIn", "GitHub", "Website", "Location", "Current company",
                "Gender", "Hispanic or Latino", "Race or ethnicity", "Veteran status", "Disability status", "Required job keywords",
            ]
            await pilot.press("down", "enter")  # Email
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, TextPrompt)
            app.screen.query_one(Input).value = "oliver@example.com"
            await pilot.press("enter")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, Settings)
            assert str(app.screen.query_one(DataTable).get_row_at(1)[1]) == "oliver@example.com"
            app.screen.query_one(DataTable).move_cursor(row=9)  # Hispanic or Latino
            await pilot.press("enter")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, Settings)
            app.screen.query_one(DataTable).move_cursor(row=2)  # No
            await pilot.press("enter")
            for _ in range(5):
                await pilot.pause()
            assert str(app.screen.query_one(DataTable).get_row_at(9)[1]) == "No"
            app.screen.query_one(DataTable).move_cursor(row=13)
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, TextPrompt)
            app.screen.query_one(Input).value = "Java"
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("escape")
            for _ in range(5):
                await pilot.pause()
            assert isinstance(app.screen, PickProfiles)  # back on the list, which now shows the profile's email
            await pilot.press("escape")
            await pilot.press("f")
            await pilot.pause()
            await pilot.press("down", "enter")  # the profile's onepage list
            for _ in range(5):
                await pilot.pause()
            assert app.contact == {"email": "oliver@example.com", "hispanic_or_latino": "No"} and app.copilot.contact == app.contact
            assert [job.company for job in app.jobs] == ["Umbrella"]

    asyncio.run(scenario())
    assert profile_named(root, "Founding").contact == {"email": "oliver@example.com", "hispanic_or_latino": "No"}  # type: ignore[union-attr]
    assert profile_named(root, "Founding").keywords == "Java"  # type: ignore[union-attr]
    assert "Founding: Email set to oliver@example.com." in said(app)


def test_enter_on_a_job_open_in_a_batch_window_brings_that_window_in_front(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fronted: list[Path] = []
    monkeypatch.setattr(csvtui, "to_front", lambda profile: fronted.append(profile) or True)

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            app.window_of = {1: (2, tmp_path / "slot2")}
            app.query_one(DataTable).move_cursor(row=0)
            await pilot.press("enter")
            await pilot.pause(0.1)
            assert fronted == [tmp_path / "slot2"]
            assert "[1] window 3 is in front." in said(app)

    asyncio.run(scenario())


def test_a_profile_folders_browser_is_found_by_its_whole_path_not_a_longer_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    from aihawk import front

    processes = [
        SimpleNamespace(info={"pid": 1, "cmdline": ["browser.exe", r"--user-data-dir=C:\Users\a\.aihawk\browser-profile"]}),
        SimpleNamespace(info={"pid": 2, "cmdline": ["browser.exe", "-profile", "C:/Users/a/.aihawk/browser-profile-slot1"]}),
        SimpleNamespace(info={"pid": 3, "cmdline": ["browser.exe", r"--user-data-dir=C:\Users\a\.aihawk\browser-profile-slot10"]}),
        SimpleNamespace(info={"pid": 4, "cmdline": None}),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: processes)
    assert front.browser_pids(Path("C:/Users/a/.aihawk/browser-profile")) == {1}
    assert front.browser_pids(Path(r"C:\Users\a\.aihawk\browser-profile-slot1")) == {2}


def test_a_batch_opens_no_more_windows_than_the_free_memory_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=2.4 * 2**30))
    assert csvtui.windows_that_fit() == 1  # 2.4 GB free: one window, the rest kept for the computer
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=8 * 2**30))
    assert csvtui.windows_that_fit() == 11
    monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=0.5 * 2**30))
    assert csvtui.windows_that_fit() == 1  # never none


def test_a_batch_uses_again_the_profile_copies_made_before(tmp_path: Path) -> None:
    from aihawk.csvrun import slot_profile

    source = tmp_path / "browser-profile"
    source.mkdir()
    (source / "cookies.sqlite").write_text("v1", encoding="utf-8")
    copy = slot_profile(source, 1, fresh=False)
    assert (copy / "cookies.sqlite").read_text(encoding="utf-8") == "v1"
    (source / "cookies.sqlite").write_text("v2", encoding="utf-8")
    assert (slot_profile(source, 1, fresh=False) / "cookies.sqlite").read_text(encoding="utf-8") == "v1"  # not copied again
    assert (slot_profile(source, 1) / "cookies.sqlite").read_text(encoding="utf-8") == "v2"  # fresh: copied anew


def test_the_screens_log_keeps_its_last_lines_only(app: CsvApp) -> None:
    from aihawk import screens

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            for n in range(screens.SAID_LINES + 50):
                app.say(f"line {n}")
            log = app.query_one(screens.Said)
            assert len(log.said) == screens.SAID_LINES and log.said[-1] == f"line {screens.SAID_LINES + 49}"
            assert log.max_lines == screens.SAID_LINES

    asyncio.run(scenario())


class FakeSheets:
    """The app's Google account: a sheet "Jobs" with two tabs; what is appended is kept."""

    def __init__(self, signed_in: bool = True) -> None:
        self.signed_in = signed_in
        self.client_file = Path("google-client.json")
        self.appended: list[tuple[str, str, list[list[str]], bool]] = []

    async def sheet(self, sid: str, *, may_sign_in: bool = True) -> tuple[str, list[str]]:
        return "Jobs", ["Leads", "Old"]

    async def append(self, sid: str, tab: str, rows: list[list[str]], *, may_sign_in: bool = True) -> int:
        self.appended.append((sid, tab, rows, may_sign_in))
        return len(rows) - 1

    async def close(self) -> None:
        pass


SHEET = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"


def test_g_adds_a_csv_file_to_the_bottom_of_a_sheet_tab(app: CsvApp, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSheets()
    monkeypatch.setattr(csvtui, "Google", lambda workspace: fake)

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("g")
            await pilot.pause()
            assert isinstance(app.screen, Settings)  # which file: jobs\mine.csv
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, Settings)  # which sheet: none used before, so only "Another sheet…"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, TextPrompt)
            app.screen.query_one(Input).value = f"https://docs.google.com/spreadsheets/d/{SHEET}/edit#gid=0"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, Settings)  # which tab
            await pilot.press("down", "enter")
            for _ in range(20):
                await pilot.pause(0.02)
                if "Added" in said(app):
                    break

    asyncio.run(scenario())
    sid, tab, rows, _ = fake.appended[0]
    assert (sid, tab) == (SHEET, "Old") and rows[0] == ["company", "title", "link"] and len(rows) == 4
    assert r"Added 3 rows of jobs\mine.csv to the bottom of Jobs › Old." in said(app)
    assert app.list_sheets() == "1. Jobs"


def test_discord_adds_a_csv_file_to_a_sheet_used_before(app: CsvApp, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.sheets import remember_sheet

    fake = FakeSheets()
    monkeypatch.setattr(csvtui, "Google", lambda workspace: fake)
    answers: list[str] = []

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            remember_sheet(app.session.config.data_dir, SHEET, "Jobs")
            assert r"1. jobs\mine.csv" in app.list_csv_files()
            assert "Which sheet?" in app.export_to_sheet("1", "Leads 2020")
            assert "no tab" not in app.export_to_sheet("mine", "jobs", "nope")
            for _ in range(20):
                await pilot.pause(0.02)
                if "no tab" in said(app):
                    break
            answers.append(app.export_to_sheet("mine", "1", "leads"))
            for _ in range(20):
                await pilot.pause(0.02)
                if "Added" in said(app):
                    break
            fake.signed_in = False
            answers.append(app.export_to_sheet("mine", "1"))

    asyncio.run(scenario())
    assert "Jobs has no tab 'nope'. Its tabs: Leads, Old." in said(app)
    assert answers[0].startswith(r"Adding jobs\mine.csv to the bottom of Jobs › leads")
    assert fake.appended[0][1] == "Leads" and fake.appended[0][3] is False  # never a sign-in from Discord
    assert "presses g in the app" in answers[1]


def test_g_lists_each_file_of_a_run_by_its_name(app: CsvApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.jobright import Found, Output, Profile

    output = Output.start(tmp_path / "jobs", Profile("Full Stack Engineer", str(tmp_path / "cv.docx"), 40))
    output.add(Found("Acme", "Engineer", "https://jobs.lever.co/acme/1", 90))      # onepage + fill
    output.add(Found("Initech", "SWE", "https://acme.wd1.myworkdayjobs.com/x/1", 90))  # onepage only
    output.add(Found("Globex", "SWE", "https://globex.example/careers/1", 90))     # other
    monkeypatch.setattr(csvtui, "Google", lambda workspace: FakeSheets())
    shown: list[tuple[str, str, str]] = []

    async def scenario() -> None:
        async with app.run_test(size=(160, 40)) as pilot:
            await loaded(pilot)
            await pilot.press("g")
            await pilot.pause()
            assert isinstance(app.screen, Settings)
            shown.extend(app.screen.rows)
            await pilot.press("escape")

    asyncio.run(scenario())
    run = output.folder.name
    assert [(what, now) for _, what, now in shown] == [
        ("onepage.csv (2)", run), ("fill.csv (1)", run), ("other.csv (1)", run), ("mine.csv (3)", "my CSV file in jobs\\"),
    ]
