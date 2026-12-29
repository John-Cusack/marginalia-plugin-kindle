"""Checked page turns, on a fake reader that behaves like the live one did.

The numbers come from a 717-screen capture on 2026-12-28: the scrubber started at
1, its largest step was 2127, and on the true last screen it read 1323700 of
1324494. The reader stalled once mid-book, and only a reload got it moving.
"""

from __future__ import annotations

import pytest

from kindle.scraper import turns
from kindle.scraper.turns import PageTurner, ReaderStalled, ReaderThrottled

MAXIMUM = 1_324_494
LAST = 1_323_700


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
        return {"value": value, "max": MAXIMUM, "text": f"Some Book\nPage {self.book.index} of 586"}

    async def move(self, x, y, **kwargs):
        self.chrome_hidden = False

    async def wait_for_timeout(self, ms):
        pass

    def _turn(self):
        book = self.book
        if book.index in book.stuck_at or book.index == book.dead_at:
            return
        book.index = min(book.index + 1, len(book.positions) - 1)

    async def press(self, key):
        if not self.book.key_dead:
            self._turn()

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
    return [LAST - 2000 * i for i in reversed(range(count))]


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
