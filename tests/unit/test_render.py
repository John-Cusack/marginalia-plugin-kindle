"""The render response, against a synthetic fixture (design 5, WP6).

The fixture is built from the recorded schema with values that are obviously not
a book: no Amazon asset, no book text, nothing downloaded. What is tested is the
shape handling, the fail-closed rules, and that the capture contract binds to a
page the way a real render would.
"""

from __future__ import annotations

import json

import pytest

from kindle.scraper.capture import binding_ok, classify_render, holes
from kindle.scraper.render import (
    KNOWN_TYPES,
    RenderError,
    page_entries,
    page_for,
    render_pages,
)

#: Two textlines of a synthetic page, in the renderer's own coordinates.
TEXTLINES = [
    {"type": "textline", "dimensions": {"left": 10.0, "right": 200.0, "top": 4.0, "bottom": 52.0}},
    {"type": "textline", "dimensions": {"left": 10.0, "right": 240.0, "top": 104.0, "bottom": 152.0}},
]
#: The ink those lines sit on once drawn at 1:1 with no offset.
INK = ((0.0, 60.0), (100.0, 160.0))


def layout_page(index: int, lines: list[dict] | None = None) -> dict:
    return {
        "type": "page",
        "pageIndex": index,
        "children": [
            {"type": "column", "dimensions": {"left": 0.0, "right": 300.0, "top": 0.0, "bottom": 200.0},
             "children": lines if lines is not None else TEXTLINES}
        ],
    }


def drawn_page(index: int, *, start: int, end: int) -> dict:
    return {
        "type": "page",
        "pageIndex": index,
        "sectionId": 0,
        "width": 300,
        "height": 200,
        "startPosition": f"pos:{start}",
        "endPosition": f"pos:{end}",
        "startPositionId": start,
        "endPositionId": end,
        "wordsInPage": 20,
        "fillColor": "#fff",
        "inkColor": "#000",
        "children": [],
    }


def render(*pages: tuple[dict, dict], **extra: object) -> dict:
    """A render as a mapping of member name to body, the way it comes off the tar."""
    members: dict[str, object] = {
        "metadata.json": {"bookTitle": "synthetic", "authors": ["nobody"], "firstPositionId": 0, "lastPositionId": 99},
        "location_map.json": {"locations": [0, 1, 2]},
        "manifest.json": {"asin": "SYNTHETIC", "contentType": "book"},
    }
    for laid, drawn in pages:
        start, end = drawn["startPositionId"], drawn["endPositionId"]
        members[f"layout_data_{start}_{end}.json"] = [laid]
        members[f"page_data_{start}_{end}.json"] = [drawn]
    members.update(extra)
    return members


def test_the_fixture_pages_are_read_with_their_textlines():
    pages = render_pages(render((layout_page(0), drawn_page(0, start=0, end=1))))
    assert len(pages) == 1
    page = pages[0]
    assert (page.start_position_id, page.end_position_id) == (0, 1)
    assert page.textlines == ((10.0, 4.0, 200.0, 52.0), (10.0, 104.0, 240.0, 152.0))


def test_a_member_that_is_bytes_is_decoded():
    members = render((layout_page(0), drawn_page(0, start=0, end=1)))
    members["page_data_0_1.json"] = json.dumps(members["page_data_0_1.json"]).encode()
    members["layout_data_0_1.json"] = json.dumps(members["layout_data_0_1.json"]).encode()
    assert render_pages(members)[0].page_index == 0


def test_an_unknown_member_fails_closed():
    members = render((layout_page(0), drawn_page(0, start=0, end=1)))
    members["glyphs.json"] = {"anything": True}
    with pytest.raises(RenderError) as raised:
        render_pages(members)
    assert "unknown render member" in str(raised.value)


def test_an_unknown_node_type_fails_closed():
    """A type that is not in the recorded set is a format change, not a node."""
    weird = layout_page(0, lines=[{"type": "hyperwidget", "dimensions": TEXTLINES[0]["dimensions"]}])
    with pytest.raises(RenderError) as raised:
        render_pages(render((weird, drawn_page(0, start=0, end=1))))
    assert "unknown node type" in str(raised.value)


def test_a_page_without_its_layout_fails_closed():
    members = render((layout_page(0), drawn_page(0, start=0, end=1)))
    del members["layout_data_0_1.json"]
    with pytest.raises(RenderError) as raised:
        render_pages(members)
    assert "no page_data" in str(raised.value) or "no matching" in str(raised.value)


def test_parallel_lists_of_different_lengths_fail_closed():
    members = render((layout_page(0), drawn_page(0, start=0, end=1)))
    members["page_data_0_1.json"] = [drawn_page(0, start=0, end=1), drawn_page(1, start=1, end=2)]
    with pytest.raises(RenderError) as raised:
        render_pages(members)
    assert "has" in str(raised.value)


def test_a_page_is_matched_by_the_scrubber_inside_it():
    members = render(
        (layout_page(0), drawn_page(0, start=0, end=3)),
        (layout_page(1), drawn_page(1, start=4, end=7)),
    )
    pages = render_pages(members)
    assert page_for(pages, scrubber=0).page_index == 0
    assert page_for(pages, scrubber=2).page_index == 0, "a page is the one the scrubber is inside"
    assert page_for(pages, scrubber=6).page_index == 1
    assert page_for(pages, scrubber=9) is None, "a position the render does not hold"


def test_the_page_entries_are_the_page_nodes_in_member_order():
    members = render((layout_page(0), drawn_page(0, start=0, end=1)))
    entries = page_entries(members)
    assert [entry["pageIndex"] for entry in entries] == [0]
    assert entries[0]["endPositionId"] == 1


def test_every_recorded_type_is_known():
    """The set the reader accepts is the set the schema records, no wider."""
    assert {
        "column", "fillStroke", "group", "image", "linkLine", "page", "run", "textline",
    } == KNOWN_TYPES


def test_the_contract_binds_a_render_page_to_its_image():
    """The fixture end to end: a page, its textlines, and the image they came from."""
    pages = render_pages(render((layout_page(0), drawn_page(0, start=4, end=5))))
    page = page_for(pages, scrubber=4)
    assert page is not None
    bound = binding_ok(
        layout_lines=page.textlines,
        ink_bands=INK,
        page_start=page.start_position_id,
        page_end=page.end_position_id,
        scrubber=4,
        footer_label="Page 4",
    )
    assert bound.ok, bound.reason


def test_the_contract_refuses_a_page_a_prefetched_render_drew():
    """The same image, bound against the wrong page: the textlines miss the ink."""
    pages = render_pages(render((layout_page(0), drawn_page(0, start=4, end=5))))
    page = page_for(pages, scrubber=4)
    assert page is not None
    stale = binding_ok(
        layout_lines=((10.0, 300.0, 200.0, 348.0),),
        ink_bands=INK,
        page_start=page.start_position_id,
        page_end=page.end_position_id,
        scrubber=4,
        footer_label="Page 4",
    )
    assert not stale.ok
    assert "blank paper" in stale.reason


def test_the_fixture_screens_tile_the_positions_the_render_holds():
    """A walk that covered the render's positions leaves no hole; one that missed does."""
    covered = [(0, 3), (4, 7)]
    assert holes(covered, 0, 7) == ()
    assert holes([(0, 3)], 0, 7) == (4, 5, 6, 7)
    assert classify_render(text="", ink_share=0.0) == "blank"
    assert classify_render(text="Chapter One", ink_share=0.05) == "screen"
