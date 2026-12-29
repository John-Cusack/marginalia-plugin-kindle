"""Checked page turns, on a fake reader that behaves like the live one did.

The numbers come from a 717-screen capture on 2026-12-28: a full screen is about
2,000 positions, the largest step was 2127, and on the true last screen the
scrubber was 794 short of its maximum. The reader stalled once mid-book, and
only a reload got it moving.
"""

from __future__ import annotations

import pytest

from kindle.scraper import turns
from kindle.scraper.turns import PageTurner, ReaderStalled, ReaderThrottled

MAXIMUM = 1 + 2000 * 59 + 794


class Book:
    """The state a reload does not lose: where the reader is."""

    def __init__(self, positions, *, stuck_at=(), dead_at=None, key_dead=False, reopen_back=0):
        self.positions = positions
        self.index = 0
        self.stuck_at = set(stuck_at)
        self.dead_at = dead_at
        self.key_dead = key_dead
        self.reopen_back = reopen_back
        self.throttled = False
        self.reloads = 0
        #: Set when the scrubber shows a value the reader has not followed.
        self.scrubber_says = None
        self.double_turn_at = {}

    async def reopen(self):
        self.reloads += 1
        self.stuck_at.discard(self.index)
        self.index = max(0, self.index - self.reopen_back)
        return Page(self)


class Page:
    def __init__(self, book):
        self.book = book
        self.keyboard = self
        self.mouse = self
        self.chrome_hidden = False

    async def evaluate(self, js):
        if self.book.throttled:
            return {"value": None, "max": None, "text": "Temporarily Unavailable"}
        if self.chrome_hidden:
            return {"value": None, "max": None, "text": ""}
        value = self.book.positions[self.book.index]
        if self.book.scrubber_says is not None:
            value = self.book.scrubber_says
        return {"value": value, "max": MAXIMUM, "text": f"Some Book\nPage {self.book.index} of 586"}

    async def screenshot(self, **kwargs):
        return str(self.book.index).encode()

    async def move(self, x, y, **kwargs):
        self.chrome_hidden = False

    async def wait_for_timeout(self, ms):
        pass

    def _turn(self, by=1):
        book = self.book
        book.scrubber_says = None
        if book.index in book.stuck_at or book.index == book.dead_at:
            return
        book.index = max(0, min(book.index + by, len(book.positions) - 1))

    async def press(self, key):
        if key == "ArrowLeft":
            self._turn(-1)
        elif not self.book.key_dead:
            self._turn(self.book.double_turn_at.pop(self.book.index, 1))

    async def query_selector(self, selector):
        return self

    async def click(self, **kwargs):
        self._turn()


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(turns.asyncio, "sleep", sleep)
    return waits


def positions(count=60):
    """A short book: starts at 1, and ends 794 short of the scrubber's maximum."""
    return [1 + 2000 * i for i in range(count)]


async def walk(book):
    turner = PageTurner(Page(book), book.reopen)
    await turner.start()
    seen = [turner.position.value]
    while await turner.advance():
        seen.append(turner.position.value)
    return seen


async def test_reads_every_screen_and_ends_short_of_the_maximum(no_waiting):
    book = Book(positions())
    assert await walk(book) == positions()
    assert book.reloads == 1  # one reload, to be sure it is the end


async def test_mid_book_stall_is_cleared_by_a_reload():
    book = Book(positions(), stuck_at={16})
    assert await walk(book) == positions()
    assert book.reloads == 2


async def test_stall_on_the_second_to_last_screen_does_not_lose_the_last():
    book = Book(positions(), stuck_at={58})
    assert await walk(book) == positions()


async def test_reload_that_reopens_a_few_screens_back_catches_up():
    book = Book(positions(), stuck_at={16}, reopen_back=3)
    assert await walk(book) == positions()


async def test_a_dead_reader_mid_book_is_a_stall_and_not_the_end(no_waiting):
    book = Book(positions(), dead_at=16)
    with pytest.raises(ReaderStalled, match="Page 16 of 586"):
        await walk(book)
    assert book.reloads == turns.MAX_RELOADS
    assert no_waiting == [45, 90, 135]


async def test_chevron_turns_the_page_when_the_key_does_not():
    book = Book(positions(), key_dead=True)
    assert await walk(book) == positions()


async def test_hidden_scrubber_is_revealed():
    book = Book(positions())
    page = Page(book)
    page.chrome_hidden = True
    assert (await turns.read_position(page)).value == positions()[0]


async def test_throttle_page_stops_at_once_without_reloading():
    book = Book(positions())
    turner = PageTurner(Page(book), book.reopen)
    await turner.start()
    book.throttled = True
    with pytest.raises(ReaderThrottled):
        await turner.advance()
    assert book.reloads == 0


async def test_failed_reloads_are_a_stall():
    book = Book(positions(), dead_at=5)

    async def broken():
        raise TimeoutError("synthetic")

    turner = PageTurner(Page(book), broken)
    await turner.start()
    with pytest.raises(ReaderStalled):
        while await turner.advance():
            pass


async def test_a_reader_that_ignored_the_jump_to_the_start_is_refused():
    """Live case: a book was captured from chapter 15 on and saved as the whole book."""
    book = Book(positions())
    book.index = 40
    book.scrubber_says = 0
    with pytest.raises(turns.ReaderLost, match="start of the book"):
        await PageTurner(Page(book), book.reopen).start()


async def test_a_frozen_reader_showing_a_false_start_cannot_skip_ahead():
    book = Book(positions(), stuck_at={40})
    book.index = 40

    class Frozen(Page):
        async def evaluate(self, js):
            return {**await super().evaluate(js), "value": 0}

    turner = PageTurner(Frozen(book), book.reopen)
    await turner.start()  # nothing gives it away yet
    with pytest.raises(turns.ReaderLost, match="jumped"):
        await turner.advance()


async def test_a_few_screens_before_the_start_are_walked_back_to():
    book = Book(positions())
    book.index = 0
    page = Page(book)
    book.positions = [0, 1, *positions()[1:]]
    book.index = 1
    turner = PageTurner(page, book.reopen)
    await turner.start()
    assert turner.position.value == 0


async def test_a_double_turn_goes_back_for_the_skipped_screen():
    book = Book(positions())
    book.double_turn_at = {20: 2}
    assert await walk(book) == positions()


async def test_a_long_screen_is_checked_and_accepted():
    long = [p if i < 30 else p + 9000 for i, p in enumerate(positions())]
    book = Book(long)
    turner = PageTurner(Page(book), book.reopen)
    await turner.start()
    seen = [turner.position.value]
    for _ in range(40):
        assert await turner.advance()
        seen.append(turner.position.value)
    assert seen == long[:41]


async def test_short_screens_that_share_a_location_are_all_read():
    """Live case: a book whose scrubber counts locations, about 18 to a screen."""
    values = [3, 3, 3, 5, 5, *range(20, 900, 18)]
    book = Book(values)
    turner = PageTurner(Page(book), book.reopen)
    await turner.start()
    seen = [book.index]
    while book.index < len(values) - 1:
        assert await turner.advance()
        seen.append(book.index)
    assert seen == list(range(len(values)))


async def test_a_reader_that_only_redraws_is_a_stall():
    book = Book(positions(), dead_at=5)
    draws = iter(range(100_000))

    class Flickering(Page):
        async def screenshot(self, **kwargs):
            return str(next(draws)).encode()

    turner = PageTurner(Flickering(book), book.reopen)
    turner._position = await turns.read_position(turner.page)
    book.index = 5
    turner._position = await turns.read_position(turner.page)
    with pytest.raises(ReaderStalled, match="keeps redrawing"):
        while await turner.advance():
            pass
