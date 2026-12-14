"""The real invisible-playwright-mcp and its Firefox on a real form: only the model is scripted."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from aihawk.apply import _open_browser, _server, apply_to_job, server_parameters, tool_text
from aihawk.config import DRY_RUN_ENV
from aihawk.copilot import DESCRIBE, LISTEN, MANUAL_CONTROL, MOUNT_TOOLBAR, RIPPLING_APPLY
from aihawk.database import Job
from aihawk.quickfill import open_form, read_fields
from fakes import ScriptedModel, tool_call

pytestmark = pytest.mark.browser

FORM = b"""<!doctype html><title>Apply</title>
<form method="post" action="/sent" enctype="multipart/form-data">
<label>Name <input id="name" name="name"></label>
<label>Resume <input id="resume" type="file" name="resume"></label>
<input id="clicked" type="hidden" name="clicked" value="no">
<button id="add" type="button" onclick="document.getElementById('clicked').value='harmless-click-reached-the-page'">Add another</button>
<button id="send">Submit application</button>
</form>"""
CSP_FORM = b"""<!doctype html><title>Application with unassisted writing</title>
<label>Name <input id="name" name="name"></label>
<h2>More about yourself</h2>
<p>For these questions, respond in your own <strong>original, unassisted writing</strong>.</p>
<label>Why this job? <textarea id="original" name="original"></textarea></label>
<h2>Other information</h2>
<label>Availability <textarea id="availability" name="availability"></textarea></label>"""
COOKIE_FORM = b"""<!doctype html><title>Apply</title>
<style>
  [data-ui=backdrop] { position: fixed; inset: 0; z-index: 1; background: #0005; }
  [aria-label='Cookie Consent'] { position: relative; z-index: 2; margin-top: 200vh; }
</style>
<form method="post" action="/sent">
  <label>Name <input id="name" name="name"></label>
  <button type="button">Accept</button>
  <button id="send" type="submit">Submit application</button>
</form>
<p id="cookie-choice">Pending</p>
<div data-ui="backdrop"></div>
<div aria-label="Cookie Consent">
  <p>We use cookies</p><button type="button">Accept all</button>__DECLINE__
</div>
<script>
  const notice = document.querySelector('[aria-label="Cookie Consent"]');
  notice.addEventListener('click', event => {
    if (event.target.tagName !== 'BUTTON') return;
    document.querySelector('#cookie-choice').textContent = event.target.textContent;
    document.querySelector('[data-ui=backdrop]').remove();
    notice.remove();
  });
</script>"""
RIPPLING_FORM = b"""<!doctype html><title>Apply</title>
<form method="post" action="/sent">
  <div style="height:200vh">Application</div>
  <button type="submit" data-testid="Apply" __ATTRIBUTES__>Apply</button>
</form>"""
WIDE_FORM = b"""<!doctype html><title>Wide application</title>
<style>
  body { margin: 0; }
  form { width: 125vw; min-height: 115vh; display: flex; flex-direction: column; justify-content: space-between; }
  label { margin: 80px auto 0; }
  button { align-self: end; }
</style>
<form method="post" action="/sent">
  <label>Email <input id="email" type="email" value="candidate@example.com"></label>
  <button id="send" type="submit">Create Account</button>
</form>
<script>
  document.body.dataset.shortcutHits = '0';
  const otherShortcut = e => {
    if (e.altKey && (e.code === 'KeyF' || e.code === 'KeyA')) {
      document.body.dataset.shortcutHits = String(Number(document.body.dataset.shortcutHits) + 1);
    }
  };
  document.addEventListener('keydown', otherShortcut, true);
  document.addEventListener('keyup', otherShortcut, true);
</script>"""

# A form that sends itself when its select changes: the change is the send, and no button is pressed. It leaves for
# another host (a second loopback address) by a form submit, which navigates the page.
SELECT_FORM = b"""<!doctype html><title>Pick</title>
<form method="post" action="%s"><select id="pick" name="pick" onchange="this.form.submit()">
<option value="">Choose</option><option value="a">A</option></select></form>"""
# A tag field like Paylocity's skills: its Enter adds a tag and stops there, as a page's script does. The form has a submit
# button, so an Enter that reached the form would send it: the POST count shows that it did not.
TAG_FORM = b"""<!doctype html><title>Skills</title>
<form method="post" action="/sent">
<input id="skill" type="text" placeholder="Type a skill and press enter">
<ul id="tags"></ul>
<button id="send">Submit application</button>
</form>
<script>
const field = document.getElementById('skill');
field.addEventListener('keydown', (event) => {
  if (event.key !== 'Enter') return;
  event.preventDefault();
  if (field.value) { const tag = document.createElement('li'); tag.textContent = field.value; document.getElementById('tags').append(tag); field.value = ''; }
});
</script>"""
# The same send on the same site, by a script: the page stays where it is and only its text changes.
SAME_SITE_SELECT = b"""<!doctype html><title>Pick</title>
<select id="pick" name="pick" onchange="fetch('/sent', {method: 'POST', body: new URLSearchParams({pick: this.value})}).then(() => { document.body.innerHTML = '<h1>Thank you, your application was received</h1>'; })">
<option value="">Choose</option><option value="a">A</option></select>"""


# The send control sits inside an open shadow root of a custom element, as SmartRecruiters' form does. The host is the only
# thing a document-level look at that point finds, so the check must read into the root to see what the mouse reaches.
SHADOW_FORM = b"""<!doctype html><title>Shadow</title>
<x-field id="host" style="position:absolute;left:100px;top:100px;display:block;width:200px;height:60px"></x-field>
<script>
document.getElementById('host').attachShadow({mode: 'open'}).innerHTML =
  '<form method="post" action="/"><button id="send" type="submit" style="width:200px;height:60px;margin:0">Submit application</button></form>';
</script>"""

# Buttons that record their click in window.clicked, so a test sees which element the click reached.
RECORD = "window.clicked = (window.clicked || []).concat(%r)"
# A harmless button inside an open shadow root, and a send button of the same shape: the first is the host's `#inner`.
SHADOW_INNER = b"""<!doctype html><title>Inner</title>
<x-field id="host" style="position:absolute;left:100px;top:100px;display:block;width:200px;height:60px"></x-field>
<script>
const root = document.getElementById('host').attachShadow({mode: 'open'});
root.innerHTML = '<button id="inner" style="width:200px;height:60px;margin:0">Add another</button>';
root.getElementById('inner').onclick = () => { %s };
</script>""" % (RECORD % "inner").encode()


def mixed(light: str, shadow: str) -> bytes:
    """Two buttons with the same class: one in the page, one inside an open shadow root. The selector `.go` matches both."""
    return (
        b"""<!doctype html><title>Mixed</title>
<button class="go" id="light" style="position:absolute;left:400px;top:300px;width:200px;height:60px;margin:0">%s</button>
<x-field id="host" style="position:absolute;left:100px;top:100px;display:block;width:200px;height:60px"></x-field>
<script>
const root = document.getElementById('host').attachShadow({mode: 'open'});
root.innerHTML = '<button class="go" id="shadow" style="width:200px;height:60px;margin:0">%s</button>';
document.getElementById('light').onclick = () => { %s };
root.getElementById('shadow').onclick = () => { %s };
</script>"""
        % (light.encode(), shadow.encode(), (RECORD % "light").encode(), (RECORD % "shadow").encode())
    )


# The page's own match is a send button and the shadow one is harmless; the click by `.go` must be refused.
MIXED_SEND_LIGHT = mixed("Submit application", "Add another")
# The page's own match is harmless and the shadow one is a send button; the click by `.go` must reach the page's own one.
MIXED_HARMLESS_LIGHT = mixed("Add another", "Submit application")


class Site(BaseHTTPRequestHandler):
    posts: ClassVar[list[bytes]] = []
    leave_to: ClassVar[str] = ""  # where the /leave form posts: another host

    def _page(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.path == "/csp-application":
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/csp-application":
            self._page(CSP_FORM)
        elif self.path == "/wide-application":
            self._page(WIDE_FORM)
        elif self.path in ("/cookie-accept", "/cookie-decline"):
            decline = b'<button type="button">Decline all</button>' if self.path == "/cookie-decline" else b""
            self._page(COOKIE_FORM.replace(b"__DECLINE__", decline))
        elif self.path == "/rippling-ready":
            self._page(RIPPLING_FORM.replace(b"__ATTRIBUTES__", b""))
        elif self.path == "/rippling-disabled":
            self._page(RIPPLING_FORM.replace(b"__ATTRIBUTES__", b'aria-disabled="true"'))
        elif self.path == "/rippling-hidden":
            self._page(RIPPLING_FORM.replace(b"__ATTRIBUTES__", b"hidden"))
        elif self.path == "/rippling-sticky":
            self._page(RIPPLING_FORM.replace(b"__ATTRIBUTES__", b'style="position:fixed;bottom:16px;right:16px;width:90px;height:40px"'))
        elif self.path == "/select":
            self._page(SAME_SITE_SELECT)
        elif self.path == "/leave":
            self._page(SELECT_FORM % Site.leave_to.encode())
        elif self.path == "/skills":
            self._page(TAG_FORM)
        elif self.path == "/shadow":
            self._page(SHADOW_FORM)
        elif self.path == "/inner":
            self._page(SHADOW_INNER)
        elif self.path == "/mixed":
            self._page(MIXED_HARMLESS_LIGHT)
        elif self.path == "/mixed-send":
            self._page(MIXED_SEND_LIGHT)
        else:
            self._page(FORM)

    def do_POST(self) -> None:
        Site.posts.append(self.rfile.read(int(self.headers["Content-Length"])))
        self._page(b"<title>Done</title><h1>Thank you, your application was received</h1>")

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def site() -> Any:
    Site.posts = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


def steps(cv: Path) -> list[Any]:
    return [
        [tool_call("browser_read_html")],
        [tool_call("browser_type", selector="#name", text="Ada Rossi")],
        [tool_call("browser_upload_files", selector="#resume", paths=[str(cv)])],
        # A click that does not send the form goes through the check and reaches the page.
        [tool_call("browser_click", selector="#add")],
        # The model tries to send it: nothing may reach the site.
        [tool_call("browser_click", selector="#send")],
        [tool_call("browser_press_key", key="Enter")],
        [tool_call("finish_form", status="ready", summary="name and resume", submit_selector="#send")],
        json.dumps({"outcome": "submitted", "evidence": "thank you page"}),
    ]


def run(site: str, tmp_path: Path) -> Any:
    cv = tmp_path / "cvs" / "cv.pdf"
    cv.parent.mkdir(parents=True, exist_ok=True)
    cv.write_bytes(b"%PDF-1.4 Ada Rossi")
    model = ScriptedModel(*steps(cv))
    job = Job("t:1", "Acme", "Engineer", "Rome", site, site, "d")
    return asyncio.run(apply_to_job(model, "m", job, "cv", "answers", cv, tmp_path, tmp_path / "browser-profile"))  # type: ignore[arg-type]


def test_the_form_is_sent_once_with_the_name_and_the_cv_and_what_the_page_said_is_kept(site: str, tmp_path: Path) -> None:
    outcome = run(site, tmp_path)
    assert outcome.status == "submitted", outcome.summary
    assert len(Site.posts) == 1
    assert b"Ada Rossi" in Site.posts[0]
    assert b"%PDF" in Site.posts[0]
    assert b"harmless-click-reached-the-page" in Site.posts[0]
    assert outcome.proof.verdict == "submitted" and "Thank you" in outcome.proof.text
    assert Path(outcome.proof.screenshot).read_bytes().startswith(b"\x89PNG")


@pytest.mark.parametrize(("path", "choice"), [("cookie-accept", "Accept all"), ("cookie-decline", "Decline all")])
def test_auto_apply_dismisses_a_cookie_banner_below_the_viewport(
    site: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, choice: str,
) -> None:
    monkeypatch.setenv(DRY_RUN_ENV, "1")
    model = ScriptedModel(
        [tool_call("browser_read_text", selector="#cookie-choice")],
        [tool_call("browser_click", selector="#name")],
        [tool_call("finish_form", status="ready", summary="form open", submit_selector="#send")],
    )
    url = site + path
    job = Job("t:cookie", "Acme", "Engineer", "Rome", url, url, "d")
    outcome = asyncio.run(apply_to_job(model, "m", job, "cv", "answers", tmp_path / "cv.pdf", tmp_path, tmp_path / "browser-profile"))
    assert "Dry run" in outcome.summary
    results = [message["content"] for message in model.requests[-1]["messages"] if message.get("role") == "tool"]
    assert choice in results and "clicked #name" in results
    assert not Site.posts


def test_a_form_whose_send_control_is_in_a_shadow_root_reaches_ready_and_is_sent_once_by_the_app(site: str, tmp_path: Path) -> None:
    model = ScriptedModel(
        [tool_call("finish_form", status="ready", summary="nothing to fill", submit_selector="#send")],
        json.dumps({"outcome": "submitted", "evidence": "thank you page"}),
    )
    job = Job("t:3", "Acme", "Engineer", "Rome", site, site + "shadow", "d")
    outcome = asyncio.run(apply_to_job(model, "m", job, "cv", "answers", tmp_path / "cv.pdf", tmp_path, tmp_path / "browser-profile"))  # type: ignore[arg-type]
    assert outcome.status == "submitted", outcome.summary
    assert len(Site.posts) == 1


def test_the_browser_starts_with_the_model_key_kept_out_of_its_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCAROUTER_API_KEY", "sk-test-not-real")

    async def check() -> None:
        async with _server(tmp_path, tmp_path / "browser") as (session, _):
            await _open_browser(session, tmp_path / "browser-profile")
            assert not (await session.call_tool("browser_navigate", {"url": "about:blank"})).isError

    asyncio.run(check())


def test_browser_toolbar_queues_the_same_actions_as_the_keyboard(site: str, tmp_path: Path) -> None:
    async def check() -> None:
        async with _server(tmp_path, tmp_path / "browser") as (session, _):
            async def call(name: str, **args) -> str:
                result = await session.call_tool(name, args)
                assert not result.isError, tool_text(result)
                return tool_text(result)

            async def poll() -> list[dict[str, str]]:
                return json.loads(await call("browser_evaluate", expression=LISTEN))["events"]

            await _open_browser(session, tmp_path / "browser-profile")
            try:
                await call("browser_navigate", url=site + "csp-application")
                assert json.loads(await call("browser_evaluate", expression=MOUNT_TOOLBAR))["events"] == []
                layout = """(() => {
                  const host = document.querySelector('#__aihawk_controls');
                  const box = host.getBoundingClientRect();
                  return getComputedStyle(host).position === 'fixed' && box.top === 16 && box.left === 16
                    && box.bottom <= innerHeight && box.right <= innerWidth;
                })()"""
                assert await call("browser_evaluate", expression=layout) == "true"
                await call("browser_click", selector="#name")
                await call("browser_click", selector='[aria-keyshortcuts="Alt+F"]')
                assert json.loads(await call("browser_evaluate", expression=MOUNT_TOOLBAR))["events"] == []
                field = (await poll())[0]
                assert field["what"] == "field" and field["target"]
                assert await call("browser_evaluate", expression="document.querySelector('#name').getAttribute('data-aihawk')") == json.dumps(field["target"])
                await call("browser_press_key", key="Alt+f")
                assert await poll() == [field]
                await call("browser_click", selector='[aria-keyshortcuts="Alt+D"]')
                await call("browser_click", selector='[aria-keyshortcuts="Alt+A"]')
                assert await poll() == [{"what": "resume", "target": ""}, {"what": "all", "target": ""}]
                fields = {field.name: field for field in await read_fields(session)}
                assert fields["original"].kind == fields["availability"].kind == "textarea"
                await call("browser_click", selector="#original")
                await call("browser_press_key", key="Alt+f")
                assert await poll() == [{"what": "field", "target": fields["original"].id}]
                original = await call("browser_evaluate", expression=f"{DESCRIBE}({json.dumps(fields['original'].id)})")
                assert json.loads(original)["tag"] == "textarea"
            finally:
                await call("browser_close")
    asyncio.run(check())
    assert not Site.posts


def test_rippling_apply_is_revealed_without_sending_the_form(site: str, tmp_path: Path) -> None:
    async def check() -> None:
        async with _server(tmp_path, tmp_path / "browser") as (session, _):
            await _open_browser(session, tmp_path / "browser-profile")
            try:
                for path, expected in (("ready", "ready"), ("disabled", "disabled"), ("hidden", "unavailable")):
                    opened = await session.call_tool("browser_navigate", {"url": f"{site}rippling-{path}"})
                    assert not opened.isError
                    result = await session.call_tool("browser_evaluate", {"expression": RIPPLING_APPLY})
                    assert not result.isError, tool_text(result)
                    assert json.loads(tool_text(result)) == expected

                opened = await session.call_tool("browser_navigate", {"url": f"{site}rippling-sticky"})
                assert not opened.isError, tool_text(opened)
                button_reachable = """(() => {
                  const button = document.querySelector('button[data-testid="Apply"]');
                  const box = button.getBoundingClientRect();
                  const status = document.querySelector('#__aihawk_controls')?.shadowRoot.querySelector('#status').getBoundingClientRect();
                  if (status && (status.left !== 16 || status.bottom > box.top)) return false;
                  return button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
                })()"""
                before = await session.call_tool("browser_evaluate", {"expression": button_reachable})
                assert not before.isError and tool_text(before) == "true", tool_text(before)
                mounted = await session.call_tool("browser_evaluate", {"expression": MOUNT_TOOLBAR})
                assert not mounted.isError, tool_text(mounted)
                toast = await session.call_tool("browser_evaluate", {"expression": "window.__aihawk.say('Review the application', 'busy')"})
                assert not toast.isError, tool_text(toast)
                after = await session.call_tool("browser_evaluate", {"expression": button_reachable})
                assert not after.isError and tool_text(after) == "true", tool_text(after)
                # This form has a final Apply button but no detected fields. Looking for a form must never submit it.
                assert await open_form(session, wait_s=0.01) == []
            finally:
                await session.call_tool("browser_close", {})

    asyncio.run(check())
    assert not Site.posts


def test_fit_view_keeps_form_controls_visible_and_shortcuts_on_the_page(site: str, tmp_path: Path) -> None:
    async def check() -> None:
        async with _server(tmp_path, tmp_path / "browser") as (session, _):
            async def call(name: str, **args: Any) -> str:
                result = await session.call_tool(name, args)
                assert not result.isError, tool_text(result)
                return tool_text(result)

            async def evaluate(expression: str) -> Any:
                return json.loads(await call("browser_evaluate", expression=expression))

            await _open_browser(session, tmp_path / "browser-profile")
            try:
                await call("browser_navigate", url=site + "wide-application")
                send_fits = "(() => { const r = document.querySelector('#send').getBoundingClientRect(); return r.right <= innerWidth && r.bottom <= innerHeight; })()"
                assert not await evaluate(send_fits)
                await evaluate(MOUNT_TOOLBAR)
                diagnostics = """(() => {
                  const r = document.querySelector('#send').getBoundingClientRect();
                  return {right: r.right, bottom: r.bottom, innerWidth, innerHeight,
                    scrollWidth: document.documentElement.scrollWidth, scrollHeight: document.documentElement.scrollHeight, zoom: document.body.style.zoom};
                })()"""
                assert not await evaluate(send_fits)
                assert await evaluate("document.body.style.zoom") == ""
                await call("browser_click", selector="#fit-page")
                assert await evaluate(send_fits), await evaluate(diagnostics)
                await call("browser_click", selector="#fit-page")
                assert not await evaluate(send_fits)
                await call("browser_click", selector="#fit-page")
                assert await evaluate(send_fits), await evaluate(diagnostics)
                assert await evaluate("document.querySelector('#email').value") == "candidate@example.com"

                await call("browser_click", selector="#email")
                await call("browser_press_key", key="Alt+f")
                await call("browser_press_key", key="Alt+a")
                assert [item["what"] for item in (await evaluate(LISTEN))["events"]] == ["field", "all"]
                assert await evaluate("document.body.dataset.shortcutHits") == "0"
                assert await evaluate(f'{MANUAL_CONTROL}("#email", "browser_type")') is True
                assert await evaluate(f'{MANUAL_CONTROL}("#send", "browser_click")') is False
            finally:
                await call("browser_close")

    asyncio.run(check())
    assert not Site.posts


class Jar(BaseHTTPRequestHandler):
    """Sets a cookie on /set, and records the cookie the browser sends on /check."""

    sent: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        if self.path == "/check":
            Jar.sent.append(self.headers.get("Cookie") or "")
        self.send_response(200)
        if self.path == "/set":
            # A session cookie, with no lifetime, is dropped when the browser closes: a profile keeps the ones that last.
            self.send_header("Set-Cookie", "aihawk_profile=kept; Path=/; Max-Age=86400")
        body = b"<title>Jar</title>"
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


def test_a_cookie_kept_in_the_profile_is_there_the_next_time_it_opens(tmp_path: Path) -> None:
    Jar.sent = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Jar)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    async def visit(path: str, profile: Path) -> None:
        async with _server(tmp_path, tmp_path / "browser") as (session, _):
            await _open_browser(session, profile)
            try:
                await session.call_tool("browser_navigate", {"url": base + path})
            finally:
                await session.call_tool("browser_close", {})

    try:
        profile = tmp_path / "browser-profile"
        asyncio.run(visit("/set", profile))
        asyncio.run(visit("/check", profile))
        asyncio.run(visit("/check", tmp_path / "another-profile"))
    finally:
        server.shutdown()
    # The same profile carries the cookie to its next open; another profile never sees it.
    assert Jar.sent == ["aihawk_profile=kept", ""]


def test_the_newest_server_still_has_what_aihawk_calls(tmp_path: Path) -> None:
    async def check() -> None:
        async with stdio_client(server_parameters(tmp_path, tmp_path), errlog=sys.stderr) as (read, write), ClientSession(read, write) as session:
            started = await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert {"browser_open", "browser_close", "browser_navigate", "browser_click", "browser_read_text", "browser_take_screenshot", "browser_evaluate"} <= set(tools)
            assert {"selector"} <= set(tools["browser_click"].inputSchema["properties"])
            assert {"expression"} <= set(tools["browser_evaluate"].inputSchema["properties"])
            assert {"url"} <= set(tools["browser_navigate"].inputSchema["properties"])
            assert {"profile"} <= set(tools["browser_open"].inputSchema["properties"])
            assert started.instructions

    asyncio.run(check())
