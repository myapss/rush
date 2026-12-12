"""Android UI hierarchy parsing and the engagement guard.

The device can tap and swipe, which is needed for research navigation
(skipping ads, dismissing pop-ups, opening the description and transcript).
The same gestures could also like, subscribe or comment, so every tap goes
through `EngagementGuard`. The guard reads the live UI hierarchy (from
`uiautomator dump`), finds the element under the tap point and refuses the
tap if that element or anything inside it looks like an engagement control.
It fails closed: if the hierarchy cannot be read, or no clickable element is
under the point, the tap is refused.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# Matched case-insensitively against text, content-desc and resource-id of the
# tapped element and all of its descendants. Deliberately broad: a false
# positive only means a navigation step is skipped.
ENGAGEMENT_PATTERNS = re.compile(
    r"like|subscri|comment|repl(y|ies)|\bpost\b|send|share|remix|save|playlist|download|"
    r"\bjoin\b|member|super ?thanks|donat|\btip\b|notification|\bbell\b|report|flag|chat|"
    r"follow|vote|\brate\b|rating|clip|\bbuy\b|shop|add to|\bcast\b",
    re.IGNORECASE,
)

STAT_COUNT = re.compile(r"^[\d.,]+\s*[KMB]?\s+(likes?|comments?|views?|subscribers?|shares?)$", re.IGNORECASE)


@dataclass
class UiElement:
    text: str
    desc: str
    resource_id: str
    class_name: str
    package: str
    clickable: bool
    bounds: tuple[int, int, int, int]
    focused: bool = False
    children: list[UiElement] = field(default_factory=list)
    parent: UiElement | None = field(default=None, repr=False)

    @property
    def label(self) -> str:
        return " ".join(x for x in (self.text, self.desc, self.resource_id) if x)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def area(self) -> int:
        x1, y1, x2, y2 = self.bounds
        return max(0, x2 - x1) * max(0, y2 - y1)

    def contains(self, x: int, y: int) -> bool:
        x1, y1, x2, y2 = self.bounds
        return x1 <= x < x2 and y1 <= y < y2

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


def extract_xml(raw: str) -> str | None:
    start = raw.find("<?xml")
    if start < 0:
        start = raw.find("<hierarchy")
    end = raw.rfind("</hierarchy>")
    if start < 0 or end < 0:
        return None
    return raw[start : end + len("</hierarchy>")]


def parse_ui_dump(raw: str) -> list[UiElement]:
    """Return all nodes (flattened, document order) from a uiautomator dump."""
    xml = extract_xml(raw)
    if xml is None:
        raise ValueError("no UI hierarchy in uiautomator output")
    root = ET.fromstring(xml)
    out: list[UiElement] = []

    def build(node: ET.Element, parent: UiElement | None) -> None:
        m = _BOUNDS.match(node.get("bounds", ""))
        el = UiElement(
            text=node.get("text", "") or "",
            desc=node.get("content-desc", "") or "",
            resource_id=node.get("resource-id", "") or "",
            class_name=node.get("class", "") or "",
            package=node.get("package", "") or "",
            clickable=node.get("clickable") == "true",
            focused=node.get("focused") == "true",
            bounds=tuple(int(v) for v in m.groups()) if m else (0, 0, 0, 0),  # type: ignore[arg-type]
            parent=parent,
        )
        if parent is not None:
            parent.children.append(el)
        out.append(el)
        for child in node.findall("node"):
            build(child, el)

    for top in root.findall("node"):
        build(top, None)
    return out


def find(elements: list[UiElement], pattern: str, clickable_only: bool = True) -> UiElement | None:
    rx = re.compile(pattern, re.IGNORECASE)
    for el in elements:
        if clickable_only and not el.clickable:
            continue
        if rx.search(el.text) or rx.search(el.desc):
            return el
    return None


def clickable_target(elements: list[UiElement], x: int, y: int) -> UiElement | None:
    """The smallest clickable element under (x, y), or the clickable ancestor
    of the smallest element there."""
    hits = [e for e in elements if e.contains(x, y) and e.area > 0]
    if not hits:
        return None
    hits.sort(key=lambda e: e.area)
    for el in hits:
        node: UiElement | None = el
        while node is not None:
            if node.clickable:
                return node
            node = node.parent
    return None


class EngagementBlocked(Exception):
    pass


# The only text field the agent may type into: the YouTube app's search box.
SEARCH_FIELD = re.compile(r"search_edit_text|search_query|search_box|^search youtube$", re.IGNORECASE)


def sanitize_search_query(query: str, max_len: int = 100) -> str:
    """Letters, digits, spaces and a little punctuation only. `adb shell input
    text` goes through the device's shell, and it cannot type non-ASCII text."""
    cleaned = re.sub(r"[^A-Za-z0-9 .,\-]", " ", query)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:max_len].strip()
    if not cleaned:
        raise EngagementBlocked("Search query is empty after removing unsupported characters")
    return cleaned


class EngagementGuard:
    def check_tap(self, elements: list[UiElement], x: int, y: int) -> UiElement:
        target = clickable_target(elements, x, y)
        if target is None:
            raise EngagementBlocked(f"No clickable element at ({x},{y}); tap refused")
        for node in target.walk():
            # A plain count shown inside the tapped area ("19M likes") is a
            # statistic, not a control; the controls themselves stay blocked.
            if node is not target and not node.clickable and STAT_COUNT.match(node.label.strip()):
                continue
            if ENGAGEMENT_PATTERNS.search(node.label):
                raise EngagementBlocked(
                    f"Tap at ({x},{y}) refused: target looks like an engagement control ({node.label[:80]!r})"
                )
        return target

    def check_screenshot_tap(self, elements: list[UiElement], x: int, y: int) -> UiElement:
        """A tap on a spot Claude read on a screenshot as a suggested video's title.
        Some YouTube layouts expose no tappable element there; the tap is then
        allowed only if nothing at that spot looks like an engagement control.
        Where a tappable element is exposed, the normal check applies."""
        if clickable_target(elements, x, y) is not None:
            return self.check_tap(elements, x, y)
        hits = sorted((e for e in elements if e.contains(x, y) and e.area > 0), key=lambda e: e.area)
        if not hits:
            raise EngagementBlocked(f"Nothing on screen at ({x},{y}); tap refused")
        # Everything under the finger, and whatever the smallest element there holds.
        for node in [*hits, *hits[0].walk()]:
            if ENGAGEMENT_PATTERNS.search(node.label):
                raise EngagementBlocked(
                    f"Tap at ({x},{y}) refused: an engagement control is there ({node.label[:80]!r})")
        return hits[0]

    def check_text_input(self, elements: list[UiElement]) -> UiElement:
        """Typing is allowed only into the focused YouTube search box. A comment
        box, reply box or any other field is refused."""
        focused = [e for e in elements if e.focused]
        if not focused:
            raise EngagementBlocked("No focused text field; typing refused")
        field = focused[-1]
        hint = " ".join((field.text, field.desc, field.resource_id))
        if "EditText" not in field.class_name:
            raise EngagementBlocked(f"Focused element is not a text field ({field.class_name}); typing refused")
        if ENGAGEMENT_PATTERNS.search(hint):
            raise EngagementBlocked(f"Focused field looks like an engagement field ({hint[:80]!r}); typing refused")
        if not (SEARCH_FIELD.search(field.resource_id) or SEARCH_FIELD.search(field.desc)
                or SEARCH_FIELD.search(field.text)):
            raise EngagementBlocked(f"Focused field is not the YouTube search box ({hint[:80]!r}); typing refused")
        return field
