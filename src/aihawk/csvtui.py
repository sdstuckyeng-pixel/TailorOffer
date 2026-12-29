"""The screen of aihawk-csv: the jobs of the CSV in a table, how each one is going, and a log under it.

It is the same work as the lines of `aihawk-csv` (csvrun.Runner), shown as it happens: each job's row says where it is
(tailoring, applying, sent...) and its match with the job, and the log says the details. Keys act on the selected jobs, or on
all of them when none is selected. The key, the answers and the mailbox are set in the AIHawk screen (run-app.ps1).
"""

from __future__ import annotations

import asyncio
import os
import time
import webbrowser
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, ClassVar

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import DataTable, Footer, Static

from aihawk import errors
from aihawk.assistant import Assistant
from aihawk.config import DRY_RUN_ENV, KEY_ENV, KEY_URL, ConfigError
from aihawk.copilot import Copilot
from aihawk.csvjobs import Source, csv_count, job_sources
from aihawk.csvrun import (
    AS_IS_STATUS,
    MAILBOXES,
    MOST_PARALLEL,
    Runner,
    browser_slots,
    open_discord,
    open_session,
    outcome_words,
    pdf_text,
    saved_score,
    since,
    slot_profile,
    tailored_folder,
)
from aihawk.database import Job
from aihawk.front import to_front
from aihawk.jobright import (
    PROFILE_DISCLOSURES,
    PROFILE_FIELDS,
    Found,
    Profile,
    all_companies,
    clean_link,
    keyword_patterns,
    load_profiles,
    platform_of,
    profile_named,
    save_profile,
    scrape,
)
from aihawk.llm import refused
from aihawk.quickfill import QUICK_PLATFORMS, quick_platform
from aihawk.screens import Confirm, PickProfiles, Rows, Said, Settings, TextPrompt, clipped
from aihawk.sheets import Google, SheetsError, csv_rows, remember_sheet, saved_sheets, sheet_id
from aihawk.store import SUBMITTED, write_applied

# Where the Jobright profiles live, in the project: each one's settings and its own browser sign-in.
PROFILES_FOLDER = "jobright-profiles"
# The resumes a profile can have, and what is done with each.
# The screen's lines, kept in the data folder as they are said.
LOG_FILE = "csv-app.log"
# The log file is started afresh past this size, the one before kept as csv-app.old.log.
LOG_MAX_BYTES = 5_000_000
# What one batch window takes: a browser of its own with a form open (some 400 to 800 MB), and the memory kept free for
# the rest of the computer. Windows past what is free made the whole computer swap to disk and slow down.
WINDOW_MB = 600
KEEP_FREE_MB = 1500


def windows_that_fit() -> int:
    """How many batch windows the free memory holds, one at least."""
    import psutil

    free_mb = psutil.virtual_memory().available / 2**20
    return max(1, int((free_mb - KEEP_FREE_MB) // WINDOW_MB))
# How many windows a batch (b) fills at once: each is a browser of its own, some 400-600 MB.
BATCH_WINDOWS = 10
RESUME_KINDS = {".pdf": "PDF: sent as it is, not tailored", ".docx": "Word: tailored to each job"}
# The colour of a row's status, by how it starts.
STATUS_COLOURS = (("✓", "green"), ("✗", "red"), ("Waiting:", "yellow"), ("Applying", "cyan"), ("Tailoring", "cyan"), ("Reading", "cyan"), ("Checking", "cyan"))


def profile_about(profile: Profile) -> str:
    """A profile's row in the j list: its resume, the lowest score it keeps, and the email its jobs are sent with."""
    pdf = " (sent as it is)" if profile.resume.lower().endswith(".pdf") else ""
    keywords = " · keyword filter" if profile.keywords else ""
    return f"resume {Path(profile.resume).name}{pdf} · score {profile.min_score}+ · {profile.contact.get('email') or 'your main email'}{keywords}"


def keyword_prompt(value: str = "") -> TextPrompt:
    def check(expression: str) -> str | None:
        try:
            keyword_patterns(expression)
        except ValueError as error:
            return str(error)
        return None

    return TextPrompt(
        "Required words or phrases in job descriptions (optional)", value=value,
        placeholder='Python, ("Ruby on Rails" OR "Rails")',
        hint="Every comma-separated requirement must match · OR allows alternatives · Enter saves · blank clears · Esc goes back",
        check=check,
    )


def pick(asked: str, choices: list[Any], name: Callable[[Any], str]) -> Any:
    """One of the choices, by its number in the list (from 1) or by its name: the same name, else the first that holds every word."""
    words = asked.strip().lower().lstrip("#")
    if words.isdigit():
        return choices[int(words) - 1] if 1 <= int(words) <= len(choices) else None
    if not words:
        return None
    return next((each for each in choices if name(each).lower() == words), None) or next(
        (each for each in choices if all(word in name(each).lower() for word in words.split())), None)


def source_row(source: Source, shown: bool) -> tuple[str, str]:
    """A list's row in the f picker: its file and job count first (the narrow column), then the scrape it came from and the
    resume it is sent with (the wide one). The person's own CSV files are one row."""
    now = "  ← shown now" if shown else ""
    if source.resume is None or len(source.files) != 1:
        return "My CSV files", f"every CSV file in jobs\\ · resume from resume\\{now}"
    file = source.files[0]
    return f"{file.name} ({source.count})", f"{file.parent.name} · resume {source.resume.name}{now}"


class CsvApp(App[None]):
    TITLE = "AIHawk"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    #top { height: 1; background: $primary; color: $text; }
    #heading { width: 1fr; padding: 0 1; text-style: bold; }
    #count { width: auto; padding: 0 1; }
    #jobs { height: 1fr; }
    #log { height: 9; border-top: solid $primary; padding: 0 1; scrollbar-size-vertical: 1; }
    ModalScreen { align: center middle; background: $background 60%; }
    #dialog { width: 80%; max-width: 100; height: auto; max-height: 85%; padding: 1 2; background: $surface; border: thick $primary; }
    #question { text-style: bold; margin-bottom: 1; }
    #wide { width: 95%; height: auto; max-height: 85%; padding: 1 2; background: $surface; border: thick $primary; }
    #settings { height: auto; max-height: 24; }
    #problem { color: $error; }
    .hint { color: $text-muted; }
    """
    BINDINGS: ClassVar = [
        Binding("o", "open_job", "Open to apply"),
        Binding("b", "batch", "Fill 10 at once"),
        Binding("n", "next_job", "Next job"),
        Binding("z", "mark_closed", "Closed"),
        Binding("s", "mark_sent", "Sent"),
        Binding("w", "close_browser", "Close browser"),
        Binding("space", "toggle", "Select"),
        Binding("t", "tailor", "Tailor"),
        Binding("m", "auto_mode", "Auto mode"),
        # The automatic applying's keys: shown and working only in auto mode (m).
        Binding("d", "dry_run", "Dry run"),
        Binding("a", "apply", "Apply"),
        Binding("k", "cancel_job", "Cancel job"),
        Binding("plus,equals_sign", "parallel(1)", "+/- at once", key_display="+/-"),
        Binding("minus", "parallel(-1)", show=False),
        Binding("r", "retry", "Retry failed"),
        Binding("x", "stop", "Stop"),
        Binding("c", "changes", "Changes"),
        Binding("p", "pdf", "PDF"),
        Binding("l", "open_link", show=False),
        Binding("f", "pick_source", "Job list"),
        Binding("j", "jobright", "Jobright"),
        Binding("g", "to_sheet", "To sheet"),
        Binding("e", "settings", "Settings"),
        Binding("q", "quit", "Quit"),
        Binding("ctrl+c", "quit", show=False, priority=True),
    ]

    def __init__(self, project: Path, parallel: int = 8) -> None:
        super().__init__()
        self.project = project
        self.parallel = parallel
        self.session: Any = None
        self.resume: Path | None = None
        self.jobs: list[Job] = []
        self.runner: Runner | None = None
        self.discord: Any = None
        self.assistant: Any = None
        self.google: Google | None = None
        self.exporting = False
        # Set the moment a run is asked for, before its worker starts: a second request then waits for it instead of replacing it.
        self.busy = False
        self.mode = ""
        # Runs asked for while one was going, started one after another as each ends: (mode, job numbers, or a count of the next
        # jobs not tried, decided when the run starts).
        self.queue: list[tuple[str, list[int], int]] = []
        self.selected: set[int] = set()
        self.statuses: dict[int, str] = {}
        self.scores: dict[int, str] = {}
        self.retry = False
        self.dry = False
        self.widths = (4, 20, 40, 6, 30)
        self.built_for = 0
        # Applying by hand is the default: the person opens a job (o) in the app's browser and the keys there fill it. The
        # automatic applying (d, a) works only once auto mode is on (m).
        self.auto = False
        self.copilot: Any = None
        self.in_browser: int | None = None
        # Jobs opened together wait their turn for the one browser window, each tailored ahead while the one before is open.
        self.lineup: list[int] = []
        self.prepared: dict[int, asyncio.Future[Any]] = {}
        # Jobs opened with the original resume because their tailoring failed: r tailors them again.
        self.untailored: set[int] = set()
        # The list of jobs shown (f switches it) and the resume in resume\, used for the person's own CSV files.
        self.source: Source | None = None
        self.main_resume: Path | None = None
        # A Jobright scrape going (j), its stop asked for (x), and where it is, shown at the top.
        self.scraping = False
        self.scrape_stop = False
        self.scrape_status = ""
        # Batch filling (b): one-page forms filled in several windows at once, each waiting for the person to send it.
        self.batching = False
        self.batch_stop = False
        self.batch_queue: list[int] = []
        # The job each batch window has open: its number, and the window's place and profile folder (Enter brings it in front).
        self.window_of: dict[int, tuple[int, Path]] = {}
        # The shown list's Jobright profile's own contact details (empty: the person's answers are used as they are).
        self.contact: dict[str, str] = {}

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("dry_run", "apply", "cancel_job", "parallel"):
            return self.auto
        if action == "batch":
            return not self.batching
        if action == "close_browser":
            return self.copilot is not None and self.copilot.is_open
        return True

    # -- the screen ----------------------------------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static("AIHawk · CSV jobs", id="heading", markup=False)
            yield Static("", id="count", markup=False)
        yield Rows(id="jobs", cursor_type="row", zebra_stripes=True)
        yield Said(id="log", wrap=True, min_width=1, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).focus()
        self.load()
        if self.session is not None:
            log = self.session.config.data_dir / LOG_FILE
            with suppress(OSError):
                if log.stat().st_size > LOG_MAX_BYTES:
                    log.replace(log.with_name("csv-app.old.log"))

    async def on_unmount(self) -> None:
        if self.copilot is not None:
            await self.copilot.close()
        if self.discord is not None:
            await self.discord.close()
        if self.google is not None:
            await self.google.close()
        if self.session is not None:
            self.session.close()

    def on_resize(self, event: events.Resize) -> None:
        self.build(event.size.width)

    def say(self, text: str) -> None:
        if self.is_running:
            self.query_one(Said).say(text)
        # Every line also goes to a file, so what a run did can be read after (and by whoever helps the person).
        if self.session is not None:
            with suppress(OSError), (self.session.config.data_dir / LOG_FILE).open("a", encoding="utf-8") as log:
                log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}" + chr(10))

    def build(self, width: int | None = None) -> None:
        """The table's columns for the screen's width, and every job's row."""
        width = width or self.size.width
        if not width or width == self.built_for:
            return
        self.built_for = width
        table = self.query_one(DataTable)
        current = table.cursor_row
        table.clear(columns=True)
        status = 34 if width >= 110 else 26
        left = max(width - 4 - 6 - status - 2 * 5 - 2, 20)
        self.widths = (4, left * 2 // 5, left - left * 2 // 5, 6, status)
        for label, size in zip(("#", "Company", "Job title", "Match", "Status"), self.widths, strict=True):
            table.add_column(label, key=label, width=size)
        for number, job in enumerate(self.jobs, 1):
            table.add_row(*self.cells(number, job), key=str(number))
        if self.jobs:
            table.move_cursor(row=min(current, len(self.jobs) - 1))

    def cells(self, number: int, job: Job) -> tuple[Text, ...]:
        mark = "●" if number in self.selected else " "
        status = self.statuses.get(number, "")
        if status.startswith("✓ Sent") and (cost := self.spent(job)):
            status = f"{status}, ${cost:.4f}"
        colour = next((colour for start, colour in STATUS_COLOURS if status.startswith(start)), "")
        return (
            Text(f"{mark}{number}", style="bold green" if number in self.selected else ""),
            clipped(job.company, self.widths[1]),
            clipped(job.title, self.widths[2]),
            Text(self.scores.get(number, "")),
            Text(clipped(status, self.widths[4]).plain, style=colour, no_wrap=True),
        )

    def spent(self, job: Job) -> float:
        """What the model calls for this job cost so far, in dollars: research, tailoring, filling and sending."""
        item = self.session.store.get(job.id) if self.session is not None else None
        return (item.cost or 0.0) if item is not None else 0.0

    def redraw(self, number: int) -> None:
        if not self.is_running or not self.jobs:
            return
        table = self.query_one(DataTable)
        for label, cell in zip(("#", "Company", "Job title", "Match", "Status"), self.cells(number, self.jobs[number - 1]), strict=True):
            try:
                table.update_cell(str(number), label, cell)
            except Exception:  # noqa: BLE001, S112  A row the table is being rebuilt without: it is drawn again then.
                continue

    def show_count(self) -> None:
        if not self.is_running:
            return
        sent = sum(1 for status in self.statuses.values() if status.startswith("✓ Sent"))
        parts = [
            f"{len(self.jobs)} jobs",
            f"{sent} sent",
            f"{len(self.selected)} selected" if self.selected else "",
            f"{self.parallel} at a time",
            "AUTO" if self.auto else "MANUAL",
            f"in browser: #{self.in_browser}" if self.in_browser else "",
            "retrying failed" if self.retry and self.auto else "",
            ("DRY RUN" if self.dry else "APPLYING") if self.runner and self.mode != "tailoring" else "TAILORING" if self.runner else "",
            self.scrape_status,
        ]
        self.query_one("#count", Static).update(" · ".join(part for part in parts if part))

    # -- the Report the runner tells ---------------------------------------------------------------------------------------------

    def line(self, number: int | None, text: str) -> None:
        self.say(text if number is None else f"[{number}] {text}")

    def state(self, number: int, status: str, score: str | None = None) -> None:
        self.statuses[number] = status
        if score is not None:
            self.scores[number] = score
        self.redraw(number)
        self.show_count()

    # -- starting ---------------------------------------------------------------------------------------------------------------

    @work(exclusive=True, group="load")
    async def load(self) -> None:
        try:
            self.session, self.resume, _jobs, maker = open_session(self.project, jobs_required=False)
        except ConfigError as error:
            self.say(f"{error}")
            return
        self.main_resume = self.resume
        sources = job_sources(self.project / "jobs")
        if sources:
            self.use_source(sources[0])
        else:
            self.say("No jobs yet: put a CSV in jobs\\, or press j to scrape Jobright.")
        self.say(f"Tailored resumes are made as PDF with {maker}. f switches the job list ({len(sources)} lists).")
        self.discord = open_discord(self.session.config.workspace)
        if self.discord is not None:
            self.assistant = Assistant(self.session.client, self.session.config.model, self)
            self.discord.listen(self.assistant.answer)
            self.say("Discord is connected: write to the bot to check or steer the app; emailed codes are asked for there.")
            self.tell("AIHawk is open. Write to me here to check how it is going, start or stop a run, or ask about a job.")
        elif self.session.mail()[1] not in MAILBOXES:
            self.say("No mailbox is connected: sites that email a code cannot be finished. Connect it in run-app.ps1: e, then Your mail.")
        self.copilot = Copilot(self.session, self.project / "tailored", self.say, self.mark_applied, self.next_in_line)
        self.copilot.contact = self.contact
        self.say(
            "o opens the job in the browser. Use the toolbar to upload the resume, fill a field or fill the page (Alt+D, Alt+F, Alt+A). "
            "Alt+S marks it applied, Alt+N goes to the next selected job. You send it yourself. t tailors ahead · r tailors failed ones again · "
            "e settings (API key) · m turns on auto-apply (off)."
        )

    def use_source(self, source: Source) -> None:
        """The screen shows this list of jobs, tailored from its resume (a Jobright profile's own, else the one in resume\\)."""
        resume = source.resume if source.resume is not None and source.resume.is_file() else self.main_resume
        if source.resume is not None and resume is self.main_resume:
            self.say(f"The resume {source.resume} is missing: {self.main_resume.name} is used for this list.")
        # A Jobright profile's list is sent with that profile's own name, email, phone and links where it has them.
        profile = profile_named(self.project / PROFILES_FOLDER, source.profile) if source.profile else None
        keywords = profile.keywords if profile else ""
        self.source, self.resume, self.jobs = source, resume, source.read(keywords=keywords)
        self.contact = dict(profile.contact) if profile else {}
        if self.copilot is not None:
            self.copilot.contact = self.contact
        self.statuses, self.scores, self.selected, self.lineup, self.untailored = {}, {}, set(), [], set()
        self.prepared = {}
        self.session.store.add_all(self.jobs)
        for number, job in enumerate(self.jobs, 1):
            item = self.session.store.get(job.id)
            folder = tailored_folder(self.project / "tailored", number, job)
            if item is not None and item.status != "new":
                self.statuses[number] = outcome_words(item.status, "", item.note or "", dry=False)
            elif self.as_is and (folder / self.resume.name).is_file():
                self.statuses[number] = AS_IS_STATUS
            elif not self.as_is and (folder / "changes.md").is_file():
                self.statuses[number] = "Tailored"
            if not self.as_is and (folder / "changes.md").is_file():
                self.scores[number] = saved_score(folder)
        self.query_one("#heading", Static).update(f"AIHawk · {source.label} · {self.resume.name}{' (not tailored)' if self.as_is else ''}")
        self.built_for = 0
        self.build()
        self.show_count()
        how = f"sent as it is (a PDF, not tailored): {self.resume.name}" if self.as_is else f"tailored from {self.resume.name}"
        qualifier = " matching the profile keywords" if keywords else ""
        self.say(f"{len(self.jobs)} jobs{qualifier}: {source.label}, {how}.")

    @property
    def as_is(self) -> bool:
        """This list's resume is a PDF: sent as it is, never tailored."""
        return self.resume is not None and self.resume.suffix.lower() == ".pdf"

    @work(exclusive=True, group="settings")
    async def action_pick_source(self) -> None:
        if self.session is None:
            self.say("Not ready: see the lines above.")
            return
        if self.busy:
            self.say("A run is going: x stops it before the list changes.")
            return
        if self.batching:
            # The batch's windows take their jobs from this list by number: it changes once they are done.
            self.say("A batch of forms is open: finish it, or stop it (x), before the list changes.")
            return
        sources = job_sources(self.project / "jobs")
        if not sources:
            self.say("No jobs yet: put a CSV in jobs\\, or press j to scrape Jobright.")
            return
        rows = [(str(at), *source_row(source, source == self.source)) for at, source in enumerate(sources)]
        choice = await self.push_screen_wait(Settings(rows, "Which jobs to show: the file, then whose scrape and which resume"))
        if choice is not None:
            self.use_source(sources[int(choice)])

    # -- Google Sheets ----------------------------------------------------------------------------------------------------------------

    def export_files(self) -> list[tuple[Path, str]]:
        """Every CSV file g can send, each with its row in the list: the newest Jobright runs' files, then the person's own."""
        own = self.project / "jobs"
        found: list[tuple[Path, str]] = []
        for source in job_sources(own):
            for path in source.files:
                found.append((path, f"jobs\\{path.name}" if path.parent == own else source.label))
        mine = [each for each in found if each[0].parent == own]
        return [each for each in found if each[0].parent != own] + mine

    def google_now(self) -> Google:
        if self.google is None:
            self.google = Google(self.session.config.workspace)
        return self.google

    @work(exclusive=True, group="sheet")
    async def action_to_sheet(self) -> None:
        """g: a CSV file's rows added at the bottom of a tab of a Google Sheet: the file, the sheet, then the tab."""
        if self.session is None:
            self.say("Not ready: see the lines above.")
            return
        if self.exporting:
            self.say("Rows are being added to a sheet already: wait for it.")
            return
        files = self.export_files()
        if not files:
            self.say("No CSV file yet: press j to scrape Jobright, or put one in jobs\\.")
            return
        # The file first (onepage.csv, fill.csv, other.csv, with its rows), in the narrow column; the run it is of beside it.
        own = self.project / "jobs"
        rows = [
            (str(at), f"{path.name} ({csv_count(path)})", "my CSV file in jobs\\" if path.parent == own else path.parent.name)
            for at, (path, _label) in enumerate(files)
        ]
        choice = await self.push_screen_wait(Settings(rows, "To a Google Sheet: which CSV file?"))
        if choice is None:
            return
        path = files[int(choice)][0]
        sheets = saved_sheets(self.session.config.data_dir)
        rows = [(str(at), each["title"], "used before") for at, each in enumerate(sheets)]
        rows.append(("new", "Another sheet…", "paste its link"))
        choice = await self.push_screen_wait(Settings(rows, f"{path.name}: to which Google Sheet?"))
        if choice is None:
            return
        if choice == "new":
            link = await self.push_screen_wait(TextPrompt(
                "The Google Sheet's link (from the browser's address bar)", placeholder="https://docs.google.com/spreadsheets/d/…",
                check=lambda text: None if sheet_id(text) else "That is not a Google Sheets link: copy it from the address bar."))
            if not link:
                return
            sid = str(sheet_id(link))
        else:
            sid = sheets[int(choice)]["id"]
        google = self.google_now()
        if not google.signed_in and google.client_file.is_file():
            self.say("Sign in to Google in your browser (the account that can edit the sheet): it opened a sign-in page.")
        try:
            title, tabs = await google.sheet(sid)
        except SheetsError as error:
            self.say(str(error))
            return
        remember_sheet(self.session.config.data_dir, sid, title)
        if len(tabs) > 1:
            choice = await self.push_screen_wait(Settings([(str(at), tab, "") for at, tab in enumerate(tabs)], f"{title}: which tab?"))
            if choice is None:
                return
            tab = tabs[int(choice)]
        else:
            tab = tabs[0] if tabs else "Sheet1"
        self.say(await self.send_to_sheet(path, sid, title, tab))

    async def send_to_sheet(self, path: Path, sid: str, title: str, tab: str, *, may_sign_in: bool = True) -> str:
        """The file's rows at the bottom of the tab; what came of it, in words."""
        self.exporting = True
        try:
            rows = csv_rows(path)
            added = await self.google_now().append(sid, tab, rows, may_sign_in=may_sign_in)
        except (SheetsError, OSError) as error:
            return f"Nothing added to {title} › {tab}: {error}"
        finally:
            self.exporting = False
        if not added:
            return f"{path.name} has no rows: nothing added to {title} › {tab}."
        return f"Added {added} rows of {path.parent.name}\\{path.name} to the bottom of {title} › {tab}."

    # -- Jobright -------------------------------------------------------------------------------------------------------------------

    @work(exclusive=True, group="jobright")
    async def action_jobright(self) -> None:
        """j: which Jobright profiles to scrape (several tick together, or a new one), then the scrapes, all at once, shown
        here as they go."""
        if self.session is None:
            self.say("Not ready: see the lines above.")
            return
        if self.scraping:
            self.say("A Jobright scrape is going: x stops it.")
            return
        root = self.project / PROFILES_FOLDER
        while True:
            profiles = load_profiles(root)
            rows = [(str(at), each.name, profile_about(each)) for at, each in enumerate(profiles)]
            rows.append((PickProfiles.NEW, "New profile…", "a Jobright login of its own, with its own resume"))
            choice = await self.push_screen_wait(PickProfiles(rows, "Scrape Jobright: which profiles?"))
            if not choice:
                return
            if not choice[0].startswith(PickProfiles.EDIT):
                break
            await self.edit_contact(root, profiles[int(choice[0].removeprefix(PickProfiles.EDIT))])
        if choice == [PickProfiles.NEW]:
            made = await self.new_profile(root, profiles)
            chosen = [made] if made is not None else []
        else:
            chosen = [profiles[int(key)] for key in choice]
        if chosen:
            await self.run_scrapes(chosen, root)

    async def edit_contact(self, root: Path, profile: Profile) -> None:
        """Edit profile keywords and application answers."""
        main = self.session.store.answers()
        while True:
            rows = [
                (key, label, profile.contact.get(key) or f"(your main answer: {main.get(key) or 'none'})")
                for key, label in PROFILE_FIELDS
            ]
            rows.append(("keywords", "Required job keywords", profile.keywords or "Any description"))
            key = await self.push_screen_wait(Settings(rows, f"{profile.name} profile settings"))
            if key is None:
                return
            if key == "keywords":
                keywords = await self.push_screen_wait(keyword_prompt(profile.keywords))
                if keywords is None or keywords == profile.keywords:
                    continue
                active = self.source is not None and self.source.profile == profile.name
                if active and (self.busy or self.batching or (self.copilot is not None and self.copilot.is_open)
                               or any(not item.done() for item in self.prepared.values())):
                    self.say("Finish or stop this profile's active run before changing its job keywords.")
                    return
                profile.keywords = keywords
                save_profile(root, profile)
                self.say(f"{profile.name} job keyword filter {'saved' if keywords else 'cleared'}.")
                if active and self.source is not None:
                    self.use_source(self.source)
                continue
            label = dict(PROFILE_FIELDS)[key]
            question = f"{profile.name}: {label}"
            value = "custom"
            if key in PROFILE_DISCLOSURES:
                _, choices = PROFILE_DISCLOSURES[key]
                options = [("", "Use main answer", main.get(key) or "No answer saved")]
                options += [(choice, "", choice) for choice in (*choices, "Prefer not to answer")]
                options.append(("custom", "Other answer…", "Enter the wording from an application"))
                value = await self.push_screen_wait(Settings(options, question))
            if value == "custom":
                value = await self.push_screen_wait(TextPrompt(
                    question, value=profile.contact.get(key, ""), hint="Enter saves · empty uses your main answer · Esc goes back",
                ))  # fmt: skip
            if value is None:
                continue
            if value.strip():
                profile.contact[key] = value.strip()
            else:
                profile.contact.pop(key, None)
            save_profile(root, profile)
            if key in PROFILE_DISCLOSURES:
                self.say(f"{question} {'saved' if value.strip() else 'uses your main answer'}.")
            else:
                self.say(f"{question} {'set to ' + value.strip() if value.strip() else 'goes back to your main answer'}.")
            if self.source is not None and self.source.profile == profile.name:
                self.contact = dict(profile.contact)
                if self.copilot is not None:
                    self.copilot.contact = self.contact

    async def new_profile(self, root: Path, profiles: list[Profile]) -> Profile | None:
        names = {each.name.casefold() for each in profiles}

        def name_problem(answer: str) -> str | None:
            if not answer:
                return "Give it a name, such as Data Engineer."
            return "There is a profile with that name already." if answer.casefold() in names else None

        name = await self.push_screen_wait(TextPrompt("Name the profile (one Jobright login)", placeholder="Data Engineer", check=name_problem))
        if not name:
            return None

        resume = await self.pick_resume(name)
        if not resume:
            return None

        def score_problem(answer: str) -> str | None:
            return None if answer.isdigit() and 0 <= int(answer) <= 100 else "A whole number from 0 to 100."

        score = await self.push_screen_wait(TextPrompt("The lowest Jobright match score worth saving", value="10", check=score_problem))
        if score is None:
            return None
        keywords = await self.push_screen_wait(keyword_prompt())
        if keywords is None:
            return None
        profile = Profile(name, str(Path(resume.strip().strip('"')).resolve()), int(score), keywords=keywords)
        save_profile(root, profile)
        self.say(f"Profile {name} made. Its browser opens on Jobright: sign in there once, it is remembered.")
        return profile

    async def pick_resume(self, name: str) -> str | None:
        """The resume a new profile's jobs are sent with, chosen from the files in resume\\ or given by its path. A PDF is
        sent as it is; a Word file (.docx) is tailored to each job."""
        folder = self.project / "resume"
        files = sorted(
            (path for path in folder.glob("*") if path.suffix.lower() in RESUME_KINDS and not path.name.startswith("~$")),
            key=lambda path: (path.suffix.lower() != ".pdf", path.name.lower()),
        ) if folder.is_dir() else []
        rows = [(str(at), path.name, RESUME_KINDS[path.suffix.lower()]) for at, path in enumerate(files)]
        rows.append(("other", "Another file…", "type the full path of a .pdf or .docx anywhere on this PC"))
        choice = await self.push_screen_wait(Settings(rows, f"The resume {name}'s jobs are sent with"))
        if choice is None:
            return None
        if choice != "other":
            return str(files[int(choice)])

        def resume_problem(answer: str) -> str | None:
            path = Path(answer.strip().strip('"'))
            if not path.is_file():
                return "No file there: give the full path of a .pdf or .docx resume."
            return None if path.suffix.lower() in RESUME_KINDS else "The resume must be a PDF (sent as it is) or a .docx (tailored)."

        return await self.push_screen_wait(
            TextPrompt(f"The resume {name}'s jobs are sent with (.pdf as it is, .docx tailored)", value=str(folder) + "\\", check=resume_problem,
                       hint="Enter · Esc goes back")
        )

    def known_links(self) -> set[str]:
        """Every job link AIHawk has, in every list and in what was sent, cleaned the way a scrape cleans its own."""
        links = {clean_link(item.job.url) for item in self.session.store.all()}
        for source in job_sources(self.project / "jobs"):
            links.update(clean_link(job.url) for job in source.read())
        return links

    async def run_scrapes(self, profiles: list[Profile], root: Path, most: int = 0) -> None:
        """The profiles' scrapes, all at once, each in its own hidden browser. One at a time may open a window to sign in,
        so it is clear whose login it is. A posting saved by one is not saved again by another: one link, one application, and a company saved by one
        (now or in an earlier run) is not saved again by another. `most`: each profile stops once it saved that many (0: no limit)."""
        names = ", ".join(profile.name for profile in profiles)
        self.scraping, self.scrape_stop = True, False
        progress = {profile.name: "opening…" for profile in profiles}
        self.refresh_bindings()

        def show() -> None:
            self.scrape_status = "Jobright " + " · ".join(f"{name} {now}" for name, now in progress.items())
            self.show_count()

        show()
        limit = f", up to {most} jobs each" if most and len(profiles) > 1 else f", up to {most} jobs" if most else ""
        self.say(f"Scraping Jobright with {names}{' together' if len(profiles) > 1 else ''}{limit}. x stops it; what was found is kept.")
        known = self.known_links()
        taken = all_companies(root)  # every profile's companies: one company is saved once, by whichever profile finds it first
        turn = asyncio.Lock()
        try:
            await asyncio.gather(*(self.run_scrape(profile, root, known, taken, turn, progress, show, several=len(profiles) > 1, most=most)
                                   for profile in profiles))
        finally:
            self.scraping, self.scrape_status = False, ""
            self.refresh_bindings()
            self.show_count()

    async def run_scrape(
        self, profile: Profile, root: Path, known: set[str], taken: set[str], turn: asyncio.Lock, progress: dict[str, str], show: Any, *, several: bool,
        most: int = 0,
    ) -> None:
        asked_to_sign_in = False
        saved = 0
        tag = f"[Jobright {profile.name}]" if several else "[Jobright]"

        def status(text: str) -> None:
            nonlocal asked_to_sign_in
            if text.startswith("Sign in"):
                if not asked_to_sign_in:
                    self.say(text)
                asked_to_sign_in = True
                progress[profile.name] = "waiting for you to sign in"
            elif several:
                progress[profile.name] = f"{saved} saved"
            else:
                progress[profile.name] = text.removeprefix(f"Scraping {profile.name}: ")
            show()

        def added(job: Found) -> None:
            nonlocal saved
            saved += 1
            self.say(f"{tag} {job.company} · {job.title} · {job.platform} · score {job.score}")

        try:
            output, tally = await scrape(
                profile, root, self.project / "jobs", known, self.session.config.data_dir / "jobright-browser",
                status=status, added=added, stopped=lambda: self.scrape_stop or bool(most and saved >= most), sign_in_turn=turn,
                companies=taken,
            )
            if output is None:
                progress[profile.name] = "not signed in"
                self.say(f"The Jobright scrape of {profile.name} ended before you signed in: nothing was saved.")
            else:
                progress[profile.name] = f"done, {tally.saved} saved"
                place = output.folder.relative_to(self.project)
                self.say(f"Jobright {profile.name} done: {tally.words()}. By platform: {output.summary()}. Saved in {place}: f shows them.")
                self.tell(f"Jobright scrape done ({profile.name}): {tally.saved} jobs. By platform: {output.summary()}.")
        except Exception as error:  # noqa: BLE001  Said on the screen, which stays open; the other profiles go on.
            progress[profile.name] = "stopped"
            self.say(f"The Jobright scrape of {profile.name} stopped: {errors.explained(error, '')}")
        show()

    # -- the work -----------------------------------------------------------------------------------------------------------------

    def ready(self) -> bool:
        if self.session is None:
            self.say("Not ready: see the lines above.")
            return False
        if self.busy:
            self.say("Already working: x stops it first.")
            return False
        return True

    def launch(self, tailor_only: bool, dry: bool, fresh: bool = False) -> None:
        self.busy = True
        self.mode = "tailoring" if tailor_only else "dry run" if dry else "applying for real"
        self.run_jobs(tailor_only, dry, fresh)

    def action_tailor(self) -> None:
        if self.ready():
            self.launch(tailor_only=True, dry=False)

    def auto_blocked(self) -> str:
        """Why the automatic applying cannot start now; empty when it can."""
        if not self.auto:
            return "Auto-apply is off: the app is in manual mode. Turn it on with m on the AIHawk screen."
        if self.copilot is not None and self.copilot.is_open:
            return "The browser is open for applying by hand: close it first (w on the AIHawk screen)."
        if self.batching:
            return "A batch of forms is open: send or skip them first, or stop it (x)."
        return ""

    def action_auto_mode(self) -> None:
        self.auto = not self.auto
        self.say("Auto mode on: d fills forms without sending, a applies by itself." if self.auto else "Manual mode: o opens a job to apply by hand.")
        self.refresh_bindings()
        self.show_count()

    def action_dry_run(self) -> None:
        if why := self.auto_blocked():
            self.say(why)
        elif self.ready():
            self.launch(tailor_only=False, dry=True)

    def action_apply(self) -> None:
        if why := self.auto_blocked():
            self.say(why)
            return
        if not self.ready():
            return
        how_many = len(self.selected) if self.selected else "all the"
        question = f"Apply for real to {how_many} jobs not sent yet, {self.parallel} at a time?"

        def answered(yes: bool | None) -> None:
            if yes and self.ready():
                self.launch(tailor_only=False, dry=False)

        self.push_screen(Confirm(question, "Each form is filled and sent · Enter applies · Esc goes back"), answered)

    @work(exclusive=True, group="run")
    async def run_jobs(self, tailor_only: bool, dry: bool, fresh: bool = False) -> None:
        began = time.monotonic()
        self.dry = dry
        if dry:
            os.environ[DRY_RUN_ENV] = "1"
        else:
            os.environ.pop(DRY_RUN_ENV, None)
        runner = Runner(self.project, self.session, self.resume, self.jobs, self, tailor_only=tailor_only, retry=self.retry, fresh=fresh, discord=self.discord)
        runner.contact = self.contact
        self.runner = runner
        self.show_count()
        try:
            chosen = [(number, job) for number, job in runner.to_try() if not self.selected or number in self.selected]
            if not chosen:
                self.say("Nothing to do: every job chosen is sent, or was tried (r retries the failed ones).")
                return
            if tailor_only:
                self.say(f"Making {len(chosen)} jobs ready: {self.resume.name} is a PDF, sent as it is (not tailored)." if self.as_is
                         else f"Tailoring {len(chosen)} resumes, 8 at a time.")
                await runner.tailor_all(chosen)
            else:
                parallel = await browser_slots(self.session, min(self.parallel, len(chosen)), self.say)
                self.say(f"{'Dry run: filling' if dry else 'Applying to'} {len(chosen)} jobs, {parallel} at a time.")
                await runner.apply_all(chosen, parallel)
            done = ", ".join(f"{count} {status}" for status, count in runner.outcomes.items()) or "nothing"
            self.say(f"Done in {since(began)}: {done}.")
            self.tell(f"The {self.mode} run is done ({since(began)}): {done}.")
        except Exception as error:  # noqa: BLE001  Said on the screen, which stays open.
            self.say(errors.explained(error, ""))
            self.key_refused(error)
            self.tell(f"The {self.mode} run stopped: {errors.explained(error, '')}")
        finally:
            os.environ.pop(DRY_RUN_ENV, None)
            self.runner = None
            self.dry = False
            self.busy = False
            self.show_count()
            if self.queue:
                self.call_later(self.next_in_queue)

    def next_in_queue(self) -> None:
        """The first run of the queue, started now that the one before it ended."""
        if self.busy or not self.queue:
            return
        mode, numbers, count = self.queue.pop(0)
        numbers = numbers or self.next_numbers(count)
        if not numbers:
            self.tell("The queued run has no job left to do: every job is sent or was tried.")
            self.next_in_queue()
            return
        self.selected = set(numbers)
        self.built_for = 0
        self.build()
        self.launch(tailor_only=mode == "tailor", dry=mode == "dry_run", fresh=mode == "tailor")
        self.say(f"Queued run started: {self.mode}, jobs {sorted(numbers)}.")
        self.tell(f"Starting the queued run: {self.mode}, jobs {sorted(numbers)}.")

    def next_numbers(self, count: int) -> list[int]:
        """The next `count` jobs in the CSV's order that are not sent and not tried (failed ones too, when retrying)."""
        found = []
        for number, job in enumerate(self.jobs, 1):
            item = self.session.store.get(job.id)
            if item is None or item.status in SUBMITTED or (item.status != "new" and not self.retry):
                continue
            found.append(number)
            if len(found) >= count:
                break
        return found

    def tell(self, text: str) -> None:
        """A message to the person on Discord, when it is connected; nothing is waited for."""
        if self.discord is not None:
            task = asyncio.create_task(self.discord.say(text))
            task.add_done_callback(lambda done: done.exception())

    def action_cancel_job(self) -> None:
        if (here := self.current()) is None:
            return
        self.say(self.cancel_job(here[0]))

    def cancel_job(self, number: int) -> str:
        if self.runner is None:
            return "Nothing is running."
        return self.runner.cancel(number)

    def clear_queue(self) -> str:
        if not self.queue:
            return "The queue is empty."
        count = len(self.queue)
        self.queue.clear()
        return f"Cleared {count} queued run{'s' if count > 1 else ''}."

    def action_stop(self) -> None:
        if self.batching and not self.batch_stop:
            self.batch_stop = True
            self.say("Stopping the batch: no new form is opened; the windows close once their forms are sent or skipped (Alt+N).")
            if self.runner is None and not self.scraping:
                return
        if self.scraping and not self.scrape_stop:
            self.scrape_stop = True
            self.say("Stopping the Jobright scrape: what was found is kept.")
            if self.runner is None:
                return
        if self.runner is None:
            self.say("Nothing is running.")
            return
        self.runner.stop = True
        self.say("Stopping: the applications under way finish, no new one starts.")

    # -- what the assistant on Discord sees and does (assistant.Controller) ------------------------------------------------------

    @staticmethod
    def kind_of(status: str) -> str:
        if status.startswith("✓ Sent"):
            return "sent"
        if status.startswith("✗"):
            return "failed"
        if status.startswith(("Applying", "Waiting:", "Checking", "Reading", "Tailoring…")):
            return "running"
        if status == "Waiting":
            return "waiting"
        return "not_tried"

    def row_words(self, number: int) -> str:
        job = self.jobs[number - 1]
        score = self.scores.get(number)
        return f"#{number} {job.company} - {job.title}: {self.statuses.get(number) or 'not tried'}" + (f" (match {score})" if score else "")

    def status(self) -> str:
        if self.session is None:
            return "The app is not ready: it could not load the jobs or the settings."
        kinds = [self.kind_of(self.statuses.get(number, "")) for number in range(1, len(self.jobs) + 1)]
        running = [self.row_words(number) for number, kind in enumerate(kinds, 1) if kind == "running"]
        lines = [
            f"Mode: {'auto-apply' if self.auto else 'manual (the person applies in the browser with the keys)'}."
            + (f" Open in the browser now: {self.row_words(self.in_browser)}." if self.in_browser else "")
            + (f" Next in line: {', '.join(f'#{n}' for n in self.lineup)}." if self.lineup else ""),
            f"A {self.mode} run is going." if self.busy else "Nothing is running.",
            (
                f"{len(self.jobs)} jobs: {kinds.count('sent')} sent, {kinds.count('failed')} failed, {kinds.count('running')} in progress, "
                f"{kinds.count('waiting')} waiting in this run, {kinds.count('not_tried')} not tried."
            ),
            f"Next run: {self.parallel} at a time, failed ones {'retried' if self.retry else 'left as they are'}"
            + (f", only jobs {sorted(self.selected)}." if self.selected else ", all jobs."),
        ]
        if running:
            lines += ["In progress now:", *running]
        for place, (mode, numbers, count) in enumerate(self.queue, 1):
            which = f"jobs {sorted(numbers)}" if numbers else f"the next {count} jobs not tried" if count else "every job not sent yet"
            lines.append(f"Queued {place}: {mode}, {which}.")
        return "\n".join(lines)

    def list_jobs(self, kind: str) -> str:
        if self.session is None:
            return "The app is not ready."
        rows = [self.row_words(number) for number in range(1, len(self.jobs) + 1) if kind == "all" or self.kind_of(self.statuses.get(number, "")) == kind]
        if not rows:
            return f"No {kind.replace('_', ' ')} jobs."
        shown = rows[:40]
        return "\n".join(shown) + (f"\n... and {len(rows) - len(shown)} more." if len(rows) > len(shown) else "")

    def job_details(self, number: int) -> str:
        if self.session is None or not 1 <= number <= len(self.jobs):
            return f"There is no job #{number}: they go from 1 to {len(self.jobs)}."
        job = self.jobs[number - 1]
        item = self.session.store.get(job.id)
        note = (item.note or "").strip() if item else ""
        folder = tailored_folder(self.project / "tailored", number, job)
        lines = [self.row_words(number), f"Link: {job.url}"]
        if (folder / "changes.md").is_file():
            lines.append(f"Tailored resume: tailored\\{folder.name}")
        if note:
            lines.append(f"What the application said (the end): {note[-900:]}")
        return "\n".join(lines)

    def start_run(self, mode: str, numbers: list[int], count: int = 0, when: str = "now") -> str:
        if self.session is None:
            return "The app is not ready."
        wrong = [number for number in numbers if not 1 <= number <= len(self.jobs)]
        if wrong:
            return f"No such jobs: {wrong}. They go from 1 to {len(self.jobs)}."
        if mode not in ("tailor", "dry_run", "apply"):
            return "The mode is tailor, dry_run or apply."
        if mode != "tailor" and (why := self.auto_blocked()):
            return why
        which = f"jobs {sorted(numbers)}" if numbers else f"the next {count} jobs not tried" if count else "every job not sent yet"
        if self.busy or when == "after_current":
            # Started when the run going now ends, as the person is told then.
            self.queue.append((mode, numbers, count))
            self.say(f"Queued from Discord: {mode}, {which}.")
            place = len(self.queue)
            return f"Queued ({place} in line): {mode}, {which}. It starts when the {self.mode or 'current'} run ends; I will message then."
        if count and not numbers:
            numbers = self.next_numbers(count)
            if not numbers:
                return "No job left to do: every job is sent or was tried."
        self.selected = set(numbers)
        self.built_for = 0
        self.build()
        # Tailoring asked for in words is a new version: what was tailored before is made again.
        self.launch(tailor_only=mode == "tailor", dry=mode == "dry_run", fresh=mode == "tailor")
        which = f"jobs {sorted(numbers)}" if numbers else "every job not sent yet"
        self.say(f"Started from Discord: {self.mode}, {which}.")
        return f"Started: {self.mode}, {which}, {self.parallel} at a time. I will message when it is done."

    def list_profiles(self) -> str:
        if self.session is None:
            return "The app is not ready."
        profiles = load_profiles(self.project / PROFILES_FOLDER)
        if not profiles:
            return "There is no Jobright profile yet: the person makes one with j in the app."
        return "\n".join(f"{at}. {each.name}: {profile_about(each)}" for at, each in enumerate(profiles, 1))

    def start_scrape(self, profiles: list[str], count: int = 0) -> str:
        """Jobright scraped with the profiles named (by their number in list_profiles, from 1, or by name), as j does;
        each stops once it saved `count` jobs (0: the whole list)."""
        if self.session is None:
            return "The app is not ready."
        if self.scraping:
            return "A Jobright scrape is going already: wait for it, or stop it first."
        root = self.project / PROFILES_FOLDER
        known = load_profiles(root)
        chosen: list[Profile] = []
        for asked in profiles:
            words = asked.strip().lower().removeprefix("profile").strip().lstrip("#")
            if words.isdigit() and 1 <= int(words) <= len(known):
                found = known[int(words) - 1]
            else:
                found = next((each for each in known if each.name.lower() == words), None) or next(
                    (each for each in known if words and words in each.name.lower()), None)
            if found is None:
                return f"No profile {asked!r}. The profiles:\n{self.list_profiles()}"
            if found not in chosen:
                chosen.append(found)
        if not chosen:
            return f"Which profile? The profiles:\n{self.list_profiles()}"
        most = max(0, count)
        self.scrape_in_background(chosen, root, most)
        names = ", ".join(each.name for each in chosen)
        limit = f", up to {most} jobs{' each' if len(chosen) > 1 else ''}" if most else ", the whole list"
        return f"Scraping Jobright with {names}{limit}. I will message when it is done."

    @work(group="jobright")
    async def scrape_in_background(self, profiles: list[Profile], root: Path, most: int) -> None:
        self.say(f"Scrape asked for on Discord: {', '.join(each.name for each in profiles)}.")
        await self.run_scrapes(profiles, root, most)

    def list_csv_files(self) -> str:
        if self.session is None:
            return "The app is not ready."
        files = self.export_files()
        return "\n".join(f"{at}. {label}" for at, (_, label) in enumerate(files, 1)) or "No CSV file yet."

    def list_sheets(self) -> str:
        if self.session is None:
            return "The app is not ready."
        sheets = saved_sheets(self.session.config.data_dir)
        if not sheets:
            return "No Google Sheet yet: the person adds one with g in the app the first time."
        return "\n".join(f"{at}. {each['title']}" for at, each in enumerate(sheets, 1))

    def export_to_sheet(self, file: str, sheet: str, tab: str = "") -> str:
        """A CSV file (its number in list_csv_files, or words of its name) added at the bottom of a sheet used before (its
        number or title) in the tab named (the first one when none)."""
        if self.session is None:
            return "The app is not ready."
        if self.exporting:
            return "Rows are being added to a sheet already: wait for it."
        files = self.export_files()
        path = pick(file, files, lambda each: f"{each[1]} {each[0].name}")
        if path is None:
            return f"Which file? The CSV files:\n{self.list_csv_files()}"
        sheets = saved_sheets(self.session.config.data_dir)
        chosen = pick(sheet, sheets, lambda each: each["title"])
        if chosen is None:
            return f"Which sheet? The sheets used before:\n{self.list_sheets()}"
        if not self.google_now().signed_in:
            return "Not signed in to Google yet: the person presses g in the app once to sign in."
        self.sheet_in_background(path[0], chosen["id"], tab.strip())
        return f"Adding {path[1]} to the bottom of {chosen['title']}{' › ' + tab.strip() if tab.strip() else ''}: I will message when it is done."

    @work(group="sheet")
    async def sheet_in_background(self, path: Path, sid: str, tab: str) -> None:
        try:
            title, tabs = await self.google_now().sheet(sid, may_sign_in=False)
        except SheetsError as error:
            words = f"Nothing added: {error}"
        else:
            found = next((each for each in tabs if each.lower() == tab.lower()), None) if tab else (tabs[0] if tabs else "Sheet1")
            if found is None:
                words = f"{title} has no tab {tab!r}. Its tabs: {', '.join(tabs)}."
            else:
                remember_sheet(self.session.config.data_dir, sid, title)
                words = await self.send_to_sheet(path, sid, title, found, may_sign_in=False)
        self.say(words)
        self.tell(words)

    def stop_run(self) -> str:
        if self.runner is None:
            return "Nothing is running."
        self.action_stop()
        return "Stopping: the applications under way finish, no new one starts."

    def set_parallel(self, count: int) -> str:
        if self.busy:
            return "That changes between runs: stop this one first."
        self.parallel = max(1, min(MOST_PARALLEL, count))
        self.show_count()
        return f"The next run applies to {self.parallel} at a time."

    def set_retry(self, on: bool) -> str:
        self.retry = on
        self.show_count()
        return "The next run tries the failed jobs again." if on else "The next run leaves the failed jobs as they are."

    # -- the jobs -----------------------------------------------------------------------------------------------------------------

    def current(self) -> tuple[int, Job] | None:
        table = self.query_one(DataTable)
        if not self.jobs or not table.row_count:
            return None
        number = table.cursor_row + 1
        return number, self.jobs[number - 1]

    def action_toggle(self) -> None:
        if (here := self.current()) is None:
            return
        number = here[0]
        self.selected.symmetric_difference_update({number})
        self.redraw(number)
        self.show_count()
        self.query_one(DataTable).move_cursor(row=number)

    def opened(self, name: str) -> None:
        """Opens a file of the current job's tailored folder with the program Windows has for it."""
        if (here := self.current()) is None:
            return
        number, job = here
        folder = tailored_folder(self.project / "tailored", number, job)
        target = folder / name
        if not target.is_file():
            self.say(f"[{number}] Not tailored yet: t tailors it.")
            return
        try:
            os.startfile(target)  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            webbrowser.open(target.as_uri())

    @on(DataTable.RowSelected)
    def row_chosen(self) -> None:
        # Enter on a row: its browser window in front when one has it open, else what was changed in its resume.
        here = self.current()
        if here is not None and here[0] in self.window_of:
            slot, profile = self.window_of[here[0]]
            self.bring_forward(here[0], f"window {slot + 1}", profile)
            return
        if here is not None and here[0] == self.in_browser and self.copilot is not None and self.copilot.is_open:
            self.bring_forward(here[0], "the browser", self.copilot.profile or self.session.config.browser_profile)
            return
        self.opened("changes.md")

    @work(group="front")
    async def bring_forward(self, number: int, which: str, profile: Path) -> None:
        if await asyncio.to_thread(to_front, profile):
            self.say(f"[{number}] {which} is in front.")
        else:
            self.say(f"[{number}] {which} could not be found on the screen.")

    def action_changes(self) -> None:
        self.opened("changes.md")

    def action_pdf(self) -> None:
        if self.resume is not None:
            self.opened(self.resume.with_suffix(".pdf").name)

    def action_open_link(self) -> None:
        if (here := self.current()) is not None:
            webbrowser.open(here[1].url)

    # -- applying by hand ---------------------------------------------------------------------------------------------------------

    def action_open_job(self) -> None:
        if self.session is None or (here := self.current()) is None:
            return
        if self.busy and self.mode != "tailoring":
            self.say("An automatic run is using the browser: wait for it, or stop it (x).")
            return
        if self.batching:
            self.say("A batch of forms is open: send or skip them first, or stop it (x).")
            return
        # The selected jobs not sent yet, in the list's order, one after another in the window; with none selected, this one.
        numbers = [number for number in sorted(self.selected) if not self.statuses.get(number, "").startswith("✓ Sent")] or [here[0]]
        if any(quick_platform(self.jobs[number - 1].url) for number in numbers):
            # Forms b can fill: opened as b does, each in its own window and filled at once (the others are said left out).
            if self.copilot is not None and self.copilot.is_open:
                self.say("The browser is open for applying by hand: close it first (w), then o opens these filled, side by side.")
                return
            self.selected = set(numbers)
            self.action_batch()
            return
        for number in [*self.lineup, *numbers]:
            if self.statuses.get(number, "").startswith("Next in line"):
                self.state(number, "")
        self.lineup = numbers[1:]
        self.selected.clear()
        self.built_for = 0
        self.build()
        self.prepare_ahead(numbers)
        for place, number in enumerate(self.lineup, 1):
            self.state(number, f"Next in line ({place})")
        if self.lineup:
            after = ", ".join(f"#{n}" for n in self.lineup)
            self.say(f"{len(numbers)} jobs lined up: #{numbers[0]} opens now, then {after}. Alt+S or Alt+N moves on.")
        self.open_job(numbers[0], self.jobs[numbers[0] - 1])

    # -- filling one-page forms several at a time ---------------------------------------------------------------------------------

    def action_batch(self) -> None:
        """The selected jobs, or every job of the list, on a one-page platform and not sent yet: filled BATCH_WINDOWS at a time,
        each in its own window, by the fixed answers and the model only for what they leave. The person checks each form and
        presses its own Submit; the window then takes the next job."""
        if self.session is None:
            return
        if self.batching:
            self.say("A batch is already open: x stops it.")
            return
        if self.busy and self.mode != "tailoring":
            self.say("An automatic run is using the browser: wait for it, or stop it (x).")
            return
        if self.copilot is not None and self.copilot.is_open:
            self.say("The browser is open for applying by hand: close it first (w).")
            return
        numbers = sorted(self.selected) or list(range(1, len(self.jobs) + 1))
        chosen: list[int] = []
        left: dict[str, list[str]] = {}  # why, and the jobs left out for it
        for number in numbers:
            job = self.jobs[number - 1]
            item = self.session.store.get(job.id)
            if item is not None and item.status in SUBMITTED:
                left.setdefault("sent already", []).append(f"#{number}")
            elif item is not None and item.status == "blocked":
                left.setdefault("closed or blocked", []).append(f"#{number}")
            elif not quick_platform(job.url):
                left.setdefault(f"on {platform_of(job.url)} (needs an account or several pages: o or a)", []).append(f"#{number}")
            else:
                chosen.append(number)
        for why, which in left.items():
            self.say(f"Left out, {why}: {', '.join(which[:15])}{' …' if len(which) > 15 else ''}")
        if not chosen:
            self.say(f"No job to fill: b fills forms on {', '.join(sorted(QUICK_PLATFORMS))} that are not sent or closed.")
            return
        self.selected.clear()
        self.built_for = 0
        self.build()
        self.batching, self.batch_stop = True, False
        self.batch_queue = list(chosen)
        self.refresh_bindings()
        self.run_batch(chosen)

    @work(exclusive=True, group="batch")
    async def run_batch(self, numbers: list[int]) -> None:
        try:
            for place, number in enumerate(numbers, 1):
                self.state(number, f"In the batch ({place})")
            self.prepare_ahead(numbers)
            windows = await browser_slots(self.session, min(BATCH_WINDOWS, len(numbers)), self.say)
            if self.batch_stop:
                return
            if windows > (fit := windows_that_fit()):
                # Opened all the same (the person's choice, 2026-12-04): only said, so a slow computer has its reason.
                self.say(f"Free memory holds about {fit} window{'s' if fit > 1 else ''} now, and {windows} open: the computer may slow down. "
                         "Closing other programs (Chrome, Edge) frees memory.")
            self.say(
                f"Filling {len(numbers)} forms, {windows} windows at a time. In each window: check the form and press its Submit; "
                "the window then takes the next job. Alt+N skips a job, Alt+S marks it sent. x stops."
            )
            await asyncio.gather(*(self.batch_window(slot) for slot in range(windows)))
        finally:
            self.batching = False
            for number in self.batch_queue:
                self.state(number, "Stopped" if self.batch_stop else "Not opened")
            if self.batch_queue and not self.batch_stop:
                self.say(f"{len(self.batch_queue)} forms stayed in the queue after the browser windows closed. Select those jobs to try them again.")
            self.batch_queue = []
            self.refresh_bindings()
            self.say("The batch is done.")

    async def batch_window(self, slot: int) -> None:
        """One window of the batch: it takes the next job, fills it and waits until it is sent or skipped, then the next."""
        finished = asyncio.Event()
        how: list[str] = []

        def applied(number: int, said: str) -> None:
            self.mark_applied(number, said)
            how.append("sent")
            finished.set()

        def skip() -> str:
            how.append("skipped")
            finished.set()
            return "the next job of the batch"

        # A copy of the browser profile (some 200 MB) for each window after the first, made in a thread: on the screen's own
        # loop the copies froze the app and the windows opened one after another.
        try:
            profile = await asyncio.to_thread(slot_profile, self.session.config.browser_profile, slot, False)
        except OSError as error:
            self.say(f"Window {slot + 1}: could not prepare the browser profile ({error}). Other windows can still take the queued jobs.")
            return
        pilot = Copilot(self.session, self.project / "tailored", self.say, applied, skip, profile=profile)
        pilot.contact = self.contact
        try:
            while self.batch_queue and not self.batch_stop:
                number = self.batch_queue.pop(0)
                job = self.jobs[number - 1]
                self.state(number, f"Getting ready (window {slot + 1})…")
                try:
                    ready = await self.prepared.pop(number)
                except Exception as error:  # noqa: BLE001  The original resume is sent instead.
                    from aihawk.csvrun import Ready

                    self.say(f"[{number}] Tailoring failed ({error}): the original resume is used.")
                    ready = Ready(skip="tailoring failed")
                if self.batch_stop:
                    self.state(number, "Stopped")
                    return
                if ready.skip == "closed":
                    self.session.store.set_status(job.id, "blocked", "The posting is closed.", "closed")
                    self.state(number, "✗ Closed")
                    continue
                finished.clear()
                how.clear()
                try:
                    self.window_of = {n: place for n, place in self.window_of.items() if place[0] != slot}
                    self.window_of[number] = (slot, profile)
                    self.say(f"[{number}] Window {slot + 1}: opening {job.company}…")
                    resume_file, resume_text = ready.file or self.resume_pdf(), ready.text or self.resume_text()
                    try:
                        await pilot.show(number, job, resume_file, resume_text)
                    except Exception as error:
                        if self.batch_stop:
                            raise
                        self.say(f"[{number}] The page could not open ({error}). Retrying in a fresh browser window.")
                        await pilot.close()
                        await pilot.show(number, job, resume_file, resume_text)
                    self.say(f"[{number}] Window {slot + 1}: the page is open, filling.")
                    self.state(number, f"Filling (window {slot + 1})…")
                    filled = await pilot.quick_fill(go_to_form=True)
                except Exception as error:  # noqa: BLE001  Said on its row; the window goes on with the next job.
                    self.say(f"[{number}] {error}")
                    self.state(number, "✗ The form could not be filled")
                    await pilot.close()
                    continue
                empty = f" · {len(filled.missing)} empty" if filled.missing else ""
                resume = "" if filled.resume else " · no resume"
                review = "Check & Submit"
                if filled.submit_issue:
                    review = "Check Apply"
                elif filled.incomplete:
                    review = "Check form"
                self.state(number, f"{review} (window {slot + 1}){empty}{resume}")
                # The window waits for the job's end: sent or skipped in the window, the window closed, or the job marked on
                # the AIHawk screen (s sent, z closed): a job marked there kept its window waiting, and the batch never ended.
                while not finished.is_set() and pilot.is_open and not self.statuses.get(number, "").startswith(("✓", "✗")):
                    with suppress(TimeoutError):
                        await asyncio.wait_for(finished.wait(), 1.0)
                if not pilot.is_open:
                    if not self.statuses.get(number, "").startswith(("✓", "✗")):
                        self.state(number, "Window closed before confirmation")
                    return
                if "skipped" in how and not self.statuses.get(number, "").startswith("✓"):
                    self.state(number, "Skipped")
                await asyncio.sleep(2.0)  # a moment to see the page's own confirmation
        finally:
            self.window_of = {n: place for n, place in self.window_of.items() if place[0] != slot}
            await pilot.close()

    def prepare_ahead(self, numbers: list[int]) -> None:
        """Each job of the line tailored now, in the background, so that the next one opens at once."""
        preparing = Runner(self.project, self.session, self.resume, self.jobs, self, retry=True)
        for number in numbers:
            if number not in self.prepared:
                self.prepared[number] = asyncio.ensure_future(preparing.prepare(number, self.jobs[number - 1]))

    def action_mark_sent(self) -> None:
        """The selected jobs, or the one under the cursor, marked as sent (applied to elsewhere, or by hand). On one marked so,
        it is undone; one the app sent itself stays sent."""
        if self.session is None or (here := self.current()) is None:
            return
        for number in sorted(self.selected) or [here[0]]:
            job = self.jobs[number - 1]
            item = self.session.store.get(job.id)
            if item is None:
                continue
            if item.status in SUBMITTED:
                if "by hand" not in (item.note or "") and "Marked as sent" not in (item.note or ""):
                    self.say(f"[{number}] Sent by the app: left as it is.")
                    continue
                self.session.store.set_status(job.id, "new")
                try:
                    write_applied(self.session.config.workspace / "applied.csv", self.session.store.sent())
                except OSError:
                    self.say("applied.csv could not be saved: close it if another program has it open.")
                self.state(number, "")
                self.say(f"[{number}] {job.company}: no longer marked as sent.")
            else:
                self.mark_applied(number, "marked as sent with s")
                self.lineup = [each for each in self.lineup if each != number]
        self.selected.clear()
        self.built_for = 0
        self.build()

    def action_mark_closed(self) -> None:
        """The selected jobs, or the one under the cursor, marked closed: skipped from then on. On a closed one, it is undone."""
        if self.session is None or (here := self.current()) is None:
            return
        numbers = sorted(self.selected) or [here[0]]
        for number in numbers:
            job = self.jobs[number - 1]
            item = self.session.store.get(job.id)
            if item is None or item.status in SUBMITTED:
                self.say(f"[{number}] Already sent: left as it is.")
                continue
            if self.statuses.get(number, "").startswith("✗ Closed"):
                self.session.store.set_status(job.id, "new")
                self.state(number, "")
                self.say(f"[{number}] {job.company}: no longer marked closed.")
            else:
                self.session.store.set_status(job.id, "blocked", "Marked closed by you.", "closed")
                self.state(number, "✗ Closed")
                self.lineup = [each for each in self.lineup if each != number]
                self.say(f"[{number}] {job.company}: marked closed, it is skipped from now on.")
        self.selected.clear()
        self.built_for = 0
        self.build()

    def action_next_job(self) -> None:
        if self.session is not None:
            following = self.next_in_line()
            if not following:
                self.say("No job left to apply to.")

    def next_in_line(self) -> str:
        """The next job opened in the window: the next of the line, else the next in the list not sent and not tried, after the
        one open. What it is, or empty when there is none."""
        if not self.lineup:
            after = self.in_browser or 0
            order = [*range(after + 1, len(self.jobs) + 1), *range(1, after)]
            following = next((n for n in order if (item := self.session.store.get(self.jobs[n - 1].id)) is not None and item.status == "new"), None)
            if following is None:
                return ""
            self.lineup = [following]
            self.prepare_ahead([following])
        number = self.lineup.pop(0)
        for place, waiting in enumerate(self.lineup, 1):
            self.state(waiting, f"Next in line ({place})")
        job = self.jobs[number - 1]
        self.open_job(number, job)
        return f"#{number} {job.company}"

    @work(exclusive=True, group="manual")
    async def open_job(self, number: int, job: Job) -> None:
        """The job tailored when it is not yet, then opened in the app's browser, where the keys fill it."""
        self.state(number, "Getting ready…")
        if number not in self.prepared:
            self.prepare_ahead([number])
        try:
            ready = await self.prepared.pop(number)
        except Exception as error:  # noqa: BLE001  Said on the screen; the job opens with the original resume.
            self.say(f"[{number}] Tailoring failed ({error}): the original resume is used.")
            self.key_refused(error)
            from aihawk.csvrun import Ready

            ready = Ready(skip="tailoring failed")
        if ready.skip == "tailoring failed":
            self.untailored.add(number)  # its row says "In browser" next: r still finds it
        if ready.skip == "closed":
            self.say(f"[{number}] The posting is closed: opened anyway, so you can see it.")
        elif ready.skip:
            self.say(f"[{number}] {ready.skip}: the original resume is used.")
        try:
            await self.copilot.show(number, job, ready.file or self.resume_pdf(), ready.text or self.resume_text())
        except Exception as error:  # noqa: BLE001  Said on the screen, which stays open.
            self.say(f"[{number}] {error}")
            self.state(number, "✗ The browser did not open")
            return
        if self.in_browser and self.in_browser != number and self.statuses.get(self.in_browser, "").startswith("In browser"):
            self.state(self.in_browser, "Opened before")
        self.in_browser = number
        self.state(number, "In browser: Alt+D · Alt+F · Alt+A · Alt+S")
        self.refresh_bindings()
        self.say(f"[{number}] Opened {job.company} in the browser.")

    def resume_pdf(self) -> Path | None:
        made = self.resume.with_suffix(".pdf") if self.resume else None
        return made if made and made.is_file() else None

    def resume_text(self) -> str:
        from docx import Document

        from aihawk.tailor import plain_text

        if self.as_is:
            return pdf_text(self.resume)  # type: ignore[arg-type]
        return plain_text(Document(str(self.resume))) if self.resume else ""

    @work(exclusive=True, group="manual")
    async def action_close_browser(self) -> None:
        if self.copilot is not None and self.copilot.is_open:
            await self.copilot.close()
            if self.in_browser and self.statuses.get(self.in_browser, "").startswith("In browser"):
                self.state(self.in_browser, "Opened before")
            self.in_browser = None
            self.refresh_bindings()
            self.show_count()
            self.say("Browser closed.")

    def mark_applied(self, number: int, how: str) -> None:
        """A job applied to by hand: recorded as sent, in applied.csv too, and told on Discord."""
        job = self.jobs[number - 1]
        item = self.session.store.get(job.id)
        if item is not None and item.status in SUBMITTED:
            return
        self.session.store.set_status(job.id, "submitted", f"Applied by hand in the browser ({how}).")
        try:
            write_applied(self.session.config.workspace / "applied.csv", self.session.store.sent())
        except OSError:
            self.say("applied.csv could not be saved: close it if another program has it open.")
        self.state(number, "✓ Sent (by hand)")
        self.say(f"[{number}] {job.company}: marked as applied ({how}).")
        self.tell(f"Applied by hand: #{number} {job.company} - {job.title}.")
        if number == self.in_browser and self.lineup:
            # A moment to see the page's own confirmation, then the next job of the line.
            self.set_timer(3, self.next_in_line)

    def action_parallel(self, step: int) -> None:
        if self.busy:
            self.say("The number at a time changes between runs: x stops this one first.")
            return
        self.parallel = max(1, min(MOST_PARALLEL, self.parallel + step))
        self.show_count()

    def action_retry(self) -> None:
        if not self.auto:
            # Manual mode: the jobs whose tailoring failed are tailored again now.
            failed = [
                number for number in range(1, len(self.jobs) + 1)
                if number in self.untailored or self.statuses.get(number, "").startswith("✗ Tailoring failed")
            ]
            if not failed:
                self.say("No job's tailoring failed.")
            elif self.ready():
                self.selected = set(failed)
                self.built_for = 0
                self.build()
                self.untailored.clear()
                self.say(f"Tailoring again: {', '.join(f'#{n}' for n in failed)}.")
                self.launch(tailor_only=True, dry=False)
            return
        self.retry = not self.retry
        self.say("Failed jobs are tried again on the next run." if self.retry else "Failed jobs are left as they are.")
        self.show_count()

    # -- settings ---------------------------------------------------------------------------------------------------------------------

    def key_refused(self, error: BaseException) -> None:
        if refused(error):
            self.say("The AI service refused the API key: press e (Settings) to paste a new one.")

    def setting_rows(self) -> list[tuple[str, str, str]]:
        config = self.session.config
        key = config.api_key()
        shown = f"{key[:8]}…{key[-4:]}" if len(key) > 16 else "saved" if key else "none yet"
        if config.key_from_environment():
            shown += f" (from {KEY_ENV}, which wins over one typed here)"
        return [("key", "OrcaRouter API key", shown)]

    @work(exclusive=True, group="settings")
    async def action_settings(self) -> None:
        if self.session is None:
            self.say("Not ready: see the lines above.")
            return
        while (choice := await self.push_screen_wait(Settings(self.setting_rows()))) is not None:
            if choice == "key":
                await self.change_key()

    async def change_key(self) -> None:
        """A new key pasted, checked with the service, saved, and used by everything from the next call on."""
        if self.session.config.key_from_environment():
            self.say(f"The key comes from the {KEY_ENV} variable, which wins over one typed here: change it there.")
            return
        problem = ""
        while True:
            key = await self.push_screen_wait(
                TextPrompt(
                    "Paste your OrcaRouter API key", placeholder="sk-orca-...", password=True, problem=problem, link=KEY_URL,
                    hint="Enter checks and saves it · Esc goes back · Ctrl+O opens OrcaRouter",
                )
            )
            if not key:
                return
            self.say("Checking the key…")
            if await self.session.key_accepted(key):
                break
            problem = "OrcaRouter refused this key: check it, or make a new one there."
        self.session.save_key(key)
        if self.assistant is not None:
            self.assistant.client = self.session.client
        self.say(f"API key saved ({key[:8]}…{key[-4:]}): it is used from now on. r tailors again the jobs that failed.")

    def action_quit(self) -> None:  # type: ignore[override]
        if not self.busy:
            self.exit()
            return

        def answered(yes: bool | None) -> None:
            if yes:
                self.exit()

        self.push_screen(Confirm("Work is running. Quit and stop it?", "Enter quits · Esc goes back"), answered)
