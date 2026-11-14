"""The capture contract, against fixtures (design 5).

No browser and no Amazon: the fixtures here are the shapes a render response has,
and the contract is what decides whether a screen may be sent.
"""

from __future__ import annotations

from kindle.scraper.capture import (
    CaptureProgress,
    binding_ok,
    capture_id,
    classify_render,
    holes,
)

#: Two ink bands, as a page of two lines of text would give: y 0..60 and 100..160.
INK = ((0.0, 60.0), (100.0, 160.0))
#: Two permitted textlines that sit inside those bands.
LINES = ((10.0, 4.0, 200.0, 52.0), (10.0, 104.0, 240.0, 152.0))


def test_a_capture_id_names_everything_that_would_make_it_a_different_screen():
    base = capture_id("B004774792", "cfg-a", 3, 0, 1, "aa")
    assert base == capture_id("B004774792", "cfg-a", 3, 0, 1, "aa")
    assert base != capture_id("B099999999", "cfg-a", 3, 0, 1, "aa")
    assert base != capture_id("B004774792", "cfg-b", 3, 0, 1, "aa")
    assert base != capture_id("B004774792", "cfg-a", 2, 0, 1, "aa")
    assert base != capture_id("B004774792", "cfg-a", 3, 1, 2, "aa")
    assert base != capture_id("B004774792", "cfg-a", 3, 0, 1, "bb")


def test_only_a_screen_may_be_sent():
    assert classify_render(text="Chapter One", ink_share=0.05) == "screen"
    assert classify_render(text="", ink_share=0.0) == "blank"
    assert classify_render(text="Something went wrong. Try again.", ink_share=0.05) == "throttle"
    assert classify_render(text="Slow down", ink_share=0.05) == "throttle"
    assert classify_render(text="Too many requests", ink_share=0.05, dom_error="Too many requests") == "error"


def test_the_positions_nothing_covers_are_the_ones_to_re_capture():
    assert holes([(0, 3), (3, 5)], 0, 5) == ()
    assert holes([(0, 1)], 0, 5) == (2, 3, 4, 5)
    assert holes([(0, 1), (4, 5)], 0, 5) == (2, 3)
    assert holes([], 0, 2) == (0, 1, 2)


def test_overlapping_screens_are_allowed_and_still_tile():
    assert holes([(0, 4), (2, 6)], 0, 6) == ()


def test_a_response_bound_to_its_image_is_a_binding():
    bound = binding_ok(
        layout_lines=LINES,
        ink_bands=INK,
        page_start=4,
        page_end=5,
        scrubber=4,
        footer_label="Page 4 of 300",
    )
    assert bound.ok, bound.reason


def test_a_stale_response_sits_over_blank_paper():
    """The prefetched response's boxes land where the image has no ink."""
    stale = binding_ok(
        layout_lines=((10.0, 300.0, 200.0, 348.0),),
        ink_bands=INK,
        page_start=4,
        page_end=5,
        scrubber=4,
        footer_label="4",
    )
    assert not stale.ok
    assert "blank paper" in stale.reason


def test_a_delayed_response_disagrees_with_the_scrubber():
    delayed = binding_ok(
        layout_lines=LINES, ink_bands=INK, page_start=7, page_end=8, scrubber=4, footer_label="7"
    )
    assert not delayed.ok
    assert "scrubber" in delayed.reason


def test_a_delayed_response_disagrees_with_the_footer():
    delayed = binding_ok(
        layout_lines=LINES, ink_bands=INK, page_start=4, page_end=5, scrubber=4, footer_label="Page 9"
    )
    assert not delayed.ok
    assert "footer" in delayed.reason


def test_two_settled_reads_have_to_agree():
    disagreed = binding_ok(
        layout_lines=LINES,
        ink_bands=INK,
        page_start=4,
        page_end=5,
        scrubber=4,
        footer_label="4",
        previous=(3, 2),
    )
    assert not disagreed.ok
    assert "disagree" in disagreed.reason


def test_a_response_with_nothing_to_bind_to_is_not_bound():
    empty = binding_ok(
        layout_lines=(), ink_bands=INK, page_start=0, page_end=1, scrubber=0, footer_label=None
    )
    assert not empty.ok
    assert "textlines" in empty.reason


def test_progress_starts_at_the_first_position_and_advances_only_on_a_commit():
    progress = CaptureProgress()
    assert progress.resume_from() == 0

    # Two settled reads that agree are what makes a screen sendable.
    progress.settle(position=0, lines=2, image_sha256="aa")
    assert not progress.agrees(position=0, lines=2, image_sha256="aa"), "one read is not agreement"
    progress.settle(position=0, lines=2, image_sha256="aa")
    assert progress.agrees(position=0, lines=2, image_sha256="aa")

    # A read that disagrees starts the count again.
    progress.settle(position=1, lines=2, image_sha256="bb")
    progress.settle(position=1, lines=3, image_sha256="cc")
    assert not progress.agrees(position=1, lines=3, image_sha256="cc")

    # The browser moving on is not progress: the host's ack is.
    assert progress.resume_from() == 0
    progress.commit(position=0, capture_id="screen-0")
    assert progress.resume_from() == 1
    assert progress.accepted == ["screen-0"]


def test_progress_never_walks_backwards_on_a_late_ack():
    progress = CaptureProgress()
    progress.commit(position=4, capture_id="screen-4")
    progress.commit(position=1, capture_id="screen-1")
    assert progress.resume_from() == 5
    assert progress.accepted == ["screen-4"]
