"""Jobs from the person's own CSV files: company name, job title and job link, one job a row, in the order given.

This replaces the job database and the search: the person picks the jobs, AIHawk applies to them. The column names are matched
loosely ("Company Name", "company", "Job Title", "title", "Job Link", "url"...), and a file with no header row is read as
company, title, link.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, replace
from pathlib import Path

from aihawk.config import ConfigError
from aihawk.database import Job

# Each column's accepted names, compared after lower-casing and dropping everything that is not a letter.
COMPANY_NAMES = {"company", "companyname", "employer", "organization", "organisation"}
TITLE_NAMES = {"title", "jobtitle", "position", "role", "jobname"}
LINK_NAMES = {"link", "joblink", "url", "joburl", "applylink", "applyurl", "posting", "postingurl", "href"}
# An optional column with the posting's text: when there, tailoring uses it instead of fetching the posting.
DESCRIPTION_NAMES = {"description", "jobdescription", "jd", "formattedjd", "postingtext"}
# A long posting is one cell: more than the csv module's own limit of 128 KB must still read.
csv.field_size_limit(16 * 1024 * 1024)


def _key(header: str) -> str:
    return re.sub(r"[^a-z]", "", header.lower())


def _columns(header: list[str]) -> tuple[int, int, int] | None:
    """The positions of company, title and link in a header row; None when the row is not a header."""
    keys = [_key(cell) for cell in header]
    found = []
    for names in (COMPANY_NAMES, TITLE_NAMES, LINK_NAMES):
        position = next((index for index, key in enumerate(keys) if key in names), None)
        if position is None and names is LINK_NAMES:
            # Any other column named for a link, such as "direct_apply_link" in a Jobright export.
            position = next((index for index, key in enumerate(keys) if "link" in key or "url" in key), None)
        if position is None:
            return None
        found.append(position)
    return found[0], found[1], found[2]


def read_jobs_csv(path: Path) -> list[Job]:
    """The jobs in one CSV file, in its order. Rows with no link starting with http are skipped; a link listed twice counts once."""
    # utf-8-sig: Excel saves a CSV with a byte-order mark.
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]
    if not rows:
        return []
    columns = _columns(rows[0])
    if columns is None:
        if len(rows[0]) >= 3 and rows[0][2].strip().lower().startswith("http"):
            columns, body = (0, 1, 2), rows
        else:
            raise ConfigError(
                f"{path.name}: the first row must name the columns, such as: company name, job title, job link. It has: {', '.join(rows[0])}"
            )
    else:
        body = rows[1:]
    company_at, title_at, link_at = columns
    keys = [_key(cell) for cell in rows[0]]
    description_at = next((index for index, key in enumerate(keys) if key in DESCRIPTION_NAMES), None) if body is not rows else None
    jobs: list[Job] = []
    seen: set[str] = set()
    for row in body:
        link = _cell(row, link_at)
        if not link.lower().startswith("http") or link in seen:
            continue
        seen.add(link)
        # The link is the job's id, as for the jobs the database gave.
        description = _cell(row, description_at) if description_at is not None else ""
        jobs.append(Job(link, _cell(row, company_at) or "Unknown company", _cell(row, title_at) or "Unknown title", "", link, link, description))
    return jobs


def _cell(row: list[str], at: int) -> str:
    """A row's cell, trimmed; empty when the row is shorter."""
    return row[at].strip() if at < len(row) else ""


@dataclass(frozen=True)
class Source:
    """A list of jobs the screen can show: the person's own CSV files in jobs\\, or the onepage or other file of a Jobright run,
    whose jobs are tailored from that run's profile's resume."""

    label: str
    files: tuple[Path, ...]
    resume: Path | None = None  # None: the resume in resume\
    count: int = 0
    profile: str = ""  # the Jobright profile whose scrape it is: its contact details are used for these jobs

    def read(self, keywords: str = "") -> list[Job]:
        """The jobs of its files; a Jobright run's come with the descriptions the run kept beside its CSV files."""
        from aihawk.jobright import descriptions, matches_keywords

        jobs: list[Job] = []
        seen: set[str] = set()
        for path in self.files:
            kept = descriptions(path.parent)
            keyword_text = descriptions(path.parent, for_keywords=True) if keywords else {}
            for job in read_jobs_csv(path):
                if job.url in seen:
                    continue
                if keywords and not matches_keywords(keywords, keyword_text.get(job.url, job.description)):
                    continue
                if not job.description and job.url in kept:
                    job = replace(job, description=kept[job.url])
                seen.add(job.url)
                jobs.append(job)
        return jobs


# A run's files in the f list, in this order; any other after them, the one with most jobs first.
RUN_FILES = ("onepage", "fill", "other")


def own_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.glob("*.csv") if not path.name.startswith("~$")) if folder.is_dir() else []


def job_sources(folder: Path) -> list[Source]:
    """Every list of jobs there is: the person's own CSV files first, then each Jobright run's onepage and other files, the newest run
    first and within a run onepage, fill, then other."""
    from aihawk.jobright import ensure_fill_file, run_source

    sources: list[Source] = []
    if files := own_files(folder):
        sources.append(Source("My CSV files (jobs\\)", tuple(files)))
    runs = [run for run in (folder / "jobright").glob("*") if run.is_dir() and run_source(run)] if (folder / "jobright").is_dir() else []
    for run in sorted(runs, key=lambda each: each.stat().st_mtime, reverse=True):
        resume = str(run_source(run).get("resume") or "")
        profile = str(run_source(run).get("profile") or "")
        ensure_fill_file(run)  # a run from before fill.csv gets one
        counted = [(path, csv_count(path)) for path in sorted(run.glob("*.csv"))]
        for path, count in sorted(counted, key=lambda item: (RUN_FILES.index(item[0].stem) if item[0].stem in RUN_FILES else len(RUN_FILES), -item[1], item[0].name)):
            sources.append(Source(f"{run.name} · {path.stem} ({count})", (path,), Path(resume) if resume else None, count, profile))
    return sources


def csv_count(path: Path) -> int:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return max(sum(1 for _ in csv.reader(handle)) - 1, 0)
    except OSError:
        return 0


def read_jobs_folder(folder: Path) -> list[Job]:
    """The jobs of every CSV file in the folder, the files in name order and each file's rows in its own order."""
    if not folder.is_dir():
        raise ConfigError(f"There is no jobs folder at {folder}.")
    files = sorted(path for path in folder.glob("*.csv") if not path.name.startswith("~$"))
    if not files:
        raise ConfigError(f"There is no CSV file in {folder}. Add one with the columns: company name, job title, job link.")
    jobs: list[Job] = []
    seen: set[str] = set()
    for path in files:
        for job in read_jobs_csv(path):
            if job.url not in seen:
                seen.add(job.url)
                jobs.append(job)
    return jobs
