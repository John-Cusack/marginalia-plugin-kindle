"""The capture contract: what one screen is, and when it may be sent (design 5).

The loop this exists for screenshotted whatever was on the page and sent it. A
screen may only be sent when it is a *settled render*: the render response that
produced it is identified by content rather than by timing, the screens tile the
position space with no hole, and throttle, blank and error renders are classified
and never sent. Progress is durable: a screen counts as done when the host has
acknowledged a committed write, so a resume starts from the host's last committed
position rather than from the browser's.

Nothing here talks to Amazon: the contract is pure, and it is exercised against
fixtures. The loop in ``reader.py`` is the only caller that knows about a browser.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = [
    "Binding",
    "CaptureError",
    "CaptureProgress",
    "LINE_OVERLAP",
    "Screen",
    "binding_ok",
    "capture_id",
    "classify_render",
    "holes",
]

#: How much of a permitted textline's rectangle must sit over ink for the response
#: to be the one that produced the image. Phase 0 calibrates this; the contract
#: needs a number, and this is the one the calibration pass started from.
LINE_OVERLAP = 0.6
#: A screen carrying less ink than this share of its own area is blank, not text.
BLANK_INK_SHARE = 0.002
#: A render whose text says one of these is a throttle page, never a page of a book.
THROTTLE_MARKERS = ("try again", "something went wrong", "unable to", "slow down", "rate limit")
#: How many settled reads must agree before the screen may be sent.
AGREEMENT = 2


class CaptureError(RuntimeError):
    """A screen that may not be sent, with the reason it may not."""


def capture_id(
    book: str, render_config: str, dpr: int, start: int, end: int, image_sha256: str
) -> str:
    """The immutable identity of one screen (design 5).

    It names everything that would have to change for the screen to be a different
    screen: the book, the render configuration, the DPR, the position range the
    screen covers and the pixels themselves.
    """
    material = "|".join((book, render_config, str(dpr), str(start), str(end), image_sha256))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def classify_render(*, text: str, ink_share: float, dom_error: str = "") -> str:
    """What a render is: ``screen``, ``blank``, ``throttle`` or ``error``.

    Only ``screen`` may be sent. The three other classes are the ones that used to
    be OCR'd and then read as a page of the book.
    """
    lowered = text.lower()
    if dom_error and lowered.strip() == dom_error.lower().strip():
        return "error"
    if any(marker in lowered for marker in THROTTLE_MARKERS):
        return "throttle"
    if ink_share < BLANK_INK_SHARE:
        return "blank"
    return "screen"


def holes(covered: Iterable[tuple[int, int]], first: int, last: int) -> tuple[int, ...]:
    """The positions a book's screens do not cover (design 5: completeness by tiling).

    Overlaps are allowed - they are recorded with their extent - but a hole is a
    hole, and each one is a position to re-capture.
    """
    spans = sorted((min(a, b), max(a, b)) for a, b in covered)
    missing: list[int] = []
    at = first
    for start, end in spans:
        if end < first or start > last:
            continue
        while at < start:
            missing.append(at)
            at += 1
        at = max(at, end + 1)
    while at <= last:
        missing.append(at)
        at += 1
    return tuple(missing)


@dataclass(frozen=True)
class Binding:
    """Whether a render response is the one that produced an image, and why not."""

    ok: bool
    reason: str = ""


def binding_ok(
    *,
    layout_lines: Sequence[tuple[float, float, float, float]],
    ink_bands: Sequence[tuple[float, float]],
    page_start: int,
    page_end: int,
    scrubber: int,
    footer_label: str | None,
    previous: tuple[int, int] | None = None,
    scale: float = 1.0,
    origin: tuple[float, float] = (0.0, 0.0),
) -> Binding:
    """Is this response the one that produced this image? (design 5)

    Three things have to hold, and each answers a failure that was seen:
    every permitted textline lands on ink (a stale or prefetched response's boxes
    sit over blank paper); the response's position agrees with the scrubber and
    the footer label (a delayed response's does not); and two consecutive settled
    reads agree on that position and on the number of lines.
    """
    if page_start > page_end:
        return Binding(False, f"page range {page_start}..{page_end} is inverted")
    if not layout_lines:
        return Binding(False, "no permitted textlines: nothing to bind to")
    unbound = [line for line in layout_lines if not _over_ink(line, ink_bands, scale, origin)]
    if unbound:
        return Binding(False, f"{len(unbound)} of {len(layout_lines)} textlines sit over blank paper")
    # The page the renderer drew against the scrubber: a page is the one the
    # scrubber is inside, not only the one it starts at.
    if not page_start <= scrubber <= page_end:
        return Binding(
            False, f"the scrubber says {scrubber}, outside the page's {page_start}..{page_end}"
        )
    if footer_label is not None and str(page_start) not in footer_label:
        return Binding(False, f"the footer says {footer_label!r}, the response says {page_start}")
    if previous is not None and previous != (page_start, len(layout_lines)):
        return Binding(False, f"two settled reads disagree: {previous} then {(page_start, len(layout_lines))}")
    return Binding(True)


def _over_ink(
    line: tuple[float, float, float, float],
    ink_bands: Sequence[tuple[float, float]],
    scale: float,
    origin: tuple[float, float] = (0.0, 0.0),
) -> bool:
    """Does this textline's rectangle sit over ink in the image?

    The renderer's dimensions are relative to the page image's on-screen x/y, so
    they are scaled and shifted onto the screenshot before the test.
    """
    top = origin[1] + line[1] * scale
    bottom = origin[1] + line[3] * scale
    height = max(1.0, bottom - top)
    for band_top, band_bottom in ink_bands:
        overlap = min(bottom, band_bottom) - max(top, band_top)
        if overlap / height >= LINE_OVERLAP:
            return True
    return False


@dataclass
class Screen:
    """One settled render, ready to send once the host has room for it."""

    capture_id: str
    position: int
    png: bytes


@dataclass
class CaptureProgress:
    """Durable progress: the host's last committed position is where a resume starts.

    Design 5: a screen is done only after the server acknowledges a committed
    write, so the browser's own place is a hint and the host's is the truth.
    """

    committed_through: int = -1
    accepted: list[str] = field(default_factory=list)
    settled: dict[int, tuple[int, str]] = field(default_factory=dict)
    #: How many consecutive reads have agreed on each position.
    agreed: dict[int, int] = field(default_factory=dict)

    def settle(self, *, position: int, lines: int, image_sha256: str) -> None:
        """Record one settled read; AGREEMENT agreeing reads make it sendable."""
        if self.settled.get(position) == (lines, image_sha256):
            self.agreed[position] = self.agreed.get(position, 1) + 1
        else:
            self.settled[position] = (lines, image_sha256)
            self.agreed[position] = 1

    def agrees(self, *, position: int, lines: int, image_sha256: str) -> bool:
        """Have AGREEMENT consecutive reads agreed on this position, as this one?"""
        return (
            self.settled.get(position) == (lines, image_sha256)
            and self.agreed.get(position, 0) >= AGREEMENT
        )

    def commit(self, *, position: int, capture_id: str) -> None:
        """The host acknowledged the write: this is the only thing that advances it."""
        if position <= self.committed_through:
            return
        self.committed_through = position
        self.accepted.append(capture_id)

    def resume_from(self) -> int:
        return self.committed_through + 1
