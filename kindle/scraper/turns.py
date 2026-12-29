"""Page turns that are checked, for the Kryptonite reader.

The reader sometimes stops answering: the arrow key and the on-screen chevron
both do nothing, and only reloading the page gets it moving again. Nothing on
screen says so. A walk that presses the key and trusts it photographs the same
page until it gives up, and from the text alone that looks the same as reaching
the end of the book.

The progress scrubber tells the two apart: its maximum says how much of the book
is left. Its unit differs by book (characters in one, Kindle locations in
another), so nothing here assumes one, and short screens can share a value. A
turn therefore counts when the value moves or when the page picture changes.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = structlog.get_logger(__name__)

#: How long one turn may take to register before it is tried another way. Generous:
#: a second key press on top of a slow first one would skip a page.
TURN_TIMEOUT_S = 12
#: Reloads tried on one stuck position. The wait before each grows by this much.
MAX_RELOADS = 3
RELOAD_WAIT_S = 45
#: A reload reopens at the reader's last synced position, which can be a few
#: screens back. This many turns may be spent getting back to where we were.
MAX_CATCH_UP_TURNS = 12
#: A step longer than this share of the book, or 1.5 times the longest so far, is
#: checked by turning back. A full screen of a long book is about 1/700 of it.
SUSPECT_SHARE = 400
#: This many screens in a row on one scrubber value is a stuck reader, not a book.
MAX_SAME_VALUE_TURNS = 12
#: Turning back only has to show that the reader is not at the start.
TURN_BACK_TIMEOUT_S = 6

#: The page area without header, footer or the side chevrons that fade in and out.
_PAGE_CLIP = {"x": 100, "y": 60, "width": 1100, "height": 780}
_THROTTLE_MARKER = "Temporarily Unavailable"
_LABEL = re.compile(r"(?:Page|Location)\s+\S+\s+of\s+\d+")
_POSITION_JS = """
() => {
    const bar = document.querySelector('#kr-scrubber-bar');
    return {
        value: bar ? Number(bar.value) : null,
        max: bar ? Number(bar.max) : null,
        text: document.body ? document.body.innerText || '' : '',
    };
}
"""


class CaptureStopped(RuntimeError):
    """The walk cannot go on. ``reason`` is what the caller reports."""

    reason = "stalled"


class ReaderStalled(CaptureStopped):
    """The reader would not turn the page, and this is not the end of the book."""


class ReaderThrottled(CaptureStopped):
    """Amazon served its "Temporarily Unavailable" page. Do not reload; come back later."""

    reason = "throttled"


class ReaderLost(CaptureStopped):
    """The reader is not where the walk needs it: part of the book would be missing."""

    reason = "lost_place"


@dataclass(frozen=True)
class Position:
    value: int
    maximum: int
    #: The footer, e.g. ``Page 375 of 586``. For messages only: page numbers can
    #: stop at the end of the main text while the back matter goes on.
    label: str | None = None

    def __str__(self) -> str:
        return self.label or f"position {self.value} of {self.maximum}"


async def read_position(page: Any) -> Position | None:
    """Where the reader is, or ``None`` when it shows no scrubber."""
    for attempt in range(3):
        state = await page.evaluate(_POSITION_JS)
        if _THROTTLE_MARKER in state["text"]:
            raise ReaderThrottled("Amazon answered with its 'Temporarily Unavailable' page")
        if state["value"] is not None and state["max"]:
            label = _LABEL.search(state["text"])
            return Position(int(state["value"]), int(state["max"]), label and label.group(0))
        if attempt < 2:
            # The reader hides its chrome, scrubber included, until the pointer moves.
            await page.mouse.move(640, 450)
            await page.mouse.move(640, 880)
            await page.wait_for_timeout(700)
    return None


async def _picture(page: Any) -> str:
    return hashlib.sha256(await page.screenshot(type="png", clip=_PAGE_CLIP)).hexdigest()


class PageTurner:
    """Turns pages of one open book and knows whether each turn happened.

    ``page`` is replaced when a stall forces a reload, so callers read it from
    here instead of holding on to their own.
    """

    def __init__(self, page: Any, reopen: Callable[[], Awaitable[Any]]) -> None:
        self.page = page
        self._reopen = reopen
        self._position: Position | None = None
        self._largest_step = 0
        self._same_value_turns = 0

    @property
    def position(self) -> Position:
        if self._position is None:
            raise RuntimeError("PageTurner.start() has not run")
        return self._position

    @property
    def started(self) -> bool:
        return self._position is not None

    async def start(self) -> None:
        """Settle on the first screen of the book, or refuse to begin.

        Moving the scrubber can set its value without the reader following, so the
        value alone proves nothing. Turning back does: the reader then reports
        where it really is.
        """
        first = await read_position(self.page)
        if first is None:
            raise ReaderStalled("the reader shows no progress scrubber, so page turns cannot be checked")
        self._position = first
        for _ in range(MAX_CATCH_UP_TURNS):
            earlier = await self._turn_back(self._position.value)
            if earlier is None:
                break
            self._position = earlier
        here = await read_position(self.page) or self._position
        self._position = here
        if here.value > first.value or here.value > here.maximum // 100:
            raise ReaderLost(f"the reader would not go to the start of the book; it is at {here}")

    async def advance(self) -> bool:
        """Turn one page. ``False`` means the book has ended.

        The end is only believed after a reload has failed to move it too, so a
        stall on the last few screens does not cost those screens.
        """
        here = self.position
        for reload in range(MAX_RELOADS + 1):
            if reload and not await self._reload(reload):
                continue
            arrived = await self._turn_past(here.value)
            if arrived is not None:
                arrived = await self._without_a_gap(here, arrived)
            if arrived is not None:
                self._same_value_turns = (
                    self._same_value_turns + 1 if arrived.value == here.value else 0
                )
                if self._same_value_turns > MAX_SAME_VALUE_TURNS:
                    raise ReaderStalled(f"the reader keeps redrawing {here} without moving on")
                self._largest_step = max(self._largest_step, arrived.value - here.value)
                self._position = arrived
                return True
            if reload and self._within_one_screen_of_end(here):
                return False
        raise ReaderStalled(f"the reader would not turn past {here} after {MAX_RELOADS} reloads")

    async def _without_a_gap(self, here: Position, arrived: Position) -> Position | None:
        """``arrived`` if it is the very next screen, else that screen once found.

        A slow turn followed by a retry moves two screens, and a reload can reopen
        far ahead. Both show as a long step, and turning back settles it.
        """
        step = arrived.value - here.value
        if step <= max(here.maximum // SUSPECT_SHARE, self._largest_step * 3 // 2):
            return arrived
        log.info("long_step_checked", start=str(here), end=str(arrived), step=step)
        back: Position | None = arrived
        for _ in range(MAX_CATCH_UP_TURNS):
            back = await self._turn_back(back.value)
            if back is None:
                break
            if back.value <= here.value:
                return await self._turn_past(here.value)
        raise ReaderLost(f"the reader jumped from {here} to {arrived} and would not go back")

    def _within_one_screen_of_end(self, here: Position) -> bool:
        # The scrubber holds the position a screen *starts* at, so on the last
        # screen it is still short of the maximum by up to one screen of text.
        return here.maximum - here.value <= self._largest_step

    async def _reload(self, attempt: int) -> bool:
        log.warning("reader_stalled_reloading", at=str(self.position), attempt=attempt)
        await asyncio.sleep(RELOAD_WAIT_S * attempt)
        try:
            self.page = await self._reopen()
        except Exception as exc:
            log.warning("reader_reload_failed", reason=type(exc).__name__, attempt=attempt)
            return False
        return True

    async def _turn_past(self, target: int) -> Position | None:
        current = await read_position(self.page)
        for _ in range(MAX_CATCH_UP_TURNS):
            if current is None or current.value > target:
                return current
            arrived = await self._turn_once(current.value)
            if arrived is not None and current.value == arrived.value == target:
                return arrived  # the next screen, too short to move the scrubber
            current = arrived
        return current if current is not None and current.value > target else None

    async def _turn_once(self, start: int) -> Position | None:
        before = await _picture(self.page)
        for press in (self._press_key, self._click_chevron, self._press_key):
            await press()
            arrived = await self._wait_for_turn(start, before, TURN_TIMEOUT_S, forward=True)
            if arrived is not None:
                return arrived
        return None

    async def _turn_back(self, start: int) -> Position | None:
        before = await _picture(self.page)
        await self.page.keyboard.press("ArrowLeft")
        return await self._wait_for_turn(start, before, TURN_BACK_TIMEOUT_S, forward=False)

    async def _wait_for_turn(
        self, start: int, before: str, seconds: int, *, forward: bool
    ) -> Position | None:
        redrawn = False
        for _ in range(seconds):
            await self.page.wait_for_timeout(1000)
            now = await read_position(self.page)
            if now is None:
                continue
            if now.value != start and (now.value > start) == forward:
                await self.page.wait_for_timeout(700)  # let the new page finish drawing
                return now
            if now.value == start and await _picture(self.page) != before:
                if redrawn:  # twice, so a slow scrubber has had time to catch up
                    return now
                redrawn = True
        return None

    async def _press_key(self) -> None:
        await self.page.keyboard.press("ArrowRight")

    async def _click_chevron(self) -> None:
        chevron = await self.page.query_selector("#kr-chevron-right")
        if chevron is None:
            return
        try:
            await chevron.click(timeout=4000)
        except Exception as exc:
            log.debug("chevron_click_failed", reason=type(exc).__name__)
