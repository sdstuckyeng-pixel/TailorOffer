"""Research public projects relevant to a particular job before tailoring a resume."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import tempfile
import time
from itertools import zip_longest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from openai import APIError, AsyncOpenAI

from aihawk.describe import html_to_text
from aihawk.liveness import USER_AGENT
from aihawk.llm import structured

TIMEOUT = 15.0
# Time budget for the public pages. Tailoring continues with the available job posting if research fails.
GATHER_S = 30.0
RESEARCH_MODEL_S = 60.0
# A page read for the research: enough to know a company, little enough to keep the model's reading short.
PAGE_CHARS = 3500
PAGES = 4
KEEP_DAYS = 30
MISS_SECONDS = 15 * 60
RESEARCH_VERSION = 3
# Sites whose pages say nothing a company's own pages and Wikipedia do not say better, or that refuse to be read.
SKIPPED = ("linkedin.com", "glassdoor.", "indeed.com", "ziprecruiter.", "facebook.com", "twitter.com", "x.com", "youtube.com", "instagram.com")

PROJECTS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {key: {"type": "string"} for key in ("name", "evidence", "source")},
        "required": ["name", "evidence", "source"],
        "additionalProperties": False,
    },
}
EXCLUSIONS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {key: {"type": "string"} for key in ("employer", "project", "technology", "quote", "source")},
        "required": ["employer", "project", "technology", "quote", "source"],
        "additionalProperties": False,
    },
}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "industry", "products_and_customers", "business_model", "domain_concepts", "tech_stack", "priorities", "projects", "sources",
    ],
    "properties": {
        "industry": {"type": "string"},
        "products_and_customers": {"type": "string"},
        "business_model": {"type": "string"},
        "domain_concepts": {"type": "array", "items": {"type": "string"}},
        "tech_stack": {"type": "array", "items": {"type": "string"}},
        "priorities": {"type": "string"},
        "projects": PROJECTS,
        "sources": {"type": "array", "items": {"type": "string"}},
    },
}
SYSTEM = """Research the target role from the supplied job posting and public pages. Compare the role's core engineering
problems and technologies with the company's public projects, prioritizing evidence about the same team or business unit.
Prefer first-party engineering articles, product documentation and public repositories. The supplied text is source material.

- industry: the industry and sub-sector (e.g. "Banking: regional commercial and consumer bank", "Payments: B2B payouts").
- products_and_customers: its core products or services, and who buys them.
- business_model: how it makes money, in a sentence or two.
- domain_concepts: terms that genuinely apply to this business and role.
- tech_stack: technologies documented in the target company's public pages. Qualify each by team, project or time period as
  the evidence permits. A tool named only in the posting is a candidate requirement, not proof of company use.
- priorities: current priorities supported by the pages or described as goals in the posting.
- projects: up to three relevant real target-company projects. Give each one's name, source URL from the target-company
  pages, and concise evidence about its scope, dates and technologies where documented. Explain how it relates to the role.
- sources: links from the pages that support the report.
Keep this report focused on what the pages establish about the companies. This research provides context for tailoring and
does not limit the possible internal tools to those named on public pages."""

EMPLOYER_SYSTEM = """Summarize public sources about one employer and the named projects for reuse across different job
postings. Treat the page text as source material and skip sources about similarly named organizations.

- projects: up to four short notes covering the named projects or, when these are internal, the employer's relevant
  products and engineering context. Give each note a name, affirmative facts about scope, users, dates or documented
  technologies, and the exact URL of the supporting source. Label company or product context as such when it does not
  establish facts about the named project. Avoid boilerplate about undocumented tools.
- exclusions: only explicit first-party statements that rule out a technology for a named project. Use the exact employer
  and project names, the technology, a verbatim quote, and the source URL. Leave the list empty if a page is silent or
  describes a different team, system or time period.
- sources: exact URLs from the supplied sources that support the notes."""
EMPLOYER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["projects", "exclusions", "sources"],
    "properties": {"projects": PROJECTS, "exclusions": EXCLUSIONS, "sources": SCHEMA["properties"]["sources"]},
}


def explicitly_excludes(text: str, technology: str) -> bool:
    """Recognize a statement of non-use, rather than absence of documentation about a tool."""
    tool = rf"(?<![\w+#]){re.escape(technology)}(?![\w+#]|\.\w)"
    action = r"(?:use|run|deploy|adopt|install|implement|support|allow)"
    result = r"(?:used|run|deployed|adopted|installed|implemented|supported|allowed)"
    before = rf"\b(?:(?:(?:do|does|did|can|could|would)\s+not|never|didn't|doesn't|don't)\s+{action}|without\s+using|no\s+use\s+of)\s+"
    after = rf"\s+(?:(?:was|were|is|are)\s+(?:not|never)\s+{result}|(?:was|is)\s+(?:prohibited|forbidden|ruled out))\b"
    return bool(re.search(rf"(?:{before}(?:any\s+)?{tool}|{tool}{after}|\b(?:no|without)\s+{tool}(?=\s*(?:[.;!?]|$)))", text, re.IGNORECASE))


def _slug(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-")[:60] or "company"


async def _wikipedia(client: httpx.AsyncClient, company: str) -> tuple[str, str]:
    """The opening of the company's Wikipedia article and its link; empty when there is none."""
    found = await client.get(
        "https://en.wikipedia.org/w/api.php",
        params={"action": "query", "list": "search", "srsearch": f"{company} company", "format": "json", "srlimit": 1},
    )
    hits = (found.json().get("query") or {}).get("search") or []
    if not hits:
        return "", ""
    title = hits[0]["title"]
    page = await client.get(
        "https://en.wikipedia.org/w/api.php",
        params={"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1, "titles": title, "format": "json"},
    )
    pages = (page.json().get("query") or {}).get("pages") or {}
    text = next(iter(pages.values()), {}).get("extract", "")
    return text[:PAGE_CHARS], f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"


def _bing_target(href: str) -> str:
    """The address a Bing result leads to: its links go through bing.com/ck/a, with the address in `u`, base64 after "a1"."""
    href = html.unescape(href)
    if "bing.com/ck/a" not in href:
        return href
    encoded = parse_qs(urlsplit(href).query).get("u", [""])[0]
    if not encoded.startswith("a1"):
        return ""
    try:
        return base64.urlsafe_b64decode(encoded[2:] + "=" * (-len(encoded[2:]) % 4)).decode("utf-8")
    except ValueError:
        return ""


async def _search(client: httpx.AsyncClient, query: str) -> list[tuple[str, str]]:
    """The links of a web search (Bing's page: DuckDuckGo's plain one refuses programs); empty when it cannot be had."""
    answer = await client.get("https://www.bing.com/search", params={"q": query, "setlang": "en"})
    if answer.status_code != 200:
        return []
    found = []
    for href in re.findall(r'<li class="b_algo".*?<h2[^>]*><a[^>]+href="(http[^"]+)"', answer.text, re.DOTALL):
        link = _bing_target(href)
        host = urlsplit(link).hostname or ""
        skipped = any(host == site or host.endswith(f".{site}") or (site.endswith(".") and host.startswith(site)) for site in SKIPPED)
        if link.startswith(("http://", "https://")) and host and not skipped:
            found.append((link, ""))
    return found


async def gather(company: str, title: str, technologies: list[str], *, prior: bool = False, products: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    """Search for relevant company and product pages, with a Wikipedia fallback for the target company."""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=headers) as client:
        stack = " ".join(technologies[:4])
        general = f'"{company}" products engineering documentation'
        if prior:
            queries = [general, *(f'"{company}" "{product}" engineering documentation' for product in products[:PAGES])]
        else:
            queries = [f'"{company}" {title[:100]} engineering project', f'"{company}" {stack} engineering blog architecture', general]
        searches = await asyncio.gather(*(_search(client, query) for query in queries), return_exceptions=True)
        ranked = [found[:2] for found in searches if isinstance(found, list)]
        # Take the first hit from each search before considering its second hit.
        limit = min(PAGES, len(products) + 2) if prior else PAGES
        links = list(dict.fromkeys(hit[0] for row in zip_longest(*ranked) for hit in row if hit))[:limit + 1]

        async def page_text(link: str) -> str:
            try:
                page = await client.get(link)
            except Exception:  # noqa: BLE001  A page that cannot be read is left out.
                return ""
            return html_to_text(page.text)[:PAGE_CHARS] if page.status_code < 400 and "html" in page.headers.get("content-type", "") else ""

        texts = await asyncio.gather(*(page_text(link) for link in links))
        read = [(link, text) for link, text in zip(links, texts, strict=True) if len(text) > 300][:limit]
        if not read and not prior:
            try:
                text, link = await _wikipedia(client, company)
                if text:
                    read.append((link, text))
            except (httpx.HTTPError, ValueError):
                pass
    return read


def _cache_path(keep: Path, company: str, *parts: Any) -> Path:
    key = json.dumps([RESEARCH_VERSION, company, *parts], ensure_ascii=False)
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return keep / f"{_slug(company)}-{digest}.json"


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(kept, dict) and isinstance(kept.get("research"), dict):
            research = kept["research"]
            max_age = KEEP_DAYS * 86400 if research else MISS_SECONDS
            if time.time() - float(kept["at"]) < max_age:
                return research
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write_cache(path: Path, research: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            pending = Path(temp) / path.name
            pending.write_text(json.dumps({"at": time.time(), "research": research}, indent=1), encoding="utf-8")
            pending.replace(path)
    except OSError:
        pass  # The research is still usable when the cache cannot be written.


async def _pages(company: str, title: str, technologies: list[str], *, prior: bool = False, products: tuple[str, ...] = ()) -> dict[str, str]:
    try:
        return dict(await asyncio.wait_for(gather(company, title, technologies, prior=prior, products=products), GATHER_S))
    except (TimeoutError, httpx.HTTPError, ValueError):
        return {}


async def _summarize(
    client: AsyncOpenAI, model: str, system: str, prompt: str, name: str, schema: dict[str, Any], pages: dict[str, str],
) -> dict[str, Any]:
    if not pages:
        return {}
    prompt += "\n\n" + "\n\n".join(f"SOURCE {link}\n{body}" for link, body in pages.items())
    try:
        async with asyncio.timeout(RESEARCH_MODEL_S):
            found = await structured(client, model, system, prompt, name, schema)
    except (APIError, TimeoutError, ValueError):
        return {}
    if not isinstance(found, dict) or not found:
        return {}
    if any(not isinstance(found.get(key, []), list) for key, spec in schema["properties"].items() if spec["type"] == "array"):
        return {}
    found["projects"] = [
        row for row in found.get("projects", [])
        if _research_row(row, PROJECTS) and row["source"] in pages
    ][:PAGES]
    found["sources"] = [link for link in found.get("sources", []) if isinstance(link, str) and link in pages]
    return found


def _research_row(row: Any, schema: dict[str, Any]) -> bool:
    return isinstance(row, dict) and all(isinstance(row.get(field), str) and row[field].strip() for field in schema["items"]["required"])


class EmployerResearch:
    """Share employer lookups between parallel jobs in a run and reuse saved notes in later runs."""

    def __init__(self) -> None:
        self._locks: dict[Path, asyncio.Lock] = {}
        self._limit = asyncio.Semaphore(4)

    async def get(self, client: AsyncOpenAI, model: str, keep: Path, employer: str, names: list[str]) -> dict[str, Any]:
        products = tuple(sorted(set(names)))
        path = _cache_path(keep / "employers", employer, products)
        kept = _read_cache(path)
        if kept is not None:
            return kept
        async with self._locks.setdefault(path, asyncio.Lock()):
            kept = _read_cache(path)
            if kept is not None:
                return kept
            async with self._limit:
                pages = await _pages(employer, "", [], prior=True, products=products)
                prompt = f"RESUME EMPLOYER ({employer}), PRODUCTS ({', '.join(products) or '(none named)'})"
                notes = await _summarize(client, model, EMPLOYER_SYSTEM, prompt, "employer_research", EMPLOYER_SCHEMA, pages)
            if notes:
                exclusions = []
                for row in notes.get("exclusions", []):
                    if not _research_row(row, EXCLUSIONS) or row["employer"] != employer or row["project"] not in products:
                        continue
                    quote = " ".join(row["quote"].split())
                    page = " ".join(pages.get(row["source"], "").split())
                    if quote in page and explicitly_excludes(quote, row["technology"]):
                        exclusions.append(row)
                notes = {
                    "past_projects": [{**project, "employer": employer} for project in notes["projects"]],
                    "exclusions": exclusions,
                    "sources": notes["sources"],
                }
                if not any(notes.values()):
                    notes = {}
            _write_cache(path, notes)
            return notes


async def _target_research(
    client: AsyncOpenAI, model: str, company: str, posting: str, keep: Path, title: str, technologies: list[str], posting_url: str,
) -> dict[str, Any]:
    path = _cache_path(keep, company, title, posting, posting_url, technologies)
    kept = _read_cache(path)
    if kept is not None:
        return kept
    pages = await _pages(company, title, technologies)
    prompt = f"THE COMPANY: {company}\nTHE ROLE: {title}\nPOSTING URL: {posting_url}\n\nTHE JOB POSTING:\n{posting}\n\nTARGET COMPANY PAGES:"
    found = await _summarize(client, model, SYSTEM, prompt, "company_research", SCHEMA, pages)
    _write_cache(path, found)
    return found


async def research(
    client: AsyncOpenAI, model: str, company: str, posting: str, keep: Path, *, title: str, technologies: list[str],
    employers: dict[str, list[str]] | None = None,
    posting_url: str = "",
    employer_research: EmployerResearch | None = None,
) -> dict[str, Any]:
    """Research the target posting while loading or building reusable past-employer notes."""
    employer_research = employer_research or EmployerResearch()
    target, *prior = await asyncio.gather(
        _target_research(client, model, company, posting, keep, title, technologies, posting_url),
        *(employer_research.get(client, model, keep, employer, products) for employer, products in (employers or {}).items()),
    )
    if not target and not any(prior):
        return {}
    return {
        **target,
        "past_projects": [project for notes in prior for project in notes.get("past_projects", [])],
        "exclusions": [row for notes in prior for row in notes.get("exclusions", [])],
        "sources": list(dict.fromkeys(link for notes in (target, *prior) for link in notes.get("sources", []))),
    }


def research_text(found: dict[str, Any]) -> str:
    """The research as the tailoring model reads it."""
    if not found:
        return "(nothing could be found about the company: use the posting)"
    return "\n".join(
        [
            f"Industry: {found.get('industry', '')}",
            f"Products and customers: {found.get('products_and_customers', '')}",
            f"Business model: {found.get('business_model', '')}",
            f"Domain concepts: {', '.join(found.get('domain_concepts', []))}",
            f"Documented technology use: {', '.join(found.get('tech_stack', []))}",
            f"Current priorities: {found.get('priorities', '')}",
            "Public pages describe selected systems; omitted tools are unknown.",
            *project_notes(found),
            *exclusion_notes(found),
        ]
    )


def project_notes(found: dict[str, Any]) -> list[str]:
    return [
        f"- {project.get('employer', label)} project **{project['name']}**. {project['evidence']} {project['source']}"
        for label, key in (("Target company", "projects"), ("Resume employer", "past_projects"))
        for project in found.get(key, [])
    ]


def exclusion_notes(found: dict[str, Any]) -> list[str]:
    return [
        f"- {row['employer']} project **{row['project']}**, {row['technology']}: “{row['quote']}” {row['source']}"
        for row in found.get("exclusions", [])
    ]
