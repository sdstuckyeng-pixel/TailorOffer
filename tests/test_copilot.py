"""Applying by hand: the keys' work, the page's "received" told apart from a job page, long text pasted, never lost."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from aihawk import apply as apply_module
from aihawk import copilot as copilot_module
from aihawk.copilot import RECEIVED, FastTyping


@pytest.mark.parametrize(
    ("text", "received"),
    [
        ("Thank you for applying to Acme! We will be in touch.", True),
        ("Your application has been received.", True),
        ("Application submitted", True),
        ("We've received your application for Engineer", True),
        ("Thank you for your interest in Acme. Apply now", False),
        ("Senior Engineer - Apply for this job", False),
    ],
)
def test_a_received_page_is_told_apart_from_a_job_page(text: str, received: bool) -> None:
    assert bool(RECEIVED.search(text)) is received


class Page:
    """A browser whose field takes a paste when `pastes`, and records what was done."""

    def __init__(self, pastes: bool) -> None:
        self.pastes = pastes
        self.focused = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        self.calls.append((name, arguments or {}))
        text = "ok"
        if name == "browser_click":
            self.focused = True
        elif name == "browser_evaluate":
            state = "focused" if self.focused else "editable"
            text = json.dumps(state if arguments["expression"].endswith(", null)") else self.pastes)
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])


@pytest.fixture
def clipboard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    held = ["the person's own clipboard"]

    @contextmanager
    def fake(text: str):
        before = held[-1]
        held.append(text)
        try:
            yield True
        finally:
            held.append(before)

    monkeypatch.setattr(apply_module, "temporary_clipboard", fake)
    monkeypatch.setattr(apply_module, "clipboard_setup_issue", lambda: "")
    monkeypatch.setattr(apply_module, "sys", SimpleNamespace(platform="win32"))
    return held


LONG = "I built the telehealth backend at Amazon in Java and Spring Boot on AWS ECS, with RabbitMQ streaming."


def test_long_text_is_pasted_and_the_clipboard_put_back(clipboard: list[str]) -> None:
    page = Page(pastes=True)
    answer = asyncio.run(FastTyping(page).call_tool("browser_type", {"selector": "#why", "text": LONG}))
    assert "pasted" in answer.content[0].text
    assert [name for name, _ in page.calls] == [
        "browser_evaluate", "browser_click", "browser_evaluate", "browser_press_key", "browser_press_key", "browser_evaluate",
    ]
    assert clipboard[-1] == "the person's own clipboard"


def test_a_paste_that_did_not_land_is_reported_without_typing(clipboard: list[str]) -> None:
    page = Page(pastes=False)
    result = asyncio.run(FastTyping(page).call_tool("browser_type", {"selector": "#why", "text": LONG}))
    assert result.isError and "did not keep the pasted text" in result.content[0].text
    assert all(name != "browser_type" for name, _ in page.calls)


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_short_text_is_pasted(clipboard: list[str], platform: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apply_module, "sys", SimpleNamespace(platform=platform))
    page = Page(pastes=True)
    asyncio.run(FastTyping(page).call_tool("browser_type", {"selector": "#first", "text": "Alex"}))
    assert ("browser_press_key", {"key": "Control+v"}) in page.calls
    assert all(name != "browser_type" for name, _ in page.calls)
    assert clipboard == ["the person's own clipboard", "Alex", "the person's own clipboard"]


def test_copilot_reports_browser_download_progress(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = Page(pastes=False)

    async def list_tools():
        return SimpleNamespace(tools=[])

    @asynccontextmanager
    async def server(*_):
        yield page, ""

    async def open_browser(*_):
        progress = apply_module.NOTE.get()
        assert progress is not None
        for text in ("Downloading: 30%", "Downloading: 30%", "Downloading: 60%", ""):
            progress(text)

    monkeypatch.setattr(page, "list_tools", list_tools, raising=False)
    monkeypatch.setattr(copilot_module, "_server", server)
    monkeypatch.setattr(copilot_module, "_open_browser", open_browser)
    messages: list[str] = []
    config = SimpleNamespace(data_dir=tmp_path, browser_profile=tmp_path / "profile")
    pilot = copilot_module.Copilot(SimpleNamespace(config=config), tmp_path, messages.append, lambda *_: None)
    pilot.closing = True

    async def check():
        await pilot._run()
        assert apply_module.NOTE.get() is None

    asyncio.run(check())
    assert pilot.opened.is_set() and not pilot.failure
    assert messages == ["Downloading: 30%", "Downloading: 60%"]


class Uploads:
    """A page whose file input refuses the file, and whose `accepting` element takes it."""

    def __init__(self, accepting: str) -> None:
        self.accepting = accepting
        self.attached = False
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = arguments or {}
        self.calls.append((name, arguments))
        text, error = "ok", False
        if name == "browser_evaluate" and "upload|attach" in arguments["expression"]:
            text = json.dumps({"buttons": ["u8"], "holders": ["u7"], "labels": ["u9"]})
        elif name == "browser_evaluate":
            text = json.dumps(self.attached)
        elif name == "browser_upload_files":
            error = self.accepting not in arguments["selector"]
            self.attached = self.attached or not error
        return SimpleNamespace(isError=error, content=[SimpleNamespace(text=text)])


def copilot_on(page: Any, tmp_path: Any) -> copilot_module.Copilot:
    made = copilot_module.Copilot(SimpleNamespace(), tmp_path, lambda line: None, lambda number, how: None)
    made.browser = page
    return made


def test_batch_form_mounts_controls_before_filling(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk.quickfill import Filled

    page = Page(pastes=True)
    made = copilot_on(page, tmp_path)
    url = "https://jobs.ashbyhq.com/example/123"
    made.current = (1, copilot_module.Job("123", "Example", "Engineer", "", url, url, ""), None, "")
    made.session = SimpleNamespace(
        plugins=(), client=None, config=SimpleNamespace(model="model", data_dir=tmp_path),
        store=SimpleNamespace(account=lambda host: None, get=lambda job_id: None, answers=dict),
    )
    monkeypatch.setattr(copilot_module, "plugin_for", lambda *_: SimpleNamespace(form_url=lambda _: url + "/application"))

    async def fill_page(*_, **__):
        assert made.busy
        assert page.calls == [
            ("browser_navigate", {"url": url + "/application"}),
            ("browser_evaluate", {"expression": copilot_module.MOUNT_TOOLBAR}),
        ]
        return Filled()

    monkeypatch.setattr(copilot_module, "fill_page", fill_page)
    asyncio.run(made.quick_fill(go_to_form=True))


@pytest.mark.parametrize(("state", "message"), [
    ("disabled", "Rippling has disabled Apply"),
    ("unavailable", "press l to open it in your usual browser"),
])
def test_rippling_batch_reports_why_the_application_cannot_be_sent(tmp_path, monkeypatch: pytest.MonkeyPatch, state: str, message: str) -> None:
    from aihawk.quickfill import Filled

    class RipplingPage(Page):
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            if name == "browser_evaluate" and (arguments or {}).get("expression") == copilot_module.RIPPLING_APPLY:
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(state))])
            return await super().call_tool(name, arguments)

    page = RipplingPage(pastes=True)
    made = copilot_on(page, tmp_path)
    url = "https://ats.rippling.com/example/jobs/123/apply"
    made.current = (1, copilot_module.Job("123", "Example", "Engineer", "", url, url, ""), None, "")
    made.session = SimpleNamespace(
        plugins=(), client=None, config=SimpleNamespace(model="model", data_dir=tmp_path),
        store=SimpleNamespace(account=lambda host: None, get=lambda job_id: None, answers=dict),
    )
    reported: list[str] = []
    made.say = reported.append

    async def fill_page(*_, **__):
        return Filled(resume=True)

    monkeypatch.setattr(copilot_module, "fill_page", fill_page)
    filled = asyncio.run(made.quick_fill(go_to_form=True))
    assert message in filled.submit_issue
    assert reported[-1] == f"[1] {filled.submit_issue}"
    assert all(name != "browser_click" for name, _ in page.calls)


def test_a_hidden_resume_input_is_reached_through_the_button_beside_it(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copilot_module.asyncio, "sleep", _no_wait)
    page = Uploads(accepting="u9")
    made = copilot_on(page, tmp_path)
    assert asyncio.run(made._attach("f3", tmp_path / "cv.pdf")) is True
    # The visible button first (Greenhouse's Attach), then the box the input lies over (SmartRecruiters' dropzone, whose
    # centre is the transparent input), then the input itself, then its label.
    assert [arguments["selector"] for name, arguments in page.calls if name == "browser_upload_files"] == [
        '[data-aihawk="u8"]', '[data-aihawk="u7"]', '[data-aihawk="f3"]', '[data-aihawk="u9"]',
    ]
    assert [try_.split(":")[0] for try_ in made.upload_tries] == ["u8", "u7", "f3"]  # what did not work is said

    first = Uploads(accepting="u8")
    asyncio.run(copilot_on(first, tmp_path)._attach("f3", tmp_path / "cv.pdf"))
    assert [arguments["selector"] for name, arguments in first.calls if name == "browser_upload_files"] == ['[data-aihawk="u8"]']


async def _no_wait(seconds: float) -> None:
    return None


def test_the_resume_fallback_can_only_read_and_give_the_file(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copilot_module.asyncio, "sleep", _no_wait)
    pdf = tmp_path / "cv.pdf"
    pdf.write_bytes(b"%PDF")
    seen: dict[str, Any] = {}

    async def fill_form(browser: Any, tools: list[dict[str, Any]], *rest: Any, **options: Any) -> Any:
        seen["tools"] = {tool["function"]["name"] for tool in tools}
        seen["scope"] = rest[-1]
        seen["check_action"] = options["check_action"]
        return SimpleNamespace(status="ready", summary="attached")

    monkeypatch.setattr(copilot_module, "fill_form", fill_form)
    page = Uploads(accepting="nothing")

    async def file_inputs(name: str, arguments: dict[str, Any] | None = None) -> Any:
        if name == "browser_evaluate" and "input[type=file]" in arguments["expression"] and "around" in arguments["expression"]:
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps([{"id": "f3", "around": "Resume", "focused": False}]))])
        return await Uploads.call_tool(page, name, arguments)

    made = copilot_on(SimpleNamespace(call_tool=file_inputs), tmp_path)
    made.session = SimpleNamespace(
        plugins=(), client=None, config=SimpleNamespace(model="m"),
        store=SimpleNamespace(account=lambda host: None, get=lambda job_id: None, answers_text=lambda: "", answers=dict),
    )
    made.tools = [{"function": {"name": name}} for name in ("browser_click", "browser_type", "browser_upload_files", "browser_snapshot")]
    made.current = (1, copilot_module.Job("u", "Acme", "Engineer", "", "u", "u", ""), pdf, "cv")
    asyncio.run(made._resume())
    assert seen["tools"] == {"browser_upload_files", "browser_snapshot"}
    assert "nothing else" in seen["scope"]
    assert asyncio.run(seen["check_action"]("browser_navigate", {"url": "https://u/other"}))


def test_a_narrow_task_comes_before_the_rules() -> None:
    from aihawk.apply import instructions

    text = instructions("", scope="Attach the resume file, nothing else.")
    assert text.startswith("THIS TASK, which limits every rule below:\nAttach the resume file, nothing else.")
    assert "Fill every required field" in text


def test_smartrecruiters_resume_goes_to_its_dropzone_first(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copilot_module.asyncio, "sleep", _no_wait)

    class Zone(Uploads):
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            if name == "browser_evaluate" and "upload|attach" in (arguments or {}).get("expression", ""):
                self.calls.append((name, arguments or {}))
                text = json.dumps({"buttons": ["u1"], "holders": [], "labels": [], "dropzone": True})
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])
            return await super().call_tool(name, arguments)

    page = Zone(accepting="resume-upload")
    assert asyncio.run(copilot_on(page, tmp_path)._attach("q1", tmp_path / "cv.pdf")) is True
    assert [arguments["selector"] for name, arguments in page.calls if name == "browser_upload_files"] == [copilot_module.SMARTRECRUITERS_DROPZONE]
