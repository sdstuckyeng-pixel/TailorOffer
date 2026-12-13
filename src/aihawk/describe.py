"""A job's description, read from its link with plain requests, for tailoring the resume to it.

Where the job site has a public JSON for the job (Workday, Greenhouse, Lever), that is read: their pages draw themselves with a
script, and the JSON has the whole text. Elsewhere the page's own JobPosting data (schema.org JSON-LD, which job pages carry for
search engines) is read, and failing that the page's visible text. A description that cannot be read is empty: the original
resume is sent then, untailored.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from aihawk.liveness import USER_AGENT, bamboohr_api, greenhouse_api, workday_api

TIMEOUT = 20.0
# What is kept of a description: enough for any real posting, and a bound on what the model is sent.
MOST = 15000
# Below this, the page's visible text is a wall, a cookie banner or a script-drawn shell, not a posting.
LEAST = 400


def html_to_text(markup: str) -> str:
    """Readable text from HTML: block ends become line breaks, list items get a dash, tags and entities go."""
    text = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", markup)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</(p|div|li|ul|ol|h[1-6]|tr|section|article)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", re.sub(r" *\n *", "\n", text))
    # A list's items one under the other, with no blank line between them or before the first.
    text = re.sub(r"\n\n- ", "\n- ", text)
    return text.strip()


def lever_api(url: str) -> str:
    """The public JSON of a Lever job, or empty when the address is not one: jobs.lever.co/<company>/<id>."""
    parts = urlsplit(url)
    found = re.match(r"^/([^/]+)/([0-9a-f-]{36})", parts.path)
    if not found or (parts.hostname or "").lower() not in ("jobs.lever.co", "jobs.eu.lever.co"):
        return ""
    api = "api.eu.lever.co" if "eu." in (parts.hostname or "") else "api.lever.co"
    return f"https://{api}/v0/postings/{found.group(1)}/{found.group(2)}"


def smartrecruiters_api(url: str) -> str:
    """The public JSON of a SmartRecruiters job: jobs.smartrecruiters.com/<company>/<id>-<slug>."""
    parts = urlsplit(url)
    found = re.match(r"^/([^/]+)/(\d+)", parts.path)
    if not found or (parts.hostname or "").lower() != "jobs.smartrecruiters.com":
        return ""
    return f"https://api.smartrecruiters.com/v1/companies/{found.group(1)}/postings/{found.group(2)}"


def workable_api(url: str) -> str:
    """The public JSON of a Workable job: apply.workable.com/<account>/j/<shortcode>."""
    parts = urlsplit(url)
    found = re.match(r"^/([^/]+)/j/([A-Za-z0-9]+)", parts.path)
    if not found or (parts.hostname or "").lower() != "apply.workable.com":
        return ""
    return f"https://apply.workable.com/api/v2/accounts/{found.group(1)}/jobs/{found.group(2)}"


def job_page(url: str) -> str:
    """The posting's own page when the link is its application form: Ashby's /application, Jobvite's and others' /apply."""
    parts = urlsplit(url)
    path = re.sub(r"/(?:apply|application|applyManually)/?$", "", parts.path, flags=re.IGNORECASE)
    return parts._replace(path=path).geturl() if path != parts.path else url


def _sections(*blocks: Any) -> str:
    """HTML blocks of a job's JSON as one text, the empty ones left out."""
    return "\n\n".join(text for block in blocks if (text := html_to_text(str(block or ""))))


def _smartrecruiters_text(data: dict[str, Any]) -> str:
    sections = (data.get("jobAd") or {}).get("sections") or {}
    return _sections(*((sections.get(name) or {}).get("text") for name in ("jobDescription", "qualifications", "additionalInformation")))


def _workable_text(data: dict[str, Any]) -> str:
    return _sections(data.get("description"), data.get("requirements"), data.get("benefits"))


def _bamboohr_text(data: dict[str, Any]) -> str:
    return _sections(((data.get("result") or {}).get("jobOpening") or {}).get("description"))


def _workday_text(data: dict[str, Any]) -> str:
    return _sections((data.get("jobPostingInfo") or {}).get("jobDescription"))


def _greenhouse_text(data: dict[str, Any]) -> str:
    return _sections(html.unescape(str(data.get("content") or "")))


def _lever_text(data: dict[str, Any]) -> str:
    parts = [str(data.get("descriptionPlain") or "")]
    for block in data.get("lists") or []:
        parts.append(f"{block.get('text', '')}\n{html_to_text(str(block.get('content') or ''))}")
    parts.append(str(data.get("additionalPlain") or ""))
    return "\n\n".join(part.strip() for part in parts if part.strip())


def _job_postings(node: Any) -> list[dict[str, Any]]:
    """Every schema.org JobPosting in a JSON-LD value, however it is nested (a list, an @graph)."""
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for each in node:
            found.extend(_job_postings(each))
    elif isinstance(node, dict):
        kind = node.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            found.append(node)
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                found.extend(_job_postings(node[key]))
    return found


def from_page(markup: str) -> str:
    """The description in a page: its JobPosting data when it has one, else its visible text when there is enough of it."""
    for block in re.findall(r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', markup):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for posting in _job_postings(data):
            text = html_to_text(html.unescape(str(posting.get("description") or "")))
            if len(text) >= LEAST // 2:
                return text
    body = re.search(r"(?is)<body[^>]*>(.*)</body>", markup)
    text = html_to_text(body.group(1) if body else markup)
    return text if len(text) >= LEAST else ""


# Each job site with a public JSON for a job: the address of that JSON for a link, and the description in it.
APIS = (
    (workday_api, _workday_text),
    (greenhouse_api, _greenhouse_text),
    (lever_api, _lever_text),
    (smartrecruiters_api, _smartrecruiters_text),
    (workable_api, _workable_text),
    (bamboohr_api, _bamboohr_text),
)


async def describe(url: str) -> str:
    """The job's description, at most MOST characters; empty when it cannot be read. Never raises: the JSON of the job's site
    when it has one, else the posting's own page, else the link as given."""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    page = job_page(url)
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=headers) as client:
        for address, read in APIS:
            if api := address(page):
                try:
                    answer = await client.get(api, headers={"Accept": "application/json"})
                    if answer.status_code == 200 and (text := read(answer.json())):
                        return text[:MOST]
                except Exception:  # noqa: BLE001, S110  The page itself is read next.
                    pass
                break
        for target in dict.fromkeys((page, url)):
            try:
                answer = await client.get(target)
            except Exception:  # noqa: BLE001, S112  A description is a help, never a reason to stop.
                continue
            if answer.status_code < 400 and (text := from_page(answer.text)):
                return text[:MOST]
    return ""
