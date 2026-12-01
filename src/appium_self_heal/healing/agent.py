"""LangChain agent that diagnoses a locator timeout and proposes a replacement locator.

Inputs come from the Phase 0 failure artifacts: failure.json, page-source.xml (redacted),
and screenshot.png, plus the failing Screen Object's source code. The agent may call
``validate_locator`` to check candidates against the captured page source; its final
answer is a structured ``HealingProposal``.

The LLM's answer is never trusted on its own: ``review_proposal`` re-checks the locator
policy and that the proposed locator matches exactly the element the agent pointed at.
Nothing here edits code or reruns tests.
"""

from __future__ import annotations

import base64
import importlib
import inspect
import json
import pkgutil
from pathlib import Path
from typing import Literal

from appium.webdriver.common.appiumby import AppiumBy
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from appium_self_heal import screens
from appium_self_heal.diagnostics import REDACTED
from appium_self_heal.healing.page_source import (
    ALLOWED_STRATEGIES,
    Element,
    UnsupportedLocatorError,
    find_matches,
    parse_elements,
)
from appium_self_heal.screens.base import BaseScreen

RECURSION_LIMIT = 12

SYSTEM_PROMPT = """\
You are a senior Android test automation engineer diagnosing a failed Appium UiAutomator2 \
locator. A Screen Object locator timed out. You get the failure context, the Screen Object \
source code, the captured page source as a compact element list, and a screenshot taken at \
the moment of failure.

Decide which situation applies:
- locator_changed: the element the locator was meant to find is still on screen, but its \
attributes changed so the locator no longer matches.
- element_missing: the intended element is genuinely not on this screen.
- wrong_screen: the app is not on the screen this Screen Object expects (e.g. a previous \
step failed, an error dialog, or a different activity).
- uncertain: you cannot tell confidently.

Rules:
- Judge by the element's purpose (what the Screen Object method does with it and what the \
screenshot shows), not by name similarity alone. A neighbouring element with a similar name \
(e.g. a label next to an input, or the second address line) is NOT a replacement.
- Only answer locator_changed when you are confident it is the same element. Prefer \
element_missing or uncertain over guessing: a wrong replacement hides a real defect.
- Allowed strategies, in priority order: "accessibility id" (content-desc), "id" \
(resource-id, short form like "nameET"), "-android uiautomator" with one plain \
`new UiSelector()` chain. Never use XPath, indexes, or coordinates.
- Before a locator_changed answer, call validate_locator and make sure your locator matches \
exactly one element, the one you set as target_element_index.
"""


class HealingProposal(BaseModel):
    """Structured diagnosis of a locator timeout."""

    verdict: Literal["locator_changed", "element_missing", "wrong_screen", "uncertain"]
    strategy: Literal["accessibility id", "id", "-android uiautomator"] | None = Field(
        default=None, description="Replacement locator strategy; only for locator_changed."
    )
    value: str | None = Field(
        default=None, description="Replacement locator value; only for locator_changed."
    )
    target_element_index: int | None = Field(
        default=None,
        description="Index of the intended element in the element list; only for locator_changed.",
    )
    confidence: Literal["high", "medium", "low"]
    reasoning: str = Field(description="Short evidence-based explanation.")


def _screen_source(screen_name: str) -> str:
    for module in pkgutil.iter_modules(screens.__path__):
        importlib.import_module(f"{screens.__name__}.{module.name}")
    for cls in BaseScreen.__subclasses__():
        if cls.__name__ == screen_name:
            return inspect.getsource(cls)
    return f"(source for {screen_name} not found)"


def _make_validate_tool(elements: list[Element]):
    @tool
    def validate_locator(strategy: str, value: str) -> str:
        """Check how many elements of the captured page source a locator matches.

        Args:
            strategy: "accessibility id", "id", or "-android uiautomator".
            value: The locator value, e.g. "Tap to login" or "nameET" or
                'new UiSelector().text("Login")'.
        """
        try:
            matches = find_matches(elements, strategy, value)
        except UnsupportedLocatorError as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps(
            {"match_count": len(matches), "matches": [m.to_dict() for m in matches[:5]]}
        )

    return validate_locator


def _build_message(
    failure: dict, elements: list[Element], screenshot: bytes | None
) -> HumanMessage:
    locator = failure["locator"]
    context = {
        "test": failure["nodeid"],
        "app_state": failure.get("app_state"),
        "failed_locator": locator,
    }
    text = (
        "## Failure context\n"
        f"```json\n{json.dumps(context, indent=2, ensure_ascii=False)}\n```\n\n"
        f"## Screen Object source ({locator['screen']})\n"
        f"```python\n{_screen_source(locator['screen'])}\n```\n\n"
        "## Captured page source (one element per line, document order; depth = nesting)\n"
        + "\n".join(json.dumps(e.to_dict(), ensure_ascii=False) for e in elements)
    )
    content: list[dict] = [{"type": "text", "text": text}]
    if screenshot:
        encoded = base64.b64encode(screenshot).decode("ascii")
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}
        )
    return HumanMessage(content=content)


def review_proposal(
    proposal: HealingProposal, elements: list[Element], failed_locator: dict
) -> tuple[str, str]:
    """Return (status, reason) after re-checking the agent's answer in code."""
    if proposal.verdict != "locator_changed":
        return "not_healed", f"agent verdict: {proposal.verdict}"
    if not proposal.strategy or not proposal.value or proposal.target_element_index is None:
        return "rejected", "locator_changed without strategy, value, and target element"
    if proposal.strategy not in ALLOWED_STRATEGIES:
        return "rejected", f"strategy {proposal.strategy!r} violates locator policy"
    if (proposal.strategy, proposal.value) == (failed_locator["strategy"], failed_locator["value"]):
        return "rejected", "proposed locator is identical to the failed one"
    if not 0 <= proposal.target_element_index < len(elements):
        return "rejected", "target_element_index is out of range"
    try:
        matches = find_matches(elements, proposal.strategy, proposal.value)
    except UnsupportedLocatorError as exc:
        return "rejected", str(exc)
    if matches != [elements[proposal.target_element_index]]:
        return "rejected", (
            f"locator matches {len(matches)} element(s), not exactly the target element"
        )
    return "proposed", "locator matches exactly the target element"


def policy_locator(elements: list[Element], target: Element) -> dict[str, str] | None:
    """Return the highest-priority locator (per AGENTS.md) that matches only the target."""
    options = []
    if target.content_desc:
        options.append((AppiumBy.ACCESSIBILITY_ID, target.content_desc))
    if ":id/" in target.resource_id:
        options.append((AppiumBy.ID, target.resource_id.split(":id/", 1)[1]))
    if target.text and target.text != REDACTED:
        quoted = target.text.replace("\\", "\\\\").replace('"', '\\"')
        options.append((AppiumBy.ANDROID_UIAUTOMATOR, f'new UiSelector().text("{quoted}")'))
    for strategy, value in options:
        if find_matches(elements, strategy, value) == [target]:
            return {"strategy": strategy, "value": value}
    return None


def heal(artifact_dir: Path, model: str) -> dict[str, object]:
    """Run the agent on one failure artifact directory and return the healing report."""
    failure = json.loads((artifact_dir / "failure.json").read_text(encoding="utf-8"))
    elements = parse_elements((artifact_dir / "page-source.xml").read_text(encoding="utf-8"))
    screenshot_path = artifact_dir / "screenshot.png"
    screenshot = screenshot_path.read_bytes() if screenshot_path.exists() else None

    agent = create_agent(
        init_chat_model(model, temperature=0),
        tools=[_make_validate_tool(elements)],
        system_prompt=SYSTEM_PROMPT,
        response_format=ToolStrategy(HealingProposal),
    )
    result = agent.invoke(
        {"messages": [_build_message(failure, elements, screenshot)]},
        config={"recursion_limit": RECURSION_LIMIT},
    )
    proposal: HealingProposal = result["structured_response"]
    status, reason = review_proposal(proposal, elements, failure["locator"])
    target = elements[proposal.target_element_index] if status == "proposed" else None
    tool_calls = sum(
        len(getattr(m, "tool_calls", []) or [])
        for m in result["messages"]
        if getattr(m, "type", "") == "ai"
    )
    return {
        "nodeid": failure["nodeid"],
        "failed_locator": failure["locator"],
        "model": model,
        "used_screenshot": screenshot is not None,
        "status": status,
        "status_reason": reason,
        "proposal": proposal.model_dump(),
        "target_element": target.to_dict() if target else None,
        # The agent's locator may skip the repository's priority order; this one does not.
        "recommended_locator": policy_locator(elements, target) if target else None,
        "agent_tool_calls": tool_calls,
    }
