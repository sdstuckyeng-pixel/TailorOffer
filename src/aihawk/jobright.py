"""Jobright, scraped inside AIHawk: the jobs of a Jobright account, read in AIHawk's own browser, saved one CSV per
kind of application form (onepage.csv for the platforms whose form is one page, other.csv for the rest) in the columns of the person's own scraper, with each posting's
description kept beside them so tailoring need not fetch it again.

A profile is one Jobright login: its own browser profile (so each account stays signed in), its own resume, and the lowest
match score worth saving. It replaces the terminal scraper in the person's other project, keeping its rules (see `_take`),
and tells Jobright "Yes, I applied" for each job it is done with, through the request Jobright's own button sends, so the
card leaves the list without anything being clicked.
"""

from __future__ import annotations

import asyncio
import csv
import json
import re
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aihawk.describe import html_to_text

# Each platform's name and the hosts its links are on, the more specific first. A host matches when the link's host is it
# or ends with "." + it. Unknown ones are "other".
PLATFORMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("linkedin", ("linkedin.com",)),
    ("greenhouse", ("greenhouse.io",)),
    ("ashby", ("ashbyhq.com",)),
    ("lever", ("lever.co",)),
    ("workday", ("myworkdayjobs.com", "myworkdaysite.com", "workdayjobs.com")),
    ("rippling", ("rippling.com", "rippling-ats.com")),
    ("smartrecruiters", ("smartrecruiters.com",)),
    ("icims", ("icims.com",)),
    ("workable", ("workable.com",)),
    ("bamboohr", ("bamboohr.com",)),
    ("paylocity", ("paylocity.com",)),
    ("adp", ("adp.com",)),
    ("dayforce", ("dayforcehcm.com",)),
    ("paycom", ("paycomonline.net", "paycomonline.com")),
    ("ukg", ("ultipro.com", "ukg.com", "ukg.net")),
    ("oracle", ("oraclecloud.com", "taleo.net")),
    ("successfactors", ("successfactors.com", "successfactors.eu", "sapsf.com", "hr.cloud.sap")),
    ("paycor", ("recruitingbypaycor.com", "paycor.com")),
    ("brassring", ("brassring.com",)),
    ("gem", ("jobs.gem.com",)),
    ("avature", ("avature.net",)),
    ("government", ("usajobs.gov", "governmentjobs.com", "calcareers.ca.gov")),
    ("jobvite", ("jobvite.com",)),
    ("jazzhr", ("applytojob.com",)),
    ("breezy", ("breezy.hr",)),
    ("teamtailor", ("teamtailor.com",)),
    ("recruitee", ("recruitee.com",)),
    ("personio", ("personio.de", "personio.com")),
    ("jobdiva", ("jobdiva.com",)),
    ("bullhorn", ("bullhornstaffing.com",)),
    ("dice", ("dice.com",)),
    ("ziprecruiter", ("ziprecruiter.com",)),
    ("indeed", ("indeed.com",)),
    ("builtin", ("builtin.com",)),
)
OTHER = "other"
# The platforms whose application is one page: their jobs go to onepage.csv, every other platform's to other.csv.
# ("jobvite" stands for the "jobnite" the person named: no platform is called that.)
ONE_PAGE = frozenset({
    "adp", "ashby", "bamboohr", "dayforce", "greenhouse", "icims", "jazzhr", "jobdiva", "jobvite", "lever", "oracle", "paylocity", "rippling",
    "smartrecruiters", "workable", "workday",
})
# The platforms not wanted at all: their jobs are never saved, and Jobright is told they were applied to so they leave the list.
NOT_WANTED = frozenset({"builtin", "dice", "linkedin", "ziprecruiter"})
ONE_PAGE_FILE = "onepage"
# The platforms whose form AIHawk fills by itself (b, quickfill): one page with no account. Their jobs are written to
# fill.csv TOO, beside onepage.csv or other.csv: a list of only the jobs b can fill.
FILL_PLATFORMS = frozenset({"greenhouse", "ashby", "lever", "rippling", "workable", "bamboohr", "jazzhr", "smartrecruiters"})
FILL_FILE = "fill"
OTHER_FILE = "other"
# Query parameters that only say where a click came from: dropped, so one posting has one link.
TRACKING = re.compile(r"^(jr_id|utm_[a-z]+|gh_src|source|src|ref|refid|trk|lever-origin|lever-source(\[\])?)$", re.IGNORECASE)
# The columns of the person's own scraper, in its order, so a run's files read the same as the ones it wrote.
CSV_FIELDS = ["company", "role", "direct_apply_link", "salary", "profile_match_score", "work_style"]
UNSPECIFIED = "Unspecified"
# Each saved job's description, one JSON line per job, beside the CSV files: tailoring reads it, the CSV stays plain.
DESCRIPTIONS_FILE = "descriptions.jsonl"
SOURCE_FILE = "source.json"
PROFILE_FILE = "profile.json"
# Every company a profile saved a job from, one name a line, in the profile's own folder, kept over all its runs: as the
# old scraper's companies.txt, a company once saved is never saved again, by that profile or any other (every profile's
# file is read; each writes only its own).
COMPANIES_FILE = "companies.txt"


def company_key(name: str) -> str:
    """A company's name as the file compares it: spaces evened out, case ignored."""
    return " ".join(name.split()).casefold()


def load_companies(path: Path) -> set[str]:
    """The companies kept in the file; none when there is no file yet."""
    try:
        return {company_key(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}
    except OSError:
        return set()


def all_companies(root: Path) -> set[str]:
    """The companies of every profile's companies.txt: one company, one job, whichever profile saved it."""
    taken: set[str] = set()
    for path in sorted(root.glob(f"*/{COMPANIES_FILE}")):
        taken |= load_companies(path)
    return taken


def add_company(path: Path, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(" ".join(name.split()) + "\n")


def platform_of(url: str) -> str:
    """The application platform a link is on, by its host; "other" when none is known."""
    host = (urlsplit(url).hostname or "").lower()
    for name, hosts in PLATFORMS:
        if any(host == each or host.endswith("." + each) for each in hosts):
            return name
    return OTHER


def file_of(platform: str) -> str:
    """The run's file a platform's jobs are written to, without ".csv": onepage or other."""
    return ONE_PAGE_FILE if platform in ONE_PAGE else OTHER_FILE


def clean_link(url: str) -> str:
    """The link without the parameters that only track the click (Jobright's jr_id, utm_...)."""
    parts = urlsplit(url.strip())
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING.match(key)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


# -- profiles -------------------------------------------------------------------------------------------------------------------


@lru_cache(maxsize=128)
def keyword_patterns(expression: str) -> tuple[re.Pattern[str], ...]:
    """Compile comma-separated requirements, each with optional OR alternatives and double quotes."""
    if not expression.strip():
        return ()
    if expression.count('"') % 2:
        raise ValueError("Close each quoted keyword with a double quote.")

    outside_quotes = r'(?=(?:[^"]*"[^"]*")*[^"]*$)'
    patterns = []
    for group in re.split("," + outside_quotes, expression):
        group = group.strip()
        if group.startswith("(") and group.endswith(")"):
            group = group[1:-1].strip()
        alternatives = []
        for term in re.split(r"(?<!\S)OR(?!\S)" + outside_quotes, group, flags=re.IGNORECASE):
            term = term.strip()
            if re.fullmatch(r'"[^"]*"', term):
                term = term[1:-1]
            elif any(char in term for char in '"()'):
                raise ValueError('Use commas between requirements and OR inside a group, like Python, ("Ruby on Rails" OR "Rails").')
            words = term.split()
            if not words:
                raise ValueError("Enter a keyword on both sides of each comma or OR.")
            alternatives.append(r"\s+".join(map(re.escape, words)))
        alternatives_text = "|".join(alternatives)
        patterns.append(re.compile(rf"(?<![\w+#])(?:{alternatives_text})(?![\w+#]|\.\w)", re.IGNORECASE))
    return tuple(patterns)


def matches_keywords(expression: str, description: str) -> bool:
    patterns = keyword_patterns(expression)
    if not patterns:
        return True
    text = html_to_text(description)
    # Test each paragraph independently so two unrelated fields cannot form a phrase together.
    paragraphs = re.split(r"\n\s*\n", text)
    return all(any(pattern.search(paragraph) for paragraph in paragraphs) for pattern in patterns)


@dataclass
class Profile:
    name: str
    resume: str  # the .docx this profile's jobs are tailored from
    min_score: int = 10
    url: str = "https://jobright.ai/jobs/recommend"
    # Profile-specific application answers. Keep the existing `contact` key in saved profiles.
    contact: dict[str, str] = field(default_factory=dict)
    keywords: str = ""

    def folder(self, root: Path) -> Path:
        return root / safe_name(self.name)

    def browser_profile(self, root: Path) -> Path:
        """Where this login's browser keeps its sign-in: its own, so each Jobright account stays signed in."""
        return self.folder(root) / "browser-profile"


# The details a profile may have of its own, each with its words for the screen: the name, the ways to reach the person, and
# where they are. Each takes the place of the answer of the same name.
CONTACT_FIELDS: tuple[tuple[str, str], ...] = (
    ("full_name", "Full name"), ("email", "Email"), ("phone", "Phone"), ("linkedin", "LinkedIn"), ("github", "GitHub"),
    ("website", "Website"), ("location", "Location"), ("current_company", "Current company"),
)  # fmt: skip

PROFILE_DISCLOSURES: dict[str, tuple[str, tuple[str, ...]]] = {
    "gender": ("Gender", ("Male", "Female", "Non-binary")),
    "hispanic_or_latino": ("Hispanic or Latino", ("Yes", "No")),
    "race_ethnicity": ("Race or ethnicity", (
        "American Indian or Alaska Native", "Asian", "Black or African American", "Hispanic or Latino",
        "Native Hawaiian or Other Pacific Islander", "White", "Two or more races",
    )),
    "veteran_status": ("Veteran status", ("I am a protected veteran", "I am not a protected veteran")),
    "disability_status": ("Disability status", ("Yes, I have a disability", "No, I do not have a disability")),
}
PROFILE_FIELDS = (*CONTACT_FIELDS, *((key, label) for key, (label, _) in PROFILE_DISCLOSURES.items()))

# Main answers about the person's own work history: a profile sent with another resume never takes them from the main
# answers (its resume says where it worked), only from its own details.
HISTORY_ANSWERS = ("current_company",)


def with_contact(answers: dict[str, str], contact: dict[str, str]) -> dict[str, str]:
    """Overlay the profile's answers. Contact overrides use the profile's work history; disclosure overrides alone keep the main history."""
    own = {key: value for key, value in contact.items() if value.strip()}
    if not own.keys() - PROFILE_DISCLOSURES.keys():
        return {**answers, **own}
    kept = {key: value for key, value in answers.items() if key not in HISTORY_ANSWERS}
    return {**kept, **own}


def profile_named(root: Path, name: str) -> Profile | None:
    return next((each for each in load_profiles(root) if each.name == name), None)


def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(". ")[:60] or "profile"


def load_profiles(root: Path) -> list[Profile]:
    """The profiles kept in `root`, by name."""
    found = []
    for settings in sorted(root.glob(f"*/{PROFILE_FILE}")) if root.is_dir() else []:
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            contact = {str(key): str(value) for key, value in (data.get("contact") or {}).items() if str(value).strip()}
            keywords = str(data.get("keywords") or "")
            keyword_patterns(keywords)
            found.append(Profile(str(data["name"]), str(data["resume"]), int(data.get("min_score", 10)), str(data.get("url") or Profile.url), contact, keywords))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda profile: profile.name.lower())


def save_profile(root: Path, profile: Profile) -> None:
    folder = profile.folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PROFILE_FILE).write_text(json.dumps(asdict(profile), indent=1), encoding="utf-8")


# -- what a job is, from Jobright's data ----------------------------------------------------------------------------------------


@dataclass
class Found:
    company: str
    title: str
    link: str
    score: int = 0
    work_style: str = ""
    salary: str = ""
    location: str = ""
    description: str = ""
    jobright_id: str = ""
    keyword_description: str | None = None

    @property
    def platform(self) -> str:
        return platform_of(self.link)

    @property
    def file(self) -> str:
        """The file of the run it goes to: onepage or other."""
        return file_of(self.platform)

    @property
    def key(self) -> str:
        """The link without its tracking: what tells one posting from another. The link itself keeps Jobright's jr_id."""
        return clean_link(self.link)

    def row(self) -> dict[str, str]:
        return {"company": self.company, "role": self.title, "direct_apply_link": self.link, "salary": self.salary or UNSPECIFIED,
                "profile_match_score": str(self.score or ""), "work_style": self.work_style}


# Jobright's own data: the results page asks this for its list, a page at a time, as the signed-in person.
LIST_PATH = "/swan/recommend/list/jobs"
# The list's order, as Jobright's own code names them: 0 Recommended, 1 Most recent, 2 Top matched. The newest first, so a
# run reaches the jobs posted since the last one before any others.
MOST_RECENT = 1
# Jobs a page, as many as Jobright's own page asks for.
PAGE_SIZE = 20
# Each field's likely names in Jobright's data, compared lower-cased, the likelier first.
FIELD_NAMES = {
    "title": ("jobtitle", "title", "positionname", "jobname"),
    "company": ("companyname", "company", "employername"),
    "link": ("applylink", "applyurl", "originalurl", "joburl", "url", "link"),
    "score": ("displayscore", "matchscore", "overallscore", "score"),
    "work_style": ("workmodel", "worktype", "workstyle", "remotetype"),
    "salary": ("salarydesc", "salary", "salaryrange"),
    "location": ("joblocation", "location", "city"),
    "id": ("jobid", "id"),
}
# The parts of a posting, in the order a description is put together from them.
FULL_DESCRIPTION_FIELDS = ("description", "jobdescription", "job_description")
TEXT_NAMES = ("jobsummary", "summary", "companydesc", "coreresponsibilities", "responsibilities", "qualifications", "musthave",
              "preferredhave", "requirements", "benefits", *FULL_DESCRIPTION_FIELDS)


def _flat(item: Any, depth: int = 0, into: dict[str, Any] | None = None) -> dict[str, Any]:
    """An item's fields, nested objects opened up (to three levels), each name lower-cased and kept at its first sighting."""
    into = {} if into is None else into
    if isinstance(item, dict) and depth <= 3:
        for key, value in item.items():
            name = str(key).lower()
            if name not in into and not isinstance(value, dict):
                into[name] = value
            if isinstance(value, dict):
                _flat(value, depth + 1, into)
    return into


def _text(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(f"- {_text(each)}" if not isinstance(each, list) else _text(each) for each in value if _text(each))
    if isinstance(value, dict):
        return "\n".join(f"{key}: {_text(each)}" for key, each in value.items() if _text(each))
    return re.sub(r"[ \t]+", " ", str(value)).strip() if value not in (None, "") else ""


def found_from(item: Any) -> Found | None:
    """A job from one item of Jobright's list; None when it lacks a title, a company or a link."""
    fields = _flat(item)

    def first(kind: str) -> Any:
        return next((fields[name] for name in FIELD_NAMES[kind] if fields.get(name) not in (None, "", [])), "")

    title, company, link = _text(first("title")), _text(first("company")), _text(first("link"))
    if not (title and company and link.startswith("http")):
        return None
    score = first("score")
    try:
        number = round(float(score)) if score != "" else 0
    except (TypeError, ValueError):
        number = 0
    parts = {name: _text(fields[name]) for name in TEXT_NAMES if name in fields}
    description = "\n\n".join([company, title, *(part for part in parts.values() if part)])
    job_result = item.get("jobResult")
    if isinstance(job_result, dict):
        fields = _flat(job_result)
        parts = {name: _text(fields[name]) for name in TEXT_NAMES if name in fields}
    full_description = next((parts[name] for name in FULL_DESCRIPTION_FIELDS if parts.get(name)), "")
    keyword_description = full_description or "\n\n".join(
        part for name, part in parts.items() if part and name not in ("companydesc", "jobsummary", "summary")
    )
    return Found(company, title, link, number, _text(first("work_style")), _text(first("salary")), _text(first("location")),
                 description, _text(first("id")), keyword_description)


def jobs_in(payload: Any) -> list[Any]:
    """The job items of a reply: the longest list of objects in it that read as jobs."""
    best: list[Any] = []

    def walk(node: Any, depth: int) -> None:
        nonlocal best
        if depth > 6:
            return
        if isinstance(node, list):
            usable = [each for each in node if isinstance(each, dict) and found_from(each) is not None]
            if len(usable) > len(best):
                best = usable
            for each in node[:5]:
                walk(each, depth + 1)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)

    walk(payload, 0)
    return best


# -- the run --------------------------------------------------------------------------------------------------------------------

# How long the person has to sign in to Jobright in the window before the run gives up, and how often it looks.
LOGIN_WAIT_S = 15 * 60
LOGIN_LOOK_S = 5.0
# The most pages of results one run reads: Jobright's list is long, and a run is meant to end by itself.
MOST_PAGES = 60
# Asks Jobright for a page of the list from inside the signed-in page, so the request is the person's own: a read, no click.
FETCH_LIST = r"""(async (path) => {
  try {
    const answer = await fetch(path, {credentials: 'include', headers: {accept: 'application/json'}});
    return JSON.stringify({status: answer.status, body: (await answer.text()).slice(0, 8000000)});
  } catch (error) {
    return JSON.stringify({status: 0, body: String(error)});
  }
})"""


# Tells Jobright "Yes, I applied" for one job: the very request its own button sends (POST /swan/job/apply with the job's id,
# source 0), made from inside the signed-in page. Nothing on the page is clicked or changed, so the window shows nothing.
APPLIED_PATH = "/swan/job/apply"
MARK_APPLIED = r"""(async (path, jobId) => {
  try {
    const answer = await fetch(path, {method: 'POST', credentials: 'include',
      headers: {accept: 'application/json', 'content-type': 'application/json'},
      body: JSON.stringify({jobId: jobId, source: 0})});
    return JSON.stringify({status: answer.status, body: (await answer.text()).slice(0, 2000)});
  } catch (error) {
    return JSON.stringify({status: 0, body: String(error)});
  }
})"""
# A short pause after each one, so a run does not send Jobright a burst no person could.
MARK_PAUSE_S = 0.4


@dataclass
class Tally:
    saved: int = 0
    low_score: int = 0
    same_company: int = 0
    already_had: int = 0
    not_wanted: int = 0
    marked: int = 0
    not_marked: int = 0
    keyword_skipped: int = 0

    def words(self) -> str:
        words = (f"{self.saved} saved · {self.low_score} low score · {self.same_company} same company · {self.already_had} already had"
                 f" · {self.not_wanted} not wanted (LinkedIn, Dice, ZipRecruiter, Built In) · {self.marked} marked applied")
        if self.keyword_skipped:
            words += f" · {self.keyword_skipped} skipped by keywords"
        return words + (f" ({self.not_marked} could not be)" if self.not_marked else "")


def list_path(position: int, first: bool) -> str:
    """A page of the list. Only a run's first look asks Jobright to refresh it: a later page at position 0 (every job before
    it marked applied) must not get a new list in the middle of the run."""
    return f"{LIST_PATH}?{urlencode({'refresh': str(first).lower(), 'sortCondition': MOST_RECENT, 'position': position, 'count': PAGE_SIZE})}"


async def read_list(browser: Any, position: int, first: bool = False) -> list[Any] | None:
    """One page of the signed-in person's Jobright list; None when Jobright did not answer with a list (not signed in, or
    the page is not Jobright's), an empty list when there are no more jobs."""
    from aihawk.apply import tool_text

    answer = await browser.call_tool("browser_evaluate", {"expression": f"{FETCH_LIST}({json.dumps(list_path(position, first))})"})
    if answer.isError:
        return None
    try:
        reply = json.loads(json.loads(tool_text(answer)))
        payload = json.loads(reply["body"])
    except (ValueError, KeyError, TypeError):
        return None
    if reply.get("status") != 200:
        return None
    found = jobs_in(payload)
    if found:
        return found
    # Signed in with nothing left says so with an empty list somewhere; anything else is not a list at all.
    return [] if '"success":true' in reply["body"].replace(" ", "").lower() else None


async def mark_applied(browser: Any, job: Found) -> bool:
    """Jobright told the person applied to the job, so it leaves their list; False when it did not take it."""
    from aihawk.apply import tool_text

    if not job.jobright_id:
        return False
    expression = f"{MARK_APPLIED}({json.dumps(APPLIED_PATH)}, {json.dumps(job.jobright_id)})"
    answer = await browser.call_tool("browser_evaluate", {"expression": expression})
    if answer.isError:
        return False
    try:
        reply = json.loads(json.loads(tool_text(answer)))
        return reply.get("status") == 200 and json.loads(reply["body"]).get("success") is True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


async def _take(job: Found, profile: Profile, companies: set[str], companies_file: Path, known: set[str], output: Output, tally: Tally,
                added: Any) -> bool:
    """The old scraper's rules for one job; True when Jobright is to be told it was applied to, so it leaves the list.

    A job on a platform not wanted (NOT_WANTED: LinkedIn, Dice, ZipRecruiter, Built In): never saved, whatever its score,
    and marked. Under the score: skipped, and marked only when its company is in companies.txt (it will never be wanted,
    while another low one may be once the score is lowered). At the score or over: always marked, and saved when its
    company is not in companies.txt and its link is new; its company is then written there."""
    keyword_description = job.description if job.keyword_description is None else job.keyword_description
    if not matches_keywords(profile.keywords, keyword_description):
        tally.keyword_skipped += 1
        return False
    if job.platform in NOT_WANTED:
        tally.not_wanted += 1
        return True
    company = company_key(job.company)
    if job.score < profile.min_score:
        tally.low_score += 1
        return company in companies
    if company in companies:
        tally.same_company += 1
    elif job.key in known:
        tally.already_had += 1
    else:
        companies.add(company)
        add_company(companies_file, job.company)
        known.add(job.key)
        output.add(job)
        tally.saved += 1
        added(job)
    return True


async def scrape(
    profile: Profile, root: Path, jobs_folder: Path, known: set[str], home: Path, *,
    status: Any, added: Any, stopped: Any, sign_in_turn: asyncio.Lock | None = None, companies: set[str] | None = None,
) -> tuple[Output | None, Tally]:
    """The profile's Jobright list read in its own browser and saved, onepage.csv and other.csv. `known` holds the links AIHawk
    has already (cleaned): those are skipped, and each one saved is added. `status(text)` says where it is, `added(job)` is
    told each job saved, `stopped()` ends it between two jobs. The output is None when the person never signed in.

    It runs with no window. Only a profile not signed in yet opens one, for the person to sign in; it closes once they are,
    and the scrape goes on hidden. Should Jobright not let the hidden browser in even then, the run goes on in a window.
    Several scrapes going at once share `sign_in_turn`, so only one sign-in window is open at a time and it is clear whose
    login it is. `companies` are the companies already saved, by any profile (all_companies): scrapes going at once share
    one set, so two of them never save the same company."""
    tally = Tally()
    if companies is None:
        companies = all_companies(root)
    for hidden, wait in ((True, False), (False, True), (True, False), (False, False)):
        if stopped():
            return None, tally
        if not hidden and not wait:
            status(f"Jobright ({profile.name}) does not answer a hidden browser: scraping in a window instead.")
        signing_in = not hidden and wait
        async with (sign_in_turn if signing_in and sign_in_turn is not None else nullcontext()):
            if stopped():
                return None, tally
            result = await _session(profile, root, jobs_folder, known, companies, home, tally, hidden=hidden, wait=wait,
                                    only_sign_in=signing_in, status=status, added=added, stopped=stopped)
        if signing_in and not result:
            return None, tally  # never signed in
        if result and not signing_in:
            return result[0], tally
    return None, tally


async def _session(
    profile: Profile, root: Path, jobs_folder: Path, known: set[str], companies: set[str], home: Path, tally: Tally, *,
    hidden: bool, wait: bool, only_sign_in: bool, status: Any, added: Any, stopped: Any,
) -> tuple[Output | None] | None:
    """One browser on the profile's Jobright: None when it is not signed in (after waiting for the person to sign in, when
    `wait`); else the run, or just (None,) when `only_sign_in`, the browser then closed so the run can go on hidden."""
    from aihawk.apply import _open_browser, _server

    async with _server(jobs_folder, home, hidden=hidden) as (browser, _rules):
        await _open_browser(browser, profile.browser_profile(root))
        try:
            await browser.call_tool("browser_navigate", {"url": profile.url})
            page = await read_list(browser, 0, first=True)
            waited = 0.0
            while page is None:
                if not wait or stopped() or waited >= LOGIN_WAIT_S:
                    return None
                status(f"Sign in to Jobright ({profile.name}) in the browser window: it closes and the scrape starts by itself once you are in.")
                await asyncio.sleep(LOGIN_LOOK_S)
                waited += LOGIN_LOOK_S
                page = await read_list(browser, 0, first=True)
            if only_sign_in:
                return (None,)
            output = Output.start(jobs_folder, profile)
            companies_file = profile.folder(root) / COMPANIES_FILE
            seen: set[str] = set()
            position, stale = 0, 0
            for _ in range(MOST_PAGES):
                fresh = marked_here = 0
                for item in page:
                    if stopped():
                        return (output,)
                    job = found_from(item)
                    if job is None or (job.jobright_id or job.key) in seen:
                        continue
                    seen.add(job.jobright_id or job.key)
                    fresh += 1
                    if await _take(job, profile, companies, companies_file, known, output, tally, added):
                        if await mark_applied(browser, job):
                            tally.marked += 1
                            marked_here += 1
                        else:
                            tally.not_marked += 1
                        await asyncio.sleep(MARK_PAUSE_S)
                    status(f"Scraping {profile.name}: {tally.words()}")
                if not page or stopped():
                    break
                # A job marked applied leaves Jobright's list, so the next page starts that many earlier. Should the list
                # keep them after all, that page repeats the jobs just read: then it moves on by a whole page instead.
                if fresh:
                    stale, position = 0, position + len(page) - marked_here
                else:
                    stale, position = stale + 1, position + len(page)
                    if stale > 2:
                        break
                page = await read_list(browser, position) or []
            return (output,)
        finally:
            with suppress(Exception):
                await browser.call_tool("browser_close", {})


# -- the files of a run ---------------------------------------------------------------------------------------------------------


@dataclass
class Output:
    """A run's files: jobs\\jobright\\<profile> <date>\\onepage.csv and other.csv, each job written the moment it is saved,
    and fill.csv: the jobs of those two that b fills by itself, again."""

    folder: Path
    counts: dict[str, dict[str, int]] = field(default_factory=dict)  # file -> platform -> jobs
    fillable: int = 0

    @classmethod
    def start(cls, jobs_folder: Path, profile: Profile, today: date | None = None) -> Output:
        base = jobs_folder / "jobright" / f"{safe_name(profile.name)} {(today or date.today()).isoformat()}"
        folder, n = base, 1
        while (folder / SOURCE_FILE).is_file() and n < 100:
            n += 1
            folder = base.with_name(f"{base.name} ({n})")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / SOURCE_FILE).write_text(json.dumps({"profile": profile.name, "resume": profile.resume}, indent=1), encoding="utf-8")
        return cls(folder)

    def add(self, job: Found) -> None:
        write_row(self.folder / f"{job.file}.csv", job.row())
        if job.platform in FILL_PLATFORMS:
            write_row(self.folder / f"{FILL_FILE}.csv", job.row())
            self.fillable += 1
        if job.description:
            with (self.folder / DESCRIPTIONS_FILE).open("a", encoding="utf-8") as handle:
                keyword_description = job.description if job.keyword_description is None else job.keyword_description
                handle.write(json.dumps({"link": job.link, "description": job.description, "keyword_description": keyword_description}) + "\n")
        platforms = self.counts.setdefault(job.file, {})
        platforms[job.platform] = platforms.get(job.platform, 0) + 1

    def summary(self) -> str:
        """Each file's jobs and, in brackets, its platforms: "onepage 3 (lever 2, workday 1) · other 1 (greenhouse 1)"."""
        def most_first(counts: dict[str, int]) -> list[tuple[str, int]]:
            return sorted(counts.items(), key=lambda item: (-item[1], item[0]))

        files = most_first({name: sum(platforms.values()) for name, platforms in self.counts.items()})
        said = " · ".join(
            f"{name} {count} ({', '.join(f'{platform} {n}' for platform, n in most_first(self.counts[name]))})" for name, count in files
        ) or "nothing"
        return said + (f" · fill.csv {self.fillable} (b fills these)" if self.fillable else "")


def write_row(path: Path, row: dict[str, str]) -> None:
    """One job added to a run's CSV file, the header first when the file is new."""
    new = not path.is_file() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def ensure_fill_file(folder: Path) -> None:
    """fill.csv for a run made before there was one: the jobs of its onepage.csv and other.csv on a platform b fills."""
    if (folder / f"{FILL_FILE}.csv").is_file():
        return
    rows = []
    for name in (ONE_PAGE_FILE, OTHER_FILE):
        with suppress(OSError), (folder / f"{name}.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows += [row for row in csv.DictReader(handle) if platform_of(row.get("direct_apply_link") or "") in FILL_PLATFORMS]
    with suppress(OSError):
        for row in rows:
            write_row(folder / f"{FILL_FILE}.csv", {key: row.get(key) or "" for key in CSV_FIELDS})


def descriptions(folder: Path, *, for_keywords: bool = False) -> dict[str, str]:
    """The descriptions a run kept, by the link its CSV has; empty for a folder without them."""
    found: dict[str, str] = {}
    with suppress(OSError):
        for line in (folder / DESCRIPTIONS_FILE).read_text(encoding="utf-8").splitlines():
            with suppress(ValueError, KeyError, TypeError):
                data = json.loads(line)
                text = data.get("keyword_description") if for_keywords else data["description"]
                if isinstance(text, str):
                    found[str(data["link"])] = text
    return found


def run_source(folder: Path) -> dict[str, Any]:
    """What a run's folder says of itself: its profile and resume; empty for a folder of another kind."""
    try:
        return json.loads((folder / SOURCE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
