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
from openai import AsyncOpenAI

from aihawk.describe import html_to_text
from aihawk.liveness import USER_AGENT
from aihawk.llm import structured

TIMEOUT = 15.0
# Time budget for the public pages. Tailoring continues with the available job posting if research fails.
GATHER_S = 45.0
# A page read for the research: enough to know a company, little enough to keep the model's reading short.
PAGE_CHARS = 3500
PAGES = 4
KEEP_DAYS = 30
RESEARCH_VERSION = 2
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
PAST_PROJECTS = {
    **PROJECTS,
    "items": {
        **PROJECTS["items"],
        "properties": {**PROJECTS["items"]["properties"], "employer": {"type": "string"}},
        "required": [*PROJECTS["items"]["required"], "employer"],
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
        "industry", "products_and_customers", "business_model", "domain_concepts", "tech_stack", "priorities", "projects", "past_projects",
        "exclusions", "sources",
    ],
    "properties": {
        "industry": {"type": "string"},
        "products_and_customers": {"type": "string"},
        "business_model": {"type": "string"},
        "domain_concepts": {"type": "array", "items": {"type": "string"}},
        "tech_stack": {"type": "array", "items": {"type": "string"}},
        "priorities": {"type": "string"},
        "projects": PROJECTS,
        "past_projects": PAST_PROJECTS,
        "exclusions": EXCLUSIONS,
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
- past_projects: the relevant projects and products from each resume employer's pages, in the same format with the exact
  employer name as supplied. Summarize affirmative facts about the product, users, or engineering problem. Product and
  marketing pages often omit internal tooling. Avoid boilerplate describing which requested tools the page does not mention.
- exclusions: only explicit first-party statements that rule out a technology for a named past project. Give the exact
  employer and project from the resume-employer input, the technology, a verbatim quote, and its URL. Leave this list empty
  when a page is silent, generic, about a different team or time, or simply names another technology.
- sources: links from the pages that support the report.
Keep this report focused on what the pages establish about the companies. This research provides context for tailoring and
does not limit the possible internal tools to those named on public pages."""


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
        queries = [f'"{company}" "{product}" engineering documentation' for product in products]
        queries.extend([
            f'"{company}" {title[:100]} engineering project',
            f'"{company}" {stack} engineering blog architecture',
            f'"{company}" products engineering documentation',
        ])
        searches = await asyncio.gather(*(_search(client, query) for query in queries), return_exceptions=True)
        ranked = [found[:2] for found in searches if isinstance(found, list)]
        # Give the role and technology searches both a chance to contribute before the general company results.
        links = list(dict.fromkeys(hit[0] for row in zip_longest(*ranked) for hit in row if hit))

        async def page_text(link: str) -> str:
            try:
                page = await client.get(link)
            except Exception:  # noqa: BLE001  A page that cannot be read is left out.
                return ""
            return html_to_text(page.text)[:PAGE_CHARS] if page.status_code < 400 and "html" in page.headers.get("content-type", "") else ""

        texts = await asyncio.gather(*(page_text(link) for link in links))
        limit = min(PAGES, len(products) + 2) if prior else PAGES
        read = [(link, text) for link, text in zip(links, texts, strict=True) if len(text) > 300][:limit]
        if not read and not prior:
            try:
                text, link = await _wikipedia(client, company)
                if text:
                    read.append((link, text))
            except (httpx.HTTPError, ValueError):
                pass
    return read


async def research(
    client: AsyncOpenAI, model: str, company: str, posting: str, keep: Path, *, title: str, technologies: list[str],
    employers: dict[str, list[str]] | None = None,
    posting_url: str = "",
) -> dict[str, Any]:
    """Research the target and the employers and products named in the resume."""
    employers = employers or {}
    key = json.dumps([RESEARCH_VERSION, company, title, posting, posting_url, employers], ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    path = keep / f"{_slug(company)}-{digest}.json"
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(kept.get("at", 0)) < KEEP_DAYS * 86400:
            return kept["research"]
    except (OSError, ValueError, KeyError):
        pass
    limit = asyncio.Semaphore(4)

    async def read(employer: str, *, prior: bool = False) -> list[tuple[str, str]]:
        async with limit:
            try:
                products = tuple(employers[employer]) if prior else ()
                return await asyncio.wait_for(gather(employer, title, technologies, prior=prior, products=products), GATHER_S)
            except (TimeoutError, httpx.HTTPError, ValueError):
                return []

    pages, *employer_pages = await asyncio.gather(read(company), *(read(employer, prior=True) for employer in employers))
    if not pages and not any(employer_pages):
        return {}
    input_text = f"THE COMPANY: {company}\nTHE ROLE: {title}\nPOSTING URL: {posting_url}\n\nTHE JOB POSTING:\n{posting}\n\nTARGET COMPANY PAGES:"
    input_text += "\n" + "\n\n".join(f"SOURCE {link}\n{text}" for link, text in pages)
    sources_by_employer = {}
    for employer, public_pages in zip(employers, employer_pages, strict=True):
        sources_by_employer[employer] = dict(public_pages)
        if public_pages:
            products = ", ".join(employers[employer]) or "(none named)"
            input_text += f"\n\nRESUME EMPLOYER ({employer}), PRODUCTS ({products}):\n"
            input_text += "\n\n".join(f"SOURCE {link}\n{text}" for link, text in public_pages)
    try:
        found = await structured(client, model, SYSTEM, input_text, "company_research", SCHEMA)
    except (ValueError, json.JSONDecodeError):
        return {}
    target_links = {link for link, _ in pages}
    for key, schema in (("projects", PROJECTS), ("past_projects", PAST_PROJECTS)):
        projects = []
        for project in found.get(key, []):
            if not isinstance(project, dict) or not all(isinstance(project.get(field), str) for field in schema["items"]["required"]):
                continue
            links = sources_by_employer.get(project["employer"], set()) if key == "past_projects" else target_links
            if project["source"] in links:
                projects.append(project)
        found[key] = projects
    exclusions = []
    for row in found.get("exclusions", []):
        if not isinstance(row, dict) or not all(isinstance(row.get(field), str) and row[field].strip() for field in EXCLUSIONS["items"]["required"]):
            continue
        page = sources_by_employer.get(row["employer"], {}).get(row["source"], "")
        quote = " ".join(row["quote"].split())
        if row["project"] in employers.get(row["employer"], []) and quote in " ".join(page.split()) and explicitly_excludes(quote, row["technology"]):
            exclusions.append(row)
    found["exclusions"] = exclusions
    if not pages:
        found["tech_stack"] = []
    verified = target_links.union(*(set(pages) for pages in sources_by_employer.values()))
    found["sources"] = [link for link in found.get("sources", []) if link in verified]
    keep.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=keep) as temp:
        pending = Path(temp) / path.name
        pending.write_text(json.dumps({"at": time.time(), "research": found}, indent=1), encoding="utf-8")
        pending.replace(path)
    return found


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
