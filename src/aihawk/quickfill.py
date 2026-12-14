"""Filling a one-page application form fast: fixed answers by rule, the AI only for the questions they leave.

The page's fields are read in one look (labels, questions, options). Each field the person's answers cover is filled by
rule, with no model: name, email, phone, links, location, the yes-or-no questions on work authorization and sponsorship,
the demographic ones, how they heard of the job, the boxes that only acknowledge. What is left goes to the model in one
request, all fields together. A choice the model made for a general question (not one naming this company) is kept in
form-answers.json and taken from there next time, so the model is asked less and less.

It never sends: the person reviews the form and presses its own Submit.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aihawk.apply import DEEP_ONE, SYSTEM, deep, dismiss_cookie_notice, tool_text
from aihawk.jobright import FILL_PLATFORMS, PROFILE_DISCLOSURES, platform_of
from aihawk.store import OWN_ANSWERS

# The platforms whose form is one page with no account: the ones filled this way. Others keep the model-driven filling.
QUICK_PLATFORMS = FILL_PLATFORMS
LEARNED_FILE = "form-answers.json"
# How long a form may take to appear after the page opens (React forms draw themselves a moment later).
FORM_WAIT_S = 20.0
FORM_POLL_S = 1.0
FORM_OPEN_TRIES = 2
# A form with fewer fields than this is not open yet: an "Apply" button may open it.
FEW_FIELDS = 3
# Waits after opening a list or typing into a search box, for its options to show.
LIST_WAIT_S = 0.6
SEARCH_WAIT_S = 4.0
SEARCH_POLL_S = 0.5
# A resume upload that did not take is tried this many times in all, this long apart.
UPLOAD_TRIES = 3
UPLOAD_AGAIN_S = 2.0
# How long a form must stay the same before it is taken as drawn.
SETTLE_S = 1.0
# After the resume is uploaded, a moment for the site to fill fields from it (Lever, Greenhouse).
RESUME_SETTLE_S = 1.0
# Answering a question can reveal more fields. Usually the first pass covers the entire form.
FOLLOW_UP_PASSES = 2

# Every field of the page, in one look. Each is marked with data-aihawk (a "q" number, apart from the keys' own marks) so
# a selector reaches it. Radio and checkbox inputs come as groups, and so do Yes/No buttons drawn as buttons (Ashby).
FIELDS = r"""(() => {
  const state = window.__aihawkq = window.__aihawkq || {n: 0};
  const mark = el => { if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'q' + (++state.n)); return el.getAttribute('data-aihawk'); };
  const words = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const shown = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const labelOf = el => {
    if (el.labels && el.labels.length) return words(el.labels[0]);
    const by = el.getAttribute('aria-labelledby');
    const root = el.getRootNode && el.getRootNode().getElementById ? el.getRootNode() : document;
    if (by) return by.split(/\s+/).map(i => words(root.getElementById(i))).join(' ').trim();
    return (el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim();
  };
  const questionOf = (el, own) => {
    const set = el.closest('fieldset');
    if (set) { const legend = set.querySelector('legend'); if (legend && words(legend)) return words(legend).slice(0, 500); }
    const group = el.closest('[role=radiogroup],[role=group]');
    if (group && labelOf(group)) return labelOf(group).slice(0, 500);
    // The nearest words around it that are not its own (each of a group's options, a label inside the box): a label
    // given only as a hint ("Start typing...") is no words on the page, and the heading beside the box is the question.
    const owns = (Array.isArray(own) ? own : [own || '']).filter(o => o).sort((a, b) => b.length - a.length);
    for (let box = el.parentElement, i = 0; box && i < 8; box = box.parentElement, i++) {
      const text = words(box);
      let rest = text;
      for (const o of owns) rest = rest.split(o).join(' ');
      if (rest.replace(/[*✱\s]/g, '').length > 1) return text.slice(0, 500);
    }
    return '';
  };
  // What to click for a choice: the box itself when it can be seen, else its label (Workable keeps the real radio
  // hidden under a styled label: a click on the box waits for it in vain), else what holds it.
  const clickable = r => {
    const box = r.getBoundingClientRect(), s = getComputedStyle(r);
    if (box.width >= 8 && box.height >= 8 && s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) > 0.05) return r;
    const label = r.labels && r.labels[0];
    if (label && shown(label)) return label;
    return shown(r.parentElement) ? r.parentElement : r;
  };
  // Boxes of one question that share no name (Ashby: one checkbox per option, each its own): the nearest box around
  // it that holds several of them and no other kind of field.
  const siblings = (el, type) => {
    for (let box = el.parentElement, i = 0; box && i < 6; box = box.parentElement, i++) {
      const all = Array.from(box.querySelectorAll('input[type=' + type + ']'));
      const other = box.querySelector('input:not([type=' + type + ']):not([type=hidden]), select, textarea, [role=combobox]');
      if (other) return [el];
      if (all.length > 1 && all.length <= 40) return all;
    }
    return [el];
  };
  const required = (el, text) => !!(el.required || el.getAttribute('aria-required') === 'true' || /[*✱]\s*$|^\s*[*✱]/.test(text || ''));
  const empty = text => !text || /^(select|choose|--|please select|start typing)/i.test(text);
  const out = [], groups = new Set(), grouped = new Set();
  for (const el of document.querySelectorAll('input, select, textarea, [role=combobox], [contenteditable=true]')) {
    if (el.closest('#__aihawk_box')) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || (tag === 'input' ? 'text' : '')).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'password', 'search'].includes(type)) continue;
    if (type === 'radio' || type === 'checkbox') {
      if (grouped.has(el)) continue;
      const named = el.name ? Array.from(el.getRootNode().querySelectorAll('input[type=' + type + '][name="' + CSS.escape(el.name) + '"]')) : [];
      const group = named.length > 1 ? named : siblings(el, type);
      const key = type + ':' + (named.length > 1 ? el.name : mark(group[0]));
      if (groups.has(key)) continue;
      groups.add(key);
      group.forEach(r => grouped.add(r));
      if (!group.some(r => shown(r) || (r.labels && r.labels[0] && shown(r.labels[0])) || shown(r.parentElement))) continue;
      const options = group.map(r => ({id: mark(r), click: mark(clickable(r)), label: labelOf(r) || words(r.parentElement), checked: r.checked}));
      const single = type === 'checkbox' && group.length === 1;
      const question = questionOf(group[0], options.map(o => o.label));
      out.push({id: options[0].id, kind: single ? 'check' : type, label: single ? options[0].label : '', question,
        required: group.some(r => required(r, '')) || required(group[0], question.slice(0, 200)), options,
        current: options.filter(o => o.checked).map(o => o.label).join(', '), name: el.name || '', maxlength: 0});
      continue;
    }
    if (type === 'file') {
      out.push({id: mark(el), kind: 'file', label: labelOf(el), question: questionOf(el, ''), required: !!el.required, options: [],
        current: el.files && el.files.length ? el.files[0].name : '', name: (el.name || el.id || ''), maxlength: 0});
      continue;
    }
    // A hidden twin a site keeps for its own validation (Greenhouse's beside each list): not a field.
    if (!shown(el) || el.disabled || el.getAttribute('aria-hidden') === 'true') continue;
    const role = el.getAttribute('role') || '';
    const combo = role === 'combobox' || el.getAttribute('aria-autocomplete') === 'list' || el.getAttribute('aria-haspopup') === 'listbox';
    if (el.readOnly && !combo) continue;
    const kind = tag === 'select' ? 'select' : tag === 'textarea' ? 'textarea' : combo ? 'combobox' : el.isContentEditable ? 'textarea'
      : (['email', 'tel', 'url', 'number', 'date'].includes(type) ? type : 'text');
    const label = labelOf(el);
    const item = {id: mark(el), kind, label, question: questionOf(el, label), required: required(el, label), options: [], current: '',
      name: el.getAttribute('name') || el.id || '', maxlength: el.maxLength > 0 ? el.maxLength : 0};
    if (tag === 'select') {
      item.options = Array.from(el.options).filter(o => o.value !== '').slice(0, 300).map(o => ({id: o.value, label: words(o) || o.label, checked: o.selected}));
      item.current = el.value ? words(el.options[el.selectedIndex]) : '';
    } else if (combo) {
      const box = el.closest('[class*="control"]') || el.parentElement;
      const shownText = words(box);
      item.current = el.value || (empty(shownText) ? '' : shownText);
    } else {
      item.current = String(('value' in el ? el.value : el.innerText) || '').slice(0, 300);
    }
    out.push(item);
  }
  for (const yes of document.querySelectorAll('button')) {
    if (!/^yes$/i.test(words(yes)) || !shown(yes)) continue;
    const parent = yes.parentElement;
    const buttons = Array.from(parent.children).filter(b => b.tagName === 'BUTTON');
    if (buttons.length < 2 || buttons.length > 4 || !buttons.some(b => /^no$/i.test(words(b)))) continue;
    const key = 'b:' + mark(parent);
    if (groups.has(key)) continue;
    groups.add(key);
    const options = buttons.map(b => ({id: mark(b), label: words(b),
      checked: b.getAttribute('aria-pressed') === 'true' || /(^|[_-])(selected|active|checked)/i.test(b.className)}));
    const question = questionOf(parent, words(parent));
    out.push({id: options[0].id, kind: 'buttons', label: '', question, required: required(parent, question.slice(0, 200)), options,
      current: options.filter(o => o.checked).map(o => o.label).join(', '), name: '', maxlength: 0});
  }
  return {url: location.href, fields: out};
})()"""

# The options a list shows once opened: every visible row, marked.
OPTIONS = r"""(() => {
  const state = window.__aihawkq = window.__aihawkq || {n: 0};
  const mark = el => { if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'q' + (++state.n)); return el.getAttribute('data-aihawk'); };
  const shown = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  return Array.from(document.querySelectorAll('[role=option]')).filter(shown).slice(0, 200)
    .map(o => ({id: mark(o), label: (o.innerText || o.textContent || '').replace(/\s+/g, ' ').trim(), checked: o.getAttribute('aria-selected') === 'true'}));
})()"""

# The buttons and links that open a form, marked: what `open_form` may click.
OPENERS = r"""(() => {
  const state = window.__aihawkq = window.__aihawkq || {n: 0};
  const mark = el => { if (!el.getAttribute('data-aihawk')) el.setAttribute('data-aihawk', 'q' + (++state.n)); return el.getAttribute('data-aihawk'); };
  const words = el => (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
  const shown = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const all = Array.from(document.querySelectorAll('button, a, [role=button], input[type=button]'))
    .filter(el => shown(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true' && !(el.form && el.type === 'submit'));
  const pick = re => { const el = all.find(b => re.test(words(b))); return el ? mark(el) : ''; };
  return {apply: pick(/^(apply|apply now|apply for this job|apply for this position|apply to this job|i'?m interested|easy apply|start application)$/i)};
})()"""

# Which fields are still empty, for the person: each field's id, read again.
STILL_EMPTY = r"""((ids) => ids.filter(id => {
  const el = document.querySelector('[data-aihawk="' + id + '"]');
  if (!el) return false;
  if (el.type === 'radio' || el.type === 'checkbox') return !(el.name ? el.getRootNode().querySelectorAll('input[name="' + CSS.escape(el.name) + '"]:checked').length : el.checked);
  if (el.type === 'file') return !(el.files && el.files.length);
  if (el.isContentEditable) return !(el.innerText || '').trim();
  if (el.tagName === 'BUTTON') return !Array.from(el.parentElement.children).some(button => button.tagName === 'BUTTON'
    && (button.getAttribute('aria-pressed') === 'true' || /(^|[_-])(selected|active|checked)/i.test(button.className)));
  if ('value' in el) {
    if (el.value) return false;
    const box = el.closest('[class*="control"]');
    return !(box && (box.innerText || '').trim() && !/^(select|choose|--)/i.test((box.innerText || '').trim()));
  }
  return false;
}))"""


# Each script finds what is inside shadow roots too.
FIELDS, OPTIONS, OPENERS, STILL_EMPTY = deep(FIELDS), deep(OPTIONS), deep(OPENERS), deep(STILL_EMPTY)


# A browser action that takes longer than this is written to the screen's log: what a window is waiting on.
SLOW_S = 6.0


class Timed:
    """The browser, with each action that takes long said: which one, on what, and for how long."""

    def __init__(self, browser: Any, say: Callable[[str], None]) -> None:
        self.browser, self.say = browser, say

    def __getattr__(self, name: str) -> Any:
        return getattr(self.browser, name)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        began = time.monotonic()
        try:
            result = await self.browser.call_tool(name, arguments)
            if getattr(result, "paste_failed", False):
                self.say(tool_text(result))
            return result
        finally:
            if (took := time.monotonic() - began) > SLOW_S:
                about = (arguments or {}).get("selector") or (arguments or {}).get("url") or ""
                self.say(f"slow: {name} {str(about)[:80]} took {took:.0f}s")


# A box's own hint, which a page may give as its only label: never what the field asks.
PLACEHOLDER = re.compile(r"^\s*(start typing|type to search|type here|search|select|choose|please (select|choose|enter)|--|e\.g\.)", re.IGNORECASE)


@dataclass
class Field:
    id: str
    kind: str  # text, email, tel, url, number, date, textarea, select, combobox, radio, checkbox, check, buttons, file
    label: str = ""
    question: str = ""
    required: bool = False
    options: list[dict[str, Any]] = field(default_factory=list)
    current: str = ""
    name: str = ""
    maxlength: int = 0

    @classmethod
    def read(cls, data: dict[str, Any]) -> Field:
        return cls(
            str(data.get("id", "")), str(data.get("kind", "text")), str(data.get("label") or ""), str(data.get("question") or ""),
            bool(data.get("required")), list(data.get("options") or []), str(data.get("current") or ""), str(data.get("name") or ""),
            int(data.get("maxlength") or 0),
        )

    @property
    def words(self) -> str:
        """What the field asks: its own label, else the question around it. A label that is only the box's hint ("Start
        typing...", Ashby's location) says nothing: the question around it does."""
        if self.label and not (PLACEHOLDER.match(self.label) and self.question):
            return self.label
        return self.question or self.label

    @property
    def chooses(self) -> bool:
        return self.kind in ("select", "radio", "buttons", "combobox", "checkbox")

    @property
    def selector(self) -> str:
        return f'[data-aihawk="{self.id}"]'


@dataclass
class Decision:
    """What is done with one field: text typed, an option chosen (by its label), boxes ticked, or nothing."""

    action: str  # type, choose, check, leave
    value: str = ""
    labels: list[str] = field(default_factory=list)
    by: str = "rule"  # rule, learned, ai


@dataclass
class Filled:
    by_rule: int = 0
    learned: int = 0
    by_ai: int = 0
    resume: bool = False
    missing: list[str] = field(default_factory=list)  # required fields still empty, by their words
    failed: list[str] = field(default_factory=list)  # fields an action did not work on
    submit_issue: str = ""  # why the site's final button needs attention, when checked

    @property
    def incomplete(self) -> bool:
        return bool(self.missing or self.failed or not self.resume)

    def words(self) -> str:
        parts = [f"{self.by_rule} by your answers"]
        if self.learned:
            parts.append(f"{self.learned} remembered")
        if self.by_ai:
            parts.append(f"{self.by_ai} by AI")
        said = "Filled " + ", ".join(parts) + ("; resume uploaded" if self.resume else "; resume NOT uploaded")
        if self.missing:
            said += ". Still empty: " + "; ".join(name[:50] for name in self.missing[:6])
        if self.failed:
            said += ". Did not work: " + "; ".join(name[:80] for name in self.failed[:6])
        return said


# -- the rules ----------------------------------------------------------------------------------------------------------------

YES, NO = "Yes", "No"
DECLINE = re.compile(r"prefer not|decline|don.?t wish|do not wish|not (to )?(say|disclose|answer|specify)|choose not", re.IGNORECASE)
CONSENT = re.compile(r"\b(agree|acknowledg|consent|certif|confirm|accept|attest|i understand|i have read|privacy|terms)", re.IGNORECASE)
NOT_CONSENT = re.compile(r"\b(sms|text messages?|marketing|newsletter|promotional|future (jobs?|opportunit|openings)|talent (community|pool)|job alerts?)\b", re.IGNORECASE)
# Each fact and the words that ask for it, the more specific first: sponsorship before authorization (a sponsorship question
# may say "authorized"), Hispanic before race.
RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("preferred_name", r"\bpreferred (first )?name\b"),
        ("first_name", r"\b(first|given)[ -]?name\b|^first$"),
        ("last_name", r"\b(last|family|sur)[ -]?name\b|^last$"),
        ("full_name", r"^(full |legal |your )?name\b"),
        ("email", r"\be-?mail\b"),
        ("phone_country", r"^(phone )?country( code)?\b"),
        ("phone", r"\b(phone|mobile|cell)\b"),
        ("linkedin", r"linkedin"),
        ("github", r"\bgithub\b"),
        ("website", r"\b(website|portfolio|personal (site|url|page)|blog)\b"),
        ("current_company", r"\b(current|most recent|present) (company|employer)\b|^(company|employer|current company)\b"),
        ("requires_sponsorship", r"sponsor"),
        ("work_authorization", r"authori[sz]ed to work|legally (authori[sz]ed|able|eligible|permitted)|right to work|eligible to work|work authori[sz]ation|work permit"),
        ("willing_to_relocate", r"relocat"),
        ("adult", r"\b18 years|at least 18|over (the age of )?18|of legal (working )?age"),
        ("desired_salary", r"salary|compensation expectation|expected (pay|compensation)|desired (pay|compensation)|pay expectation"),
        ("start_date_notice_period", r"start date|notice period|when can you start|available to start|earliest (date|start)"),
        ("hear", r"how did you (hear|find|learn)|where did you (hear|find|learn)|source of (your )?application|referral source"),
        ("hispanic_or_latino", r"hispanic|latin[oax]"),
        ("race_ethnicity", r"\brace\b|ethnicity|ethnic (background|group)"),
        ("gender", r"\bgender\b|^sex\b"),
        ("sexual_orientation", r"sexual orientation"),
        ("veteran_status", r"veteran|military (service|status)"),
        ("disability_status", r"disabilit"),
        ("location", r"^(current )?(location|city|city, state)\b|where are you (currently )?(based|located)|current location"),
    )
)
# Facts that only fit a text box: never matched to a list's options.
TEXT_ONLY = {"first_name", "last_name", "preferred_name", "full_name", "email", "phone", "linkedin", "github", "website"}
# The written questions a field may ask that the rules must not answer though a word matches: "why do you want to relocate"
# is the model's, not a yes.
WRITTEN = re.compile(r"^(why|describe|tell us|explain|what|how (would|do|have)|please (describe|explain|share|tell))", re.IGNORECASE)


def facts_from(answers: dict[str, str], resume_text: str) -> dict[str, str]:
    """The values the rules fill in: the person's answers, the name from the resume's first line, and the few fixed ones."""
    facts = {name: value.strip() for name, value in answers.items() if value and value.strip() and name not in OWN_ANSWERS}
    name = facts.get("full_name") or _name_in(resume_text)
    if name:
        parts = name.split()
        facts.setdefault("full_name", name)
        facts.setdefault("first_name", parts[0])
        facts.setdefault("last_name", " ".join(parts[1:]) if len(parts) > 1 else "")
    if "first_name" in facts:
        facts.setdefault("preferred_name", facts["first_name"])
    facts.setdefault("adult", YES)
    facts.setdefault("hear", facts.get("how_did_you_hear", "") or "Online job board")
    facts.setdefault("phone_country", facts.get("country", "") or "United States")
    return {name: value for name, value in facts.items() if value}


def _name_in(resume_text: str) -> str:
    for line in resume_text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line if len(line) <= 60 and not re.search(r"[@|:\d]", line) else ""
    return ""


def fact_for(item: Field) -> str:
    """The fact a field asks for, by its words; empty when none."""
    words = " ".join(item.words.split()).rstrip("*✱ ").strip()
    if not words or (item.kind == "textarea" and WRITTEN.search(words)):
        return ""
    for name, pattern in RULES:
        if pattern.search(words):
            if name in TEXT_ONLY and item.chooses:
                continue
            return name
    return ""


def norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def pick(options: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """The option that says what `wanted` says: a yes or a no, a decline, the same words, or the most words in common."""
    w = norm(wanted)
    labelled = [option for option in options if norm(str(option.get("label", "")))]
    if not w or not labelled:
        return None
    label = {id(option): norm(str(option["label"])) for option in labelled}
    if DECLINE.search(wanted):
        found = next((option for option in labelled if DECLINE.search(str(option["label"]))), None)
        if found:
            return found
    for exact in labelled:
        if label[id(exact)] == w:
            return exact
    first = w.split()[0]
    if first in ("yes", "no", "true", "false"):
        yes = first in ("yes", "true")
        for option in labelled:
            said = label[id(option)].split()
            if said and said[0] == ("yes" if yes else "no"):
                return option
    contained = [option for option in labelled if label[id(option)] in w or w in label[id(option)]]
    if contained:
        return min(contained, key=lambda option: abs(len(label[id(option)]) - len(w)))
    mine = set(w.split())
    best, score = None, 0.0
    for option in labelled:
        theirs = set(label[id(option)].split())
        overlap = len(mine & theirs) / max(len(mine | theirs), 1)
        if overlap > score:
            best, score = option, overlap
    return best if score >= 0.5 else None


# A saved answer may carry a note for whoever fills it: "https://linkedin.com/in/x (enter it only where the form marks the
# LinkedIn field required; leave an optional LinkedIn field empty)", "$180,000 per year (USD); 180000 where a plain number
# is asked". The note is followed, never typed.
NOTE = re.compile(r"\s*\(([^()]*)\)")
ONLY_REQUIRED = re.compile(r"only (where|when|if)\b[^.;]*\brequired|leave (an |the |it )?(optional|empty|blank)[^.;]*|optional[^.;]*\b(empty|blank)\b", re.IGNORECASE)
NUMBER = re.compile(r"\d[\d,]*(\.\d+)?")


def answer_for(item: Field, raw: str) -> str | None:
    """The words to fill from a saved answer: without its notes, the plain number where a number box asks, and None where
    its note says to leave this field (an optional one, when it is given only where required)."""
    notes = NOTE.findall(raw)
    if not item.required and any(ONLY_REQUIRED.search(note) for note in notes):
        return None
    main, *others = [part.strip() for part in NOTE.sub("", raw).split(";")]
    if item.kind == "number":
        for part in [*others, main]:
            if found := NUMBER.search(part):
                return found.group().replace(",", "")
    return main


def by_rule(item: Field, facts: dict[str, str]) -> Decision | None:
    """What the rules fill this field with, or None when they do not cover it."""
    if item.kind == "file":
        return None
    if item.kind == "check":
        if CONSENT.search(item.words) and not NOT_CONSENT.search(item.words):
            return Decision("check", labels=[str(item.options[0]["label"])] if item.options else [])
        return None
    name = fact_for(item)
    value = facts.get(name, "") if name else ""
    if name in PROFILE_DISCLOSURES:
        # The general fuzzy matcher can confuse disclosure options that say opposite things.
        if item.chooses:
            wanted = norm(value)
            options = [str(option["label"]) for option in item.options if option.get("label")]
            if not wanted or DECLINE.search(value):
                matches = [label for label in options if DECLINE.search(label)]
            else:
                matches = [label for label in options if norm(label) == wanted]
                if not matches and name in ("race_ethnicity", "veteran_status", "disability_status"):
                    matches = [label for label in options if norm(label).startswith(wanted + " ")]
            if len(matches) == 1:
                return Decision("check", labels=matches) if item.kind == "checkbox" else Decision("choose", matches[0])
        elif value and (provided := answer_for(item, value)):
            return Decision("type", provided[:item.maxlength or None])
        return Decision("leave", "this disclosure needs your selection")
    if not value:
        return None
    value = answer_for(item, value)
    if value is None:
        return Decision("leave", "your answer says to fill it only where required")
    if not value:
        return None
    if item.kind in ("select", "radio", "buttons"):
        chosen = pick(item.options, value)
        return Decision("choose", str(chosen["label"])) if chosen else None
    if item.kind == "checkbox":
        chosen = pick(item.options, value)
        return Decision("check", labels=[str(chosen["label"])]) if chosen else None
    if item.kind == "combobox":
        if item.options:
            chosen = pick(item.options, value)
            return Decision("choose", str(chosen["label"])) if chosen else None
        return Decision("choose", value)  # a search list (a city): the words typed, the first match taken
    if item.maxlength and len(value) > item.maxlength:
        value = value[: item.maxlength]
    return Decision("type", value)


# -- remembered answers -------------------------------------------------------------------------------------------------------


def question_key(item: Field) -> str:
    return norm(item.words)[:200]


def load_learned(folder: Path) -> dict[str, str]:
    try:
        data = json.loads((folder / LEARNED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}


def remember(folder: Path, learned: dict[str, str], item: Field, decision: Decision, company: str) -> None:
    """A choice the model made, kept for the same question on another form; not one that names this company or a written answer."""
    if decision.action not in ("choose", "check") or item.kind in ("text", "textarea", "combobox") and not item.options:
        return
    if item.kind == "check":
        # A lone box: its words are its own label, which may be one option of a question the page did not group ("Yes").
        return
    key = question_key(item)
    if not key or (company and norm(company) in key):
        return
    learned[key] = decision.value if decision.action == "choose" else " | ".join(decision.labels)
    with suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / LEARNED_FILE).write_text(json.dumps(learned, indent=1, ensure_ascii=False), encoding="utf-8")


def from_learned(item: Field, learned: dict[str, str]) -> Decision | None:
    said = learned.get(question_key(item))
    if not said or not item.chooses:
        return None
    if item.kind == "checkbox":
        labels = [str(chosen["label"]) for part in said.split(" | ") if (chosen := pick(item.options, part))]
        return Decision("check", labels=labels, by="learned") if labels else None
    chosen = pick(item.options, said) if item.options else None
    return Decision("choose", str(chosen["label"]) if chosen else said, by="learned") if chosen or item.kind == "combobox" else None


# -- the model, for what is left ----------------------------------------------------------------------------------------------

LEFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answers"],
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "action", "value", "options"],
                "properties": {
                    "id": {"type": "string"},
                    "action": {"type": "string", "enum": ["type", "choose", "check", "leave"]},
                    "value": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}
LEFT_TASK = """\
The fields below, as JSON, are the ones the candidate's fixed answers did not cover. Give one answer for each, by its id:
- action "type": the text to type, in value (a text box, a number, a written question).
- action "choose": the chosen option's label, word for word, in value (a dropdown, radio buttons, Yes/No buttons). A list
  with no options given is a search box: put the words to type in value.
- action "check": the labels of every box that should end up ticked, in options.
- action "leave": it stays as it is (an optional field you have nothing for, or one only the candidate can answer); say why
  in value.
Work history (companies, job titles, years of experience, schools) comes from the CV given above, and only from it:
never from anywhere else. Fill nothing else, and never send the form."""


def _for_model(item: Field) -> dict[str, Any]:
    shown = {"id": item.id, "kind": item.kind, "label": item.label, "question": item.question[:400], "required": item.required}
    if item.options:
        shown["options"] = [str(option.get("label", "")) for option in item.options[:80]]
    if item.maxlength:
        shown["maxlength"] = item.maxlength
    return shown


async def ask_model(structured: Callable[..., Awaitable[dict[str, Any]]], brief: str, left: list[Field]) -> dict[str, Decision]:
    """One request for every field left; its answers by field id."""
    fields = json.dumps([_for_model(item) for item in left], ensure_ascii=False)
    answer = await structured(SYSTEM, f"{brief}\n\n{LEFT_TASK}\n\nThe fields:\n{fields}", "form_answers", LEFT_SCHEMA)
    decided: dict[str, Decision] = {}
    for each in answer.get("answers") or []:
        decided[str(each.get("id", ""))] = Decision(str(each.get("action", "leave")), str(each.get("value", "")), [str(x) for x in each.get("options") or []], "ai")
    return decided


# -- the page -------------------------------------------------------------------------------------------------------------------


async def _json(browser: Any, expression: str) -> Any:
    try:
        return json.loads(tool_text(await browser.call_tool("browser_evaluate", {"expression": expression})))
    except Exception:  # noqa: BLE001  A page between two loads reads as nothing.
        return None


async def read_fields(browser: Any) -> list[Field]:
    seen = await _json(browser, FIELDS)
    return [Field.read(each) for each in (seen or {}).get("fields", [])] if isinstance(seen, dict) else []


async def open_form(browser: Any, wait_s: float | None = None, *, open_posting: bool = True) -> list[Field]:
    """Get the form's fields after dismissing a cookie notice and opening the form as needed."""
    waited, opened = 0.0, False
    open_tries = 0
    wait_s = FORM_WAIT_S if wait_s is None else wait_s
    fields: list[Field] = []
    while waited < wait_s:
        if open_posting and await dismiss_cookie_notice(browser):
            await asyncio.sleep(FORM_POLL_S)
            waited += FORM_POLL_S
            continue
        fields = await read_fields(browser)
        if fields and (not open_posting or sum(1 for each in fields if each.kind != "file") >= FEW_FIELDS):
            # A form a site draws again a moment after it shows (Greenhouse's, once its script runs) replaces every field,
            # and the marks with them: it is read until two looks a moment apart find the same fields.
            await asyncio.sleep(SETTLE_S)
            again = await read_fields(browser)
            if [each.id for each in again] == [each.id for each in fields]:
                if not open_posting or not await dismiss_cookie_notice(browser):
                    return again
                await asyncio.sleep(FORM_POLL_S)
                waited += FORM_POLL_S
            waited += SETTLE_S
            continue
        if open_posting and not opened and open_tries < FORM_OPEN_TRIES:
            found = await _json(browser, OPENERS) or {}
            if target := found.get("apply"):
                open_tries += 1
                with suppress(Exception):
                    result = await browser.call_tool("browser_click", {"selector": f'[data-aihawk="{target}"]'})
                    opened = not result.isError
        await asyncio.sleep(FORM_POLL_S)
        waited += FORM_POLL_S
    return fields


async def list_options(browser: Any, item: Field) -> list[dict[str, Any]]:
    """A drawn list's options: it is opened, read and closed again."""
    with suppress(Exception):
        await browser.call_tool("browser_click", {"selector": item.selector})
        await asyncio.sleep(LIST_WAIT_S)
        options = await _json(browser, OPTIONS) or []
        await browser.call_tool("browser_press_key", {"key": "Escape"})
        return options if isinstance(options, list) else []
    return []


async def act(browser: Any, item: Field, decision: Decision) -> bool:
    """The decision done on the page with the browser's own typing, choosing and clicking; whether it took."""
    calls: list[tuple[str, dict[str, Any]]] = []
    if decision.action == "leave":
        return True
    if decision.action == "type" and item.kind not in ("select", "radio", "buttons", "checkbox", "check"):
        if item.current.strip() == decision.value.strip():
            return True
        calls.append(("browser_type", {"selector": item.selector, "text": decision.value}))
    elif item.kind == "select":
        chosen = pick(item.options, decision.value)
        if not chosen or chosen.get("checked"):
            return bool(chosen)
        calls.append(("browser_select_option", {"selector": item.selector, "value": str(chosen["id"])}))
    elif item.kind in ("radio", "buttons"):
        chosen = pick(item.options, decision.value)
        if not chosen or chosen.get("checked"):
            return bool(chosen)
        calls.append(("browser_click", {"selector": f'[data-aihawk="{chosen.get("click") or chosen["id"]}"]'}))
    elif item.kind in ("checkbox", "check"):
        if decision.labels:
            wanted = [found for label in decision.labels if (found := pick(item.options, label))]
        else:
            wanted = item.options[:1] if decision.action == "check" else []
        for option in wanted:
            if not option.get("checked"):
                calls.append(("browser_click", {"selector": f'[data-aihawk="{option.get("click") or option["id"]}"]'}))
    elif item.kind == "combobox":
        return await _choose_in_list(browser, item, decision.value)
    for name, arguments in calls:
        try:
            answer = await browser.call_tool(name, arguments)
        except Exception:  # noqa: BLE001
            return False
        if answer.isError:
            return False
    return True


async def _choose_in_list(browser: Any, item: Field, wanted: str) -> bool:
    """A drawn list: opened, its options read and the one meant clicked. A search box (a city) is typed into first: the
    words before the first comma, then the whole answer ("New York", then "New York, NY 10009"), as a search for a place
    finds the city and not a street address with its zip."""
    if not wanted or norm(item.current) == norm(wanted):
        return bool(wanted)
    try:
        await browser.call_tool("browser_click", {"selector": item.selector})
        await asyncio.sleep(LIST_WAIT_S)
        options = await _json(browser, OPTIONS) or []
        if fact_for(item) in PROFILE_DISCLOSURES:
            chosen = next((option for option in options if norm(str(option.get("label", ""))) == norm(wanted)), None)
            if chosen is None:
                await browser.call_tool("browser_press_key", {"key": "Escape"})
                return False
        else:
            chosen = pick(options, wanted) if options else None
        searches = list(dict.fromkeys([wanted.split(",")[0].strip(), wanted])) if "," in wanted else [wanted]
        for search in searches if chosen is None else []:
            before = [str(option.get("label", "")) for option in options]
            await browser.call_tool("browser_type", {"selector": item.selector, "text": search})
            # Only a suggestion that says what was searched for: the list read before the site answered the typing still
            # shows what it showed before (a country list, "Norway" first), and its first row is no answer.
            offered = [option for option in await _offered(browser, before) if norm(search) in norm(str(option.get("label", "")))]
            if offered:
                chosen = pick(offered, wanted) or offered[0]
                break
        if chosen is not None:
            answer = await browser.call_tool("browser_click", {"selector": f'[data-aihawk="{chosen["id"]}"]'})
            return not answer.isError
        # Nothing that says it: the list is closed and the box left for the person. Enter would take whatever row is lit.
        await browser.call_tool("browser_press_key", {"key": "Escape"})
    except Exception:  # noqa: BLE001
        return False
    return False


async def _offered(browser: Any, before: list[str]) -> list[dict[str, Any]]:
    """The options a search box shows once it has answered the typing: asked again until the list is not the one shown
    `before` it, or SEARCH_WAIT_S is over. A place search answers from its server, in a second or three."""
    waited = 0.0
    while True:
        options = await _json(browser, OPTIONS) or []
        options = options if isinstance(options, list) else []
        changed = [str(option.get("label", "")) for option in options] != before
        if (options and changed) or waited >= SEARCH_WAIT_S:
            return options
        await asyncio.sleep(SEARCH_POLL_S)
        waited += SEARCH_POLL_S


async def _here(browser: Any, item: Field) -> bool:
    """Whether the field is still the one on the page: a page that drew itself again took the mark with the old one."""
    return await _json(browser, f"!!{DEEP_ONE}({json.dumps(item.selector)})") is not False


def _what(item: Field) -> tuple[str, str, str, str]:
    return item.kind, item.name, item.label, item.question[:120]


async def _again(browser: Any, wanted: list[Field]) -> list[Field]:
    """The fields wanted, as the page has them now: read again and found by kind, name and words; one not found stays."""
    now = {_what(each): each for each in await read_fields(browser)}
    return [now.get(_what(each), each) for each in wanted]


def resume_input(fields: list[Field]) -> Field | None:
    """The file input for the resume: not an "autofill from resume" one, nor the cover letter's."""
    files = [each for each in fields if each.kind == "file"]
    said = lambda each: f"{each.name} {each.label} {each.question}".lower()
    usable = [each for each in files if "autofill" not in said(each) and "cover" not in said(each)] or files
    return next((each for each in usable if re.search(r"resume|\bcv\b", said(each))), usable[0] if usable else None)


async def fill_page(
    browser: Any,
    *,
    facts: dict[str, str],
    learned: dict[str, str],
    learned_folder: Path,
    company: str,
    brief: str,
    structured: Callable[..., Awaitable[dict[str, Any]]],
    attach: Callable[[str], Awaitable[bool]] | None,
    status: Callable[[str], Awaitable[None]] | None = None,
    open_posting: bool = True,
) -> Filled:
    """Fill the open form using the resume, saved answers and the model. Recheck for questions revealed by those answers.

    `attach(input_id)` uploads the resume to that input; `structured(system, user, name, schema)` asks the model.
    The person reviews and sends the form."""
    async def say(text: str) -> None:
        if status is not None:
            await status(text)

    done = Filled()
    await say("Reading the form…")
    fields = await open_form(browser, open_posting=open_posting)
    await say(f"{len(fields)} fields found ({sum(1 for each in fields if each.required)} required)")
    if not fields:
        done.failed.append("no form found on the page")
        return done
    if attach is not None and (target := resume_input(fields)) is not None:
        await say("Uploading the resume…")
        done.resume = bool(target.current) or await attach(target.id)
        for _ in range(UPLOAD_TRIES - 1):
            # A page still drawing itself takes the click elsewhere or replaces the input (seen on Greenhouse): a moment,
            # the form read again, and the upload tried again.
            if done.resume:
                break
            await asyncio.sleep(UPLOAD_AGAIN_S)
            if open_posting:
                await dismiss_cookie_notice(browser)
            fields = await read_fields(browser) or fields
            if (target := resume_input(fields)) is None:
                break
            await say("Uploading the resume again…")
            done.resume = bool(target.current) or await attach(target.id)
        if done.resume:
            # A site may fill fields from the resume (Lever, Greenhouse): what it wrote is read before deciding.
            await asyncio.sleep(RESUME_SETTLE_S)
            fields = await read_fields(browser) or fields
    async def answer_fields(pending: list[Field]) -> None:
        left: list[Field] = []
        for at, item in enumerate(pending):
            if item.kind == "file":
                continue
            if not await _here(browser, item):
                # A redraw can replace the controls with new IDs while the same questions stay on the page.
                pending[at:] = await _again(browser, pending[at:])
                item = pending[at]
            if item.kind == "combobox" and not item.options and fact_for(item) not in ("location", ""):
                item.options = await list_options(browser, item)
            decision = by_rule(item, facts) or from_learned(item, learned)
            if decision is None:
                if not item.current.strip() and (item.required or item.kind in ("textarea", "text", "select", "radio", "buttons", "combobox")):
                    left.append(item)
                continue
            if decision.action == "leave":
                continue  # left empty on purpose (an optional field the answer says to skip): neither filled nor asked
            if await act(browser, item, decision):
                done.by_rule += decision.by == "rule"
                done.learned += decision.by == "learned"
            else:
                done.failed.append(item.words[:60])
        if not left:
            return
        await say(f"Asking AI about {len(left)} question{'s' if len(left) > 1 else ''}…")
        for item in left:
            if item.kind == "combobox" and not item.options:
                item.options = await list_options(browser, item)
        try:
            decided = await ask_model(structured, brief, left)
        except Exception as error:  # noqa: BLE001  Without the model, what the rules did stays: the rest is the person's.
            done.failed.append(f"the AI did not answer: {error}")
            decided = {}
        for item in left:
            decision = decided.get(item.id)
            if not await _here(browser, item):
                fresh = (await _again(browser, [item]))[0]
                fresh.options = fresh.options or item.options
                item.id = fresh.id
            if decision is None or decision.action == "leave":
                why = decision.value if decision is not None else "no answer for it"
                done.failed.append(f"AI left {item.words[:40]!r}: {why[:60]}")
                continue
            if await act(browser, item, decision):
                done.by_ai += 1
                remember(learned_folder, learned, item, decision, company)
            else:
                done.failed.append(item.words[:60])

    await say(f"Resume {'uploaded' if done.resume else 'NOT uploaded'}. Filling your answers…" if attach is not None else "Filling your answers…")
    seen = {_what(item): item.required for item in fields}
    await answer_fields(fields)
    for _ in range(FOLLOW_UP_PASSES):
        await asyncio.sleep(SETTLE_S)
        current = await read_fields(browser)
        follow_up = [
            item for item in current if item.kind != "file" and not item.current.strip()
            and ((key := _what(item)) not in seen or (item.required and not seen[key]))
        ]
        if not follow_up:
            break
        await say(f"Filling {len(follow_up)} newly shown fields…")
        seen.update((_what(item), item.required) for item in follow_up)
        await answer_fields(follow_up)
    else:
        await asyncio.sleep(SETTLE_S)
        current = await read_fields(browser)
    if not current:
        done.failed.append("could not verify the fields after filling")
        return done
    attached_resume = resume_input(current) if done.resume else None
    required = {item.id: item.words for item in current if item.required and item is not attached_resume}
    if required:
        empty = await _json(browser, f"{STILL_EMPTY}({json.dumps(list(required))})")
        if isinstance(empty, list):
            done.missing = [required[item] for item in empty if item in required]
        else:
            done.failed.append("could not check which required fields are empty")
    return done


def quick_platform(url: str) -> bool:
    return platform_of(url) in QUICK_PLATFORMS
