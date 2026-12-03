"""Tests for the labeller's posting lookup."""

from __future__ import annotations

from unittest.mock import AsyncMock

from src.labeller.prepare import load_posting


async def test_load_posting_reads_archive_title_and_prefers_archive_locale() -> None:
    pool = AsyncMock()
    pool.fetchrow.return_value = {
        "id": "posting-closed-after-sampling",
        "source_url": "https://example.invalid/jobs/closed",
        "title_raw": "Ingénieur logiciel",
        "description_html": "<p>Description en français.</p>",
        "locale": "fr_CA",
        "company_slug": "example",
        "company_name": "Example",
        "board_slug": "example-jobs",
        "monitor": "jsonld",
        "first_seen_at": None,
    }

    posting = await load_posting(pool, "posting-closed-after-sampling")

    assert posting is not None
    assert posting.title_raw == "Ingénieur logiciel"
    assert posting.description_locale == "fr_CA"
    assert posting.description_html_raw == "<p>Description en français.</p>"
    sql, posting_id = pool.fetchrow.await_args.args
    sql = " ".join(sql.split())
    assert posting_id == "posting-closed-after-sampling"
    assert "FROM public.job_posting_with_inactive_payload WHERE id = $1 AND NOT tdm_reserved" in sql
    assert "substr(locale, 1, 2) = substr((SELECT locale FROM p), 1, 2)" in sql
