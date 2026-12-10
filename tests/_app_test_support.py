from __future__ import annotations

import os
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser

__all__ = ["Form", "PageElements", "app", "submit_form"]

_test_state = tempfile.TemporaryDirectory(prefix="relay-app-tests-")
_previous_state_dir = os.environ.get("RELAY_STATE_DIR")
os.environ["RELAY_STATE_DIR"] = _test_state.name
try:
    import app
finally:
    if _previous_state_dir is None:
        os.environ.pop("RELAY_STATE_DIR", None)
    else:
        os.environ["RELAY_STATE_DIR"] = _previous_state_dir


@dataclass
class Form:
    action: str
    fields: dict[str, str] = field(default_factory=dict)


class PageElements(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.details: list[dict[str, str | None]] = []
        self.details_stack: list[dict[str, str | None]] = []
        self.prompt_details: dict[str, str | None] | None = None
        self.inputs: dict[str, dict[str, str | None]] = {}
        self.submit_values: list[str] = []
        self.buttons: list[dict[str, str | None]] = []
        self.forms: list[Form] = []
        self.links: list[dict[str, str | None]] = []
        self.sections: list[dict[str, str | None]] = []
        self.pre_texts: list[str] = []
        self.round_summary = ""
        self.in_round_summary = False
        self.in_pre = False
        self.current_pre = ""
        self.current_form: Form | None = None

    def form(self, action: str) -> Form:
        return next(form for form in self.forms if form.action == action)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        collected = {"a": self.links, "button": self.buttons, "section": self.sections}
        if tag in collected:
            collected[tag].append(attributes)
        elif tag == "details":
            self.details.append(attributes)
            self.details_stack.append(attributes)
        elif tag == "form":
            self.current_form = Form(attributes.get("action") or "")
            self.forms.append(self.current_form)
        elif tag == "textarea" and attributes.get("id") == "prompt" and self.details_stack:
            self.prompt_details = self.details_stack[-1]
        elif tag == "input":
            self.handle_input(attributes)
        elif tag == "pre":
            self.in_pre = True
            self.current_pre = ""
        elif attributes.get("id") == "round-summary":
            self.in_round_summary = True

    def handle_input(self, attributes: dict[str, str | None]) -> None:
        element_id = attributes.get("id")
        if element_id:
            self.inputs[element_id] = attributes
        if attributes.get("type") == "submit":
            self.submit_values.append(attributes.get("value") or "")
        name = attributes.get("name")
        if self.current_form is not None and name:
            self.current_form.fields[name] = attributes.get("value") or ""

    def handle_data(self, data: str) -> None:
        if self.in_round_summary:
            self.round_summary += data
        if self.in_pre:
            self.current_pre += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "details" and self.details_stack:
            self.details_stack.pop()
        elif tag == "form":
            self.current_form = None
        elif tag == "pre":
            self.pre_texts.append(self.current_pre)
            self.in_pre = False
            self.current_pre = ""
        elif tag in ("p", "div") and self.in_round_summary:
            self.in_round_summary = False


def submit_form(
    url: str, page: str, action: str, updates: dict[str, str] | None = None,
) -> str:
    elements = PageElements()
    elements.feed(page)
    form = elements.form(action)
    fields = {**form.fields, **(updates or {})}
    request = urllib.request.Request(
        urllib.parse.urljoin(url, form.action),
        data=urllib.parse.urlencode(fields).encode(),
    )
    with urllib.request.urlopen(request) as response:
        return response.read().decode("utf-8")
