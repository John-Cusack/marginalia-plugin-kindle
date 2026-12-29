"""The render response, read in memory (design 5).

A render is a tar of members. This module knows which members are allowed and
what shape they have, turns them into the few facts the capture contract needs -
a page's position range, its permitted textlines, its page index - and refuses
anything it does not recognise. It never writes a tar to disk: the old harness
did, and the new capture must not.

Fail closed, twice over: an unknown member or an unknown ``type`` inside a member
raises, because a shape that changed under us is a different book format and not
something to guess at.
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "RenderError",
    "RenderPage",
    "ALLOWED_MEMBERS",
    "LAYOUT_MEMBER",
    "PAGE_MEMBER",
    "KNOWN_TYPES",
    "page_entries",
    "page_for",
    "render_pages",
]

#: The members a render tar may carry. Anything else is a format change.
ALLOWED_MEMBERS = (
    "metadata.json",
    "location_map.json",
    "manifest.json",
    "toc.json",
)
#: ``layout_data_<start>_<end>.json`` and ``page_data_<start>_<end>.json``, which
#: are parallel lists and are zipped position by position.
LAYOUT_MEMBER = re.compile(r"^layout_data_(-?\d+)_(-?\d+)\.json$")
PAGE_MEMBER = re.compile(r"^page_data_(-?\d+)_(-?\d+)\.json$")
#: The structural types seen in a real render. A new one is a format change.
KNOWN_TYPES = frozenset(
    {"column", "fillStroke", "group", "image", "linkLine", "page", "run", "textline"}
)
#: A textline is the only thing the binding may be given: a border or a rule is
#: decoration the readers see as ink, and a fill is not text at all.
TEXTLINE = "textline"


class RenderError(RuntimeError):
    """A render whose shape is not the one this reader knows."""


@dataclass(frozen=True)
class RenderPage:
    """One page of a render, as the capture contract needs it."""

    page_index: int
    start_position_id: int
    end_position_id: int
    width: int
    height: int
    #: The permitted textlines, in the renderer's own coordinates.
    textlines: tuple[tuple[float, float, float, float], ...]


def _decode(member: str, body: object) -> object:
    if isinstance(body, (bytes, bytearray)):
        try:
            return json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RenderError(f"{member}: not JSON: {exc}") from exc
    return body


def _walk(node: object, member: str) -> list[dict]:
    """Every node of a layout/page tree, refusing a type this reader does not know."""
    if not isinstance(node, (list, dict)):
        raise RenderError(f"{member}: expected an object or a list, got {type(node).__name__}")
    found: list[dict] = []
    # Document order, not a stack: a page's textlines are what the page's own
    # order says they are, and reversing them would bind the wrong lines.
    queue = deque(node) if isinstance(node, list) else deque([node])
    while queue:
        item = queue.popleft()
        if not isinstance(item, dict):
            raise RenderError(f"{member}: expected an object, got {type(item).__name__}")
        kind = item.get("type")
        if kind not in KNOWN_TYPES:
            raise RenderError(f"{member}: unknown node type {kind!r}")
        found.append(item)
        children = item.get("children")
        if children is not None:
            if not isinstance(children, list):
                raise RenderError(f"{member}: children of {kind!r} is not a list")
            queue.extend(children)
    return found


def _rect(node: Mapping, member: str) -> tuple[float, float, float, float]:
    box = node.get("dimensions") or node.get("rect")
    if not isinstance(box, dict):
        raise RenderError(f"{member}: a {node.get('type')!r} has no rectangle")
    try:
        return (
            float(box["left"]),
            float(box["top"]),
            float(box["right"]),
            float(box["bottom"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError(f"{member}: a rectangle is missing an edge: {exc}") from exc


def page_entries(members: Mapping[str, object]) -> list[dict]:
    """The ``page`` nodes of the page_data members, in member order."""
    nodes: list[dict] = []
    for name in sorted(_page_members(members)):
        for node in _decode(name, members[name]) or []:
            if not isinstance(node, dict):
                raise RenderError(f"{name}: expected a list of objects")
            if node.get("type") != "page":
                raise RenderError(f"{name}: expected a page, got {node.get('type')!r}")
            nodes.append(node)
    return nodes


def _page_members(members: Mapping[str, object]) -> list[str]:
    found = [name for name in members if PAGE_MEMBER.match(name)]
    if not found:
        raise RenderError("no page_data member in the render")
    return found


def render_pages(members: Mapping[str, object]) -> tuple[RenderPage, ...]:
    """Every page of a render, with its permitted textlines.

    ``layout_data`` and ``page_data`` are parallel lists: they are zipped, and a
    length that disagrees is a format change rather than something to pad.
    """
    unknown = [name for name in members if not _known_member(name)]
    if unknown:
        raise RenderError(f"unknown render member(s): {sorted(unknown)}")

    for name in members:
        match = PAGE_MEMBER.match(name)
        if match and f"layout_data_{match.group(1)}_{match.group(2)}.json" not in members:
            raise RenderError(f"{name} has no matching layout_data member")

    pages: list[RenderPage] = []
    for layout_name in sorted(name for name in members if LAYOUT_MEMBER.match(name)):
        start, end = LAYOUT_MEMBER.match(layout_name).groups()
        page_name = f"page_data_{start}_{end}.json"
        if page_name not in members:
            raise RenderError(f"{layout_name} has no matching {page_name}")
        layout = _decode(layout_name, members[layout_name]) or []
        page_data = _decode(page_name, members[page_name]) or []
        if len(layout) != len(page_data):
            raise RenderError(
                f"{layout_name} has {len(layout)} pages, {page_name} has {len(page_data)}"
            )
        for laid, drawn in zip(layout, page_data, strict=True):
            pages.append(_page(laid, drawn, layout_name))
    return tuple(pages)


def _known_member(name: str) -> bool:
    return name in ALLOWED_MEMBERS or bool(
        LAYOUT_MEMBER.match(name) or PAGE_MEMBER.match(name)
    )


def _page(laid: dict, drawn: dict, member: str) -> RenderPage:
    if laid.get("pageIndex") != drawn.get("pageIndex"):
        raise RenderError(
            f"{member}: layout page {laid.get('pageIndex')} is not drawn page "
            f"{drawn.get('pageIndex')}"
        )
    lines = tuple(
        _rect(node, member)
        for node in _walk(laid, member)
        if node.get("type") == TEXTLINE
    )
    try:
        return RenderPage(
            page_index=int(drawn["pageIndex"]),
            start_position_id=int(drawn["startPositionId"]),
            end_position_id=int(drawn["endPositionId"]),
            width=int(drawn["width"]),
            height=int(drawn["height"]),
            textlines=lines,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError(f"{member}: a page is missing a field: {exc}") from exc


def page_for(pages: Sequence[RenderPage], *, scrubber: int) -> RenderPage | None:
    """The page the scrubber is inside, or None if the render does not hold it."""
    for page in pages:
        if page.start_position_id <= scrubber <= page.end_position_id:
            return page
    return None
