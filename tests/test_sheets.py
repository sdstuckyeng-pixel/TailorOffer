"""Google Sheets export: the sign-in and the Sheets calls against a fake Google (no network, no browser)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx
import pytest

from aihawk import sheets
from aihawk.sheets import Google, SheetsError, cell, csv_rows, remember_sheet, saved_sheets, sheet_id

SID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd"


class FakeGoogle:
    """Google's token endpoint and Sheets API: a spreadsheet "Jobs" with the tabs given, each a list of rows."""

    def __init__(self, tabs: dict[str, list[list[Any]]], grid: int = 1000) -> None:
        self.tabs = tabs
        self.grid = {tab: max(grid, len(rows)) for tab, rows in tabs.items()}  # the tab's rows, filled or not
        self.tokens: list[dict[str, str]] = []
        self.appended: list[tuple[str, dict[str, str], list[list[Any]]]] = []
        self.grown: list[int] = []
        self.expired_once = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(sheets.TOKEN_URL):
            form = dict(parse_qsl(request.content.decode()))
            self.tokens.append(form)
            reply = {"access_token": f"access-{len(self.tokens)}", "expires_in": 3600}
            if form["grant_type"] == "authorization_code":
                reply["refresh_token"] = "refresh-1"
            return httpx.Response(200, json=reply)
        assert request.headers["Authorization"].startswith("Bearer access-")
        if self.expired_once is False and request.headers["Authorization"] == "Bearer access-expired":
            self.expired_once = True
            return httpx.Response(401, json={"error": {"message": "expired"}})
        path = unquote(request.url.path)
        if f"/{SID}" not in path:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        names = list(self.tabs)
        if path.endswith(SID):
            return httpx.Response(200, json={"properties": {"title": "Jobs"}, "sheets": [
                {"properties": {"title": t, "sheetId": at, "gridProperties": {"rowCount": self.grid[t]}}} for at, t in enumerate(names)]})
        if path.endswith(":batchUpdate"):
            grow = json.loads(request.content)["requests"][0]["appendDimension"]
            self.grid[names[grow["sheetId"]]] += grow["length"]
            self.grown.append(grow["length"])
            return httpx.Response(200, json={})
        where = path.split("/values/")[1]
        tab = where.split("'!")[0].strip("'").replace("''", "'")
        rows = self.tabs[tab]
        if request.method == "GET":
            while rows and not any(str(v).strip() for v in rows[-1]):
                rows = rows[:-1]  # Google leaves the empty rows at the end out
            return httpx.Response(200, json={"values": rows} if rows else {})
        assert request.method == "PUT"
        start = int(where.split("'!A")[1])
        body = json.loads(request.content)["values"]
        assert start - 1 + len(body) <= self.grid[tab], "written past the sheet's last row"
        self.appended.append((tab, dict(request.url.params), body))
        while len(self.tabs[tab]) < start - 1:
            self.tabs[tab].append([])
        self.tabs[tab][start - 1:start - 1 + len(body)] = body
        return httpx.Response(200, json={"updatedRows": len(body)})


def google(tmp_path: Path, fake: FakeGoogle, **kwargs: Any) -> Google:
    (tmp_path / sheets.CLIENT_FILE).write_text(json.dumps({"installed": {"client_id": "id-1", "client_secret": "secret-1"}}), encoding="utf-8")
    return Google(tmp_path, http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)), **kwargs)


def write_csv(path: Path) -> Path:
    path.write_text(
        "company,role,direct_apply_link,salary,profile_match_score,work_style\n"
        "Acme,Engineer,https://jobs.lever.co/acme/1,$120K,85,Remote\n"
        "\n"
        "Globex,Backend,https://boards.greenhouse.io/globex/2,Unspecified,72,Onsite\n",
        encoding="utf-8",
    )
    return path


def test_sheet_links_and_cells() -> None:
    assert sheet_id(f"https://docs.google.com/spreadsheets/d/{SID}/edit#gid=0") == SID
    assert sheet_id(SID) == SID
    assert sheet_id("https://example.com/sheet") is None
    assert cell("85") == 85 and cell("72.5") == 72.5 and cell("007") == "007" and cell("$120K") == "$120K"
    assert cell("=HYPERLINK(1)") == "=HYPERLINK(1)"  # sent as RAW: shown as text, never run


def test_sheets_used_before_are_kept_latest_first(tmp_path: Path) -> None:
    remember_sheet(tmp_path, "a" * 40, "Leads")
    remember_sheet(tmp_path, "b" * 40, "Jobs")
    remember_sheet(tmp_path, "a" * 40, "Leads 2026")
    assert saved_sheets(tmp_path) == [{"id": "a" * 40, "title": "Leads 2026"}, {"id": "b" * 40, "title": "Jobs"}]


def test_no_client_file_says_how_to_set_up(tmp_path: Path) -> None:
    with pytest.raises(SheetsError, match="Desktop app"):
        asyncio.run(Google(tmp_path).token())


def test_sign_in_then_rows_go_to_the_bottom_with_the_header_only_on_an_empty_tab(tmp_path: Path) -> None:
    # "Old" is as the person's tab was: rows filled to 3, then empty rows (a formatted table) down to row 1000.
    fake = FakeGoogle({"Leads": [], "Old": [["company", "role"], ["Initech", "SWE"], ["Hooli", ""], *[[""]] * 40]}, grid=1000)
    opened: list[str] = []

    def browser(url: str) -> None:
        # The person signs in: Google sends the browser back to the app's one-time address with a code.
        opened.append(url)
        query = dict(parse_qsl(urlsplit(url).query))

        async def come_back() -> None:
            async with httpx.AsyncClient() as http:
                await http.get(f"{query['redirect_uri']}/favicon.ico")  # a stray request is not the answer
                page = await http.get(query["redirect_uri"], params={"code": "code-1", "state": query["state"]})
                assert "Signed in" in page.text

        asyncio.get_running_loop().create_task(come_back())

    rows = csv_rows(write_csv(tmp_path / "fill.csv"))

    async def scenario() -> tuple[int, int, tuple[str, list[str]]]:
        account = google(tmp_path, fake, open_url=browser)
        about = await account.sheet(SID)
        first = await account.append(SID, "Leads", rows)
        second = await account.append(SID, "Old", rows)
        return first, second, about

    first, second, about = asyncio.run(scenario())
    assert about == ("Jobs", ["Leads", "Old"])
    query = dict(parse_qsl(urlsplit(opened[0]).query))
    assert query["scope"] == sheets.SCOPE and query["code_challenge_method"] == "S256" and query["redirect_uri"].startswith("http://127.0.0.1:")
    assert fake.tokens[0]["grant_type"] == "authorization_code" and fake.tokens[0]["code"] == "code-1" and fake.tokens[0]["code_verifier"]
    assert (first, second) == (2, 2)
    leads, old = fake.appended
    assert leads[1] == {"valueInputOption": "RAW"}
    assert leads[2][0][0] == "company" and leads[2][1] == ["Acme", "Engineer", "https://jobs.lever.co/acme/1", "$120K", 85, "Remote"]
    assert len(leads[2]) == 3  # the header, then the two jobs (the blank line left out)
    assert old[2][0][0] == "Acme" and len(old[2]) == 2  # a tab with rows: no header again, nothing replaced
    assert fake.tabs["Old"][:5] == [["company", "role"], ["Initech", "SWE"], ["Hooli", ""], old[2][0], old[2][1]]  # right under row 3
    assert fake.grown == []
    saved = json.loads((tmp_path / "data" / sheets.TOKEN_FILE).read_text(encoding="utf-8"))
    assert "refresh-1" not in json.dumps(saved)  # kept sealed

    # Later: the kept sign-in is used, no browser.
    later = google(tmp_path, fake, open_url=lambda url: pytest.fail("no sign-in again"))
    assert asyncio.run(later.append(SID, "Leads", rows)) == 2
    assert fake.tokens[-1]["grant_type"] == "refresh_token" and fake.tokens[-1]["refresh_token"] == "refresh-1"


def test_an_expired_access_token_is_renewed_once_and_unknown_sheets_are_explained(tmp_path: Path) -> None:
    fake = FakeGoogle({"Sheet1": []})
    account = google(tmp_path, fake)
    account._keep("refresh-1")
    account.access, account.expires = "access-expired", 10**12

    async def scenario() -> None:
        assert await account.sheet(SID) == ("Jobs", ["Sheet1"])
        with pytest.raises(SheetsError, match="cannot open it"):
            await account.sheet("2" * 44)

    asyncio.run(scenario())
    assert fake.expired_once


def test_without_a_kept_sign_in_discord_does_not_open_a_browser(tmp_path: Path) -> None:
    account = google(tmp_path, FakeGoogle({"Sheet1": []}), open_url=lambda url: pytest.fail("no browser"))
    with pytest.raises(SheetsError, match="press g"):
        asyncio.run(account.sheet(SID, may_sign_in=False))


def test_a_full_tab_gets_more_rows_first(tmp_path: Path) -> None:
    fake = FakeGoogle({"Sheet1": [["company"], ["Acme"]]}, grid=2)
    account = google(tmp_path, fake)
    account._keep("refresh-1")
    rows = csv_rows(write_csv(tmp_path / "fill.csv"))
    assert asyncio.run(account.append(SID, "Sheet1", rows)) == 2
    assert fake.grown == [2] and fake.tabs["Sheet1"][2][0] == "Acme" and fake.tabs["Sheet1"][3][0] == "Globex"
