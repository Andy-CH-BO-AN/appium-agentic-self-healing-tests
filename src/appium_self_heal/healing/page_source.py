"""Compact view of a saved Android page source and an offline locator matcher.

The matcher lets the agent (and the post-check that guards its answer) confirm that a
proposed locator matches exactly one element in the captured screen. It supports the
locator forms allowed by the repository policy:

- ``AppiumBy.ACCESSIBILITY_ID`` (``content-desc``)
- ``AppiumBy.ID`` (short ``nameET`` or fully qualified ``pkg:id/nameET``)
- ``AppiumBy.ANDROID_UIAUTOMATOR`` with one plain ``new UiSelector()`` chain of
  ``resourceId`` / ``text`` / ``textContains`` / ``description`` / ``descriptionContains`` /
  ``className``
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from appium.webdriver.common.appiumby import AppiumBy

ALLOWED_STRATEGIES = (AppiumBy.ACCESSIBILITY_ID, AppiumBy.ID, AppiumBy.ANDROID_UIAUTOMATOR)

_UI_SELECTOR = re.compile(r'new UiSelector\(\)((?:\.\w+\("(?:[^"\\]|\\.)*"\))+)')
_UI_SELECTOR_CALL = re.compile(r'\.(\w+)\("((?:[^"\\]|\\.)*)"\)')


class UnsupportedLocatorError(ValueError):
    """Raised when a locator cannot be checked against a static page source."""


@dataclass(frozen=True)
class Element:
    """One element of the page source; ``index`` is its position in document order."""

    index: int
    depth: int
    class_name: str
    resource_id: str
    content_desc: str
    text: str
    clickable: bool
    bounds: str

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "index": self.index,
            "depth": self.depth,
            "class": self.class_name.rsplit(".", 1)[-1],
        }
        for key, value in (
            ("resource_id", self.resource_id),
            ("content_desc", self.content_desc),
            ("text", self.text),
        ):
            if value:
                data[key] = value
        if self.clickable:
            data["clickable"] = True
        data["bounds"] = self.bounds
        return data


def parse_elements(page_source: str) -> list[Element]:
    """Flatten an Android page source into elements in document order."""
    root = ET.fromstring(page_source)
    elements: list[Element] = []

    def visit(node: ET.Element, depth: int) -> None:
        for child in node:
            elements.append(
                Element(
                    index=len(elements),
                    depth=depth,
                    class_name=child.get("class", child.tag),
                    resource_id=child.get("resource-id", ""),
                    content_desc=child.get("content-desc", ""),
                    text=child.get("text", ""),
                    clickable=child.get("clickable") == "true",
                    bounds=child.get("bounds", ""),
                )
            )
            visit(child, depth + 1)

    visit(root, 0)
    return elements


_UI_SELECTOR_PREDICATES = {
    "resourceId": lambda e, v: e.resource_id == v,
    "text": lambda e, v: e.text == v,
    "textContains": lambda e, v: v in e.text,
    "description": lambda e, v: e.content_desc == v,
    "descriptionContains": lambda e, v: v in e.content_desc,
    "className": lambda e, v: e.class_name == v,
}


def _parse_ui_selector(value: str) -> list[tuple[str, str]]:
    match = _UI_SELECTOR.fullmatch(value.strip())
    if not match:
        raise UnsupportedLocatorError(
            "Only one plain `new UiSelector()` chain can be checked offline "
            "(no UiScrollable, fromParent, or childSelector)."
        )
    calls = [(m, a.replace('\\"', '"')) for m, a in _UI_SELECTOR_CALL.findall(match[1])]
    unsupported = sorted({m for m, _ in calls} - set(_UI_SELECTOR_PREDICATES))
    if unsupported:
        raise UnsupportedLocatorError(f"Unsupported UiSelector methods: {unsupported}")
    return calls


def find_matches(elements: list[Element], strategy: str, value: str) -> list[Element]:
    """Return every element the locator would match in this page source."""
    if strategy == AppiumBy.ACCESSIBILITY_ID:
        return [e for e in elements if e.content_desc == value]
    if strategy == AppiumBy.ID:
        if ":id/" in value:
            return [e for e in elements if e.resource_id == value]
        return [e for e in elements if e.resource_id.endswith(f":id/{value}")]
    if strategy == AppiumBy.ANDROID_UIAUTOMATOR:
        calls = _parse_ui_selector(value)
        return [e for e in elements if all(_UI_SELECTOR_PREDICATES[m](e, a) for m, a in calls)]
    raise UnsupportedLocatorError(
        f"Strategy {strategy!r} is not allowed; use one of {list(ALLOWED_STRATEGIES)}."
    )
