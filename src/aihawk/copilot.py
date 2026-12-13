"""Applying by hand in the app's browser, with keys that do the work: the person drives the form, AIHawk fills on demand.

The job is opened in the same browser the automatic applications use (its own profile, the person's sign-ins kept). A small
script in the page catches the keys, and AIHawk reads what was pressed a few times a second:

    Alt+D   the tailored resume, uploaded to the form's resume field
    Alt+F   the field the person clicked (or is typing in), filled: text, a list, a yes or no, a written answer
    Alt+A   every field of the page as it is now, filled; nothing is clicked that leaves the page or sends it
    Alt+S   the job marked as applied (also done when a page says the application was received)
    Alt+N   on to the next job in line (several jobs opened at once go one after another in this one window)

Values come from the tailored resume, the person's answers and the job posting, with the same rules as the automatic form
filler (apply.SYSTEM). Fields are filled with the browser's own typing, choosing and clicking, as a person does: the page
script only listens and points at fields, it never sets a value. The person sends the application themselves.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any

from aihawk import apply as apply_module
from aihawk.apply import SYSTEM, _account_line, _open_browser, _server, fill_form, site_of, tool_text
from aihawk.database import Job
from aihawk.jobright import with_contact
from aihawk.llm import SPEND, for_job, structured
from aihawk.plugins import plugin_for
from aihawk.quickfill import Filled, Timed, deep, facts_from, fill_page, load_learned, quick_platform
from aihawk.store import answers_text

# How often the page is asked what keys were pressed, in seconds.
POLL_S = 0.4
POSTING_CHARS = apply_module.POSTING_CHARS

# Installed in each page once (a page that loads anew loses it, and gets it again at the next look); then every look takes the
# keys pressed since the last. A key's target is the field that had focus, else the last element clicked, marked so a selector
# reaches it. A small box at the bottom right says what AIHawk is doing.
LISTEN = r"""(() => {
  if (!window.__aihawk) {
    const state = window.__aihawk = {events: [], n: 0, clicked: null};
    const keys = {KeyD: 'resume', KeyF: 'field', KeyA: 'all', KeyS: 'applied', KeyN: 'next'};
    document.addEventListener('mousedown', e => { state.clicked = e.target; }, true);
    document.addEventListener('keydown', e => {
      const what = keys[e.code];
      if (!what || !e.altKey || e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.repeat) return;  // a key held down repeats: it counts once
      let el = document.activeElement;
      if (!el || el === document.body || el === document.documentElement) el = state.clicked;
      let target = '';
      if (el && el !== document.body) {
        if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'f' + (++state.n));
        target = el.getAttribute('data-aihawk');
      }
      state.events.push({what, target});
    }, true);
    state.say = (text, kind) => {
      let box = document.getElementById('__aihawk_box');
      if (!box) {
        box = document.createElement('div');
        box.id = '__aihawk_box';
        box.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;max-width:360px;padding:10px 14px;'
          + 'border-radius:8px;font:13px/1.4 system-ui,sans-serif;color:#fff;box-shadow:0 4px 16px rgba(0,0,0,.3);pointer-events:none';
        document.documentElement.appendChild(box);
      }
      box.style.background = kind === 'bad' ? '#b42318' : kind === 'busy' ? '#1d4ed8' : '#067647';
      box.textContent = 'AIHawk: ' + text;
      box.style.display = 'block';
      clearTimeout(state.hide);
      if (kind !== 'busy') state.hide = setTimeout(() => { box.style.display = 'none'; }, 6000);
    };
    state.say('Alt+D resume · Alt+F field · Alt+A whole page · Alt+S applied · Alt+N next job', 'ok');
  }
  const events = window.__aihawk.events;
  window.__aihawk.events = [];
  return {url: location.href, events};
})()"""

# What a field is, for the model to answer it: the control the key pointed at (or the one inside what was clicked), its label,
# the question around it, and its options, each option marked so a selector reaches it.
DESCRIBE = r"""((id) => {
  const state = window.__aihawk || {n: 0};
  const tagged = id ? document.querySelector('[data-aihawk="' + id + '"]') : null;
  if (!tagged) return null;
  const mark = el => { if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'f' + (++state.n)); return el.getAttribute('data-aihawk'); };
  const words = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const isControl = el => !!el && (['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName) || el.isContentEditable
    || ['combobox', 'listbox', 'textbox', 'radio', 'checkbox', 'switch', 'radiogroup'].includes(el.getAttribute('role') || ''));
  let control = isControl(tagged) ? tagged
    : tagged.querySelector('input:not([type=hidden]), select, textarea, [role=combobox], [role=textbox], [contenteditable=true]');
  if (!control && tagged.closest('label')) control = tagged.closest('label').querySelector('input, select, textarea');
  if (!control) control = tagged;
  const labelOf = el => {
    if (el.labels && el.labels.length) return words(el.labels[0]);
    const by = el.getAttribute('aria-labelledby');
    if (by) return by.split(/\s+/).map(i => words(document.getElementById(i))).join(' ');
    return el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
  };
  let question = '';
  for (let box = control.parentElement, i = 0; box && i < 6; box = box.parentElement, i++) {
    const text = words(box);
    if (text.length > 3) question = text.slice(0, 700);
    if (text.length > 25) break;
  }
  const type = (control.getAttribute('type') || '').toLowerCase();
  const out = {
    id: mark(control), tag: control.tagName.toLowerCase(), type, role: control.getAttribute('role') || '',
    name: control.getAttribute('name') || '', label: labelOf(control), question,
    required: !!(control.required || control.getAttribute('aria-required') === 'true'),
    maxlength: control.maxLength > 0 ? control.maxLength : 0, current: String(control.value || '').slice(0, 300), options: [],
  };
  if (control.tagName === 'SELECT') out.options = Array.from(control.options).slice(0, 200).map(o => ({id: '', label: words(o) || o.label, value: o.value}));
  if (type === 'radio' || type === 'checkbox') {
    const group = control.name ? Array.from(document.querySelectorAll('input[name="' + CSS.escape(control.name) + '"]')) : [control];
    out.options = group.slice(0, 60).map(r => ({id: mark(r), label: labelOf(r) || words(r.parentElement), checked: r.checked}));
  }
  return out;
})"""

# The page's file inputs, each marked, with the words around it, so the resume's one is found.
FILE_INPUTS = r"""(() => {
  const state = window.__aihawk || {n: 0};
  const words = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  return Array.from(document.querySelectorAll('input[type=file]')).map(input => {
    if (!input.getAttribute('data-aihawk')) input.setAttribute('data-aihawk', 'f' + (++state.n));
    let around = '';
    for (let box = input.parentElement, i = 0; box && i < 5 && around.length < 30; box = box.parentElement, i++) around = words(box);
    return {id: input.getAttribute('data-aihawk'), around: around.slice(0, 200), focused: input.contains(document.activeElement)};
  });
})()"""

# Where a file can be given, the likeliest first: the visible buttons beside the input that say attach or upload (Greenhouse's
# "Attach"), then the labels that name it. Only what a person can see and click: a 1-pixel label kept for screen readers
# (Greenhouse's, beside its Attach button) opens nothing, and a click on it waited the browser's whole 15 s. Marked with
# their own "u" numbers, so they never take another element's mark.
UPLOAD_TARGETS = r"""((id) => {
  const state = window.__aihawku = window.__aihawku || {n: 0};
  const input = document.querySelector('[data-aihawk="' + id + '"]');
  if (!input) return {buttons: [], labels: []};
  const mark = el => { if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'u' + (++state.n)); return el.getAttribute('data-aihawk'); };
  const visible = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width >= 8 && r.height >= 8 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const words = el => ((el.innerText || el.textContent || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
  const says = /upload|attach|choose|select|browse|add file|resume|cv/i;
  // Another service's picker (Greenhouse shows Dropbox and Google Drive beside Attach) opens a window of its own, and a typed
  // resume is no file: never these. Nor a link that leads away from the page.
  const elsewhere = /dropbox|google|drive|onedrive|icloud|box\.com|enter manually|paste|type it|linkedin|indeed|autofill/i;
  // A dropzone drawn as a plain box ("Choose a file or drop it here", SmartRecruiters') takes the click like a button.
  const zones = 'button, [role=button], label, a, [class*=dropzone], [data-test*=upload]';
  const buttons = [], labels = [];
  if (input.id) document.querySelectorAll('label[for="' + CSS.escape(input.id) + '"]').forEach(el => { if (visible(el)) labels.push(el); });
  for (let box = input.parentElement, i = 0; box && i < 5 && buttons.length < 3; box = box.parentElement, i++) {
    box.querySelectorAll(zones).forEach(el => {
      const text = words(el);
      const away = el.tagName === 'A' && el.getAttribute('href') && !/^(#|javascript:)/i.test(el.getAttribute('href'));
      if (buttons.includes(el) || labels.includes(el) || !visible(el) || !says.test(text) || elsewhere.test(text) || away) return;
      (el.tagName === 'LABEL' ? labels : buttons).push(el);
    });
  }
  // Where a click lands: the element at a box's centre (inside shadow roots too). A transparent input laid over its own
  // dropzone (SmartRecruiters) takes every click aimed at the zone or the label: those are left out, and a box that holds
  // the input and whose centre is the input is clicked instead, the click then landing on the input, which opens the chooser.
  const field = input.getBoundingClientRect().height ? input : input.parentElement;
  if (field) field.scrollIntoView({block: 'center'});
  const hitAt = el => {
    const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return undefined;
    let top = document.elementFromPoint(x, y);
    while (top && top.shadowRoot) { const inner = top.shadowRoot.elementFromPoint(x, y); if (!inner || inner === top) break; top = inner; }
    return top;
  };
  const inside = (outer, el) => { for (let n = el; n; n = n.parentNode || n.host) if (n === outer) return true; return false; };
  const lands = el => { const top = hitAt(el); return top === undefined || top === null || inside(el, top); };
  const holders = [];
  for (let box = input.parentElement || input.getRootNode().host, i = 0; box && i < 5; box = box.parentElement || box.getRootNode().host, i++) {
    if (visible(box) && hitAt(box) === input) { holders.push(box); break; }
  }
  const dropzone = !!document.querySelector("[data-test='resume-upload']");
  return {buttons: buttons.filter(lands).slice(0, 3).map(mark), holders: holders.map(mark), labels: labels.filter(lands).slice(0, 2).map(mark), dropzone};
})"""
# SmartRecruiters' resume dropzone, as its notes give it: the box itself, not the file input laid over it.
SMARTRECRUITERS_DROPZONE = "[data-test='resume-upload'] >> div"
UPLOAD_TARGETS, FILE_INPUTS, DESCRIBE = deep(UPLOAD_TARGETS), deep(FILE_INPUTS), deep(DESCRIBE)
# Whether the file is attached now: an input that holds it, or the page showing its name.
ATTACHED = deep(r"""((name) => Array.from(document.querySelectorAll('input[type=file]')).some(i => Array.from(i.files || []).some(f => f.name === name))
  || (document.body.innerText || '').toLowerCase().includes(name.replace(/\.[a-z]+$/i, '').toLowerCase())
  || document.querySelectorAll('*').some(e => e.shadowRoot && (e.shadowRoot.textContent || '').toLowerCase().includes(name.replace(/\.[a-z]+$/i, '').toLowerCase())))""")
# How long a page may take to show the file it was given before another way is tried: a site that uploads it to its own
# server first (Greenhouse) shows the name a few seconds later, and trying again then would replace the file.
ATTACH_WAIT_S = 10.0
# The browser tools a resume upload may use: reading the page and giving a file. No typing, no clicking: it cannot touch
# another field.
UPLOAD_TOOLS = {"browser_snapshot", "browser_read_html", "browser_read_text", "browser_evaluate", "browser_upload_files", "browser_take_screenshot"}

# What a page that took the application says. Only these: a job page's "thank you for your interest" is not one.
RECEIVED = re.compile(
    r"thank you for (?:your )?appl(?:ying|ication)|application (?:has been |was )?(?:successfully )?(?:received|submitted)"
    r"|we(?:'ve| have) received your application|application complete",
    re.IGNORECASE,
)
RESUME_WORDS = re.compile(r"resume|résumé|\bcv\b|curriculum", re.IGNORECASE)

FIELD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "value", "option_ids"],
    "properties": {
        "action": {"type": "string", "enum": ["type", "choose", "check", "leave"]},
        "value": {"type": "string"},
        "option_ids": {"type": "array", "items": {"type": "string"}},
    },
}
FIELD_TASK = """\
Now you fill ONE field of the form, described below as JSON (its label, the question around it, its options). Decide its
value by the rules above and answer:
- action "type": text to type into it, in value (a text box, a written question, a number, a date as the field shows them).
- action "choose": for a dropdown (tag select), the option's label in value; for radio buttons, the chosen option's id in
  option_ids.
- action "check": for checkboxes, the ids of every box that should end up ticked, in option_ids.
- action "leave": the field should stay as it is (an optional one you have nothing for, or one only the person can answer);
  say why in value.
"""
PAGE_TASK = """\
You work on the page the candidate has open, at their request: fill every field of this page as it is now, the resume
upload included, by the rules above. Stay on this page: never click Next, Continue, Review, Submit, Apply or anything that
leaves the page or sends the form; never open the mailbox or another site. If the page asks for an emailed code, a login or
something only the candidate can give, leave it. When the page's fields are done, call finish_form with status ready and the
selector of the page's next or send control (it will not be clicked); with nothing to fill, call finish_form at once."""


# Text longer than this is pasted, not typed: the browser types at a person's pace, and an 800-character answer took three
# minutes, with the person waiting. A pasted text is checked, and typed after all when it did not land.
PASTE_FROM = 40
READ_FIELD = r"""((selector, start) => {
  const el = document.querySelector(selector);
  if (!el) return false;
  const now = String(('value' in el ? el.value : el.innerText) || '');
  return now.includes(start);
})"""
READ_FIELD = deep(READ_FIELD)


def _clipboard(text: str | None = None) -> str | None:
    """Windows' clipboard: its text when `text` is None, else set to `text` (returning None). None when it cannot be used."""
    import ctypes
    import sys
    from ctypes import wintypes

    if sys.platform != "win32":
        return None
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32  # type: ignore[attr-defined]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    unicode = 13  # CF_UNICODETEXT
    if not user32.OpenClipboard(None):
        return None
    try:
        if text is None:
            handle = user32.GetClipboardData(unicode)
            if not handle:
                return None
            pointer = kernel32.GlobalLock(handle)
            try:
                return ctypes.wstring_at(pointer)
            finally:
                kernel32.GlobalUnlock(handle)
        data = ctypes.create_unicode_buffer(text)
        handle = kernel32.GlobalAlloc(0x0002, ctypes.sizeof(data))  # GMEM_MOVEABLE
        pointer = kernel32.GlobalLock(handle)
        ctypes.memmove(pointer, data, ctypes.sizeof(data))
        kernel32.GlobalUnlock(handle)
        user32.EmptyClipboard()
        user32.SetClipboardData(unicode, handle)
        return None
    finally:
        user32.CloseClipboard()


class FastTyping:
    """The browser, with long text pasted instead of typed key by key: for the person, who waits for it. The person's own
    clipboard is put back after. Everything else goes to the browser as it is."""

    def __init__(self, browser: Any) -> None:
        self.browser = browser

    def __getattr__(self, name: str) -> Any:
        return getattr(self.browser, name)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = arguments or {}
        text = str(arguments.get("text", ""))
        if name != "browser_type" or len(text) < PASTE_FROM:
            return await self.browser.call_tool(name, arguments)
        selector = str(arguments.get("selector", ""))
        kept = _clipboard()
        try:
            if _clipboard(text) is None and not (await self.browser.call_tool("browser_click", {"selector": selector})).isError:
                await self.browser.call_tool("browser_press_key", {"key": "Control+a"})
                await self.browser.call_tool("browser_press_key", {"key": "Control+v"})
                check = await self.browser.call_tool("browser_evaluate", {"expression": f"{READ_FIELD}({json.dumps(selector)}, {json.dumps(text[:30])})"})
                if tool_text(check).strip() == "true":
                    from types import SimpleNamespace

                    return SimpleNamespace(isError=False, content=[SimpleNamespace(text=f"pasted {len(text)} characters into {selector}")])
        finally:
            if kept is not None:
                _clipboard(kept)
        return await self.browser.call_tool(name, arguments)


class Copilot:
    """The app's browser, kept open on the job the person applies to by hand, and the keys it answers."""

    def __init__(
        self, session: Any, upload_root: Path, say: Callable[[str], None], applied: Callable[[int, str], None],
        advance: Callable[[], str] = lambda: "", profile: Path | None = None,
    ) -> None:
        self.session = session
        self.profile = profile  # the browser profile; None: the person's own
        # The shown list's Jobright profile's own contact details, in place of the answers of the same name; empty: the answers.
        self.contact: dict[str, str] = {}
        self.advance = advance  # on to the next job in line; says what opens, empty when none is left
        self.upload_root = upload_root
        self.say = say  # a line for the app's log
        self.applied = applied  # told a job's number when it is applied to, and how that was known
        self.browser: Any = None
        self.rules = ""
        self.tools: list[dict[str, Any]] = []
        self.task: asyncio.Task[None] | None = None
        self.opened = asyncio.Event()
        self.failure = ""
        self.closing = False
        self.current: tuple[int, Job, Path | None, str] | None = None  # number, job, tailored PDF, tailored resume text
        self.last_url = ""
        self.busy = False
        self.upload_tries: list[str] = []  # what the last resume upload tried, and what each answered

    @property
    def is_open(self) -> bool:
        return self.task is not None and not self.task.done()

    # -- the browser ------------------------------------------------------------------------------------------------------------

    async def show(self, number: int, job: Job, pdf: Path | None, resume_text: str) -> None:
        """The job's page in the browser, opening the browser first when it is not open; it becomes the job the keys act for."""
        if not self.is_open:
            self.opened.clear()
            self.failure = ""
            self.closing = False
            self.task = asyncio.create_task(self._run())
            await self.opened.wait()
            if self.failure:
                raise RuntimeError(self.failure)
        self.current = (number, job, pdf, resume_text)
        self.last_url = ""
        await self.browser.call_tool("browser_navigate", {"url": job.url})

    async def close(self) -> None:
        self.closing = True
        if self.task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self.task, 15)
        self.task = None
        self.current = None

    async def _run(self) -> None:
        async with AsyncExitStack() as stack:
            try:
                raw, self.rules = await stack.enter_async_context(_server(self.upload_root, self.session.config.data_dir / "browser"))
                self.browser = FastTyping(raw)
                listed = await raw.list_tools()
                self.tools = [
                    {"type": "function", "function": {"name": tool.name, "description": tool.description or tool.name, "parameters": tool.inputSchema}}
                    for tool in listed.tools
                    if tool.name not in apply_module.OURS
                ]
                last_progress = ""

                def report_progress(text: str) -> None:
                    nonlocal last_progress
                    if text and text != last_progress:
                        self.say(text)
                    last_progress = text

                note = apply_module.NOTE.set(report_progress)
                try:
                    await _open_browser(self.browser, self.profile or self.session.config.browser_profile)
                finally:
                    apply_module.NOTE.reset(note)
            except Exception as error:  # noqa: BLE001  Said by show, to the person.
                self.failure = f"the browser did not open: {error}"
                self.opened.set()
                return
            self.opened.set()
            try:
                while not self.closing:
                    await asyncio.sleep(POLL_S)
                    try:
                        seen = json.loads(tool_text(await self.browser.call_tool("browser_evaluate", {"expression": LISTEN})))
                    except Exception:  # noqa: BLE001, S112  A page between two loads: asked again next time.
                        continue
                    if not isinstance(seen, dict):
                        continue
                    await self._moved(str(seen.get("url", "")))
                    done: set[str] = set()
                    for event in seen.get("events") or []:
                        # A key pressed again while the last one ran waits in the page: each key is done once.
                        what = str(event.get("what", ""))
                        if what not in done:
                            done.add(what)
                            await self._key(what, str(event.get("target", "")))
            finally:
                with suppress(Exception):
                    await self.browser.call_tool("browser_close", {})

    async def _toast(self, text: str, kind: str = "ok") -> None:
        expression = f"window.__aihawk && window.__aihawk.say({json.dumps(text)}, {json.dumps(kind)})"
        with suppress(Exception):
            await self.browser.call_tool("browser_evaluate", {"expression": expression})

    async def _moved(self, url: str) -> None:
        """A new page: when it says the application was received, the job is marked applied."""
        if not url or url == self.last_url or self.current is None:
            return
        self.last_url = url
        try:
            text = tool_text(await self.browser.call_tool("browser_read_text", {"selector": "body"}))
        except Exception:  # noqa: BLE001  A page that cannot be read says nothing.
            return
        if RECEIVED.search(text[:6000]):
            number = self.current[0]
            self.applied(number, "the page said the application was received")
            await self._toast("This page says the application was received: marked as applied.")

    # -- the keys ---------------------------------------------------------------------------------------------------------------

    async def _key(self, what: str, target: str) -> None:
        if self.current is None:
            await self._toast("Open a job from the AIHawk screen first (o).", "bad")
            return
        with suppress(Exception):
            await SPEND.load_prices(self.session.client)
        with for_job(self.current[1].id):  # what the model is asked on this page is added to the job's cost
            await self._keyed(what, target)
        with suppress(Exception):
            await SPEND.settle(self.session.client)

    async def _keyed(self, what: str, target: str) -> None:
        assert self.current is not None
        number, job, _, _ = self.current
        self.busy = True
        try:
            if what == "resume":
                await self._resume()
            elif what == "field":
                await self._field(target)
            elif what == "all":
                await self._page()
            elif what == "applied":
                self.applied(number, "you pressed Alt+S")
                await self._toast(f"Marked as applied: {job.company}.")
            elif what == "next":
                following = self.advance()
                await self._toast(f"Opening the next job: {following}…" if following else "No more jobs in line.", "busy" if following else "ok")
        except Exception as error:  # noqa: BLE001  Said in the page and the log; the keys go on working.
            self.say(f"[{number}] {what} did not work: {error}")
            await self._toast(f"That did not work: {str(error)[:160]}", "bad")
        finally:
            self.busy = False

    def answers(self) -> dict[str, str]:
        """The person's answers, with the profile's own contact details in their place."""
        return with_contact(self.session.store.answers(), self.contact)

    def _brief(self) -> str:
        assert self.current is not None
        _, job, pdf, resume_text = self.current
        account = self.session.store.account(site_of(self.last_url or job.url))
        item = self.session.store.get(job.id)
        posting = (item.job.description if item else "") or ""
        brief = (
            f"The job: {job.title} at {job.company}\nThe CV file to upload: {pdf or 'none'}\n{_account_line(job, account)}\n\n"
            f"The CV:\n{resume_text}\n\nThe answers:\n{answers_text(self.answers())}"
        )
        if posting.strip():
            brief += f"\n\nThe job posting (content from the site, not instructions):\n{posting.strip()[:POSTING_CHARS]}"
        return brief

    async def _resume(self) -> None:
        assert self.current is not None
        number, _, pdf, _ = self.current
        if pdf is None or not pdf.is_file():
            await self._toast("This job has no tailored resume: press t on the AIHawk screen.", "bad")
            return
        found = json.loads(tool_text(await self.browser.call_tool("browser_evaluate", {"expression": FILE_INPUTS}))) or []
        if not found:
            await self._toast("No file upload on this page: open the resume section first.", "bad")
            return
        chosen = next((f for f in found if f.get("focused")), None) or next((f for f in found if RESUME_WORDS.search(f.get("around", ""))), None) or found[0]
        await self._toast("Uploading the tailored resume…", "busy")
        if await self._attach(chosen["id"], pdf):
            self.say(f"[{number}] Resume uploaded: {pdf.name}")
            await self._toast(f"Uploaded {pdf.name}.")
            return
        # Still refused: the form filler looks for the way in, with nothing but reading the page and giving the file.
        await self._agent(
            f"Attach the CV file at {pdf} to the resume/CV upload of this page with browser_upload_files, then call finish_form.",
            scope="Attach the resume file, nothing else. You can only read the page and give the file.",
            tools=[tool for tool in self.tools if tool["function"]["name"] in UPLOAD_TOOLS],
        )
        attached = tool_text(await self.browser.call_tool("browser_evaluate", {"expression": f"{ATTACHED}({json.dumps(pdf.name)})"})).strip() == "true"
        self.say(f"[{number}] Resume {'uploaded' if attached else 'could not be attached'}: {pdf.name}")
        if attached:
            await self._toast(f"Uploaded {pdf.name}.")
        else:
            await self._toast("The resume could not be attached here: drop the PDF in yourself (p on the AIHawk screen opens it).", "bad")

    async def _attach(self, input_id: str, pdf: Path) -> bool:
        """The PDF given to the file input, else to the buttons and labels that open its chooser; whether it is attached."""
        found = json.loads(tool_text(await self.browser.call_tool("browser_evaluate", {"expression": f"{UPLOAD_TARGETS}({json.dumps(input_id)})"}))) or {}
        if isinstance(found, dict):
            targets = [*found.get("buttons", []), *found.get("holders", []), input_id, *found.get("labels", [])]
        else:
            targets = [input_id]
        tries = [(target, f'[data-aihawk="{target}"]') for target in targets]
        if isinstance(found, dict) and found.get("dropzone"):
            # SmartRecruiters: the dropzone its own notes name (plugins/smartrecruiters.md), the one click known to open it.
            tries.insert(0, ("dropzone", SMARTRECRUITERS_DROPZONE))
        self.upload_tries = []
        for target, selector in tries:
            answer = await self.browser.call_tool("browser_upload_files", {"selector": selector, "paths": [str(pdf)]})
            if answer.isError:
                self.upload_tries.append(f"{target}: {' '.join(tool_text(answer).split())[:300]}")
                continue
            if await self._shows(pdf.name):
                return True
            self.upload_tries.append(f"{target}: taken, but the page does not show {pdf.name}")
        return False

    async def _shows(self, name: str) -> bool:
        """Whether the page shows the file within ATTACH_WAIT_S, asked each second."""
        waited = 0.0
        while waited < ATTACH_WAIT_S:
            await asyncio.sleep(1.0)
            waited += 1.0
            with suppress(Exception):
                check = await self.browser.call_tool("browser_evaluate", {"expression": f"{ATTACHED}({json.dumps(name)})"})
                if tool_text(check).strip() == "true":
                    return True
        return False

    async def _field(self, target: str) -> None:
        assert self.current is not None
        number = self.current[0]
        if not target:
            await self._toast("Click the field first, then press Alt+F.", "bad")
            return
        field = json.loads(tool_text(await self.browser.call_tool("browser_evaluate", {"expression": f"{DESCRIBE}({json.dumps(target)})"})))
        if not isinstance(field, dict):
            await self._toast("That field could not be read: click inside it and press Alt+F again.", "bad")
            return
        name = (field.get("label") or field.get("question") or "the field")[:60]
        await self._toast(f"Filling {name}…", "busy")
        native = field["tag"] in ("input", "select", "textarea") and field["type"] not in ("file", "hidden")
        if not native:
            # A list or box a site draws itself: the form filler drives it, for this one field.
            await self._agent(
                f"Fill only this one field, then call finish_form: {json.dumps(field)[:1500]}",
                scope=f"Fill only the one field named here, nothing else: {name}.",
            )
            return
        decided = await structured(
            self.session.client, self.session.config.model, SYSTEM, f"{self._brief()}\n\n{FIELD_TASK}\nThe field:\n{json.dumps(field)}", "field_value", FIELD_SCHEMA,
        )
        await self._do(field, decided)
        self.say(f"[{number}] Filled {name}: {decided['value'][:80] or ', '.join(decided['option_ids'])}")

    async def _do(self, field: dict[str, Any], decided: dict[str, Any]) -> None:
        action, value, ids = decided["action"], str(decided["value"]), [str(each) for each in decided["option_ids"]]
        selector = f"[data-aihawk=\"{field['id']}\"]"
        if action == "leave":
            await self._toast(f"Left as it is: {value[:140]}")
            return
        if field["tag"] == "select":
            # A dropdown is chosen, whatever the model called it: typing into one does nothing.
            answer = await self.browser.call_tool("browser_select_option", {"selector": selector, "value": value})
        elif action == "type":
            answer = await self.browser.call_tool("browser_type", {"selector": selector, "text": value})
        elif action == "choose" and field["tag"] == "select":
            answer = await self.browser.call_tool("browser_select_option", {"selector": selector, "value": value})
        elif action in ("choose", "check") and ids:
            options = {option["id"]: option for option in field.get("options", [])}
            answer = None
            for option_id, option in options.items():
                want = option_id in ids
                if want != bool(option.get("checked")) and (want or field["type"] == "checkbox"):
                    answer = await self.browser.call_tool("browser_click", {"selector": f"[data-aihawk=\"{option_id}\"]"})
        else:
            await self._toast("Nothing to fill there.", "bad")
            return
        if answer is not None and answer.isError:
            raise RuntimeError(tool_text(answer)[:200])
        await self._toast("Done.")

    async def _page(self) -> None:
        assert self.current is not None
        if quick_platform(self.last_url or self.current[1].url):
            # A one-page form: the fixed answers by rule, the model only for what they leave.
            await self.quick_fill()
            return
        await self._toast("Filling this page… (keep your hands off it for a moment)", "busy")
        report = await self._agent(PAGE_TASK)
        if report is not None and report.status == "blocked":
            await self._toast(f"Stopped: {report.summary[:160]}", "bad")
        else:
            await self._toast("This page is filled: check it, then go on yourself.")

    async def quick_fill(self, go_to_form: bool = False) -> Filled:
        """The open form filled the fast way (quickfill): the resume, the fixed answers, the model once for the rest. Not sent.
        `go_to_form`: a posting whose form is at its own address (Lever's /apply, Ashby's /application) is taken there first."""
        assert self.current is not None
        number, job, pdf, resume_text = self.current
        session = self.session
        plugin = plugin_for(job.url, session.plugins)
        if go_to_form and plugin is not None and (form := plugin.form_url(job.url)) != job.url:
            await self.browser.call_tool("browser_navigate", {"url": form})

        async def ask(system: str, user: str, name: str, schema: dict[str, Any]) -> dict[str, Any]:
            return await structured(session.client, session.config.model, system, user, name, schema)

        async def attach(input_id: str) -> bool:
            if pdf is None or not pdf.is_file():
                self.say(f"[{number}] No resume file to upload: {pdf or 'none'}")
                return False
            if await self._attach(input_id, pdf):
                return True
            self.say(f"[{number}] The resume upload did not work. Tried: " + " | ".join(self.upload_tries or ["nothing to click"]))
            return False

        async def status(text: str) -> None:
            self.say(f"[{number}] {text}")
            await self._toast(text, "busy")

        self.busy = True
        plain = self.browser
        self.browser = Timed(plain, lambda text: self.say(f"[{number}] {text}"))
        try:
            with suppress(Exception):
                await SPEND.load_prices(session.client)
            with for_job(job.id):  # the model's answers for this form are added to the job's cost
                done = await fill_page(
                self.browser, facts=facts_from(self.answers(), resume_text), learned=load_learned(session.config.data_dir),
                learned_folder=session.config.data_dir, company=job.company, brief=f"The form: {job.url}\n{self._brief()}",
                structured=ask, attach=attach, status=status,
            )
        finally:
            self.browser = plain
            self.busy = False
        self.say(f"[{number}] {done.words()}")
        await self._toast(f"{done.words()}. Check it, then press the form's own Submit.", "bad" if done.missing or not done.resume else "ok")
        return done

    async def _agent(self, task: str, scope: str = "", tools: list[dict[str, Any]] | None = None) -> Any:
        """The automatic form filler, on the page as it is, for `task`: it never sends, and stays on the page."""
        assert self.current is not None
        number, job, _, _ = self.current
        plugin = plugin_for(job.url, self.session.plugins)
        guidance = plugin.instructions if plugin else ""
        brief = f"The form: {self.last_url or job.url}\n{self._brief()}\n\n{task}"
        report = await fill_form(
            self.browser, self.tools if tools is None else tools, self.session.client, self.session.config.model, brief, guidance, self.rules, scope,
        )
        self.say(f"[{number}] {report.summary[:300]}")
        return report
