"""aihawk-csv: apply to the jobs in your own CSV files, each with your resume tailored to its description.

In the project folder:
    jobs/      one or more CSV files: company name, job title, job link
    resume/    your resume as a Word file (.docx)
    tailored/  made here: one folder per job, with the tailored resume (PDF and .docx) and changes.md (what was reworded)

`aihawk-csv --ui` opens a screen with the jobs and how each is going (csvtui.py); without it the same work prints its lines.
The key, the answers and the mailbox are the ones the AIHawk screen keeps: set them up there once (run-app.ps1). Jobs are tried
in the CSV's order; one already sent is never sent again, and one tried before is skipped unless --retry is given.

How it goes fast:
- A posting that has closed is found with one plain request and skipped, before any AI call or browser.
- Resumes are tailored up to TAILORING at a time, ahead of the applications, and a job tailored before (its PDF newer than the
  resume) is not tailored again unless --fresh is given.
- Up to --parallel applications run side by side, each in its own browser on its own copy of the browser profile (a Firefox
  profile opens in one browser at a time). Two forms on the same site never run at once: a site seeing two applications at
  the same moment may take it for a bot, and two codes from it in the mailbox at once could be mixed up.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import click
from docx import Document
from openai import OpenAIError

from aihawk import apply as apply_module
from aihawk.apply import site_of, why_not_sent
from aihawk.ask_discord import Discord, DiscordError, load_settings, looks_like_user_id, save_settings
from aihawk.company import EmployerResearch
from aihawk.company import research as company_research
from aihawk.config import DRY_RUN_ENV, ConfigError, default_home
from aihawk.csvjobs import own_files, read_jobs_folder
from aihawk.database import Job
from aihawk.describe import describe
from aihawk.liveness import posting_is_closed
from aihawk.llm import ACCOUNT_CAUSES, SPEND, explain, for_job, refused
from aihawk.store import SUBMITTED
from aihawk.tailor import (
    EXPERIENCE_NOTES_PRESENT,
    EXPERIENCE_NOTES_SUFFIX,
    NO_DESCRIPTION,
    Tailored,
    find_resume,
    match_score,
    pdf_maker,
    plain_text,
    research_context,
    tailor,
    write_changes,
)
from aihawk.tailor import mode as tailor_mode

MAILBOXES = ("gmail", "outlook")
# How many resumes are tailored at the same time: each is one AI call and one PDF.
TAILORING = 8
# The most applications side by side: each is a browser window (about 400 MB) and its own stream of AI calls.
MOST_PARALLEL = 10
# What is not copied from the browser profile into a slot's copy: caches the browser remakes, and the lock that says the
# profile is open.
NOT_COPIED = ("cache2", "startupCache", "safebrowsing", "parent.lock", "lock", ".parentlock")
# What a closed posting's job is marked with, as an application that found it closed is.
CLOSED_WORDS = "This posting is closed: it was not opened."
# The match line of a changes.md, read back for a job tailored before.
MATCH_LINE = re.compile(r"names (\d+) of the job's (\d+)")
# The posting's text, kept in the job's tailored folder: the form's written questions are answered from it.
DESCRIPTION_FILE = "job-description.txt"
# A job whose resume is a PDF, sent as it is: its row, and what its changes.md says.
AS_IS_STATUS = "Ready (not tailored)"
AS_IS_NOTE = "Not tailored: this resume is a PDF, sent as it is."


def pdf_text(path: Path) -> str:
    """A PDF's text, for the form's written questions; empty when it has none to read (a scan)."""
    from pypdf import PdfReader

    try:
        return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages).strip()
    except Exception:  # noqa: BLE001  An unreadable PDF is still sent: only its text for the questions is missing.
        return ""


def folder_name(number: int, company: str, title: str) -> str:
    """A folder name for a job that Windows accepts: its place in the list, the company and the title."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", f"{number:03d} {company} - {title}")
    return re.sub(r"\s+", " ", name).strip().rstrip(". ")[:90]


def tailored_folder(out: Path, number: int, job: Job) -> Path:
    """The job's tailored folder in `out`: the one made before for it under any number (the CSV may have changed order since),
    the newest when there are several, else a new name with its place in the list now."""
    named = out / folder_name(number, job.company, job.title)
    if named.is_dir() or not out.is_dir():
        return named
    rest = named.name[4:]
    before = [each for each in out.iterdir() if each.is_dir() and re.fullmatch(r"\d{3}", each.name[:3]) and each.name[4:] == rest]
    return max(before, key=lambda each: each.stat().st_mtime) if before else named


def seconds(took: float) -> str:
    return f"{took:.0f}s" if took < 90 else f"{took / 60:.1f} min"


def since(started: float) -> str:
    return seconds(time.monotonic() - started)


def saved_score(folder: Path) -> str:
    """The match of a job tailored before, "12/20", from its changes.md; empty when it has none."""
    try:
        found = MATCH_LINE.search((folder / "changes.md").read_text(encoding="utf-8-sig"))
    except OSError:
        return ""
    return f"{found.group(1)}/{found.group(2)}" if found else ""


class Report(Protocol):
    """Where the work tells how it goes: the terminal's lines, or the screen's table and log."""

    def line(self, number: int | None, text: str) -> None:
        """A line about job `number` (its place in the CSV), or about the whole run when None."""

    def state(self, number: int, status: str, score: str | None = None) -> None:
        """Where job `number` is now, in a few words; and its match, when known."""


class Printed:
    """The terminal's report: each line under its job's name, the name said once."""

    def __init__(self, jobs: list[Job]) -> None:
        self.jobs = jobs
        self.named: set[int] = set()

    def line(self, number: int | None, text: str) -> None:
        if number is None:
            click.echo(text)
            return
        if number not in self.named:
            self.named.add(number)
            job = self.jobs[number - 1]
            click.echo(f"[{number}/{len(self.jobs)}] {job.title} at {job.company}")
        click.echo(f"  [{number}] {text}")

    def state(self, number: int, status: str, score: str | None = None) -> None:
        pass


@dataclass
class Ready:
    """A job made ready to apply to: its tailored resume, or why it is not to be applied to."""

    file: Path | None = None  # the PDF to upload
    text: str = ""  # the tailored resume as text, for the form's questions
    skip: str = ""  # why it is skipped: "closed", "tailoring failed", "stopped"


def slot_profile(source: Path, slot: int, fresh: bool = True) -> Path:
    """The browser profile for parallel slot `slot`: the person's own for the first, a fresh copy for the others, so each
    browser has the mailbox signed in and the sites' sign-ins, and none waits for another's lock. With `fresh` False, a copy
    made before is used again (a batch of one-page forms needs no new sign-in): some 200 MB not copied for each window."""
    if slot == 0:
        return source
    copy = source.parent / f"{source.name}-slot{slot}"
    if not fresh and copy.is_dir() and any(copy.iterdir()):
        return copy
    shutil.rmtree(copy, ignore_errors=True)
    if source.is_dir():
        try:
            shutil.copytree(source, copy, ignore=shutil.ignore_patterns(*NOT_COPIED), dirs_exist_ok=True)
        except OSError:
            shutil.rmtree(copy, ignore_errors=True)
            raise
    else:
        copy.mkdir(parents=True)
    return copy


async def browser_slots(session: Any, count: int, say: Callable[[str], None]) -> int:
    """Finish the first browser download before starting multiple browser processes."""
    if count < 2 or session.engine_here():
        return count
    session.bring_engine()
    await session.engine_coming(lambda line: say(line) if line else None)
    if session.engine_here():
        return count
    say("The browser download could not finish in the background. Only one window will start to retry it.")
    return 1


def outcome_words(status: str, reason: str, summary: str, dry: bool) -> str:
    """What came of an application, for its row: short, with why when it was not sent."""
    if status == "submitted":
        return "✓ Sent"
    if status == "unconfirmed":
        return "✓ Sent (not confirmed)"
    if dry and status == "blocked" and summary.startswith("Dry run"):
        return "✓ Ready (dry run)"
    why = why_not_sent(reason) or (summary.splitlines()[0][:80] if summary else "")
    return f"✗ {status}" + (f": {why}" if why else "")


class Runner:
    """The work on the CSV's jobs: tailoring, and applying. It says how it goes to its Report, and stops between jobs when
    `stop` is set."""

    def __init__(
        self, project: Path, session: Any, resume: Path, jobs: list[Job], report: Report, *, tailor_only: bool = False,
        retry: bool = False, fresh: bool = False, discord: Discord | None = None,
    ) -> None:
        self.project = project
        self.session = session
        self.resume = resume
        self.jobs = jobs
        self.report = report
        self.tailor_only = tailor_only
        self.retry = retry
        self.fresh = fresh
        # Where a form that mailed a code or a link asks the person for it; None: the mailbox is read, as AIHawk always did.
        self.discord = discord
        # A Jobright profile's own contact details (name, email, phone, links), used for these jobs in place of the answers'.
        self.contact: dict[str, str] = {}
        self.out = project / "tailored"
        self.tailoring = asyncio.Semaphore(TAILORING)
        self.employer_research = EmployerResearch()
        self.outcomes: Counter[str] = Counter()
        self.stop = False
        # The applying run's jobs: those still waiting their turn, each one's tailoring, the task of each being applied to,
        # those whose send is being clicked (no longer cancellable), and those the person cancelled.
        self.waiting: list[tuple[int, Job]] = []
        self.ready: dict[int, asyncio.Future[Ready]] = {}
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.sending: set[int] = set()
        self.cancelled: set[int] = set()

    def folder(self, number: int, job: Job) -> Path:
        return tailored_folder(self.out, number, job)

    @property
    def as_is(self) -> bool:
        """A resume given as a PDF is sent as it is: never tailored, copied into each job's folder to be uploaded from there."""
        return self.resume.suffix.lower() == ".pdf"

    def tailored_before(self, folder: Path) -> bool:
        """Whether the folder holds a finished tailoring newer than the resume, to be used as it is. One made without the
        posting (it could not be read) is not: the posting is tried again."""
        pdf = folder / self.resume.with_suffix(".pdf").name
        docx = folder / self.resume.name
        changes = folder / "changes.md"
        if self.as_is:
            return not self.fresh and pdf.is_file() and changes.is_file() and pdf.stat().st_mtime >= self.resume.stat().st_mtime
        if self.fresh or not (pdf.is_file() and docx.is_file() and changes.is_file()):
            return False
        notes = self.resume.with_suffix(EXPERIENCE_NOTES_SUFFIX)
        has_notes = tailor_mode() != "strict" and notes.is_file()
        latest_source = max(self.resume.stat().st_mtime, notes.stat().st_mtime if has_notes else 0)
        report = changes.read_text(encoding="utf-8", errors="replace")
        return pdf.stat().st_mtime > latest_source and NO_DESCRIPTION not in report and (EXPERIENCE_NOTES_PRESENT in report) == has_notes

    async def reuse(self, number: int, job: Job, folder: Path) -> Ready:
        say = self.report.line
        say(number, f"{'Ready before' if self.as_is else 'Tailored before'}, reused: tailored\\{folder.name}")
        if not self.tailor_only:
            # The form's written questions are answered from the posting: read again when it was not kept.
            saved = folder / DESCRIPTION_FILE
            description = saved.read_text(encoding="utf-8") if saved.is_file() else job.description.strip() or await describe(job.url)
            self.keep_description(job, folder, description)
        pdf = folder / self.resume.with_suffix(".pdf").name
        if self.as_is:
            self.report.state(number, AS_IS_STATUS)
            return Ready(pdf, pdf_text(pdf))
        self.report.state(number, "Tailored", saved_score(folder))
        docx = folder / self.resume.name
        return Ready(pdf, plain_text(Document(str(docx))))

    def as_it_is(self, number: int, job: Job, folder: Path) -> Ready:
        """The PDF resume made ready for the job untouched: copied into its folder (the browser uploads from tailored\\ only),
        with a changes.md that says nothing was changed."""
        folder.mkdir(parents=True, exist_ok=True)
        pdf = folder / self.resume.name
        shutil.copy2(self.resume, pdf)
        (folder / "changes.md").write_text(
            f"# {job.title} at {job.company}\n\n{job.url}\n\n{AS_IS_NOTE}\n\nResume: {self.resume}\n", encoding="utf-8"
        )
        self.report.line(number, f"Resume sent as it is (not tailored): tailored\\{folder.name}")
        self.report.state(number, AS_IS_STATUS)
        return Ready(pdf, pdf_text(pdf))

    async def research(self, job: Job, description: str) -> dict[str, Any]:
        """Research the target team and load reusable notes on employers in the base resume."""
        if not description or tailor_mode() not in ("research", "product"):
            return {}
        self.report.state(self.number_of(job), "Researching the job and loading employer notes…")
        try:
            technologies, employers = await asyncio.to_thread(research_context, self.resume, description)
            return await company_research(
                self.session.client, self.session.config.research_model, job.company, description, self.session.config.data_dir / "companies",
                title=job.title, technologies=technologies, employers=employers, posting_url=job.url, employer_research=self.employer_research,
            )
        except Exception:  # noqa: BLE001  The tailoring goes on from the posting alone.
            return {}

    async def tailor_with_fallback(self, number: int, job: Job, description: str, folder: Path, found: dict[str, Any]) -> Tailored:
        """The resume tailored by the tailoring model; by the main model when that one fails (down, refused for the account, or
        an answer that is not the JSON asked for). A refused key is not a model's failure: it stops the run as before."""
        config = self.session.config
        models = [config.tailor_model] + ([config.model] if config.model != config.tailor_model else [])
        for index, model in enumerate(models):
            try:
                return await tailor(self.session.client, model, self.resume, description, job.title, job.company, folder, found)
            except (OpenAIError, ValueError) as error:
                if refused(error) or index == len(models) - 1:
                    raise
                self.report.line(number, f"{model} failed ({explain(error) if hasattr(error, 'status_code') else type(error).__name__}): tailoring with {models[-1]}.")
        raise AssertionError("unreachable")

    def number_of(self, job: Job) -> int:
        return next((number for number, each in enumerate(self.jobs, 1) if each.id == job.id), 0)

    def keep_description(self, job: Job, folder: Path, description: str) -> None:
        """The posting's text kept beside its tailored resume, and with the job for the form's written questions."""
        if not description:
            return
        folder.mkdir(parents=True, exist_ok=True)
        (folder / DESCRIPTION_FILE).write_text(description, encoding="utf-8")
        if not self.tailor_only and self.session.store.get(job.id) is not None:
            self.session.store.set_description(job.id, description)

    # -- making a job ready ----------------------------------------------------------------------------------------------------

    async def prepare(self, number: int, job: Job) -> Ready:
        """The job checked, its description read and the resume tailored to it, saying how long each took. What the model
        calls for it cost (research, tailoring) is added to the job's own cost."""
        with suppress(Exception):
            await SPEND.load_prices(self.session.client)
        with for_job(job.id):
            ready = await self._prepare(number, job)
        with suppress(Exception):
            await SPEND.settle(self.session.client)
        return ready

    async def _prepare(self, number: int, job: Job) -> Ready:
        say = self.report.line
        # A job tailored before is used at once: no check of the posting, no wait behind the jobs being tailored.
        if not self.stop and self.tailored_before(folder := self.folder(number, job)):
            return await self.reuse(number, job, folder)
        async with self.tailoring:
            if self.stop:
                self.report.state(number, "Stopped")
                return Ready(skip="stopped")
            started = time.monotonic()
            self.report.state(number, "Checking…")
            if await posting_is_closed(job.url):
                say(number, f"The posting is closed: skipped ({since(started)}).")
                self.report.state(number, "✗ Closed")
                return Ready(skip="closed")
            folder = self.folder(number, job)
            if self.tailored_before(folder):  # tailored by another run while this one waited
                return await self.reuse(number, job, folder)
            if job.description.strip():
                # Given with the job (a Jobright scrape keeps it): the posting is not fetched again.
                description = job.description.strip()
                say(number, "Description: from the job list.")
            else:
                self.report.state(number, "Reading the job…")
                description = await describe(job.url)
                say(number, f"Description: {'read' if description else 'could not be read, the original resume is used'} ({since(started)}).")
            self.keep_description(job, folder, description)
            if self.as_is:
                return self.as_it_is(number, job, folder)
            started = time.monotonic()
            try:
                found = await self.research(job, description)
                rewrite_started = time.monotonic()
                self.report.state(number, "Tailoring…")
                result = await self.tailor_with_fallback(number, job, description, folder, found)
                rewrite_seconds = time.monotonic() - rewrite_started - result.pdf_seconds
            except Exception as error:
                if refused(error):
                    raise
                why = explain(error) if hasattr(error, "status_code") else str(error)
                say(number, f"Tailoring failed ({why}): skipped.")
                self.report.state(number, "✗ Tailoring failed")
                return Ready(skip="tailoring failed")
            write_changes(folder / "changes.md", job.title, job.company, job.url, bool(description), result)
            score = f"{match_score(result.requirements, result.text)}/{len(result.requirements)}" if result.requirements else ""
            edits = (len(result.changed) + len(result.summaries) + len(result.titles) + len(result.skills)
                     + len(result.headlines) + len(result.role_stacks))
            say(number, f"Research {seconds(rewrite_started - started)}, rewrite {seconds(rewrite_seconds)}, PDF {seconds(result.pdf_seconds)}.")
            say(number, f"Tailored: {edits} resume edits, PDF made ({since(started)}). Saved in tailored\\{folder.name}")
            self.report.state(number, "Tailored" if description else "Tailored (no description)", score)
            return Ready(result.file, result.text)

    # -- which jobs to try -----------------------------------------------------------------------------------------------------

    def to_try(self, limit: int | None = None) -> list[tuple[int, Job]]:
        """The jobs of this run, each with its place in the CSV."""
        chosen = []
        for number, job in enumerate(self.jobs, 1):
            if self.tailor_only:
                # A job already sent keeps the resume it was sent with: tailoring again would lose the record of it.
                item = self.session.store.get(job.id)
                if item is not None and item.status in SUBMITTED:
                    self.outcomes["already sent, kept"] += 1
                    continue
            else:
                item = self.session.store.get(job.id)
                if item is None:
                    self.report.line(number, "Skipped: it is already in the list under another link.")
                    continue
                if item.status in SUBMITTED:
                    self.outcomes["already sent"] += 1
                    continue
                if item.status != "new" and not self.retry:
                    self.outcomes["tried before"] += 1
                    continue
            chosen.append((number, job))
        return chosen[:limit] if limit is not None else chosen

    # -- tailoring only --------------------------------------------------------------------------------------------------------

    async def tailor_all(self, chosen: list[tuple[int, Job]]) -> None:
        async def one(number: int, job: Job) -> None:
            ready = await self.prepare(number, job)
            self.outcomes[ready.skip or "tailored"] += 1

        await asyncio.gather(*(one(number, job) for number, job in chosen))

    # -- applying --------------------------------------------------------------------------------------------------------------

    async def apply_all(self, chosen: list[tuple[int, Job]], parallel: int) -> None:
        sites = {site_of(job.url) for _, job in chosen}
        if len(sites) < parallel:
            parallel = len(sites)
            if sites:
                window = "window" if parallel == 1 else "windows"
                self.report.line(None, f"Automatic mode opens one application per site host. This queue can use up to {parallel} {window}.")
        for number, _ in chosen:
            self.report.state(number, "Waiting")
        # Every job starts getting ready at once, TAILORING at a time, in the CSV's order: the browsers never wait for the AI.
        ready = {number: asyncio.ensure_future(self.prepare(number, job)) for number, job in chosen}
        self.ready = ready
        waiting = self.waiting = list(chosen)
        busy_sites: set[str] = set()
        picking = asyncio.Lock()
        # Copied in threads, all at once: a copy is some 200 MB, and on the loop it froze everything while it was made.
        copies = await asyncio.gather(
            *(asyncio.to_thread(slot_profile, self.session.config.browser_profile, slot) for slot in range(parallel)), return_exceptions=True,
        )
        profiles: list[Path] = []
        for slot, copy in enumerate(copies, 1):
            if isinstance(copy, BaseException):
                self.report.line(None, f"Window {slot}: could not prepare the browser profile ({copy}).")
            else:
                profiles.append(copy)

        async def next_job() -> tuple[int, Job] | None:
            """The first waiting job whose site has no form open; None when none is left. Waits while every one left is on a
            busy site."""
            while True:
                async with picking:
                    if self.stop or not waiting:
                        return None
                    for at, (number, job) in enumerate(waiting):
                        if site_of(job.url) not in busy_sites:
                            busy_sites.add(site_of(job.url))
                            return waiting.pop(at)
                await asyncio.sleep(1)

        async def one(number: int, job: Job, profile: Path) -> None:
            await self.apply_one(number, job, await ready[number], profile)

        async def worker(profile: Path) -> None:
            while (picked := await next_job()) is not None:
                number, job = picked
                # Its own task, so that this one job can be cancelled (cancel) while the others go on.
                task = self.tasks[number] = asyncio.ensure_future(one(number, job, profile))
                try:
                    await task
                except asyncio.CancelledError:
                    if number not in self.cancelled:
                        raise
                    self.was_cancelled(number, job)
                finally:
                    self.tasks.pop(number, None)
                    busy_sites.discard(site_of(job.url))

        try:
            await asyncio.gather(*(worker(profile) for profile in profiles))
        finally:
            for number, future in ready.items():
                if not future.done():
                    future.cancel()
                    self.report.state(number, "Stopped")
            for number, _ in waiting:
                self.report.state(number, "Stopped")
            # The slots' copies of the profile (about 200 MB each) are made again at the next run: they go now, not to fill the disk.
            for copy in profiles:
                if copy != self.session.config.browser_profile:
                    shutil.rmtree(copy, ignore_errors=True)

    def cancel(self, number: int) -> str:
        """Cancel one job of this run: taken out of the line when it waits, stopped when it is being filled. One whose send is
        being clicked is not cancelled: it may be gone already, and must be recorded as what it is."""
        if number in self.sending:
            return f"Job #{number} is being sent right now: it may be gone already, so it is not cancelled."
        job = self.jobs[number - 1] if 1 <= number <= len(self.jobs) else None
        if job is None:
            return f"There is no job #{number}."
        if (number, job) in self.waiting:
            self.waiting.remove((number, job))
            if (future := self.ready.get(number)) is not None and not future.done():
                future.cancel()
            self.was_cancelled(number, job)
            return f"Job #{number} ({job.company}) is taken out of this run."
        if (task := self.tasks.get(number)) is not None:
            self.cancelled.add(number)
            task.cancel()
            return f"Cancelling job #{number} ({job.company}): its browser closes, nothing is sent."
        return f"Job #{number} is not in this run (it is done, or was never in it)."

    def was_cancelled(self, number: int, job: Job) -> None:
        if os.environ.get(DRY_RUN_ENV):
            self.session.store.set_status(job.id, "new")
        else:
            self.session.store.set_status(job.id, "blocked", "Cancelled by you: nothing was sent.", "cancelled")
        self.report.line(number, "Cancelled: nothing was sent.")
        self.report.state(number, "✗ Cancelled")
        self.outcomes["cancelled"] += 1

    async def apply_one(self, number: int, job: Job, ready: Ready, profile: Path) -> None:
        say = self.report.line
        if ready.skip == "closed":
            self.session.store.set_status(job.id, "blocked", CLOSED_WORDS, "closed")
        if ready.skip:
            self.outcomes[ready.skip] += 1
            return
        item = self.session.store.get(job.id)
        if item is None or item.status in SUBMITTED:
            return
        say(number, "Applying...")
        self.report.state(number, "Applying…")
        started = time.monotonic()

        def note(line: str) -> None:
            # What the application waits for (the browser coming, a code in the mail), and empty when it works again.
            self.report.state(number, f"Waiting: {line}" if line else "Applying…")
            if line:
                say(number, line)

        async def ask(question: str) -> str | None:
            assert self.discord is not None
            say(number, f"Asking on Discord: {question}")
            return await self.discord.ask(
                f"**[{number}] {job.company} - {job.title}**\n{question}\nReply to this message with the code or the link."
            )

        asking = apply_module.ASK.set(ask if self.discord else None)
        sending = apply_module.ON_SEND.set(lambda: self.sending.add(number))
        try:
            outcome = await self.session.apply(item, lambda line: say(number, line), note, ready.file, ready.text, profile, self.contact)
        finally:
            apply_module.ON_SEND.reset(sending)
            apply_module.ASK.reset(asking)
            self.sending.discard(number)
        dry = bool(os.environ.get(DRY_RUN_ENV))
        summary = (outcome.summary or "").strip()
        words = outcome_words(outcome.status, outcome.reason or "", summary, dry)
        took = since(started)
        say(number, f"-> {words} ({took})" + (f"\n     {summary.splitlines()[0][:200]}" if summary and not words.startswith("✓ Ready") else ""))
        self.report.state(number, f"{words} · {took}")
        if dry and outcome.status not in SUBMITTED:
            # A trial is not a try: the real run afterwards applies to this job like to any other.
            self.session.store.set_status(job.id, "new")
        self.outcomes[words.split(":")[0].lstrip("✓✗ ")] += 1
        if outcome.reason in ACCOUNT_CAUSES:
            say(number, "The AI account stopped this application, and would stop the next ones too: stopping here.")
            self.stop = True


def open_session(project: Path, jobs_required: bool = True) -> tuple[Any, Path, list[Job], str]:
    """The AIHawk session, the resume, the CSV's jobs and what makes the PDFs; ConfigError when one of them is missing. Without
    `jobs_required`, no CSV of the person's own gives no jobs: the screen then shows a Jobright run's, or none yet."""
    from aihawk.session import Session  # The browser's packages load here, after --help.

    resume = find_resume(project / "resume")
    jobs = read_jobs_folder(project / "jobs") if jobs_required or own_files(project / "jobs") else []
    maker = pdf_maker()
    if not maker:
        raise ConfigError(
            "Tailored resumes are sent as PDF, and nothing here can make one. Install LibreOffice: winget install TheDocumentFoundation.LibreOffice"
        )
    session = Session(default_home().resolve())
    if session.needs_key():
        session.close()
        raise ConfigError("There is no OrcaRouter key yet. Start AIHawk once with run-app.ps1 and paste it there.")
    return session, resume, jobs, maker


def open_discord(workspace: Path) -> Discord | None:
    """The person's Discord bot, when it was set up (--setup-discord); None otherwise."""
    settings = load_settings(workspace)
    return Discord(*settings) if settings else None


async def connect_discord(workspace: Path) -> None:
    """Asks for the bot's token and the person's user id, says hello to them on Discord, and keeps both once they answer."""
    click.echo(
        "Codes and links that job sites email you will be asked for on Discord, by your own bot.\n"
        "1. discord.com/developers/applications: New Application, then Bot: Reset Token, and copy the token.\n"
        "2. OAuth2 > URL Generator: tick bot, open the link, add the bot to a server of yours (a private one is fine).\n"
        "3. In Discord: Settings > Advanced > Developer Mode on; then right-click your own name > Copy User ID.\n"
    )
    token = click.prompt("Bot token", hide_input=True).strip()
    user_id = click.prompt("Your user ID").strip()
    if not looks_like_user_id(user_id):
        raise ConfigError("A user ID is a long number, like 123456789012345678: Copy User ID gives it.")
    discord = Discord(token, user_id)
    try:
        click.echo("Sending you a message on Discord: answer it there...")
        answer = await discord.ask("AIHawk is connecting to you here. Reply anything (ok) to finish.", wait=180)
    except DiscordError as error:
        raise ConfigError(f"Discord refused: {error}. Check the token, and that the bot is in a server you are in.") from error
    finally:
        await discord.close()
    if answer is None:
        raise ConfigError("No reply came on Discord in 3 minutes: nothing was saved. Run it again.")
    save_settings(workspace, token, user_id)
    click.echo("Connected: forms that email you a code or a link will ask you for it on Discord.")


async def run(project: Path, tailor_only: bool, retry: bool, limit: int | None, parallel: int, fresh: bool) -> int:
    began = time.monotonic()
    session, resume, jobs, maker = open_session(project)
    report = Printed(jobs)
    discord = None if tailor_only else open_discord(session.config.workspace)
    try:
        if discord:
            report.line(None, "Codes and links that sites email you are asked for on Discord.")
        elif not tailor_only and session.mail()[1] not in MAILBOXES:
            report.line(None, "Note: no mailbox is connected, so sites that email a code cannot be finished. Connect it in run-app.ps1: e, then Your mail.")
        report.line(None, f"Resume: {resume.name}. Tailored resumes are saved and sent as PDF, made with {maker}.")
        if os.environ.get(DRY_RUN_ENV):
            report.line(None, "Dry run: forms are filled but nothing is sent.")
        if not tailor_only:
            # Only an application is recorded: making the tailored resumes leaves AIHawk's list of jobs as it was.
            session.store.add_all(jobs)
        runner = Runner(project, session, resume, jobs, report, tailor_only=tailor_only, retry=retry, fresh=fresh, discord=discord)
        chosen = runner.to_try(limit)
        if tailor_only:
            report.line(None, f"Tailoring {len(chosen)} resumes, {TAILORING} at a time.\n")
            await runner.tailor_all(chosen)
        else:
            parallel = await browser_slots(session, min(parallel, len(chosen)), lambda line: report.line(None, line))
            report.line(None, f"Applying to {len(chosen)} jobs, {parallel} at a time.\n")
            await runner.apply_all(chosen, parallel)
        done = ", ".join(f"{count} {status}" for status, count in runner.outcomes.items()) or "nothing to do"
        report.line(None, f"\nDone in {since(began)}: {done}.")
        if not tailor_only:
            report.line(None, f"Every application sent is listed in {session.config.workspace / 'applied.csv'}")
        return 0
    finally:
        if discord:
            await discord.close()
        session.close()


@click.command()
@click.option("--project", type=click.Path(file_okay=False, path_type=Path), default=Path.cwd, help="The folder with jobs/ and resume/.")
@click.option("--ui", is_flag=True, help="Open the screen with the jobs, instead of printing lines.")
@click.option("--tailor-only", is_flag=True, help="Make the tailored resumes, apply to nothing.")
@click.option("--dry-run", is_flag=True, help="Fill each form but send nothing.")
@click.option("--retry", is_flag=True, help="Try again the jobs tried before that were not sent.")
@click.option("--limit", type=int, default=None, help="At most this many jobs this run.")
@click.option("--parallel", type=click.IntRange(1, MOST_PARALLEL), default=8, show_default=True, help="Applications side by side.")
@click.option("--fresh", is_flag=True, help="Tailor again the jobs tailored before.")
@click.option("--setup-discord", is_flag=True, help="Connect your Discord bot, to be asked there for emailed codes and links.")
def main(
    project: Path, ui: bool, tailor_only: bool, dry_run: bool, retry: bool, limit: int | None, parallel: int, fresh: bool, setup_discord: bool,
) -> None:
    """Apply to the jobs in your CSV files, with your resume tailored to each."""
    project = project.resolve()
    if setup_discord:
        asyncio.run(connect_discord(default_home().resolve()))
        return
    if ui:
        from aihawk.csvtui import CsvApp  # The screen's packages load here, after --help.

        CsvApp(project, parallel).run()
        return
    if dry_run:
        os.environ[DRY_RUN_ENV] = "1"
    raise SystemExit(asyncio.run(run(project, tailor_only, retry, limit, parallel, fresh)))


def cli() -> None:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        main()
    except ConfigError as error:
        raise SystemExit(f"aihawk-csv: {error}") from error
