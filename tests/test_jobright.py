"""Jobright scraped inside AIHawk: platforms told from links, jobs read from Jobright's data, the old scraper's rules (score,
one job per company, jobs already had, platforms not wanted), Jobright told "Yes, I applied" through its own request, the
onepage and other CSV files in the old scraper's columns, and the lists the screen can show. The browser is a fake that answers as
Jobright does: nothing here opens a real one."""

from __future__ import annotations

import asyncio
import csv
import json
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from aihawk import apply as apply_module
from aihawk import jobright
from aihawk.csvjobs import job_sources, read_jobs_csv
from aihawk.jobright import Output, Profile, clean_link, descriptions, found_from, jobs_in, load_profiles, platform_of, save_profile


def test_platforms_are_told_from_the_link() -> None:
    assert platform_of("https://job-boards.greenhouse.io/embed/job_app?for=x&token=1") == "greenhouse"
    assert platform_of("https://boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert platform_of("https://jobs.ashbyhq.com/acme/123") == "ashby"
    assert platform_of("https://jobs.lever.co/acme/abc") == "lever"
    assert platform_of("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1") == "workday"
    assert platform_of("https://ats.rippling.com/acme/jobs/1") == "rippling"
    assert platform_of("https://www.linkedin.com/jobs/view/123") == "linkedin"
    assert platform_of("https://careers.acme.com/jobs/1") == "other"
    assert platform_of("https://notgreenhouse.io/x") == "other"  # a host that only ends in the same letters


def test_a_link_loses_only_its_tracking() -> None:
    link = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77&jr_id=6b0f&utm_source=jobright"
    assert clean_link(link) == "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77"


def item(title: str, company: str, link: str, score: Any = 80, **more: Any) -> dict[str, Any]:
    """One job as Jobright's list gives it: the job and the company in objects of their own, the score beside them."""
    return {
        "jobResult": {"jobId": f"id-{company}-{title}", "jobTitle": title, "applyLink": link, "workModel": "Remote",
                      "salaryDesc": "$150K/yr", "jobLocation": "New York, NY", "jobSummary": f"{company} builds things.",
                      "coreResponsibilities": ["Build APIs", "Run Kafka"], "qualifications": {"mustHave": ["Java", "AWS"]}, **more},
        "companyResult": {"companyName": company},
        "displayScore": score,
    }


def test_a_job_is_read_from_jobrights_data() -> None:
    found = found_from(item("Backend Engineer", "Acme", "https://jobs.lever.co/acme/1?jr_id=9", score="87.4"))
    assert found is not None
    assert (found.company, found.title, found.score) == ("Acme", "Backend Engineer", 87)
    assert found.link == "https://jobs.lever.co/acme/1?jr_id=9" and found.key == "https://jobs.lever.co/acme/1"  # kept as Jobright gave it
    assert (found.work_style, found.salary, found.location, found.platform) == ("Remote", "$150K/yr", "New York, NY", "lever")
    assert found.jobright_id == "id-Acme-Backend Engineer"
    assert "Build APIs" in found.description and "Java" in found.description and found.description.startswith("Acme\n\nBackend Engineer")
    assert found_from({"jobResult": {"jobTitle": "No link"}, "companyResult": {"companyName": "Acme"}}) is None


def test_the_jobs_are_found_wherever_the_reply_keeps_them() -> None:
    reply = {"data": {"banner": [{"text": "hello"}], "list": [item("A", "One", "https://a.example/1"), item("B", "Two", "https://b.example/2")]}}
    assert [found_from(each).company for each in jobs_in(reply)] == ["One", "Two"]  # type: ignore[union-attr]
    assert jobs_in({"success": True, "result": {"jobList": []}}) == []


def test_profiles_are_kept(tmp_path: Path) -> None:
    save_profile(tmp_path, Profile("Data Engineer", r"D:\cv\de.docx", 40, keywords='Python, ("Ruby on Rails" OR "Rails")'))
    old = tmp_path / "Full Stack" / "profile.json"
    old.parent.mkdir()
    old.write_text(json.dumps({"name": "Full Stack", "resume": r"D:\cv\fs.docx"}), encoding="utf-8")
    found = load_profiles(tmp_path)
    assert [(each.name, each.resume, each.min_score) for each in found] == [("Data Engineer", r"D:\cv\de.docx", 40), ("Full Stack", r"D:\cv\fs.docx", 10)]
    assert [each.keywords for each in found] == ['Python, ("Ruby on Rails" OR "Rails")', ""]
    assert found[0].browser_profile(tmp_path) == tmp_path / "Data Engineer" / "browser-profile"


def test_keywords_match_literal_requirements_and_or_alternatives() -> None:
    matches = jobright.matches_keywords
    expression = 'Python, ("Ruby on Rails" OR "Rails")'
    assert matches(expression, "<p>Build with ruby on <strong>rails</strong> and Python.</p>")
    assert matches(expression, "PYTHON and Rails-based services.")
    assert not matches(expression, "Build Rails services.")
    assert not matches(expression, "Python with Railstack.")
    assert not matches(expression, '<a title="Rails">Python</a>')
    assert not matches("C, .NET", "C++ and .NET")
    assert not matches('"Ruby on Rails"', "Ruby on\n\nRails")
    assert matches('', '') and matches('"SQL, JSON", C#', "C# services with SQL, JSON")
    for invalid in ('Python,', '(Rails OR)', '"Rails', '(Python'):
        with pytest.raises(ValueError):
            jobright.keyword_patterns(invalid)


def test_one_page_platforms_go_to_onepage_and_the_rest_to_other() -> None:
    from aihawk.jobright import file_of

    for name in ("adp", "ashby", "bamboohr", "dayforce", "greenhouse", "icims", "jazzhr", "jobdiva", "jobvite", "lever", "oracle", "paylocity",
                 "rippling", "smartrecruiters", "workable", "workday"):
        assert file_of(name) == "onepage"
    for name in ("indeed", "paycom", "other"):
        assert file_of(name) == "other"


def test_a_run_writes_the_old_scrapers_columns_in_onepage_and_other(tmp_path: Path) -> None:
    output = Output.start(tmp_path / "jobs", Profile("Data Engineer", "de.docx"), date(2026, 12, 2))
    for each in (item("A", "One", "https://jobs.lever.co/one/1?jr_id=1"), item("B", "Two", "https://careers.two.example/2", salaryDesc=""),
                 item("C", "Three", "https://jobs.lever.co/three/3")):
        output.add(found_from(each))  # type: ignore[arg-type]
    assert output.folder == tmp_path / "jobs" / "jobright" / "Data Engineer 2026-12-02"
    assert sorted(path.name for path in output.folder.glob("*.csv")) == ["fill.csv", "onepage.csv", "other.csv"]
    assert output.summary() == "onepage 2 (lever 2) · other 1 (other 1) · fill.csv 2 (b fills these)"
    assert read_jobs_csv(output.folder / "fill.csv") == read_jobs_csv(output.folder / "onepage.csv")  # Lever: b fills them, kept in both
    with (output.folder / "onepage.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["company", "role", "direct_apply_link", "salary", "profile_match_score", "work_style"]
    assert rows[1] == ["One", "A", "https://jobs.lever.co/one/1?jr_id=1", "$150K/yr", "80", "Remote"]
    with (output.folder / "other.csv").open(encoding="utf-8", newline="") as handle:
        assert list(csv.reader(handle))[1][3] == "Unspecified"
    jobs = read_jobs_csv(output.folder / "onepage.csv")
    assert [(job.company, job.title, job.url) for job in jobs] == [("One", "A", "https://jobs.lever.co/one/1?jr_id=1"), ("Three", "C", "https://jobs.lever.co/three/3")]
    assert "Run Kafka" in descriptions(output.folder)["https://jobs.lever.co/one/1?jr_id=1"]
    again = Output.start(tmp_path / "jobs", Profile("Data Engineer", "de.docx"), date(2026, 12, 2))
    assert again.folder.name == "Data Engineer 2026-12-02 (2)"  # a second run that day keeps the first's files


def test_the_screen_lists_my_files_then_each_runs_platforms_with_their_descriptions(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "mine.csv").write_text("company,title,link\nAcme,Engineer,https://acme.example/1\n", encoding="utf-8")
    output = Output.start(jobs, Profile("Data Engineer", str(tmp_path / "de.docx")), date(2026, 12, 2))
    for each in (item("A", "One", "https://jobs.lever.co/one/1"), item("B", "Two", "https://careers.two.example/2"),
                 item("C", "Three", "https://jobs.lever.co/three/3")):
        output.add(found_from(each))  # type: ignore[arg-type]
    sources = job_sources(jobs)
    assert [source.label for source in sources] == [
        "My CSV files (jobs\\)", "Data Engineer 2026-12-02 · onepage (2)", "Data Engineer 2026-12-02 · fill (2)", "Data Engineer 2026-12-02 · other (1)",
    ]
    assert sources[0].resume is None and sources[1].resume == tmp_path / "de.docx"
    read = sources[1].read()
    assert [job.company for job in read] == ["One", "Three"]
    assert "Run Kafka" in read[0].description and sources[0].read()[0].description == ""


class FakeJobright:
    """A browser on Jobright: not signed in for the first `sign_in_after` looks, then the jobs given, two to a page. A job
    marked applied leaves the list when `drops_applied`, as it may on the real site; otherwise it stays."""

    def __init__(self, jobs: list[dict[str, Any]], sign_in_after: int = 0, drops_applied: bool = True, refuses_hidden: bool = False) -> None:
        self.jobs = list(jobs)
        self.sign_in_after = sign_in_after
        self.drops_applied = drops_applied
        self.refuses_hidden = refuses_hidden  # a site that will not answer a browser with no window
        self.hidden = False
        self.windows: list[str] = []
        self.asked: list[str] = []
        self.applied: list[str] = []
        self.closed = False

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        text = "ok"
        if name == "browser_evaluate":
            code, given = arguments["expression"].rsplit("})(", 1)
            args = json.loads("[" + given[:-1] + "]")
            assert ".click(" not in code and "dispatchEvent" not in code  # a request, not an act on the page
            if args[0] == "/swan/job/apply":
                assert "'POST'" in code
                self.applied.append(args[1])
                if self.drops_applied:
                    self.jobs = [each for each in self.jobs if each["jobResult"]["jobId"] != args[1]]
                reply = {"status": 200, "body": '{"success":true,"result":true}'}
            else:
                self.asked.append(args[0])
                if self.refuses_hidden and self.hidden:
                    reply = {"status": 403, "body": "blocked"}
                elif self.sign_in_after > 0:
                    self.sign_in_after -= 1
                    reply = {"status": 401, "body": '{"success":false,"msg":"login"}'}
                else:
                    query = dict(parse_qsl(urlsplit(args[0]).query))
                    assert query["count"] == "20"
                    position = int(query["position"])
                    body = {"success": True, "result": {"jobList": self.jobs[position:position + 2]}}
                    reply = {"status": 200, "body": json.dumps(body)}
            text = json.dumps(json.dumps(reply))
        elif name == "browser_close":
            self.closed = True
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])


def use(monkeypatch: pytest.MonkeyPatch, browser: FakeJobright) -> None:
    @asynccontextmanager
    async def server(*_: object, hidden: bool = False) -> Any:
        browser.hidden = hidden
        browser.windows.append("hidden" if hidden else "window")
        yield browser, ""

    async def opened(*_: object) -> None:
        return None

    monkeypatch.setattr(apply_module, "_server", server)
    monkeypatch.setattr(apply_module, "_open_browser", opened)
    monkeypatch.setattr(jobright, "LOGIN_LOOK_S", 0)
    monkeypatch.setattr(jobright, "MARK_PAUSE_S", 0)


def run(tmp_path: Path, profile: Profile, known: set[str], stop_after: int = 0) -> tuple[Any, Any, list[str], list[str]]:
    said: list[str] = []
    added: list[str] = []

    def stopped() -> bool:
        return bool(stop_after) and len(added) >= stop_after

    output, tally = asyncio.run(jobright.scrape(
        profile, tmp_path / "profiles", tmp_path / "jobs", known, tmp_path / "home",
        status=said.append, added=lambda job: added.append(f"{job.company} | {job.title}"), stopped=stopped,
    ))
    return output, tally, said, added


THE_LIST = [
    item("Data Engineer", "Acme", "https://jobs.lever.co/acme/1?jr_id=1"),           # saved, marked
    item("Too Low", "Low Co", "https://low.example/1", score=5),                     # low score, a new company: left for later
    item("Another Acme Job", "ACME", "https://jobs.lever.co/acme/2"),                # same company: marked, not saved
    item("Had It", "Old Co", "https://boards.greenhouse.io/old/1?jr_id=2"),          # already had: marked, not saved
    item("Platform", "Globex", "https://boards.greenhouse.io/globex/9"),             # saved, marked
    item("Acme On LinkedIn", "Hooli", "https://www.linkedin.com/jobs/view/77"),      # LinkedIn: not wanted, marked
    item("Low LinkedIn", "Initech", "https://www.linkedin.com/jobs/view/88", score=5),  # not wanted, even low: marked
    item("On Dice", "Vandelay", "https://www.dice.com/job-detail/1"),                # not wanted: marked
    item("On ZipRecruiter", "Pied Piper", "https://www.ziprecruiter.com/c/x/1"),     # not wanted: marked
    item("On Built In", "Umbrella", "https://builtin.com/job/x/1"),                  # not wanted: marked
    item("Low Acme", "Acme", "https://jobs.lever.co/acme/3", score=5),               # low, company already had: marked
]


@pytest.mark.parametrize("drops_applied", [True, False])
def test_a_scrape_keeps_the_old_rules_and_marks_jobs_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drops_applied: bool) -> None:
    browser = FakeJobright(THE_LIST, drops_applied=drops_applied)
    use(monkeypatch, browser)
    known = {"https://boards.greenhouse.io/old/1"}
    output, tally, _, added = run(tmp_path, Profile("Data Engineer", "de.docx", 10), known)
    assert added == ["Acme | Data Engineer", "Globex | Platform"]
    assert (tally.saved, tally.low_score, tally.same_company, tally.already_had, tally.not_wanted, tally.marked, tally.not_marked) == (2, 2, 1, 1, 5, 10, 0)
    assert sorted(browser.applied) == sorted(f"id-{c}-{t}" for t, c in [
        ("Data Engineer", "Acme"), ("Another Acme Job", "ACME"), ("Had It", "Old Co"), ("Platform", "Globex"),
        ("Acme On LinkedIn", "Hooli"), ("Low LinkedIn", "Initech"), ("On Dice", "Vandelay"), ("On ZipRecruiter", "Pied Piper"),
        ("On Built In", "Umbrella"), ("Low Acme", "Acme")])
    assert "id-Low Co-Too Low" not in browser.applied
    assert output.summary() == "onepage 2 (greenhouse 1, lever 1) · fill.csv 2 (b fills these)"
    assert "Hooli" not in (tmp_path / "profiles" / "Data Engineer" / "companies.txt").read_text(encoding="utf-8")
    assert "https://boards.greenhouse.io/globex/9" in known  # saved now: a later scrape skips it
    assert "refresh=true" in browser.asked[0] and "refresh=false" in browser.asked[1]
    assert all("sortCondition=1&" in path for path in browser.asked)  # Most recent, not Recommended
    assert browser.closed


def test_keyword_misses_are_not_saved_or_marked_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = item("Rails Engineer", "Example", "https://jobs.lever.co/example/1", jobDescription="Build Python services.",
                 companyDesc="We built Rails.", jobSummary="A Rails job")
    company_only = item("Platform Engineer", "Another", "https://jobs.lever.co/another/1")
    company_only["companyResult"]["description"] = "Our company has teams using Ruby on Rails and Python."
    second = item("Backend Engineer", "Example", "https://jobs.lever.co/example/2", qualifications={"mustHave": ["Python", "Rails"]})
    browser = FakeJobright([first, company_only, second])
    use(monkeypatch, browser)
    profile = Profile("Backend", "resume.docx", keywords='Python, ("Ruby on Rails" OR "Rails")')
    output, tally, _, added = run(tmp_path, profile, set())
    assert added == ["Example | Backend Engineer"] and tally.keyword_skipped == 2
    assert browser.applied == [second["jobResult"]["jobId"]]
    source = job_sources(tmp_path / "jobs")[0]
    assert [job.title for job in source.read(profile.keywords)] == ["Backend Engineer"]
    assert source.read("Kubernetes") == []
    sidecar = output.folder / jobright.DESCRIPTIONS_FILE
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    del record["keyword_description"]
    sidecar.write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert len(source.read()) == 1 and source.read(profile.keywords) == []


def test_a_company_is_saved_once_over_all_runs_and_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "profiles" / "Data Engineer" / "companies.txt"
    data.parent.mkdir(parents=True)
    data.write_text("Google\n  Thermo   Fisher Scientific \n", encoding="utf-8")
    first = FakeJobright([
        item("SWE", "google", "https://boards.greenhouse.io/google/1"),               # in the profile's file: not saved
        item("SWE", "Thermo Fisher Scientific", "https://jobs.lever.co/tf/1"),       # spaces and case evened out
        item("SWE", "Globex", "https://jobs.lever.co/globex/1"),                     # new: saved and written down
        item("SWE On LinkedIn", "Initech", "https://www.linkedin.com/jobs/view/5"),  # LinkedIn: not wanted, not written down
    ])
    use(monkeypatch, first)
    _, tally, _, added = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert added == ["Globex | SWE"] and tally.same_company == 2 and tally.not_wanted == 1
    assert data.read_text(encoding="utf-8").splitlines() == ["Google", "  Thermo   Fisher Scientific ", "Globex"]

    again = FakeJobright([item("Data Engineer", "GLOBEX", "https://jobs.lever.co/globex/2")])
    use(monkeypatch, again)
    _, tally, _, added = run(tmp_path, Profile("Data Engineer", "de.docx"), set())  # the same profile, a later run
    assert added == [] and tally.same_company == 1

    other = FakeJobright([item("Backend", "Globex", "https://jobs.lever.co/globex/3"), item("SWE", "Google", "https://boards.greenhouse.io/google/2"),
                          item("SWE", "Hooli", "https://jobs.lever.co/hooli/1")])
    use(monkeypatch, other)
    _, tally, _, added = run(tmp_path, Profile("Full Stack", "fs.docx"), set())  # another profile: the first one's companies count too
    assert added == ["Hooli | SWE"] and tally.same_company == 2
    assert (tmp_path / "profiles" / "Full Stack" / "companies.txt").read_text(encoding="utf-8").splitlines() == ["Hooli"]
    assert "Hooli" not in data.read_text(encoding="utf-8")  # each profile writes only its own file


def test_scrapes_at_once_share_one_set_of_companies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    taken = jobright.all_companies(tmp_path / "profiles")
    use(monkeypatch, FakeJobright([item("SWE", "Globex", "https://jobs.lever.co/globex/1")]))
    asyncio.run(jobright.scrape(Profile("Data Engineer", "de.docx"), tmp_path / "profiles", tmp_path / "jobs", set(), tmp_path / "home",
                       status=lambda _: None, added=lambda _: None, stopped=lambda: False, companies=taken))
    use(monkeypatch, FakeJobright([item("Backend", "GLOBEX", "https://jobs.lever.co/globex/2")]))
    _, tally = asyncio.run(jobright.scrape(Profile("Full Stack", "fs.docx"), tmp_path / "profiles", tmp_path / "jobs", set(), tmp_path / "home",
                                  status=lambda _: None, added=lambda _: None, stopped=lambda: False, companies=taken))
    assert tally.saved == 0 and tally.same_company == 1 and "globex" in taken


def test_a_signed_in_scrape_opens_no_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = FakeJobright([item("Data Engineer", "Acme", "https://jobs.lever.co/acme/1")])
    use(monkeypatch, browser)
    _, tally, _, _ = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert browser.windows == ["hidden"] and tally.saved == 1


def test_a_window_opens_only_to_sign_in_and_the_scrape_goes_on_hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = FakeJobright([item("Data Engineer", "Acme", "https://jobs.lever.co/acme/1")], sign_in_after=2)
    use(monkeypatch, browser)
    output, tally, said, _ = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert said[0].startswith("Sign in to Jobright (Data Engineer)")
    assert browser.windows == ["hidden", "window", "hidden"]
    assert tally.saved == 1 and tally.marked == 1 and output is not None


def test_a_site_that_refuses_a_hidden_browser_is_scraped_in_a_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = FakeJobright([item("Data Engineer", "Acme", "https://jobs.lever.co/acme/1")], refuses_hidden=True)
    use(monkeypatch, browser)
    output, tally, said, _ = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert browser.windows == ["hidden", "window", "hidden", "window"]
    assert any("hidden browser" in line for line in said) and tally.saved == 1 and output is not None


def test_never_signing_in_saves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobright, "LOGIN_WAIT_S", 0)
    browser = FakeJobright([item("Data Engineer", "Acme", "https://jobs.lever.co/acme/1")], sign_in_after=99)
    use(monkeypatch, browser)
    output, tally, _, _ = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert output is None and tally.saved == 0 and browser.windows == ["hidden", "window"]


def test_stopping_a_scrape_keeps_what_was_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, FakeJobright([item("Engineer", f"Company {n}", f"https://jobs.lever.co/c{n}/1") for n in range(6)]))
    output, tally, _, added = run(tmp_path, Profile("Data Engineer", "de.docx"), set(), stop_after=2)
    assert len(added) == tally.saved == 2
    assert len(read_jobs_csv(output.folder / "onepage.csv")) == 2


def test_a_job_jobright_did_not_take_is_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = FakeJobright([item("Engineer", "Acme", "https://jobs.lever.co/acme/1")])

    async def refused(name: str, arguments: dict[str, Any]) -> Any:
        if "/swan/job/apply" in arguments.get("expression", ""):
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(json.dumps({"status": 403, "body": "{}"})))])
        return await FakeJobright.call_tool(browser, name, arguments)

    browser.call_tool = refused  # type: ignore[method-assign]
    use(monkeypatch, browser)
    _, tally, _, _ = run(tmp_path, Profile("Data Engineer", "de.docx"), set())
    assert (tally.saved, tally.marked, tally.not_marked) == (1, 0, 1)
    assert "1 could not be" in tally.words()


def test_two_scrapes_at_once_take_turns_at_the_sign_in_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two profiles, neither signed in, scraped together: one sign-in window at a time, then both go on hidden."""
    signed: set[str] = set()
    windows = {"open": 0, "most": 0}

    class Session:
        def __init__(self, hidden: bool) -> None:
            self.hidden, self.profile, self.looks = hidden, "", 0

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            reply: dict[str, Any] = {"status": 200, "body": '{"success":true,"result":true}'}
            if name == "browser_evaluate" and "/swan/recommend/list/jobs" in arguments["expression"]:
                if self.profile not in signed:
                    self.looks += 1
                    if not self.hidden and self.looks > 1:
                        signed.add(self.profile)  # the person signs in while the window is open
                    reply = {"status": 401, "body": "{}"}
                else:
                    first = "position=0&" in arguments["expression"]
                    jobs = [item("Engineer", self.profile, f"https://jobs.lever.co/{self.profile}/1")] if first else []
                    reply = {"status": 200, "body": json.dumps({"success": True, "result": {"jobList": jobs}})}
            text = json.dumps(json.dumps(reply)) if name == "browser_evaluate" else "ok"
            await asyncio.sleep(0)
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])

    @asynccontextmanager
    async def server(*_: object, hidden: bool = False) -> Any:
        session = Session(hidden)
        if not hidden:
            windows["open"] += 1
            windows["most"] = max(windows["most"], windows["open"])
        try:
            yield session, ""
        finally:
            if not hidden:
                windows["open"] -= 1

    async def opened(session: Session, profile_path: Path) -> None:
        session.profile = profile_path.parent.name

    monkeypatch.setattr(apply_module, "_server", server)
    monkeypatch.setattr(apply_module, "_open_browser", opened)
    monkeypatch.setattr(jobright, "LOGIN_LOOK_S", 0)
    monkeypatch.setattr(jobright, "MARK_PAUSE_S", 0)

    async def both() -> list[Any]:
        turn, known = asyncio.Lock(), set()
        return await asyncio.gather(*(jobright.scrape(
            Profile(name, f"{name}.docx"), tmp_path / "profiles", tmp_path / "jobs", known, tmp_path / "home",
            status=lambda _: None, added=lambda _: None, stopped=lambda: False, sign_in_turn=turn,
        ) for name in ("Alpha", "Beta")))

    results = asyncio.run(both())
    assert [tally.saved for _, tally in results] == [1, 1]
    assert windows["most"] == 1 and signed == {"Alpha", "Beta"}


def test_a_profile_keeps_its_own_contact_details_in_place_of_the_main_answers(tmp_path: Path) -> None:
    from aihawk.jobright import profile_named, with_contact

    save_profile(tmp_path, Profile("Founding", "f.pdf", contact={"email": "oliver@example.com", "phone": "+1 555 0199", "github": " "}))
    found = profile_named(tmp_path, "Founding")
    assert found is not None and found.contact == {"email": "oliver@example.com", "phone": "+1 555 0199"}  # a blank one is not kept
    main = {"email": "alex@example.com", "phone": "+1 555 0100", "linkedin": "https://linkedin.com/in/alex"}
    assert with_contact(main, found.contact) == {"email": "oliver@example.com", "phone": "+1 555 0199", "linkedin": "https://linkedin.com/in/alex"}
    assert profile_named(tmp_path, "Nobody") is None


def test_a_run_from_before_fill_csv_gets_one_when_the_lists_are_read(tmp_path: Path) -> None:
    jobs = tmp_path / "jobs"
    output = Output.start(jobs, Profile("Data Engineer", "de.docx"), date(2026, 12, 2))
    for each in (item("A", "One", "https://jobs.lever.co/one/1"), item("B", "Two", "https://acme.wd5.myworkdayjobs.com/x/job/2"),
                 item("C", "Three", "https://careers.three.example/3"), item("D", "Four", "https://jobs.ashbyhq.com/four/4")):
        output.add(found_from(each))  # type: ignore[arg-type]
    (output.folder / "fill.csv").unlink()  # as a run made before there was one
    labels = [source.label for source in job_sources(jobs)]
    assert labels == ["Data Engineer 2026-12-02 · onepage (3)", "Data Engineer 2026-12-02 · fill (2)", "Data Engineer 2026-12-02 · other (1)"]
    assert [job.company for job in read_jobs_csv(output.folder / "fill.csv")] == ["One", "Four"]  # Lever and Ashby, not Workday


def test_a_profile_with_its_own_details_never_takes_the_main_answers_work_history() -> None:
    from aihawk.jobright import with_contact

    main = {"current_company": "Amazon", "email": "main@x.com", "gender": "Male"}
    # The person's own profile (no details of its own): the main answers as they are.
    assert with_contact(main, {}) == main
    # Another resume's profile: its email, the shared answers, and no current company (its resume says it).
    assert with_contact(main, {"email": "other@x.com", "phone": " "}) == {"email": "other@x.com", "gender": "Male"}
    # Unless the profile gives its own.
    assert with_contact(main, {"email": "other@x.com", "current_company": "Stripe"})["current_company"] == "Stripe"
