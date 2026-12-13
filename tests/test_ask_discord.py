"""Asking the person on Discord for a mailed code: each reply goes to the question it answers, and none in time is None."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from aihawk import apply as apply_module
from aihawk import ask_discord
from aihawk.ask_discord import Discord, load_settings, save_settings

ME = "111111111111111111"
BOT = "999999999999999999"


class FakeDiscord:
    """Discord's REST API for one direct-message channel: what the bot sends, and the person's replies, scripted by a test."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.next_id = 1000
        self.replies: list[tuple[str, str]] = []  # (text, which question's text it replies to; "" for none), given once asked

    def add(self, author: str, text: str, reply_to: str = "") -> dict[str, Any]:
        self.next_id += 1
        message = {"id": str(self.next_id), "author": {"id": author}, "content": text}
        if reply_to:
            message["message_reference"] = {"message_id": reply_to}
        self.messages.append(message)
        return message

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/users/@me/channels"):
            return httpx.Response(200, json={"id": "42"})
        if request.method == "POST":
            body = json.loads(request.content)
            sent = self.add(BOT, body["content"], (body.get("message_reference") or {}).get("message_id", ""))
            return httpx.Response(200, json=sent)
        after = int(request.url.params.get("after", "0"))
        if self.replies and any(message["author"]["id"] == BOT for message in self.messages):
            # The person answers once the questions are out.
            for text, to in self.replies:
                target = next((m["id"] for m in self.messages if m["author"]["id"] == BOT and to and to in m["content"]), "")
                self.add(ME, text, target)
            self.replies = []
        newer = [message for message in self.messages if int(message["id"]) > after]
        if request.url.params.get("limit") == "1":
            newer = self.messages[-1:]
        return httpx.Response(200, json=list(reversed(newer)))

    def bot(self) -> Discord:
        client = httpx.AsyncClient(base_url=ask_discord.API, transport=httpx.MockTransport(self.handler))
        return Discord("token", ME, client)


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_discord, "POLL_S", 0)
    monkeypatch.setattr(apply_module, "SEND_POLL_S", 0)


def test_one_question_takes_any_reply() -> None:
    fake = FakeDiscord()
    fake.replies = [("482913", "")]
    assert asyncio.run(fake.bot().ask("[3] Acme wants the code")) == "482913"
    assert any(m["content"] == "Got it, going on." for m in fake.messages)


def test_each_reply_goes_to_the_question_it_replies_to() -> None:
    fake = FakeDiscord()
    fake.replies = [("code-for-beta", "Beta"), ("code-for-acme", "Acme")]

    async def both() -> list[str | None]:
        bot = fake.bot()
        return list(await asyncio.gather(bot.ask("[1] Acme wants the code"), bot.ask("[2] Beta wants the code")))

    assert asyncio.run(both()) == ["code-for-acme", "code-for-beta"]


def test_no_reply_in_time_is_none_and_the_person_is_told() -> None:
    fake = FakeDiscord()
    assert asyncio.run(fake.bot().ask("[3] Acme wants the code", wait=0.05)) is None
    assert "left for later" in fake.messages[-1]["content"]


def test_settings_keep_the_token_sealed(tmp_path: Path) -> None:
    save_settings(tmp_path, "the-token", ME)
    assert "the-token" not in (tmp_path / "discord.json").read_text(encoding="utf-8")
    assert load_settings(tmp_path) == ("the-token", ME)
    assert load_settings(tmp_path / "nowhere") is None


def test_the_form_asks_the_person_and_types_what_they_say(tmp_path: Path) -> None:
    from fakes import ScriptedBrowser, ScriptedModel, tool_call
    from test_apply import JOB, SUBMIT, VERIFIED, ready

    asked: list[str] = []

    async def ask(question: str) -> str | None:
        asked.append(question)
        return "482913"

    model = ScriptedModel(
        [tool_call("ask_person_for_code", question="the code Acme emailed")], [tool_call("browser_type", selector="#code", text="482913")], ready(), VERIFIED,
    )
    token = apply_module.ASK.set(ask)
    try:
        outcome = asyncio.run(
            apply_module.run_on_page(ScriptedBrowser({"#send": SUBMIT}), [], model, "m", JOB, "cv", "answers", Path("cv.pdf"), tmp_path / "p.png")  # type: ignore[arg-type]
        )
    finally:
        apply_module.ASK.reset(token)
    assert outcome.status == "submitted" and asked == ["the code Acme emailed"]
    # The model was offered the tool and told the person's answer.
    assert any(tool["function"]["name"] == "ask_person_for_code" for tool in model.requests[0]["tools"])
    assert any("The candidate answered: 482913" in str(message) for message in model.requests[1]["messages"])


def test_no_answer_ends_the_form_as_no_code(tmp_path: Path) -> None:
    from fakes import ScriptedBrowser, ScriptedModel, tool_call
    from test_apply import JOB, SUBMIT

    async def ask(question: str) -> str | None:
        return None

    model = ScriptedModel([tool_call("ask_person_for_code", question="the code")])
    token = apply_module.ASK.set(ask)
    try:
        outcome = asyncio.run(
            apply_module.run_on_page(ScriptedBrowser({"#send": SUBMIT}), [], model, "m", JOB, "cv", "answers", Path("cv.pdf"), tmp_path / "p.png")  # type: ignore[arg-type]
        )
    finally:
        apply_module.ASK.reset(token)
    assert (outcome.status, outcome.reason) == ("blocked", apply_module.NO_CODE_REASON)


def test_without_discord_the_tool_is_not_offered(tmp_path: Path) -> None:
    from fakes import ScriptedBrowser, ScriptedModel
    from test_apply import JOB, SUBMIT, VERIFIED, ready

    model = ScriptedModel(ready(), VERIFIED)
    asyncio.run(apply_module.run_on_page(ScriptedBrowser({"#send": SUBMIT}), [], model, "m", JOB, "cv", "answers", Path("cv.pdf"), tmp_path / "p.png"))  # type: ignore[arg-type]
    assert all(tool["function"]["name"] != "ask_person_for_code" for tool in model.requests[0]["tools"])


def test_a_message_that_answers_no_question_goes_to_the_assistant_and_its_answer_comes_back() -> None:
    fake = FakeDiscord()

    async def scenario() -> list[str]:
        bot = fake.bot()
        heard: list[str] = []

        async def handler(text: str) -> str:
            heard.append(text)
            return f"You said {text}"

        bot.listen(handler)
        await bot.start()
        fake.add(ME, "how is it going?")
        for _ in range(50):
            await asyncio.sleep(0)
            if heard:
                break
        await asyncio.sleep(0.01)
        await bot.close()
        return heard

    assert asyncio.run(scenario()) == ["how is it going?"]
    assert any(m["author"]["id"] == BOT and m["content"] == "You said how is it going?" for m in fake.messages)


def test_with_a_question_open_a_code_answers_it_and_words_go_to_the_assistant() -> None:
    fake = FakeDiscord()
    fake.replies = [("status", ""), ("482913", "")]

    async def scenario() -> tuple[str | None, list[str]]:
        bot = fake.bot()
        heard: list[str] = []

        async def handler(text: str) -> str:
            heard.append(text)
            return "All fine."

        bot.listen(handler)
        answer = await bot.ask("[3] Acme wants the code")
        await bot.close()
        return answer, heard

    assert asyncio.run(scenario()) == ("482913", ["status"])


class Steered:
    """The app as the assistant sees it, recording what it was asked to do."""

    def __init__(self) -> None:
        self.done: list[tuple[str, Any]] = []

    def status(self) -> str:
        return "Nothing is running. 89 jobs: 6 sent, 3 failed."

    def list_jobs(self, kind: str) -> str:
        self.done.append(("list_jobs", kind))
        return "#18 T. Rowe Price - Engineer: x blocked"

    def job_details(self, number: int) -> str:
        return f"#{number}"

    def start_run(self, mode: str, numbers: list[int], count: int = 0, when: str = "now") -> str:
        self.done.append((mode, numbers))
        return "Started."

    def cancel_job(self, number: int) -> str:
        self.done.append(("cancel", number))
        return "Cancelling."

    def clear_queue(self) -> str:
        return "The queue is empty."

    def stop_run(self) -> str:
        return "Stopping."

    def set_parallel(self, count: int) -> str:
        return "ok"

    def set_retry(self, on: bool) -> str:
        self.done.append(("retry", on))
        return "ok"


def test_the_assistant_uses_the_app_tools_and_answers_in_words() -> None:
    from aihawk.assistant import Assistant
    from fakes import ScriptedModel, tool_call

    app = Steered()
    model = ScriptedModel(
        [tool_call("set_retry", on=True), tool_call("start", call_id="c2", mode="dry_run", numbers=[18])],
        "Started a dry run of job 18, with failed jobs retried.",
    )
    model_answer = asyncio.run(Assistant(model, "m", app).answer("try the failed T. Rowe Price one again, without sending"))  # type: ignore[arg-type]
    assert model_answer == "Started a dry run of job 18, with failed jobs retried."
    assert app.done == [("retry", True), ("dry_run", [18])]
