"""Asking the person on Discord for what a form sends to their email: a verification code, or a link.

A form that wants a code it mailed cannot be finished from here when the mailbox cannot be read (Gmail signs out the
browser's copies of the profile). The person's own Discord bot sends them a direct message saying which job wants what, and
their reply goes back to the form that asked. Several forms may ask at once: each question is its own message, and the
person answers one by replying to it (Discord's Reply); with one question open, any message answers it.

The bot is the person's: they make it at discord.com/developers, invite it to a server of theirs (a bot can only message
someone it shares a server with), and give its token and their own user id once, with `aihawk-csv --setup-discord`. Both
are kept in discord.json in the AIHawk folder, the token sealed with the store's key. Only Discord's REST API is used, by
polling the direct-message channel: no gateway connection, no library.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from aihawk.secret import seal, unseal

API = "https://discord.com/api/v10"
# How often the direct messages are read for a reply, in seconds; and how long a question waits for one.
POLL_S = 3.0
WAIT_S = 600
FILE = "discord.json"
# What a reply that answers an open question looks like when it is not a Discord Reply: a code (one word, no spaces) or a link.
CODE_OR_LINK = re.compile(r"^(?=\S*\d)\S{3,16}$|https?://")
# Discord's limit on one message.
LONGEST = 1900


class DiscordError(Exception):
    """Discord refused: a wrong token, a user the bot shares no server with, a network that cannot reach it."""


def settings_file(workspace: Path) -> Path:
    return workspace / FILE


def key_file(workspace: Path) -> Path:
    # The store's own key, beside its database.
    return workspace / "data" / "secret.key"


def save_settings(workspace: Path, token: str, user_id: str) -> None:
    settings_file(workspace).write_text(
        json.dumps({"token": seal(token.strip(), key_file(workspace)), "user_id": user_id.strip()}), encoding="utf-8",
    )


def load_settings(workspace: Path) -> tuple[str, str] | None:
    """The bot's token and the person's user id; None when Discord was never set up."""
    path = settings_file(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return unseal(str(data["token"]), key_file(workspace)), str(data["user_id"])
    except (ValueError, KeyError):
        return None


@dataclass
class Question:
    message_id: str
    answer: asyncio.Future[str] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class Discord:
    """The person's bot, asking them in a direct message and reading their replies. One for a whole run: every form that
    asks goes through it, and one reader routes each reply to the question it answers."""

    def __init__(self, token: str, user_id: str, client: httpx.AsyncClient | None = None) -> None:
        self.user_id = user_id
        self.client = client or httpx.AsyncClient(
            base_url=API, timeout=20.0, headers={"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (aihawk, 1.0)"},
        )
        self.channel = ""
        self.last_seen = ""
        self.open: dict[str, Question] = {}
        self.reader: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()
        # What answers the person's other messages (the app's assistant), while the app listens; None: only questions are read.
        self.handler: Callable[[str], Awaitable[str]] | None = None

    def listen(self, handler: Callable[[str], Awaitable[str]]) -> None:
        """From now on every message the person sends that answers no question goes to `handler`, and its answer is sent back."""
        self.handler = handler
        self._keep_reading()

    def _keep_reading(self) -> None:
        if self.reader is None or self.reader.done():
            self.reader = asyncio.create_task(self._read())

    async def _call(self, method: str, path: str, **options: Any) -> Any:
        for _ in range(5):
            answer = await self.client.request(method, path, **options)
            if answer.status_code == 429:
                # Discord says how long to wait before asking again.
                await asyncio.sleep(float(answer.json().get("retry_after", 1.0)))
                continue
            if answer.status_code >= 400:
                raise DiscordError(f"Discord answered {answer.status_code}: {answer.text[:200]}")
            return answer.json() if answer.content else None
        raise DiscordError("Discord kept saying to slow down.")

    async def start(self) -> None:
        """The direct-message channel with the person, and where its messages stand now: only what comes after is a reply."""
        if self.channel:
            return
        channel = await self._call("POST", "/users/@me/channels", json={"recipient_id": self.user_id})
        self.channel = str(channel["id"])
        newest = await self._call("GET", f"/channels/{self.channel}/messages", params={"limit": 1})
        self.last_seen = str(newest[0]["id"]) if newest else "0"

    async def say(self, text: str, reply_to: str = "") -> str:
        """A message to the person; its id."""
        await self.start()
        body: dict[str, Any] = {"content": text[:LONGEST], "allowed_mentions": {"parse": []}}
        if reply_to:
            body["message_reference"] = {"message_id": reply_to, "fail_if_not_exists": False}
        sent = await self._call("POST", f"/channels/{self.channel}/messages", json=body)
        return str(sent["id"])

    async def ask(self, text: str, wait: float = WAIT_S) -> str | None:
        """Ask the person, and wait for their answer; None when none came in `wait` seconds."""
        async with self.lock:
            message_id = await self.say(text)
            question = Question(message_id)
            self.open[message_id] = question
            self._keep_reading()
        try:
            return await asyncio.wait_for(asyncio.shield(question.answer), wait)
        except TimeoutError:
            await self.say("No answer came in time: this application is left for later.", reply_to=message_id)
            return None
        finally:
            self.open.pop(message_id, None)

    async def _read(self) -> None:
        """Reads the person's new messages while a question is open or the app listens, and gives each to the question it
        answers, or to the app's assistant."""
        while self.open or self.handler is not None:
            await asyncio.sleep(POLL_S)
            try:
                await self.start()
            except (DiscordError, httpx.HTTPError):
                continue
            try:
                new = await self._call("GET", f"/channels/{self.channel}/messages", params={"after": self.last_seen, "limit": 50})
            except (DiscordError, httpx.HTTPError):
                continue
            for message in sorted(new or [], key=lambda message: int(message["id"])):
                self.last_seen = str(message["id"])
                if str((message.get("author") or {}).get("id")) != self.user_id:
                    continue
                await self._route(message)

    async def _route(self, message: dict[str, Any]) -> None:
        text = str(message.get("content") or "").strip()
        replied = str((message.get("message_reference") or {}).get("message_id") or "")
        question = self.open.get(replied)
        # Not a Reply: with one question open, a code or a link answers it; anything else is a message for the assistant.
        if question is None and not replied and len(self.open) == 1 and (CODE_OR_LINK.search(text) or self.handler is None):
            question = next(iter(self.open.values()))
        if question is None and self.open and not replied and CODE_OR_LINK.search(text) and len(self.open) > 1:
            await self.say("Several applications are waiting: reply to the question you are answering (Reply on its message).", reply_to=str(message["id"]))
            return
        if question is None:
            await self._chat(text, str(message["id"]))
            return
        if not text:
            await self.say("That message has no text: send the code or the link as text.", reply_to=str(message["id"]))
            return
        if not question.answer.done():
            question.answer.set_result(text)
            await self.say("Got it, going on.", reply_to=str(message["id"]))

    async def _chat(self, text: str, message_id: str) -> None:
        """The person's message to the app: the assistant's answer, sent back as a reply to it."""
        if self.handler is None or not text:
            return
        try:
            answer = await self.handler(text)
        except Exception as error:  # noqa: BLE001  Said to the person, and the bot goes on listening.
            answer = f"Something went wrong: {error}"
        for start in range(0, len(answer), LONGEST):
            await self.say(answer[start : start + LONGEST], reply_to=message_id)

    async def close(self) -> None:
        self.handler = None
        if self.reader is not None:
            self.reader.cancel()
        await self.client.aclose()


def looks_like_user_id(text: str) -> bool:
    return bool(re.fullmatch(r"\d{15,21}", text.strip()))
