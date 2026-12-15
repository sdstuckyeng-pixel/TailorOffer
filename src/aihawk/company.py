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
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "industry", "products_and_customers", "business_model", "domain_concepts", "tech_stack", "priorities", "projects", "past_projects", "sources",
    ],
    "properties": {
        "industry": {"type": "string"},
        "products_and_customers": {"type": "string"},
        "business_model": {"type": "string"},
        "domain_concepts": {"type": "array", "items": {"type": "string"}},
        "tech_stack": {"type": "array", "items": {"type": "string"}},
        "priorities": {"type": "string"},
        "projects": PROJECTS,
        "past_projects": PROJECTS,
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
- past_projects: up to two relevant projects from the supplied prior-employer pages, in the same format. These can establish
  the employer's public product and tech context, never the candidate's involvement.
- sources: links from the pages that support the report.
Leave any claim or project out if the organization, team or technology connection cannot be supported by the source."""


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


async def gather(company: str, title: str, technologies: list[str], *, prior: bool = False) -> list[tuple[str, str]]:
    """The pages read about the company: (link, text). Never raises: a source that fails is left out. Wikipedia and the
    searches are asked at once, then the pages found are read at once: a slow site costs one wait, not one each."""
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, headers=headers) as client:
        stack = " ".join(technologies[:4])
        queries = [f'"{company}" {title[:100]} engineering project', f'"{company}" {stack} engineering blog architecture']
        if not prior:
            queries.append(f'"{company}" products engineering documentation')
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
        limit = 2 if prior else PAGES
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
    client: AsyncOpenAI, model: str, company: str, posting: str, keep: Path, *, title: str, technologies: list[str], prior_employer: str = "",
    posting_url: str = "",
) -> dict[str, Any]:
    """Reuse research for the same role and posting, including its selected prior-employer context."""
    key = json.dumps([company, title, posting, posting_url, prior_employer], ensure_ascii=False)
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    path = keep / f"{_slug(company)}-{digest}.json"
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(kept.get("at", 0)) < KEEP_DAYS * 86400:
            return kept["research"]
    except (OSError, ValueError, KeyError):
        pass
    async def read(employer: str, *, prior: bool = False) -> list[tuple[str, str]]:
        if not employer:
            return []
        try:
            return await asyncio.wait_for(gather(employer, title, technologies, prior=prior), GATHER_S)
        except (TimeoutError, httpx.HTTPError, ValueError):
            return []

    pages, prior_pages = await asyncio.gather(read(company), read(prior_employer, prior=True))
    if not pages and not prior_pages:
        return {}
    input_text = f"THE COMPANY: {company}\nTHE ROLE: {title}\nPOSTING URL: {posting_url}\n\nTHE JOB POSTING:\n{posting}\n\nTARGET COMPANY PAGES:"
    input_text += "\n" + "\n\n".join(f"SOURCE {link}\n{text}" for link, text in pages)
    if prior_pages:
        input_text += f"\n\nPRIOR EMPLOYER PAGES ({prior_employer}):\n" + "\n\n".join(f"SOURCE {link}\n{text}" for link, text in prior_pages)
    try:
        found = await structured(client, model, SYSTEM, input_text, "company_research", SCHEMA)
    except (ValueError, json.JSONDecodeError):
        return {}
    verified = {link for link, _ in pages + prior_pages}
    for name, sources in (("projects", pages), ("past_projects", prior_pages)):
        links = {link for link, _ in sources}
        found[name] = [
            project for project in found.get(name, [])
            if isinstance(project, dict) and all(isinstance(project.get(key), str) for key in PROJECTS["items"]["required"])
            and project["source"] in links
        ]
    if not pages:
        found["tech_stack"] = []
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
            *project_notes(found),
        ]
    )


def project_notes(found: dict[str, Any]) -> list[str]:
    return [
        f"- {label} project **{project['name']}**. {project['evidence']} {project['source']}"
        for label, key in (("Target company", "projects"), ("Prior employer", "past_projects"))
        for project in found.get(key, [])
    ]
