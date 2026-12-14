"""Filling one-page forms fast: the rules that take fixed answers, the option matching, what is remembered, and a whole page
filled through a fake browser that answers as a form does. Nothing here opens a real browser."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aihawk import quickfill
from aihawk.quickfill import OPTIONS, Field, by_rule, fact_for, facts_from, fill_page, pick, quick_platform, resume_input

ANSWERS = {
    "email": "alex@example.com", "phone": "+1 555 0100", "linkedin": "https://linkedin.com/in/alex", "location": "New York, NY",
    "requires_sponsorship": "No", "work_authorization": "Yes, US citizen", "gender": "Male", "veteran_status": "I am not a protected veteran",
    "disability_status": "No, I do not have a disability", "hispanic_or_latino": "No", "race_ethnicity": "Asian", "account_password": "secret",
    "desired_salary": "150000", "current_company": "Acme",
}  # fmt: skip
RESUME = "Alex Lee\nalex@example.com | New York\nSoftware Engineer"


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FORM_WAIT_S", "FORM_POLL_S", "LIST_WAIT_S", "SEARCH_WAIT_S", "RESUME_SETTLE_S", "SETTLE_S", "UPLOAD_AGAIN_S", "SEARCH_POLL_S"):
        monkeypatch.setattr(quickfill, name, 0.0 if name != "FORM_WAIT_S" else 0.05)
    monkeypatch.setattr(quickfill, "FORM_POLL_S", 0.01)


def field(kind: str, label: str = "", question: str = "", options: list[str] | None = None, **rest: Any) -> Field:
    made = [{"id": f"o{n}", "label": text, "checked": False} for n, text in enumerate(options or [])]
    return Field(rest.pop("id", "q1"), kind, label, question, options=made, **rest)


def test_the_name_comes_from_the_resume_and_the_password_never_goes_in() -> None:
    facts = facts_from(ANSWERS, RESUME)
    assert (facts["first_name"], facts["last_name"], facts["full_name"]) == ("Alex", "Lee", "Alex Lee")
    assert "account_password" not in facts
    assert facts["adult"] == "Yes" and facts["phone_country"] == "United States"


@pytest.mark.parametrize(("label", "fact"), [
    ("First Name*", "first_name"), ("Last name", "last_name"), ("Preferred First Name", "preferred_name"), ("Full name", "full_name"),
    ("Email", "email"), ("Phone", "phone"), ("LinkedIn Profile", "linkedin"), ("Website", "website"),
    ("Will you now or in the future require sponsorship for employment visa status?", "requires_sponsorship"),
    ("Are you legally authorized to work in the United States?", "work_authorization"),
    ("Are you Hispanic/Latino?", "hispanic_or_latino"), ("Please identify your race", "race_ethnicity"), ("Gender", "gender"),
    ("Veteran Status", "veteran_status"), ("Disability Status", "disability_status"), ("Current location", "location"),
    ("How did you hear about this job?", "hear"), ("Current company", "current_company"), ("Are you at least 18 years of age?", "adult"),
    ("Why do you want to work here?", ""), ("Tell us about a project you are proud of", ""),
])  # fmt: skip
def test_fields_are_told_by_their_words(label: str, fact: str) -> None:
    assert fact_for(field("text" if fact else "textarea", label)) == fact


def test_options_are_matched_by_what_the_answer_says() -> None:
    options = [{"id": str(n), "label": text} for n, text in enumerate(["Yes", "No", "Decline to self-identify"])]
    assert pick(options, "No")["label"] == "No"
    assert pick(options, "Yes, US citizen")["label"] == "Yes"
    assert pick(options, "I prefer not to say")["label"] == "Decline to self-identify"
    race = [{"id": "1", "label": "Asian (Not Hispanic or Latino)"}, {"id": "2", "label": "White (Not Hispanic or Latino)"}]
    assert pick(race, "Asian")["id"] == "1"
    assert pick(race, "Martian") is None


def test_the_rules_fill_text_and_choices_and_leave_what_they_do_not_know() -> None:
    facts = facts_from(ANSWERS, RESUME)
    assert by_rule(field("text", "First Name"), facts).value == "Alex"
    sponsor = by_rule(field("select", "Do you require visa sponsorship?", options=["Yes", "No"]), facts)
    assert (sponsor.action, sponsor.value) == ("choose", "No")
    assert by_rule(field("combobox", "Location (City)"), facts).value == "New York, NY"  # a search list: the words typed
    assert by_rule(field("check", "I agree to the privacy policy", options=["I agree to the privacy policy"]), facts).action == "check"
    assert by_rule(field("check", "Send me job alerts by text message", options=["Send me job alerts"]), facts) is None
    assert by_rule(field("textarea", "Why do you want to relocate?"), facts) is None  # a written question is the model's
    assert by_rule(field("select", "Email", options=["a", "b"]), facts) is None  # an email is never a list's option


def test_disclosures_use_profile_answers_and_never_guess_an_unmatched_choice() -> None:
    from aihawk.jobright import with_contact

    overridden = with_contact(ANSWERS, {"gender": "Female", "race_ethnicity": "Asian"})
    assert overridden["current_company"] == ANSWERS["current_company"]
    gender = field("select", "Gender", options=["Male", "Female", "Decline to self-identify"])
    assert by_rule(gender, overridden).value == "Female"
    assert by_rule(gender, {}).value == "Decline to self-identify"
    assert by_rule(gender, {"gender": "Non-binary"}).action == "leave"
    race = field("combobox", "Please identify your race", options=["Asian (Not Hispanic or Latino)", "White"])
    assert by_rule(race, overridden).value == "Asian (Not Hispanic or Latino)"
    veteran = field("select", "Veteran status", options=["I am a protected veteran"])
    assert by_rule(veteran, overridden).action == "leave"


def test_the_resume_goes_to_the_real_input_not_the_autofill_one() -> None:
    fields = [Field("a", "file", "Autofill from resume", name="autofill"), Field("b", "file", "Resume/CV", name="_systemfield_resume"),
              Field("c", "file", "Cover letter", name="cover_letter")]
    assert resume_input(fields).id == "b"


def test_the_platforms_filled_this_way() -> None:
    assert quick_platform("https://job-boards.greenhouse.io/acme/jobs/1") and quick_platform("https://jobs.ashbyhq.com/acme/1")
    assert quick_platform("https://jobs.lever.co/acme/1") and quick_platform("https://apply.workable.com/acme/j/1")
    assert not quick_platform("https://acme.wd5.myworkdayjobs.com/x/job/1")


class FakeForm:
    """A browser on a form: the fields given, a search list that offers cities once typed into, and every action recorded."""

    def __init__(self, fields: list[dict[str, Any]]) -> None:
        self.fields = fields
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.typed_in_list = False

    @staticmethod
    def answer(value: Any, error: bool = False) -> Any:
        return SimpleNamespace(isError=error, content=[SimpleNamespace(text=json.dumps(value) if not isinstance(value, str) else value)])

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = arguments or {}
        expression = str(arguments.get("expression", ""))
        if name == "browser_evaluate":
            if expression == quickfill.FIELDS:
                return self.answer({"url": "https://jobs.lever.co/acme/1/apply", "fields": self.fields})
            if expression == OPTIONS:
                return self.answer([{"id": "city1", "label": "New York, New York, United States"}] if self.typed_in_list else [])
            if expression.startswith(quickfill.STILL_EMPTY):
                ids = json.loads(expression[len(quickfill.STILL_EMPTY) + 1 : -1])
                return self.answer([each for each in ids if each in ("q0", "q9")])
            return self.answer(None)
        self.calls.append((name, arguments))
        if name == "browser_type" and arguments["selector"] == '[data-aihawk="q5"]':
            self.typed_in_list = True
        return self.answer("ok")


FORM = [
    {"id": "q0", "kind": "file", "label": "Resume/CV", "name": "resume"},
    {"id": "q1", "kind": "text", "label": "Full name", "required": True},
    {"id": "q2", "kind": "email", "label": "Email", "required": True},
    {"id": "q3", "kind": "radio", "question": "Will you require visa sponsorship?", "required": True,
     "options": [{"id": "r1", "label": "Yes"}, {"id": "r2", "label": "No"}]},
    {"id": "q4", "kind": "buttons", "question": "Are you authorized to work in the US?", "options": [{"id": "b1", "label": "Yes"}, {"id": "b2", "label": "No"}]},
    {"id": "q5", "kind": "combobox", "label": "Location (City)", "required": True},
    {"id": "q6", "kind": "select", "label": "Years of experience with Python", "required": True,
     "options": [{"id": "1", "label": "0-2"}, {"id": "2", "label": "3-5"}, {"id": "3", "label": "6+"}]},
    {"id": "q7", "kind": "textarea", "label": "Why do you want to work at Acme?", "required": False},
    {"id": "q8", "kind": "check", "label": "I agree to the privacy policy", "required": True, "options": [{"id": "c1", "label": "I agree"}]},
    {"id": "q9", "kind": "text", "label": "Reference's name", "required": True},
]  # fmt: skip


def test_a_late_cookie_notice_is_dismissed_even_when_the_form_is_already_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    browser = FakeForm(FORM)
    notice_checks = 0

    async def dismiss(page: FakeForm) -> bool:
        nonlocal notice_checks
        assert page is browser
        notice_checks += 1
        return notice_checks == 2  # The overlay appeared while the already-mounted form settled.

    monkeypatch.setattr(quickfill, "dismiss_cookie_notice", dismiss)
    fields = asyncio.run(quickfill.open_form(browser))
    assert len(fields) == len(FORM)
    assert notice_checks == 4  # Read and settle the form again after dismissing the overlay.


def test_a_form_is_filled_by_rule_then_the_model_once_for_the_rest(tmp_path: Path) -> None:
    browser = FakeForm(FORM)
    asked: list[str] = []
    uploaded: list[str] = []

    async def model(system: str, user: str, name: str, schema: dict[str, Any]) -> dict[str, Any]:
        asked.append(user)
        return {"answers": [
            {"id": "q6", "action": "choose", "value": "6+", "options": []},
            {"id": "q7", "action": "type", "value": "I built payment APIs like yours.", "options": []},
            {"id": "q9", "action": "leave", "value": "only the candidate knows", "options": []},
        ]}  # fmt: skip

    async def attach(input_id: str) -> bool:
        uploaded.append(input_id)
        return True

    done = asyncio.run(fill_page(
        browser, facts=facts_from(ANSWERS, RESUME), learned={}, learned_folder=tmp_path, company="Acme", brief="the CV",
        structured=model, attach=attach,
    ))  # fmt: skip
    assert uploaded == ["q0"] and done.resume
    acted = {(name, arguments.get("selector"), arguments.get("text") or arguments.get("value")) for name, arguments in browser.calls}
    assert ("browser_type", '[data-aihawk="q1"]', "Alex Lee") in acted
    assert ("browser_type", '[data-aihawk="q2"]', "alex@example.com") in acted
    assert ("browser_click", '[data-aihawk="r2"]', None) in acted  # sponsorship: No
    assert ("browser_click", '[data-aihawk="b1"]', None) in acted  # authorized: Yes
    assert ("browser_click", '[data-aihawk="city1"]', None) in acted  # the city typed, then the suggestion taken
    assert ("browser_click", '[data-aihawk="c1"]', None) in acted  # the privacy box
    assert ("browser_select_option", '[data-aihawk="q6"]', "3") in acted  # the model's choice
    assert ("browser_type", '[data-aihawk="q7"]', "I built payment APIs like yours.") in acted
    assert len(asked) == 1 and '"q6"' in asked[0] and '"q1"' not in asked[0]  # one request, only for what the rules left
    assert (done.by_rule, done.by_ai) == (6, 2)
    assert done.missing == ["Reference's name"]
    learned = json.loads((tmp_path / quickfill.LEARNED_FILE).read_text(encoding="utf-8"))
    assert learned == {"years of experience with python": "6+"}  # the written answer, about Acme, is not kept

    # The next form asks the same: taken from what was remembered, with no model.
    again = FakeForm([FORM[6]])

    async def no_model(*_: Any) -> dict[str, Any]:
        raise AssertionError("the remembered answer is used")

    done = asyncio.run(fill_page(
        again, facts={}, learned=learned, learned_folder=tmp_path, company="Globex", brief="", structured=no_model, attach=None,
    ))  # fmt: skip
    assert done.learned == 1 and ("browser_select_option", {"selector": '[data-aihawk="q6"]', "value": "3"}) in again.calls


class RedrawnForm(FakeForm):
    """A form the site draws again after its first look (Greenhouse's): every field comes back with a new mark, and an
    action on an old mark finds nothing."""

    def __init__(self, fields: list[dict[str, Any]], redrawn_at: int) -> None:
        super().__init__(fields)
        self.looks, self.redrawn_at = 0, redrawn_at

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = arguments or {}
        expression = str(arguments.get("expression", ""))
        if name == "browser_evaluate" and expression == quickfill.FIELDS:
            self.looks += 1
            if self.looks >= self.redrawn_at:  # drawn again: new marks
                self.fields = [{**each, "id": each["id"].replace("q", "n")} for each in FORM_SIMPLE]
        if name == "browser_evaluate" and expression.startswith("!!" + quickfill.DEEP_ONE + "("):
            return self.answer('"n' in expression)
        if name in ("browser_type", "browser_click") and '"q' in str(arguments.get("selector")):
            self.calls.append(("stale", arguments))
            return self.answer("timed out", error=True)
        return await super().call_tool(name, arguments)


FORM_SIMPLE = [
    {"id": "q1", "kind": "text", "label": "First Name", "required": True},
    {"id": "q2", "kind": "email", "label": "Email", "required": True},
    {"id": "q3", "kind": "tel", "label": "Phone", "required": True},
]


def test_the_apply_link_is_retried_if_the_first_click_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class DelayedForm(FakeForm):
        tries = 0

        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            if name == "browser_evaluate" and (arguments or {}).get("expression") == quickfill.OPENERS:
                return self.answer({"apply": "open"})
            if name == "browser_click":
                self.tries += 1
                if self.tries == 1:
                    return self.answer("Click timed out", error=True)
                self.fields = FORM_SIMPLE
                return self.answer("ok")
            return await super().call_tool(name, arguments)

    monkeypatch.setattr(quickfill, "FORM_POLL_S", 0.01)
    monkeypatch.setattr(quickfill, "SETTLE_S", 0.01)
    page = DelayedForm([])
    fields = asyncio.run(quickfill.open_form(page, wait_s=0.1))
    assert page.tries == 2 and len(fields) == 3


def test_follow_up_fields_are_filled_and_missing_fields_are_reported_after_the_form_changes(tmp_path: Path) -> None:
    class ConditionalForm(FakeForm):
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            selector = (arguments or {}).get("selector")
            if name == "browser_click" and selector == '[data-aihawk="r2"]':
                self.fields.append({**FORM_SIMPLE[2], "id": "q6"})
            if name == "browser_type" and selector == '[data-aihawk="q6"]':
                self.fields.append(FORM[9])
            return await super().call_tool(name, arguments)

    browser = ConditionalForm([*FORM_SIMPLE[:2], FORM[3]])
    asked: list[str] = []

    async def model(_system: str, user: str, *_: Any) -> dict[str, Any]:
        asked.append(user)
        return {"answers": [{"id": "q9", "action": "leave", "value": "only the candidate knows", "options": []}]}

    done = asyncio.run(fill_page(
        browser, facts=facts_from(ANSWERS, RESUME), learned={}, learned_folder=tmp_path, company="Acme", brief="",
        structured=model, attach=None,
    ))
    assert done.by_rule == 4
    assert ("browser_type", {"selector": '[data-aihawk="q6"]', "text": "+1 555 0100"}) in browser.calls
    assert len(asked) == 1 and '"q9"' in asked[0] and '"q6"' not in asked[0]
    assert done.missing == ["Reference's name"]


def test_filling_the_current_page_does_not_follow_an_apply_link(monkeypatch: pytest.MonkeyPatch) -> None:
    class Posting(FakeForm):
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            if name == "browser_evaluate" and (arguments or {}).get("expression") == quickfill.OPENERS:
                raise AssertionError("The shortcut must stay on the current page")
            return await super().call_tool(name, arguments)

    async def dismiss(*_: Any) -> bool:
        raise AssertionError("Dismissal can reload the current page")

    monkeypatch.setattr(quickfill, "dismiss_cookie_notice", dismiss)
    monkeypatch.setattr(quickfill, "FORM_POLL_S", 0.01)
    page = Posting([])
    assert asyncio.run(quickfill.open_form(page, wait_s=0.01, open_posting=False)) == []
    assert not page.calls


@pytest.mark.parametrize("redrawn_at", [2, 3])  # while the form is first read; after it was taken as drawn
def test_a_form_drawn_again_after_it_is_read_is_read_again_not_acted_on_by_old_marks(tmp_path: Path, redrawn_at: int) -> None:
    browser = RedrawnForm(list(FORM_SIMPLE), redrawn_at)

    async def no_model(*_: Any) -> dict[str, Any]:
        return {"answers": []}

    done = asyncio.run(fill_page(
        browser, facts=facts_from(ANSWERS, RESUME), learned={}, learned_folder=tmp_path, company="Acme", brief="", structured=no_model,
        attach=None,
    ))  # fmt: skip
    assert not [call for call in browser.calls if call[0] == "stale"]  # nothing waited on a field that is gone
    typed = {arguments["selector"]: arguments["text"] for name, arguments in browser.calls if name == "browser_type"}
    assert typed == {'[data-aihawk="n1"]': "Alex", '[data-aihawk="n2"]': "alex@example.com", '[data-aihawk="n3"]': "+1 555 0100"}
    assert done.by_rule == 3 and not done.failed


def test_a_resume_upload_that_did_not_take_is_tried_again_on_the_form_read_afresh(tmp_path: Path) -> None:
    fields = [{"id": "q0", "kind": "file", "label": "Resume/CV", "name": "resume", "required": True}, *FORM_SIMPLE]
    browser = FakeForm(fields)
    tries: list[str] = []

    async def attach(input_id: str) -> bool:
        tries.append(input_id)
        return len(tries) == 2  # the page was still drawing itself the first time

    async def no_model(*_: Any) -> dict[str, Any]:
        return {"answers": []}

    done = asyncio.run(fill_page(
        browser, facts=facts_from(ANSWERS, RESUME), learned={}, learned_folder=tmp_path, company="Acme", brief="", structured=no_model,
        attach=attach,
    ))  # fmt: skip
    assert tries == ["q0", "q0"] and done.resume and not done.missing

    never = FakeForm(fields)
    tries.clear()

    async def refused(input_id: str) -> bool:
        tries.append(input_id)
        return False

    done = asyncio.run(fill_page(
        never, facts=facts_from(ANSWERS, RESUME), learned={}, learned_folder=tmp_path, company="Acme", brief="", structured=no_model,
        attach=refused,
    ))  # fmt: skip
    assert len(tries) == quickfill.UPLOAD_TRIES and not done.resume and done.by_rule == 3  # the rest is filled all the same
    assert done.missing == ["Resume/CV"]


def test_a_box_whose_only_label_is_its_hint_is_known_by_the_question_around_it() -> None:
    ashby = Field("q1", "combobox", "Start typing...", "Location* Start typing...")
    assert ashby.words == "Location* Start typing..." and fact_for(ashby) == "location"
    assert Field("q2", "text", "Email", "Contact Email").words == "Email"


def test_a_place_is_searched_by_its_city_and_the_closest_suggestion_taken(tmp_path: Path) -> None:
    browser = FakeForm([{"id": "q5", "kind": "combobox", "label": "Location (City)", "required": True}])

    async def no_model(*_: Any) -> dict[str, Any]:
        return {"answers": []}

    facts = facts_from({**ANSWERS, "location": "New York, NY 10009"}, RESUME)
    asyncio.run(fill_page(
        browser, facts=facts, learned={}, learned_folder=tmp_path, company="Acme", brief="", structured=no_model, attach=None,
    ))  # fmt: skip
    typed = [arguments["text"] for name, arguments in browser.calls if name == "browser_type"]
    assert typed == ["New York"]  # the city, not the street address with its zip
    assert ("browser_click", {"selector": '[data-aihawk="city1"]'}) in browser.calls


class SlowPlaces(FakeForm):
    """A place search that shows a country list when opened, and answers the typing a few looks later."""

    def __init__(self, answers: list[str]) -> None:
        super().__init__([{"id": "q5", "kind": "combobox", "label": "Start typing...", "question": "Location*", "required": True}])
        self.answers, self.looks_after_typing = answers, 0

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if name == "browser_evaluate" and (arguments or {}).get("expression") == OPTIONS:
            if not self.typed_in_list:
                return self.answer([{"id": "c1", "label": "Norway"}, {"id": "c2", "label": "Sweden"}])
            self.looks_after_typing += 1
            if self.looks_after_typing < 3:  # the site has not answered yet
                return self.answer([{"id": "c1", "label": "Norway"}, {"id": "c2", "label": "Sweden"}])
            return self.answer([{"id": f"p{n}", "label": label} for n, label in enumerate(self.answers)])
        return await super().call_tool(name, arguments)


@pytest.mark.parametrize(("answers", "clicked"), [
    (["New York, NY, USA", "New York Mills, MN, USA"], "p0"),
    (["Newark, NJ, USA"], None),  # nothing says New York: left empty, never the first row
])  # fmt: skip
def test_a_place_search_waits_for_its_answer_and_takes_only_a_place_that_says_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str], clicked: str | None,
) -> None:
    monkeypatch.setattr(quickfill, "SEARCH_WAIT_S", 1.0)  # the site answers on the third look
    browser = SlowPlaces(answers)

    async def no_model(*_: Any) -> dict[str, Any]:
        return {"answers": []}

    facts = facts_from({**ANSWERS, "location": "New York, NY 10009"}, RESUME)
    asyncio.run(fill_page(
        browser, facts=facts, learned={}, learned_folder=tmp_path, company="Acme", brief="", structured=no_model, attach=None,
    ))  # fmt: skip
    picked = [arguments["selector"] for name, arguments in browser.calls if name == "browser_click" and '"q5"' not in arguments["selector"]]
    assert picked == ([f'[data-aihawk="{clicked}"]'] if clicked else [])
    assert ("browser_press_key", {"key": "Enter"}) not in browser.calls


def test_a_choice_is_clicked_where_the_page_shows_it_and_a_lone_box_is_not_remembered(tmp_path: Path) -> None:
    clicked: list[str] = []

    class Browser:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            clicked.append((arguments or {}).get("selector", ""))
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="ok")])

    # Workable: the radio itself is hidden under its label; the label (marked q9) is what takes the click.
    radio = Field("q7", "radio", question="Are you eligible to work in the U.S.?",
                  options=[{"id": "q7", "click": "q9", "label": "Yes"}, {"id": "q8", "click": "q10", "label": "No"}])
    assert asyncio.run(quickfill.act(Browser(), radio, quickfill.Decision("choose", "Yes")))
    assert clicked == ['[data-aihawk="q9"]']
    # An option read before the click target existed is clicked on itself, as before.
    clicked.clear()
    boxes = Field("q1", "checkbox", question="How did you hear?", options=[{"id": "q1", "label": "LinkedIn"}, {"id": "q2", "label": "Other"}])
    assert asyncio.run(quickfill.act(Browser(), boxes, quickfill.Decision("check", labels=["Other"])))
    assert clicked == ['[data-aihawk="q2"]']
    # A lone box's words are its own label ("Yes" of an ungrouped question): never kept as an answer to "yes".
    learned: dict[str, str] = {}
    quickfill.remember(tmp_path, learned, Field("q3", "check", label="Yes", options=[{"id": "q3", "label": "Yes"}]), quickfill.Decision("check"), "Acme")
    assert learned == {} and not (tmp_path / quickfill.LEARNED_FILE).exists()


def test_the_field_reader_groups_boxes_that_share_no_name_and_reads_their_question() -> None:
    # The page script itself cannot run here (no browser in tests): what it must do is in its text.
    assert "siblings(el, type)" in quickfill.FIELDS and "click: mark(clickable(r))" in quickfill.FIELDS
    assert "questionOf(group[0], options.map(o => o.label))" in quickfill.FIELDS


def test_a_saved_answers_note_is_followed_never_typed() -> None:
    linkedin = "https://linkedin.com/in/alex (enter it only where the form marks the LinkedIn field required; leave an optional LinkedIn field empty)"
    facts = {"linkedin": linkedin, "desired_salary": "$180,000 per year (USD); 180000 where a plain number is asked"}
    # An optional LinkedIn box: left empty, as the note says. A required one: the link alone.
    assert by_rule(Field("q1", "url", label="LinkedIn Profile"), facts) == quickfill.Decision("leave", "your answer says to fill it only where required")
    assert by_rule(Field("q2", "url", label="LinkedIn Profile", required=True), facts) == quickfill.Decision("type", "https://linkedin.com/in/alex")
    # A salary: the words without the note in a text box, the plain number in a number box.
    assert by_rule(Field("q3", "text", label="Desired salary"), facts) == quickfill.Decision("type", "$180,000 per year")
    assert by_rule(Field("q4", "number", label="Desired salary"), facts) == quickfill.Decision("type", "180000")


def test_the_page_scripts_look_inside_shadow_roots_too() -> None:
    # SmartRecruiters draws its whole form inside a shadow root: a plain document.querySelectorAll saw no field.
    from aihawk import apply, copilot

    for script in (quickfill.FIELDS, quickfill.OPTIONS, quickfill.OPENERS, quickfill.STILL_EMPTY, copilot.UPLOAD_TARGETS, copilot.ATTACHED, apply._PASTE_FIELD):
        assert "document.querySelector" not in script and "shadowRoot" in script
