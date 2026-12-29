"""Shared scrape helper — runs Playwright scrape and writes the text to disk."""

from __future__ import annotations

from typing import Any

import structlog

from ._paths import COOKIE_PATH, EXTRACTED_DIR, partial_path, text_path_for
from .scraper.auth import ensure_authenticated
from .scraper.browser import create_browser
from .scraper.reader import scrape_book
from .session.cookies import CookieStore

log = structlog.get_logger(__name__)


async def scrape_to_disk(
    book_asin: str,
    *,
    force_reauth: bool = False,
    page_delay_min: float = 1.5,
    page_delay_max: float = 4.0,
    max_pages: int | None = None,
    max_consecutive_empty: int = 20,
) -> dict[str, Any]:
    """Scrape KCR for ``book_asin`` and persist the text under EXTRACTED_DIR.

    Returns what ``scrape_book`` returned plus ``output_path``. Only a capture
    that reached the end of the book is written to ``{asin}.txt``, the file later
    ingests trust; a partial one goes to ``{asin}.txt.partial`` and leaves any
    earlier full text alone. ``output_path``
    is ``None`` when the scrape produced no text — in that case nothing is
    written to disk, so a retry will scrape fresh rather than getting stuck on
    a 0-byte cache file.
    """
    session = None
    try:
        cookie_store = CookieStore(COOKIE_PATH)
        session = await create_browser(headless=False)
        await ensure_authenticated(session, cookie_store, force_reauth=force_reauth)

        result = await scrape_book(
            session.context,
            book_asin=book_asin,
            page_delay_min=page_delay_min,
            page_delay_max=page_delay_max,
            max_pages=max_pages,
            max_consecutive_empty=max_consecutive_empty,
        )

        text: str = result["text"]
        output_path: str | None = None
        if text.strip():
            EXTRACTED_DIR.mkdir(parents=True, exist_ok=True)
            path = text_path_for(book_asin)
            if not result["complete"]:
                path = partial_path(path)
            path.write_text(text, encoding="utf-8")
            output_path = str(path)
            log.info("text_saved", path=output_path, chars=len(text), complete=result["complete"])
        else:
            log.warning(
                "scrape_produced_no_text",
                asin=book_asin,
                pages=result.get("page_count"),
            )

        return {**result, "output_path": output_path}
    finally:
        if session is not None:
            await session.close()


def incomplete_capture_error(book_asin: str, result: dict[str, Any]) -> dict[str, Any]:
    """The tool answer for a capture that did not reach the end of the book."""
    where = result["last_position"] or f"screen {result['page_count']}"
    if result["ended_by"] == "throttled":
        advice = "Amazon is refusing requests: wait several hours before trying again."
    else:
        advice = "Run it again to capture the book from the start."
    saved = ""
    if result["output_path"]:
        saved = (
            f" The partial text is at {result['output_path']}; if you have checked that it is "
            f"the whole book, rename it to {text_path_for(book_asin).name} and call "
            "kindle.ingest_book."
        )
    return {
        "status": "error",
        "error_type": "incomplete_capture",
        "message": (
            f"The capture of {book_asin} stopped at {where} ({result['ended_by']}) without "
            f"reaching the end of the book, so nothing was ingested. {advice}{saved}"
        ),
        "asin": book_asin,
        "ended_by": result["ended_by"],
        "last_position": result["last_position"],
        "page_count": result["page_count"],
        "output_path": result["output_path"],
    }
