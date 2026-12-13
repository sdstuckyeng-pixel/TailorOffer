"""Google Sheets: a CSV file's rows added at the bottom of a tab of one of the person's sheets (g, or on Discord).

Nothing in the sheet is replaced: the rows are written right under the last row that holds anything (not after the
end of a formatted table, as Google's own append does), with the CSV's own columns in its order;
a tab still empty gets the CSV's header row first. Every row is added, even one whose link the sheet has already.

The app signs in to Google once, with the person's own OAuth client (a "Desktop app" client of their Google Cloud project,
its JSON file saved as ~/.aihawk/google-client.json): the browser opens Google's sign-in, Google sends the answer back to a
one-time address on this PC (127.0.0.1), and the refresh token is kept sealed in data\\google-token.json. The access asked
for is the spreadsheets only, not the rest of Drive. The sheets used are remembered by title in data\\google-sheets.json.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import json
import re
import secrets
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx

from aihawk.secret import SecretError, seal, unseal

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://sheets.googleapis.com/v4/spreadsheets"
CLIENT_FILE = "google-client.json"  # in the AIHawk folder (~/.aihawk)
TOKEN_FILE = "google-token.json"  # in its data folder
SHEETS_FILE = "google-sheets.json"
SECRET_KEY = "secret.key"
# How long the sign-in in the browser is waited for.
SIGN_IN_WAIT_S = 300
TIMEOUT_S = 30
SETUP = (
    "Google is not set up yet. Once: in console.cloud.google.com make a project, turn on the Google Sheets API, set up the "
    "OAuth consent screen (External, add your Google address as a test user), then Credentials > Create credentials > OAuth "
    "client ID > Desktop app, download its JSON and save it as {path}. Then press g again."
)
SIGNED_IN_PAGE = (
    "<!doctype html><meta charset=utf-8><title>AIHawk</title><body style='font-family:sans-serif;margin:3em'>"
    "<h2>{text}</h2><p>You can close this tab and go back to AIHawk.</p>"
)
NUMBER = re.compile(r"-?\d+(\.\d+)?")


class SheetsError(Exception):
    """Something Google refused or the setup misses, in words for the person."""


def sheet_id(link: str) -> str | None:
    """The spreadsheet's id from its link (…/spreadsheets/d/<id>/edit…), or the id itself; None when it is neither."""
    text = link.strip()
    found = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})", text)
    if found:
        return found.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9_-]{30,}", text) else None


def read_client(path: Path) -> tuple[str, str]:
    """The OAuth client's id and secret, from the JSON file Google gives for a Desktop app client."""
    if not path.is_file():
        raise SheetsError(SETUP.format(path=path))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        client = data.get("installed") or data.get("web") or data
        return str(client["client_id"]), str(client.get("client_secret", ""))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SheetsError(f"{path.name} is not a Google OAuth client file ({error}): download it again from Credentials.") from error


def saved_sheets(data_dir: Path) -> list[dict[str, str]]:
    """The sheets used before, the latest first: each {"id", "title"}."""
    try:
        data = json.loads((data_dir / SHEETS_FILE).read_text(encoding="utf-8"))
        return [{"id": str(each["id"]), "title": str(each.get("title") or each["id"])} for each in data if each.get("id")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def remember_sheet(data_dir: Path, sid: str, title: str) -> None:
    kept = [each for each in saved_sheets(data_dir) if each["id"] != sid]
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / SHEETS_FILE).write_text(json.dumps([{"id": sid, "title": title}, *kept], indent=1), encoding="utf-8")


def csv_rows(path: Path) -> list[list[str]]:
    """The file's header row and its rows, as written (blank rows left out)."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [row for row in csv.reader(handle) if any(cell.strip() for cell in row)]


def cell(value: str) -> Any:
    """A number stays a number in the sheet (a match score sorts as one); anything else is sent as plain text."""
    text = value.strip()
    if NUMBER.fullmatch(text) and not (len(text) > 1 and text.lstrip("-").startswith("0") and "." not in text):
        return float(text) if "." in text else int(text)
    return value


def tab_range(tab: str, cells: str) -> str:
    return "'" + tab.replace("'", "''") + "'!" + cells


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


class Google:
    """The person's Google sign-in and the Sheets calls made with it."""

    def __init__(self, workspace: Path, *, http: httpx.AsyncClient | None = None, open_url: Callable[[str], Any] = webbrowser.open) -> None:
        self.workspace = workspace
        self.data_dir = workspace / "data"
        self.http = http
        self.open_url = open_url
        self.access = ""
        self.expires = 0.0

    @property
    def client_file(self) -> Path:
        return self.workspace / CLIENT_FILE

    @property
    def signed_in(self) -> bool:
        return self._refresh_token() is not None

    def _refresh_token(self) -> str | None:
        try:
            data = json.loads((self.data_dir / TOKEN_FILE).read_text(encoding="utf-8"))
            return unseal(str(data["refresh_token"]), self.data_dir / SECRET_KEY)
        except (OSError, ValueError, KeyError, TypeError, SecretError):
            return None

    def _keep(self, refresh: str) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / TOKEN_FILE).write_text(json.dumps({"refresh_token": seal(refresh, self.data_dir / SECRET_KEY)}), encoding="utf-8")

    async def _client(self) -> httpx.AsyncClient:
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=TIMEOUT_S)
        return self.http

    async def close(self) -> None:
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    async def _token_call(self, form: dict[str, str]) -> dict[str, Any]:
        http = await self._client()
        try:
            response = await http.post(TOKEN_URL, data=form)
        except httpx.HTTPError as error:
            raise SheetsError(f"Google could not be reached: {error}") from error
        data = response.json() if response.content else {}
        if response.status_code != 200:
            raise SheetsError(f"Google refused the sign-in: {data.get('error_description') or data.get('error') or response.status_code}")
        self.access = str(data["access_token"])
        self.expires = time.monotonic() + float(data.get("expires_in", 3600)) - 60
        return data

    async def token(self, *, may_sign_in: bool = True) -> str:
        """An access token: the one held while it lasts, else a new one from the kept refresh token, else a sign-in."""
        if self.access and time.monotonic() < self.expires:
            return self.access
        client_id, client_secret = read_client(self.client_file)
        refresh = self._refresh_token()
        if refresh:
            try:
                await self._token_call({"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh, "grant_type": "refresh_token"})
                return self.access
            except SheetsError:
                (self.data_dir / TOKEN_FILE).unlink(missing_ok=True)  # revoked or expired: signed in again below
        if not may_sign_in:
            raise SheetsError("Not signed in to Google yet: press g in the app once to sign in.")
        await self.sign_in(client_id, client_secret)
        return self.access

    async def sign_in(self, client_id: str, client_secret: str) -> None:
        """Google's sign-in in the person's browser; its answer comes back to a one-time address on this PC."""
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(16)
        got: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()

        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                first = (await reader.readline()).decode("latin-1").split()
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                query = dict(parse_qsl(urlsplit(first[1] if len(first) > 1 else "/").query))
                ok = query.get("state") == state and "code" in query
                if (ok or ("error" in query and query.get("state") == state)) and not got.done():
                    got.set_result(query)
                text = "Signed in: AIHawk can add rows to your sheets." if ok else "The sign-in did not finish."
                body = SIGNED_IN_PAGE.format(text=text).encode("utf-8")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nConnection: close\r\n"
                             + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        redirect = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        self.open_url(AUTH_URL + "?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE, "state": state,
            "code_challenge": _challenge(verifier), "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent",
        }))
        try:
            query = await asyncio.wait_for(got, SIGN_IN_WAIT_S)
        except TimeoutError as error:
            raise SheetsError("The Google sign-in was not finished in 5 minutes: press g to try again.") from error
        finally:
            server.close()
        if "code" not in query:
            raise SheetsError(f"Google sign-in was not allowed: {query.get('error', 'no answer')}.")
        data = await self._token_call({
            "client_id": client_id, "client_secret": client_secret, "code": query["code"], "code_verifier": verifier,
            "redirect_uri": redirect, "grant_type": "authorization_code",
        })
        if not data.get("refresh_token"):
            raise SheetsError("Google gave no lasting sign-in: remove AIHawk under myaccount.google.com > Security > Third-party access, then try again.")
        self._keep(str(data["refresh_token"]))

    async def _api(self, method: str, url: str, *, may_sign_in: bool = True, **kwargs: Any) -> dict[str, Any]:
        http = await self._client()
        for attempt in range(2):
            token = await self.token(may_sign_in=may_sign_in)
            try:
                response = await http.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            except httpx.HTTPError as error:
                raise SheetsError(f"Google Sheets could not be reached: {error}") from error
            if response.status_code == 401 and attempt == 0:
                self.access = ""  # the access token ran out early: a new one, once
                continue
            data = response.json() if response.content else {}
            if response.status_code >= 400:
                message = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error")
                if response.status_code == 404:
                    message = "no such sheet, or this Google account cannot open it"
                elif response.status_code == 403:
                    message = f"this Google account may not edit that sheet ({message})"
                raise SheetsError(f"Google Sheets said: {message or response.status_code}")
            return data
        raise SheetsError("Google Sheets did not take the sign-in.")

    async def sheet(self, sid: str, *, may_sign_in: bool = True) -> tuple[str, list[str]]:
        """The spreadsheet's title and its tabs, in order."""
        data = await self._api("GET", f"{API}/{sid}", params={"fields": "properties.title,sheets.properties.title"}, may_sign_in=may_sign_in)
        tabs = [str(each["properties"]["title"]) for each in data.get("sheets", [])]
        return str(data.get("properties", {}).get("title") or sid), tabs

    async def append(self, sid: str, tab: str, rows: list[list[str]], *, may_sign_in: bool = True) -> int:
        """The rows (the first is the CSV's header) added at the bottom of the tab; the header only when the tab is empty.
        The number of job rows added."""
        header, body = (rows[0], rows[1:]) if rows else ([], [])
        if not body:
            return 0
        # Right under the last row that holds anything. Google's own append goes after the end of a formatted table or
        # filled range instead, and a sheet formatted down to row 1000 got its rows at 1001.
        whole = "'" + tab.replace("'", "''") + "'"
        filled = (await self._api("GET", f"{API}/{sid}/values/{quote(whole, safe='')}", may_sign_in=may_sign_in)).get("values", [])
        last = max((at for at, row in enumerate(filled, 1) if any(str(value).strip() for value in row)), default=0)
        values = ([header] if not last else []) + body
        start = last + 1
        about = await self._api("GET", f"{API}/{sid}", params={"fields": "sheets.properties(sheetId,title,gridProperties.rowCount)"},
                                may_sign_in=may_sign_in)
        grid = next((each["properties"] for each in about.get("sheets", []) if each["properties"].get("title") == tab), None)
        if grid is None:
            raise SheetsError(f"The sheet has no tab {tab!r}.")
        short = start + len(values) - 1 - int(grid.get("gridProperties", {}).get("rowCount", 0))
        if short > 0:
            await self._api("POST", f"{API}/{sid}:batchUpdate", may_sign_in=may_sign_in, json={"requests": [
                {"appendDimension": {"sheetId": grid.get("sheetId", 0), "dimension": "ROWS", "length": short}},
            ]})
        await self._api(
            "PUT", f"{API}/{sid}/values/{quote(tab_range(tab, f'A{start}'), safe='')}", params={"valueInputOption": "RAW"},
            json={"values": [[cell(value) for value in row] for row in values]}, may_sign_in=may_sign_in,
        )
        return len(body)
