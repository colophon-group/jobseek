"""Scrape processing — single job scraping, fallback chain, batch scrape."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol, cast
from urllib.parse import urlparse

import asyncpg
import httpx
import structlog
from asyncpg.pool import PoolConnectionProxy

import src.queries.lookups as _lookups_mod  # noqa: E402
from src.core.enum_normalize import normalize_employment_type
from src.core.job_content import JobContent
from src.core.location_resolve import LocationResolver
from src.lightpanda.write_fence import (
    LightpandaWriteFence,
    WriteAuthorityGuard,
    authoritative_write,
    validate_write_fence_target,
)
from src.metrics import browser_target_closed_retries_total
from src.processing.cpu import (
    BatchResult,
    _build_locales,
    _build_titles,
    _coerce_locations,
    _coerce_text,
    _error_message,
    _extract_experience_fields,
    _extract_salary_fields,
    _is_garbage_title,
    _parse_metadata,
    _parse_update_count,
    _resolve_locations_sync,
    _resolve_occupation_seniority,
    _resolve_technology_ids,
)
from src.processing.r2_stage import _stage_r2_pending
from src.processing.tdm import posting_reserved, record_reservation
from src.queries.scrape import (
    _CLEAR_SCRAPE_FOR_RICH,
    _FETCH_BOARD_SCRAPERS,
    _FETCH_DUE_JOB_POSTINGS,
    _FETCH_POSTING_FOR_ENRICH,
    _HYDRATE_POSTING_ARCHIVE_PAYLOAD,
    _RECORD_SCRAPE_FAILURE,
    _RECORD_SCRAPE_SUCCESS,
    _RECORD_SCRAPE_TRANSIENT,
    _UPDATE_ENRICH_CONTENT,
)
from src.runtime.extraction import PythonScrapeRuntime, ScrapeRuntime
from src.shared.html_normalize import normalize_description_html
from src.shared.http import is_avature_job_detail_url
from src.shared.langdetect import detect_all_languages, detect_language
from src.shared.navigation_errors import BrowserNavigationHTTPStatusError
from src.shared.tdm import TDMReservedError

log = structlog.get_logger()


def _runtime_for_scrape(
    board_id: str,
    scraper_type: str,
    scraper_config: dict | None,
    provided: ScrapeRuntime | None,
    *,
    url: str | None = None,
) -> ScrapeRuntime | None:
    if provided is not None or not board_id:
        return provided
    if scraper_type == "json-ld" and url is not None:
        from src.runtime.jsonld_go_detail import GoJsonLdDetailRuntime, percentage_selected

        if percentage_selected(board_id, url, scraper_config):
            return GoJsonLdDetailRuntime()
    if scraper_type == "nextdata" and url is not None:
        from src.runtime.join_go_detail import GoJoinDetailRuntime, percentage_selected

        if percentage_selected(board_id, url, scraper_config):
            return GoJoinDetailRuntime()
    if scraper_type == "smartrecruiters":
        from src.runtime.smartrecruiters_go_detail import (
            GoSmartRecruitersDetailRuntime,
            percentage_selected,
        )

        selected = {
            value.strip()
            for value in os.environ.get("SMARTRECRUITERS_GO_DETAIL_BOARD_IDS", "").split(",")
            if value.strip()
        }
        if board_id in selected or (
            url is not None and percentage_selected(board_id, url, scraper_config)
        ):
            return GoSmartRecruitersDetailRuntime(board_id=board_id)
        return None
    if scraper_type == "workable":
        selected = {
            value.strip()
            for value in os.environ.get("WORKABLE_GO_DETAIL_BOARD_IDS", "").split(",")
            if value.strip()
        }
        if board_id in selected:
            from src.runtime.workable_go_detail import GoWorkableDetailRuntime

            return GoWorkableDetailRuntime()
        return None
    if scraper_type != "workday":
        return None
    selected = {
        value.strip()
        for value in os.environ.get("WORKDAY_GO_DETAIL_BOARD_IDS", "").split(",")
        if value.strip()
    }
    if board_id in selected:
        if (scraper_config or {}).get("proxy") or (scraper_config or {}).get("skip_ssl"):
            raise ValueError("Go Workday detail requires direct verified TLS transport")
        from src.runtime.workday_go_detail import GoWorkdayDetailRuntime

        return GoWorkdayDetailRuntime()
    return None


# ``descriptions (posting_id, locale)`` is the content authority. The scalar
# hash on ``job_posting`` is updated only after an R2 upload and is unsafe as a
# pre-write deduplication guard: it has no locale identity and may be stale in
# Redis. Locking the locale row and comparing the exact normalized HTML keeps
# retries and active drain claims intact when bytes are equal. A real byte
# change replaces the row with one pending version; the drain's conditional
# completion still handles a superseded in-flight upload.
#
# $5 remains as a compatibility fallback for existing rich-monitor call sites.
# New staging passes the byte hash in both $4 and $5, so $4 is authoritative.
_UPSERT_DESCRIPTION = """
WITH prior AS MATERIALIZED (
    SELECT html, hash, r2_uploaded
    FROM descriptions
    WHERE posting_id = $1
      AND locale = $2
    FOR UPDATE
),
upserted AS (
    INSERT INTO descriptions (posting_id, locale, html, hash, r2_uploaded)
    SELECT $1, $2, $3, COALESCE($4::bigint, $5::bigint), false
    FROM (SELECT count(*) FROM prior) AS locked_prior
    WHERE true
    ON CONFLICT (posting_id, locale) DO UPDATE
    SET html = EXCLUDED.html,
        hash = EXCLUDED.hash,
        r2_uploaded = false,
        r2_upload_failures = 0,
        r2_next_attempt_at = '-infinity'::timestamptz,
        updated_at = now()
    WHERE convert_to(descriptions.html, 'UTF8')
        IS DISTINCT FROM convert_to(EXCLUDED.html, 'UTF8')
    RETURNING r2_uploaded
)
SELECT sample.keep AS diagnostic_sampled,
       EXISTS (SELECT 1 FROM prior) AS row_existed,
       CASE WHEN sample.keep THEN (SELECT md5(html) FROM prior) END
           AS old_html_checksum,
       CASE WHEN sample.keep THEN md5($3) END AS new_html_checksum,
       EXISTS (SELECT 1 FROM upserted) AS upload_scheduled,
       EXISTS (SELECT 1 FROM upserted)
           AND (SELECT r2_uploaded FROM prior) IS DISTINCT FROM false
           AS upload_state_changed
FROM (
    SELECT get_byte(uuid_send($1::uuid), 15) = 0 AS keep
) AS sample
"""

_DESCRIPTION_DIAGNOSTIC_SAMPLE_MODULUS = 256


async def _upsert_staged_description(
    conn: asyncpg.Connection | PoolConnectionProxy,
    *,
    posting_id: str,
    board_id: str,
    staged: tuple[str, str, int, int],
    source: str,
) -> None:
    """Atomically dedupe one candidate and emit sampled checksum evidence."""
    html, locale, byte_hash, compatibility_hash = staged
    diagnostic = await conn.fetchrow(
        _UPSERT_DESCRIPTION,
        posting_id,
        locale,
        html,
        byte_hash,
        compatibility_hash,
    )
    if diagnostic is None:
        raise RuntimeError("description_upsert_missing_diagnostic")

    if diagnostic["diagnostic_sampled"]:
        log.info(
            "r2.description_dedupe_sample",
            posting_id=posting_id,
            board_id=board_id or None,
            locale=locale,
            source=source,
            old_html_checksum=diagnostic["old_html_checksum"],
            new_html_checksum=diagnostic["new_html_checksum"],
            row_existed=bool(diagnostic["row_existed"]),
            upload_scheduled=bool(diagnostic["upload_scheduled"]),
            upload_state_changed=bool(diagnostic["upload_state_changed"]),
            sample_modulus=_DESCRIPTION_DIAGNOSTIC_SAMPLE_MODULUS,
        )


class _BatchLookups:
    """Late-binding proxy so monkeypatch on src.batch propagates."""

    def __getattr__(self, name):
        import src.batch  # noqa: F811

        return getattr(src.batch, name)


_batch = _BatchLookups()


class _ScrapeLookupProvider(Protocol):
    async def _get_location_resolver(self, pool: asyncpg.Pool) -> LocationResolver: ...

    async def _get_technology_ids(self, pool: asyncpg.Pool) -> dict[str, int]: ...

    async def _get_occupation_ids(self, pool: asyncpg.Pool) -> dict[str, int]: ...

    async def _get_seniority_ids(self, pool: asyncpg.Pool) -> dict[str, int]: ...

    async def _get_currency_rates(self, pool: asyncpg.Pool) -> dict[str, float]: ...

    async def _resolve_locations(
        self,
        resolver: LocationResolver,
        locations: list[str] | None,
        job_location_type: str | None,
        posting_language: str | None = None,
    ) -> tuple[list[int] | None, list[str] | None]: ...

    async def _flush_location_misses(
        self,
        resolver: LocationResolver,
        pool: asyncpg.Pool,
    ) -> None: ...


_SLOW_SCRAPE_SECONDS = 15.0

_JOBCONTENT_FIELDS = frozenset(f.name for f in __import__("dataclasses").fields(JobContent))


@dataclass
class ScrapeResult:
    """Scrape result -> DB writer runs _UPDATE_JOB_CONTENT or _UPDATE_ENRICH_CONTENT."""

    job_posting_id: str
    params: tuple  # positional args for the SQL query
    is_enrich: bool
    staged: tuple[str, str, int, int] | None = None  # (html, locale, byte_hash, byte_hash)


@dataclass
class ScrapeError:
    """Scrape error -> DB writer runs _RECORD_SCRAPE_FAILURE."""

    job_posting_id: str


@dataclass
class _ScrapeWorkItem:
    """Bundle of ScrapeItem + resolved scraper config for the pipeline worker."""

    item: ScrapeItem
    scraper_type: str
    scraper_config: dict | None
    enrich_fields: list[str] | None
    ssl_verify: bool = True


@dataclass
class ScrapeItem:
    """A job posting claimed from Postgres for scraping."""

    job_posting_id: str
    url: str
    board_id: str = ""
    description_r2_hash: int | None = None


@dataclass
class BoardScraperConfig:
    """Scraper settings for a board (fallback chain lives inside scraper_config)."""

    scraper_type: str
    scraper_config: dict | None
    ssl_verify: bool = True
    use_proxy: bool = False


@dataclass
class _BoardScraperInfo:
    """Scraper info plus whether the board is a rich monitor (no scraping needed)."""

    scrapers: dict[str, BoardScraperConfig]
    rich_board_ids: set[str]  # boards from rich monitors with no explicit scraper


# ── Failure classification (scrape-side delisting authority) ───────────
#
# Part of the dual-authority delisting model — see
# docs/03-crawler-architecture.md "Delisting model — when is a posting
# 'gone'?" for the full design. This module owns the SCRAPE-SIDE
# AUTHORITY (the fallback half); the monitor-side primary authority
# lives in ``queries/monitor.py:_MARK_GONE_BY_TIMESTAMP``.
#
# Every scrape failure is classified into one of three buckets, and the
# bucket decides whether the failure counts toward the 3-failure budget
# tombstone in ``_RECORD_SCRAPE_FAILURE``. The split exists because a
# "every failure counts toward tombstone" policy is unsafe: a 2-hour
# upstream 5xx incident or a regex break in an extraction config would
# mass-tombstone live postings.
#
#   * ``permanent_gone`` (HTTP 404 / 410): RFC-defined "this resource is
#     gone". Tombstone IMMEDIATELY, on the first failure, no budget
#     consumed. Caller passes ``permanent_gone=True`` to the SQL.
#   * ``budget_eligible`` (4xx other than 401, 403, 429 and provider-specific
#     transient statuses): the upstream
#     said "no" with a status that's typically meaningful — most
#     archived-posting flows return one of these. Counts toward the
#     3-failure tombstone budget. Caller passes ``permanent_gone=False``;
#     the budget condition in the SQL fires after 3 such failures.
#   * ``transient`` (5xx, timeouts, connect errors, 401/403/429,
#     provider-specific overload responses such as Avature JobDetail 406,
#     successful HTTP fetch with empty extraction): the upstream is
#     either temporarily unhealthy or our extraction config is broken.
#     Either way, tombstoning is wrong. Caller takes the
#     ``_RECORD_SCRAPE_TRANSIENT`` path which backs off without bumping
#     the tombstone counter.
#
# Note: 403 is in ``transient``, not ``budget_eligible``. The Avature
# archived-JobDetail 403 (issue #2708 trigger) is *not* auto-tombstoned
# by this path. It tombstones via the monitor authority once Avature's
# SearchJobs SPA stops citing the URL (eventually), or by a one-shot
# operator cleanup if the listing lies indefinitely. Adding 403 to
# budget_eligible would re-introduce the false-positive risk on
# transient WAF challenges (Cloudflare/Datadome/Akamai cold-connect
# patterns return 403). Trade-off accepted: a small set of
# Avature-style URLs may stay orphaned briefly, but no live posting
# gets falsely tombstoned during a WAF blip.
#
# 401 is transient because it usually signals a missing session cookie,
# not a deleted resource. 429 is transient because it's literally
# "back off, try later".


def _http_status_code(exc: BaseException) -> int | None:
    """Return a terminal HTTP status across static and browser transports."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    if isinstance(exc, BrowserNavigationHTTPStatusError):
        return exc.status
    return None


def _http_error_url(exc: BaseException) -> str | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return str(exc.request.url)
    if isinstance(exc, BrowserNavigationHTTPStatusError):
        return exc.response_url or exc.requested_url
    return None


def _is_permanent_gone(exc: BaseException) -> bool:
    """Return True for HTTP 404 / 410 — RFC-defined "this resource is
    gone". The caller short-circuits the budget and tombstones on the
    first failure when this returns True.

    Static HTTP scrapers raise ``httpx.HTTPStatusError`` while rendered
    scrapers raise ``BrowserNavigationHTTPStatusError``. Both carry the
    same upstream semantics and must take the same delisting path.

    Coverage caveat: several scrapers swallow the status and
    return an empty ``JobContent()`` instead — eightfold (jsonld
    fallback), workday (S22 / 404 returns blank), api_sniffer scraper.
    For those, a real 404 reaches us as an empty-extraction signal,
    which the caller correctly classifies as transient (no false
    tombstone) at the cost of leaving the orphan visible until the
    monitor delists it. Documented in
    docs/03-crawler-architecture.md.
    """
    return _http_status_code(exc) in (404, 410)


def _is_budget_eligible_failure(exc: BaseException) -> bool:
    """Return True for failures that should COUNT toward the 3-failure
    tombstone budget in ``_RECORD_SCRAPE_FAILURE``.

    Eligible: HTTP 4xx other than 401 / 403 / 404 / 410 / 429 and Avature
    JobDetail 406 responses.
    Ineligible: everything else (5xx, network errors, 401 / 403 / 429,
    Avature JobDetail 406, non-HTTP exceptions, AND 404 / 410 — those go through the
    immediate-tombstone short-circuit via ``_is_permanent_gone``, NOT
    the budget). 404 / 410 are excluded here so the two predicates
    stay disjoint at the call site: callers test ``permanent_gone``
    first, then ``budget_eligible``, then fall through to transient.
    """
    status = _http_status_code(exc)
    if status is None:
        return False
    s = status
    if s in (404, 410):
        # Disjoint from _is_permanent_gone. See docstring.
        return False
    error_url = _http_error_url(exc)
    if s == 406 and error_url and is_avature_job_detail_url(error_url):
        # #5710: five Avature tenants emitted bursty 406s for live pages that
        # later returned 200 unchanged. Counting these toward the three-strike
        # tombstone budget can hide valid jobs during a provider throttle.
        return False
    return 400 <= s < 500 and s not in (401, 403, 429)


def _board_has_enrich(metadata: dict) -> list[str] | None:
    """Extract the ``enrich`` list from ``metadata["scraper_config"]``, or None."""
    sc = metadata.get("scraper_config")
    if not isinstance(sc, dict):
        return None
    enrich = sc.get("enrich")
    if isinstance(enrich, list) and enrich:
        return enrich
    return None


def _effective_board_enrich(metadata: dict, crawler_type: str | None) -> list[str] | None:
    """Return persisted enrichment or a monitor's complete auto-configured default.

    Runtime scheduling must match scraper resolution even when a board arrived
    through direct CSV/config ingress instead of ``ws select``. A caller-
    supplied scraper config remains authoritative and is never merged with an
    auto default; only a genuinely absent config can inherit auto enrichment.
    """
    configured = _board_has_enrich(metadata)
    if configured is not None:
        return configured
    if metadata.get("scraper_type") or "scraper_config" in metadata:
        return None
    if not crawler_type:
        return None

    from src.workspace._compat import auto_scraper_type

    auto = auto_scraper_type(crawler_type, metadata)
    auto_config = auto[1] if auto is not None else None
    return _board_has_enrich({"scraper_config": auto_config})


def _is_skip_no_scrape(metadata: dict, crawler_type: str | None = None) -> bool:
    """Return True if this board is 'rich monitor, no scraping needed'.

    A board is skip-no-scrape when it will never use the scrape pipeline:

    1. ``metadata.scraper_type = "skip"`` with no enrichment — explicit.
    2. ``metadata.scraper_type`` is unset AND ``crawler_type`` auto-resolves
       to ``("skip", None)`` via ``auto_scraper_type()`` AND no enrichment —
       implicit rich monitor that relies on CSV defaults. Includes
       ``api_sniffer``/``nextdata`` when ``fields`` is set in the monitor
       metadata (conditionally rich).

    Such boards provide full job data from the monitor and must never be
    sent through the scrape pipeline, or the placeholder ``skip`` scraper
    raises ``RuntimeError("skip scraper called for …")``.

    ``crawler_type`` is optional so legacy callers keep working. Pass it
    whenever you have it (board record, Redis config hash) so implicit
    rich monitors are caught too.

    Use this at every point that writes ``next_scrape_at`` or enqueues a
    scrape task so rich-monitor postings stay out of the scrape loop.
    """
    if _board_has_enrich(metadata) is not None:
        return False
    scraper_type = metadata.get("scraper_type")
    if scraper_type == "skip":
        return True
    # Normalize empty string (can come from Redis hash fields) to None so the
    # implicit-rich branch only fires with a real crawler_type.
    ct = crawler_type or None
    if scraper_type is None and ct:
        # Import here to avoid the workspace._compat dependency at module load
        from src.workspace._compat import auto_skip_crawler_types

        if ct in auto_skip_crawler_types():
            return True
        # RSS is conditionally rich: ordinary feeds include descriptions,
        # while legacy SuccessFactors DWR listings require DOM enrichment.
        if ct == "rss" and metadata.get("variant") != "legacy":
            return True
        # Conditionally-rich monitors auto-resolve to skip only for the
        # relevant config (api_sniffer/nextdata fields, SmartRecruiters exact
        # jobId locale collapse). Ask the canonical resolver so this scheduling
        # guard cannot drift from dry-run/runtime scraper selection.
        from src.workspace._compat import auto_scraper_type

        auto = auto_scraper_type(ct, metadata)
        if auto and auto[0] == "skip":
            return True
    return False


async def _load_board_scrapers(
    pool: asyncpg.Pool,
    board_ids: set[str],
) -> _BoardScraperInfo:
    """Load scraper type/config by board id from job_board metadata."""
    if not board_ids:
        return _BoardScraperInfo(scrapers={}, rich_board_ids=set())

    rows = await pool.fetch(_FETCH_BOARD_SCRAPERS, list(board_ids))
    resolved: dict[str, BoardScraperConfig] = {}
    rich_board_ids: set[str] = set()

    for row in rows:
        board_id = row["id"]
        metadata = _parse_metadata(row["metadata"])
        crawler_type = row["crawler_type"]
        explicit_scraper = metadata.get("scraper_type")

        enrich_fields = _board_has_enrich(metadata)

        # Determine scraper: explicit > auto-configured > default (json-ld)
        if not explicit_scraper:
            # Check if monitor auto-configures a scraper
            from src.workspace._compat import auto_scraper_type

            auto = auto_scraper_type(crawler_type, metadata)
            if auto and auto[0] == "skip":
                if enrich_fields:
                    # Enrich boards need a scraper -- use json-ld as default
                    scraper_type = "json-ld"
                    auto_config = None
                else:
                    rich_board_ids.add(board_id)
                    continue
            else:
                scraper_type = auto[0] if auto else "json-ld"
                auto_config = auto[1] if auto else None
        elif explicit_scraper == "skip":
            if enrich_fields:
                scraper_type = "json-ld"
                auto_config = None
            else:
                rich_board_ids.add(board_id)
                continue
        else:
            scraper_type = explicit_scraper
            auto_config = None
        scraper_config = metadata.get("scraper_config")
        if not isinstance(scraper_config, dict):
            scraper_config = auto_config

        try:
            from src.core.scrapers import get_scraper

            get_scraper(scraper_type)
        except Exception:
            log.warning(
                "batch.scrape.invalid_scraper_type",
                board_id=board_id,
                scraper_type=scraper_type,
            )
            scraper_type = "json-ld"
            scraper_config = None

        resolved[board_id] = BoardScraperConfig(
            scraper_type=scraper_type,
            scraper_config=scraper_config,
            ssl_verify=metadata.get("ssl_verify", True),
            use_proxy=bool((scraper_config or {}).get("proxy")),
        )

    return _BoardScraperInfo(scrapers=resolved, rich_board_ids=rich_board_ids)


def _merge_fields(primary: JobContent, fallback: JobContent, fields: list[str]) -> JobContent:
    """Create a merged JobContent, taking listed fields from fallback if not None."""
    from dataclasses import replace

    overrides: dict = {}
    for name in fields:
        if name not in _JOBCONTENT_FIELDS:
            log.warning("batch.fallback.unknown_field", field=name)
            continue
        fb_val = getattr(fallback, name)
        if fb_val is not None:
            overrides[name] = fb_val
    return replace(primary, **overrides) if overrides else primary


def _get_scraper_at_step(
    scraper_type: str, scraper_config: dict | None, step: int
) -> tuple[str, dict]:
    """Walk the fallback chain to the given step. Returns (type, config) for that step."""
    cfg = scraper_config or {}
    current_type = scraper_type
    for _ in range(step):
        fb = cfg.get("fallback")
        if not fb:
            return current_type, cfg  # step beyond chain — just use last
        current_type = fb["type"]
        cfg = fb.get("config") or {}
    return current_type, cfg


def _get_next_fallback(
    scraper_type: str, scraper_config: dict | None, step: int
) -> tuple[str, dict, list[str] | None] | None:
    """Get the fallback at step+1. Returns (type, config, fields) or None."""
    cfg = scraper_config or {}
    for _ in range(step):
        fb = cfg.get("fallback")
        if not fb:
            return None
        cfg = fb.get("config") or {}
    fb = cfg.get("fallback")
    if not fb:
        return None
    return fb["type"], fb.get("config") or {}, fb.get("fields")


def _apply_defaults(content: JobContent, cfg: dict) -> JobContent:
    """Apply constant defaults for fields that are still None after scraping.

    Config example::

        "defaults": {"locations": ["Zurich, Switzerland"], "job_location_type": "onsite"}

    Only fills fields that are ``None`` (or empty list for ``locations``).
    Useful for regional boards where all jobs share a location, or small
    companies with a single office.
    """
    defaults = cfg.get("defaults")
    if not defaults or not isinstance(defaults, dict):
        return content

    for field_name, value in defaults.items():
        if field_name not in _JOBCONTENT_FIELDS:
            log.warning("batch.defaults.unknown_field", field=field_name)
            continue
        current = getattr(content, field_name)
        if current is None or (isinstance(current, list) and not current):
            setattr(content, field_name, value)
    return content


async def _scrape_with_browser_target_recovery(
    url: str,
    scraper_type: str,
    scraper_config: dict | None,
    http: httpx.AsyncClient,
    *,
    pw=None,
    scrape_runtime: ScrapeRuntime | None = None,
    recover_browser_target: bool = True,
) -> JobContent:
    """Retry one lost Playwright target with a newly launched context.

    Browser scrapers create and close their browser/context inside each
    ``scrape_one`` call.  Re-dispatching once after ``TargetClosedError``
    therefore recreates the failed resource without recycling the worker's
    healthy long-lived Playwright driver.  Other Playwright and scraper
    failures propagate unchanged, and a second target loss exhausts the
    bounded retry so the normal transient queue backoff still applies.
    """
    runtime = scrape_runtime or PythonScrapeRuntime(_batch.scrape_one)
    try:
        return await runtime.scrape(url, scraper_type, scraper_config, http, pw=pw)
    except Exception as exc:
        if not recover_browser_target:
            raise
        from src.core.scrapers import scraper_needs_browser
        from src.shared.browser import is_target_closed_error

        if not scraper_needs_browser(scraper_type, scraper_config) or not is_target_closed_error(
            exc
        ):
            raise

    # This is the single scheduling/acceptance edge for the bounded
    # redispatch.  Emit exactly once before the replacement attempt begins;
    # exception logging and resource cleanup must not create retries.
    browser_target_closed_retries_total.labels(outcome="retry").inc()
    log.warning(
        "batch.scrape.browser_target_closed_retry",
        url=url,
        scraper_type=scraper_type,
        attempt=1,
    )
    try:
        content = await runtime.scrape(url, scraper_type, scraper_config, http, pw=pw)
    except BaseException:
        # Cancellation is a BaseException on supported Python versions. Close
        # the accepted retry's terminal accounting, then propagate unchanged.
        browser_target_closed_retries_total.labels(outcome="failed").inc()
        raise

    browser_target_closed_retries_total.labels(outcome="recovered").inc()
    log.info(
        "batch.scrape.browser_target_closed_recovered",
        url=url,
        scraper_type=scraper_type,
        attempts=2,
    )
    return content


async def _process_one_enrich_scrape(
    item: ScrapeItem,
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    scraper_type: str,
    scraper_config: dict | None,
    enrich_fields: list[str],
    pw=None,
    scrape_runtime: ScrapeRuntime | None = None,
    write_fence: LightpandaWriteFence | None = None,
    recover_browser_target: bool = True,
    authority_guard: WriteAuthorityGuard | None = None,
    lookup_provider: _ScrapeLookupProvider | None = None,
) -> tuple[bool, float]:
    """Run a scrape that only enriches specific fields. Returns (success, duration_s).

    Backfill-on-empty: ``title``, ``employment_type``, and ``locations`` are
    opportunistically filled from the scraper output when the existing
    posting row has them empty. This recovers URL-only stubs inserted when
    a hybrid monitor could not deliver rich data (e.g. the eightfold
    ``awaiting_manual_backfill`` path on Starbucks, which yields sitemap
    URLs without any PCSX data). ``_UPDATE_ENRICH_CONTENT`` uses COALESCE
    on every column, so once PCSX does run, real rich data is preserved
    and never clobbered by a later json-ld scrape.

    Garbage scraped titles (``_is_garbage_title``) are not backfilled — an
    obviously-broken page should not poison a still-empty row that PCSX
    might fill correctly later.
    """
    validate_write_fence_target(write_fence, item.job_posting_id)
    lookups = lookup_provider or cast(_ScrapeLookupProvider, _batch)
    t0 = monotonic()
    try:
        if await posting_reserved(pool, item.job_posting_id):
            return True, monotonic() - t0
        cfg = scraper_config or {}
        content = await _scrape_with_browser_target_recovery(
            item.url,
            scraper_type,
            scraper_config,
            http,
            pw=pw,
            scrape_runtime=scrape_runtime,
            recover_browser_target=recover_browser_target,
        )
        content = _apply_defaults(content, cfg)

        # Normalize before checking -- normalize can strip degenerate HTML to None
        content.description = normalize_description_html(content.description)

        # Success check: at least one enriched field is non-empty
        has_data = any(getattr(content, f, None) is not None for f in enrich_fields)
        if not has_data:
            # Successful HTTP fetch but no usable enrichment fields.
            # Could mean the page is now an archive shell (real "gone")
            # OR the extraction config broke. Indistinguishable here,
            # so we MUST take the transient path — tombstoning a live
            # posting because of a regex bug would be much worse than
            # leaving an archived posting visible until the monitor
            # delists it.
            async with authoritative_write(
                pool,
                write_fence,
                job_posting_id=item.job_posting_id,
                authority_guard=authority_guard,
            ) as conn:
                await conn.execute(_RECORD_SCRAPE_TRANSIENT, item.job_posting_id)
            return False, monotonic() - t0

        # Fetch existing row once: used for both backfill detection and
        # R2 staging. ``existing`` may be None in tests or if the row was
        # concurrently deleted; treat that as "don't backfill".
        existing = await pool.fetchrow(_FETCH_POSTING_FOR_ENRICH, item.job_posting_id)

        # Expand enrich_fields with any core fields that are currently empty
        # on the DB row, so the rest of this function naturally populates
        # them via its existing if-branches. Guarded by a garbage-title
        # check so a broken page can't poison a stub row.
        effective_fields = list(enrich_fields)
        if existing:
            existing_titles = existing.get("titles")
            existing_loc_ids = existing.get("location_ids")
            existing_et = existing.get("employment_type")
            scraped_title = _coerce_text(content.title)
            title_is_usable = bool(scraped_title) and not _is_garbage_title(scraped_title)
            if "title" not in effective_fields and not existing_titles and title_is_usable:
                effective_fields.append("title")
            if (
                "locations" not in effective_fields
                and not existing_loc_ids
                and _coerce_locations(content.locations)
            ):
                effective_fields.append("locations")
            if (
                "employment_type" not in effective_fields
                and not existing_et
                and _coerce_text(content.employment_type)
            ):
                effective_fields.append("employment_type")

        # Detect language if not already set
        language = content.language
        if not language and content.description:
            language = detect_language(content.description)

        # Compute derived columns only for enriched fields
        loc_resolver = await lookups._get_location_resolver(pool)
        tech_id_map = await lookups._get_technology_ids(pool)
        occ_ids = await lookups._get_occupation_ids(pool)
        sen_ids = await lookups._get_seniority_ids(pool)
        rates = await lookups._get_currency_rates(pool)

        # Default all params to None (COALESCE preserves existing)
        norm_emp_type = None
        all_titles = None
        locales = None
        loc_ids = None
        loc_types = None
        tech_ids = None
        s_min = s_max = s_cur = s_per = s_eur = None
        exp_min = exp_max = None
        occ_id = sen_id = None
        staged = None

        raw_emp_type = (
            _coerce_text(content.employment_type) if "employment_type" in effective_fields else None
        )
        if "employment_type" in effective_fields:
            norm_emp_type = normalize_employment_type(raw_emp_type)

        if "title" in effective_fields:
            title_text = _coerce_text(content.title)
            all_titles = _build_titles(title_text, None) or None
            occ_id, sen_id = _resolve_occupation_seniority(
                all_titles,
                occ_ids,
                sen_ids,
                employment_type=raw_emp_type,
            )
            # Only overwrite locales if we have real language evidence --
            # _build_locales defaults to ["en"] which would overwrite
            # richer monitor-sourced locale data via COALESCE.
            lang_text = _coerce_text(language)
            if lang_text or content.description:
                detected_langs = (
                    detect_all_languages(content.description) if content.description else []
                )
                built = _build_locales(lang_text, None, detected_languages=detected_langs)
                # Only set if we have data beyond the bare "en" default
                if lang_text or detected_langs:
                    locales = built

        elif "employment_type" in effective_fields:
            _, sen_id = _resolve_occupation_seniority(
                None,
                occ_ids,
                sen_ids,
                employment_type=raw_emp_type,
            )

        if "locations" in effective_fields:
            lang_text = _coerce_text(language)
            loc_ids, loc_types = await lookups._resolve_locations(
                loc_resolver,
                _coerce_locations(content.locations),
                _coerce_text(content.job_location_type),
                posting_language=lang_text,
            )

        if "description" in effective_fields:
            desc_text = _coerce_text(content.description)
            tech_ids = _resolve_technology_ids(desc_text, tech_id_map)
            s_min, s_max, s_cur, s_per, s_eur = _extract_salary_fields(desc_text, rates)
            exp_min, exp_max = _extract_experience_fields(desc_text)

            # Reuse the earlier fetch for R2 extras.
            r2_title = None
            if existing:
                titles_arr = existing["titles"]
                if titles_arr:
                    r2_title = titles_arr[0]
            r2_title = r2_title or _coerce_text(content.title)
            r2_locations = _coerce_locations(content.locations)

            staged = _stage_r2_pending(
                title=r2_title,
                description=desc_text,
                language=_coerce_text(language),
                locations=r2_locations,
                localizations=None,
                extras=content.extras,
                metadata=content.metadata,
                date_posted=content.date_posted,
                base_salary=content.base_salary,
                employment_type=_coerce_text(content.employment_type),
                job_location_type=_coerce_text(content.job_location_type),
                current_hash=item.description_r2_hash,
                source="scrape",
                tech_ids=tech_ids,
            )
            if staged:
                # The primary locale must name the same R2 object we staged,
                # even when the monitor already supplied a usable title.
                locales = _build_locales(
                    staged[1], None, detected_languages=detect_all_languages(staged[0])
                )

        async with authoritative_write(
            pool,
            write_fence,
            job_posting_id=item.job_posting_id,
            authority_guard=authority_guard,
        ) as conn:
            await conn.execute(_HYDRATE_POSTING_ARCHIVE_PAYLOAD, item.job_posting_id)
            await conn.execute(
                _UPDATE_ENRICH_CONTENT,
                item.job_posting_id,
                norm_emp_type,
                all_titles,
                locales,
                loc_ids,
                loc_types,
                tech_ids,
                s_min,
                s_max,
                s_cur,
                s_per,
                s_eur,
                exp_min,
                exp_max,
                occ_id,
                sen_id,
            )
            if staged:
                await _upsert_staged_description(
                    conn,
                    posting_id=item.job_posting_id,
                    board_id=item.board_id,
                    staged=staged,
                    source="enrich",
                )
            await conn.execute(_RECORD_SCRAPE_SUCCESS, item.job_posting_id)

        if authority_guard is not None:
            # B0 does not emit auxiliary writes outside its one fenced
            # posting transaction. Misses remain operator telemetry only.
            loc_resolver.drain_location_misses()
        else:
            try:
                await lookups._flush_location_misses(loc_resolver, pool)
            except Exception as exc:
                log.warning(
                    "batch.enrich.location_miss_flush_failed",
                    url=item.url,
                    error=_error_message(exc),
                )
        elapsed = monotonic() - t0
        log.debug(
            "batch.enrich.success",
            url=item.url,
            fields=enrich_fields,
            duration_s=round(elapsed, 2),
        )
        return True, elapsed

    except TDMReservedError as exc:
        async with authoritative_write(
            pool,
            write_fence,
            job_posting_id=item.job_posting_id,
            authority_guard=authority_guard,
        ) as conn:
            await record_reservation(conn, posting_id=item.job_posting_id, error=exc)
        log.info("batch.scrape.tdm_reserved", posting_id=item.job_posting_id, source=exc.source)
        return True, monotonic() - t0

    except Exception as exc:
        elapsed = monotonic() - t0
        error_msg = _error_message(exc)
        permanent_gone = _is_permanent_gone(exc)
        budget_eligible = _is_budget_eligible_failure(exc)
        # Permanent-gone (#2708): demote to info — the posting is just
        # archived upstream, not a real error worth paging on.
        if permanent_gone:
            log.info(
                "batch.enrich.gone",
                url=item.url,
                error=error_msg,
                duration_s=round(elapsed, 2),
            )
        else:
            log.error(
                "batch.enrich.error",
                url=item.url,
                error=error_msg,
                duration_s=round(elapsed, 2),
            )
        if _lookups_mod._location_resolver is not None:
            _lookups_mod._location_resolver.drain_location_misses()

        async def persist_failure() -> None:
            async with authoritative_write(
                pool,
                write_fence,
                job_posting_id=item.job_posting_id,
                authority_guard=authority_guard,
            ) as conn:
                if permanent_gone or budget_eligible:
                    await conn.execute(
                        _RECORD_SCRAPE_FAILURE,
                        item.job_posting_id,
                        permanent_gone,
                    )
                else:
                    # Transient class — 5xx, timeout, connect, 401 / 403
                    # / 429, etc. Backs off without bumping the
                    # tombstone budget, so a brief upstream incident
                    # cannot mass-tombstone live postings.
                    await conn.execute(_RECORD_SCRAPE_TRANSIENT, item.job_posting_id)

        if write_fence is None:
            with contextlib.suppress(Exception):
                await persist_failure()
        else:
            await persist_failure()
        return False, elapsed


async def _process_one_scrape(
    item: ScrapeItem,
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    scraper_type: str,
    scraper_config: dict | None,
    pw=None,
    scrape_step: int = 0,
    scrape_interval: int = 24,
    scrape_runtime: ScrapeRuntime | None = None,
    write_fence: LightpandaWriteFence | None = None,
    recover_browser_target: bool = True,
    authority_guard: WriteAuthorityGuard | None = None,
    lookup_provider: _ScrapeLookupProvider | None = None,
) -> tuple[bool, float]:
    """Run a single scrape step for a job posting. Returns (success, duration_s).

    Each step runs ONE scraper (determined by ``scrape_step`` walking the
    fallback chain).  After saving with COALESCE (never erasing existing
    values), the next fallback step (if any) is enqueued as a separate job.
    """
    validate_write_fence_target(write_fence, item.job_posting_id)
    lookups = lookup_provider or cast(_ScrapeLookupProvider, _batch)

    t0 = monotonic()
    operation = "scrape_fetch"
    try:
        if await posting_reserved(pool, item.job_posting_id):
            return True, monotonic() - t0
        board_cfg = scraper_config or {}

        # Early dispatch for enrich-only scrapes (step 0 only)
        if scrape_step == 0:
            enrich_fields = board_cfg.get("enrich")
            if isinstance(enrich_fields, list) and enrich_fields:
                return await _process_one_enrich_scrape(
                    item,
                    pool,
                    http,
                    scraper_type,
                    scraper_config,
                    enrich_fields,
                    pw=pw,
                    scrape_runtime=_runtime_for_scrape(
                        item.board_id, scraper_type, scraper_config, scrape_runtime, url=item.url
                    ),
                    write_fence=write_fence,
                    recover_browser_target=recover_browser_target,
                    authority_guard=authority_guard,
                    lookup_provider=lookups,
                )

        # Resolve which scraper to run at this step
        step_type, step_cfg = _get_scraper_at_step(scraper_type, scraper_config, scrape_step)

        content = await _scrape_with_browser_target_recovery(
            item.url,
            step_type,
            step_cfg or None,
            http,
            pw=pw,
            scrape_runtime=_runtime_for_scrape(
                item.board_id, step_type, step_cfg, scrape_runtime, url=item.url
            ),
            recover_browser_target=recover_browser_target,
        )
        content = _apply_defaults(content, step_cfg)

        # For step 0, require a usable title; later steps use COALESCE
        if scrape_step == 0 and (not content.title or _is_garbage_title(content.title)):
            if content.title:
                log.info("batch.scrape.garbage_title", url=item.url, title=content.title)
            # Still enqueue next fallback if available
            next_fb = _get_next_fallback(scraper_type, scraper_config, scrape_step)
            if not content.title:
                log.warning(
                    "batch.scrape.required_field_missing",
                    url=item.url,
                    scraper_type=step_type,
                    required_field="title",
                    fallback_configured=next_fb is not None,
                )
            if next_fb:
                fb_type, fb_cfg, _fb_fields = next_fb
                from src.core.scrapers import scraper_needs_browser
                from src.redis_queue import enqueue_scrape

                needs_browser = scraper_needs_browser(fb_type, fb_cfg)
                domain = urlparse(item.url).hostname or ""
                await enqueue_scrape(
                    domain,
                    item.job_posting_id,
                    time.time(),
                    {
                        "source_url": item.url,
                        "board_id": item.board_id,
                        "description_r2_hash": str(item.description_r2_hash or ""),
                        "scrape_step": str(scrape_step + 1),
                        "scrape_interval_hours": str(scrape_interval),
                    },
                    browser=needs_browser,
                    first_time=True,
                )
                log.info(
                    "batch.scrape.step_failed_enqueue_next",
                    url=item.url,
                    step=scrape_step,
                    next_type=fb_type,
                )
            else:
                # Step failed without an HTTP exception (e.g. extraction
                # produced no title or garbage title) and no fallback
                # step is configured. Could be a real archive page OR a
                # broken extraction config. Take the transient path so
                # a regex regression on a popular board (eightfold,
                # workday) doesn't tombstone thousands of live postings
                # — the monitor authority will delist real archives
                # eventually.
                operation = "record_empty_result"
                async with authoritative_write(
                    pool,
                    write_fence,
                    job_posting_id=item.job_posting_id,
                    authority_guard=authority_guard,
                ) as conn:
                    await conn.execute(_RECORD_SCRAPE_TRANSIENT, item.job_posting_id)
            return False, monotonic() - t0

        operation = "content_processing"
        content.description = normalize_description_html(content.description)

        # Detect language if not already set
        language = content.language
        if not language and content.description:
            language = detect_language(content.description)

        detected_langs = detect_all_languages(content.description) if content.description else []

        title_text = _coerce_text(content.title)
        desc_text = _coerce_text(content.description)
        lang_text = _coerce_text(language)
        raw_emp_type = _coerce_text(content.employment_type)
        norm_emp_type = normalize_employment_type(raw_emp_type)

        # Resolve locations
        operation = "location_lookup"
        loc_resolver = await lookups._get_location_resolver(pool)
        loc_ids, loc_types = await lookups._resolve_locations(
            loc_resolver,
            _coerce_locations(content.locations),
            _coerce_text(content.job_location_type),
            posting_language=lang_text,
        )

        # Resolve technologies from description
        operation = "taxonomy_lookup"
        tech_id_map = await lookups._get_technology_ids(pool)
        tech_ids = _resolve_technology_ids(desc_text, tech_id_map)

        # Resolve occupation + seniority from title
        occ_ids = await lookups._get_occupation_ids(pool)
        sen_ids = await lookups._get_seniority_ids(pool)
        occ_id, sen_id = _resolve_occupation_seniority(
            title_text,
            occ_ids,
            sen_ids,
            employment_type=raw_emp_type,
        )

        # Extract salary + experience from description
        rates = await lookups._get_currency_rates(pool)
        s_min, s_max, s_cur, s_per, s_eur = _extract_salary_fields(desc_text, rates)
        exp_min, exp_max = _extract_experience_fields(desc_text)

        # Stage R2 pending data (pure computation, no I/O)
        staged = _stage_r2_pending(
            title=title_text,
            description=desc_text,
            language=lang_text,
            locations=_coerce_locations(content.locations),
            localizations=None,
            extras=content.extras,
            metadata=content.metadata,
            date_posted=content.date_posted,
            base_salary=content.base_salary,
            employment_type=raw_emp_type,
            job_location_type=_coerce_text(content.job_location_type),
            current_hash=item.description_r2_hash,
            source="scrape",
            tech_ids=tech_ids,
        )

        # Always use COALESCE save — never erases existing values.
        # ``_build_titles`` returns ``[]`` (not ``None``) when title is
        # missing, and ``COALESCE($3, titles)`` only treats SQL ``NULL``
        # as null — empty arrays pass through and overwrite. Pass
        # ``None`` explicitly so step-N fallbacks (which often only
        # extract description, e.g. Migros's dom step) don't wipe the
        # title that step 0 successfully extracted. Same logic for
        # locales: ``_build_locales`` always returns at least ``["en"]``
        # via the ``primary or "en"`` default, so without the language-
        # signal gate it would clobber a real language with the default.
        all_titles = _build_titles(title_text, None) or None
        all_locales = (
            _build_locales(lang_text, None, detected_languages=detected_langs)
            if (lang_text or detected_langs)
            else None
        )
        operation = "database_save"
        async with authoritative_write(
            pool,
            write_fence,
            job_posting_id=item.job_posting_id,
            authority_guard=authority_guard,
        ) as conn:
            await conn.execute(_HYDRATE_POSTING_ARCHIVE_PAYLOAD, item.job_posting_id)
            update_result = await conn.execute(
                _UPDATE_ENRICH_CONTENT,
                item.job_posting_id,
                norm_emp_type,
                all_titles,
                all_locales,
                loc_ids,
                loc_types,
                tech_ids,
                s_min,
                s_max,
                s_cur,
                s_per,
                s_eur,
                exp_min,
                exp_max,
                occ_id,
                sen_id,
            )
            if _parse_update_count(update_result) != 1:
                raise RuntimeError(f"job_posting_not_found:{item.job_posting_id}")
            if staged:
                await _upsert_staged_description(
                    conn,
                    posting_id=item.job_posting_id,
                    board_id=item.board_id,
                    staged=staged,
                    source="scrape",
                )
            await conn.execute(_RECORD_SCRAPE_SUCCESS, item.job_posting_id)

        operation = "location_miss_flush"
        if authority_guard is not None:
            # B0 has no unfenced auxiliary write after its authoritative
            # posting transaction; discard telemetry misses locally.
            loc_resolver.drain_location_misses()
        else:
            try:
                await lookups._flush_location_misses(loc_resolver, pool)
            except Exception as exc:
                log.warning(
                    "batch.scrape.location_miss_flush_failed",
                    url=item.url,
                    error=_error_message(exc),
                )

        # Enqueue next fallback step if one exists
        next_fb = _get_next_fallback(scraper_type, scraper_config, scrape_step)
        if next_fb:
            operation = "fallback_enqueue"
            fb_type, fb_cfg, _fb_fields = next_fb
            from src.core.scrapers import scraper_needs_browser
            from src.redis_queue import enqueue_scrape

            needs_browser = scraper_needs_browser(fb_type, fb_cfg)
            domain = urlparse(item.url).hostname or ""
            await enqueue_scrape(
                domain,
                item.job_posting_id,
                time.time(),
                {
                    "source_url": item.url,
                    "board_id": item.board_id,
                    "description_r2_hash": str(item.description_r2_hash or ""),
                    "scrape_step": str(scrape_step + 1),
                    "scrape_interval_hours": str(scrape_interval),
                },
                browser=needs_browser,
                first_time=True,
            )
            log.info(
                "batch.scrape.enqueue_next_step",
                url=item.url,
                step=scrape_step,
                next_type=fb_type,
                next_step=scrape_step + 1,
            )

        elapsed = monotonic() - t0
        log.debug(
            "batch.scrape.success",
            url=item.url,
            title=content.title,
            step=scrape_step,
            duration_s=round(elapsed, 2),
        )
        if elapsed >= _SLOW_SCRAPE_SECONDS:
            log.warning("batch.scrape.slow", url=item.url, duration_s=round(elapsed, 2))
        return True, elapsed

    except TDMReservedError as exc:
        async with authoritative_write(
            pool,
            write_fence,
            job_posting_id=item.job_posting_id,
            authority_guard=authority_guard,
        ) as conn:
            await record_reservation(conn, posting_id=item.job_posting_id, error=exc)
        log.info("batch.scrape.tdm_reserved", posting_id=item.job_posting_id, source=exc.source)
        return True, monotonic() - t0

    except Exception as exc:
        elapsed = monotonic() - t0
        error_msg = _error_message(exc)
        permanent_gone = _is_permanent_gone(exc)
        budget_eligible = _is_budget_eligible_failure(exc)
        if permanent_gone:
            log.info(
                "batch.scrape.gone",
                url=item.url,
                error=error_msg,
                operation=operation,
                step=scrape_step,
                duration_s=round(elapsed, 2),
            )
        else:
            log.error(
                "batch.scrape.error",
                url=item.url,
                error=error_msg,
                operation=operation,
                step=scrape_step,
                duration_s=round(elapsed, 2),
            )
        if _lookups_mod._location_resolver is not None:
            _lookups_mod._location_resolver.drain_location_misses()

        async def persist_failure() -> None:
            async with authoritative_write(
                pool,
                write_fence,
                job_posting_id=item.job_posting_id,
                authority_guard=authority_guard,
            ) as conn:
                if permanent_gone or budget_eligible:
                    await conn.execute(
                        _RECORD_SCRAPE_FAILURE,
                        item.job_posting_id,
                        permanent_gone,
                    )
                else:
                    await conn.execute(_RECORD_SCRAPE_TRANSIENT, item.job_posting_id)

        if write_fence is None:
            with contextlib.suppress(Exception):
                await persist_failure()
        else:
            await persist_failure()
        return False, elapsed


async def _do_one_enrich_scrape(
    work: _ScrapeWorkItem,
    http: httpx.AsyncClient,
    pool: asyncpg.Pool,
    loc_resolver: LocationResolver,
    rates: dict[str, float],
    tech_id_map: dict[str, int],
    occ_ids: dict[str, int],
    sen_ids: dict[str, int],
) -> ScrapeResult | ScrapeError:
    """Scrape + enrich inline (no threading). Returns ScrapeResult or ScrapeError.

    Shares the backfill-on-empty semantics documented on
    :func:`_process_one_enrich_scrape`. See that docstring for the rationale.
    """
    item = work.item
    enrich_fields = work.enrich_fields or []
    cfg = work.scraper_config or {}

    content = await _scrape_with_browser_target_recovery(
        item.url,
        work.scraper_type,
        work.scraper_config,
        http,
    )
    content = _apply_defaults(content, cfg)

    # Normalize before checking
    content.description = normalize_description_html(content.description)

    # Success check: at least one enriched field is non-empty
    has_data = any(getattr(content, f, None) is not None for f in enrich_fields)
    if not has_data:
        return ScrapeError(job_posting_id=item.job_posting_id)

    # Fetch existing row once: used for both backfill detection and R2 staging.
    existing = await pool.fetchrow(_FETCH_POSTING_FOR_ENRICH, item.job_posting_id)

    # Expand enrich_fields with any core fields currently empty on the row
    # (see _process_one_enrich_scrape for rationale).
    effective_fields = list(enrich_fields)
    if existing:
        existing_titles = existing.get("titles")
        existing_loc_ids = existing.get("location_ids")
        existing_et = existing.get("employment_type")
        scraped_title = _coerce_text(content.title)
        title_is_usable = bool(scraped_title) and not _is_garbage_title(scraped_title)
        if "title" not in effective_fields and not existing_titles and title_is_usable:
            effective_fields.append("title")
        if (
            "locations" not in effective_fields
            and not existing_loc_ids
            and _coerce_locations(content.locations)
        ):
            effective_fields.append("locations")
        if (
            "employment_type" not in effective_fields
            and not existing_et
            and _coerce_text(content.employment_type)
        ):
            effective_fields.append("employment_type")

    # Detect language if not already set
    language = content.language
    if not language and content.description:
        language = detect_language(content.description)

    # Default all params to None (COALESCE preserves existing)
    norm_emp_type = None
    all_titles = None
    locales = None
    loc_ids = None
    loc_types = None
    tech_ids = None
    s_min = s_max = s_cur = s_per = s_eur = None
    exp_min = exp_max = None
    occ_id = sen_id = None
    staged = None

    raw_emp_type = (
        _coerce_text(content.employment_type) if "employment_type" in effective_fields else None
    )
    if "employment_type" in effective_fields:
        norm_emp_type = normalize_employment_type(raw_emp_type)

    if "title" in effective_fields:
        title_text = _coerce_text(content.title)
        all_titles = _build_titles(title_text, None) or None
        occ_id, sen_id = _resolve_occupation_seniority(
            all_titles,
            occ_ids,
            sen_ids,
            employment_type=raw_emp_type,
        )
        lang_text = _coerce_text(language)
        if lang_text or content.description:
            detected_langs = (
                detect_all_languages(content.description) if content.description else []
            )
            built = _build_locales(lang_text, None, detected_languages=detected_langs)
            if lang_text or detected_langs:
                locales = built

    elif "employment_type" in effective_fields:
        _, sen_id = _resolve_occupation_seniority(
            None,
            occ_ids,
            sen_ids,
            employment_type=raw_emp_type,
        )

    if "locations" in effective_fields:
        lang_text = _coerce_text(language)
        loc_ids, loc_types = _resolve_locations_sync(
            loc_resolver,
            _coerce_locations(content.locations),
            _coerce_text(content.job_location_type),
            posting_language=lang_text,
        )

    if "description" in effective_fields:
        desc_text = _coerce_text(content.description)
        tech_ids = _resolve_technology_ids(desc_text, tech_id_map)
        s_min, s_max, s_cur, s_per, s_eur = _extract_salary_fields(desc_text, rates)
        exp_min, exp_max = _extract_experience_fields(desc_text)

        # Reuse the earlier fetch for R2 extras.
        r2_title = None
        if existing:
            titles_arr = existing["titles"]
            if titles_arr:
                r2_title = titles_arr[0]
        r2_title = r2_title or _coerce_text(content.title)
        r2_locations = _coerce_locations(content.locations)

        staged = _stage_r2_pending(
            title=r2_title,
            description=desc_text,
            language=_coerce_text(language),
            locations=r2_locations,
            localizations=None,
            extras=content.extras,
            metadata=content.metadata,
            date_posted=content.date_posted,
            base_salary=content.base_salary,
            employment_type=_coerce_text(content.employment_type),
            job_location_type=_coerce_text(content.job_location_type),
            current_hash=item.description_r2_hash,
            source="scrape",
            tech_ids=tech_ids,
        )
        if staged:
            locales = _build_locales(
                staged[1], None, detected_languages=detect_all_languages(staged[0])
            )

    params = (
        item.job_posting_id,
        norm_emp_type,
        all_titles,
        locales,
        loc_ids,
        loc_types,
        tech_ids,
        s_min,
        s_max,
        s_cur,
        s_per,
        s_eur,
        exp_min,
        exp_max,
        occ_id,
        sen_id,
    )

    return ScrapeResult(
        job_posting_id=item.job_posting_id,
        params=params,
        is_enrich=True,
        staged=staged,
    )


async def _do_one_scrape(
    work: _ScrapeWorkItem,
    http: httpx.AsyncClient,
    pool: asyncpg.Pool,
    loc_resolver: LocationResolver,
    rates: dict[str, float],
    tech_id_map: dict[str, int],
    occ_ids: dict[str, int],
    sen_ids: dict[str, int],
) -> ScrapeResult | ScrapeError:
    """Scrape + CPU work inline (no threading). Returns ScrapeResult or ScrapeError.

    Modeled on ``_process_one_scrape()`` but returns a result for the DB
    writer instead of writing directly.
    """
    item = work.item
    cfg = work.scraper_config or {}

    # Early dispatch for enrich-only scrapes
    enrich_fields = cfg.get("enrich")
    if isinstance(enrich_fields, list) and enrich_fields:
        return await _do_one_enrich_scrape(
            work, http, pool, loc_resolver, rates, tech_id_map, occ_ids, sen_ids
        )

    content = await _scrape_with_browser_target_recovery(
        item.url,
        work.scraper_type,
        work.scraper_config,
        http,
    )
    content = _apply_defaults(content, cfg)

    if not content.title or _is_garbage_title(content.title):
        if content.title:
            log.info("pipeline.scrape.garbage_title", url=item.url, title=content.title)
        return ScrapeError(job_posting_id=item.job_posting_id)

    content.description = normalize_description_html(content.description)

    # Detect language if not already set
    language = content.language
    if not language and content.description:
        language = detect_language(content.description)

    detected_langs = detect_all_languages(content.description) if content.description else []

    title_text = _coerce_text(content.title)
    desc_text = _coerce_text(content.description)
    lang_text = _coerce_text(language)
    raw_emp_type = _coerce_text(content.employment_type)
    norm_emp_type = normalize_employment_type(raw_emp_type)

    # Resolve locations (sync -- no threading, no DB backfill)
    loc_ids, loc_types = _resolve_locations_sync(
        loc_resolver,
        _coerce_locations(content.locations),
        _coerce_text(content.job_location_type),
        posting_language=lang_text,
    )

    # Resolve technologies from description
    tech_ids = _resolve_technology_ids(desc_text, tech_id_map)

    # Resolve occupation + seniority from title
    occ_id, sen_id = _resolve_occupation_seniority(
        title_text,
        occ_ids,
        sen_ids,
        employment_type=raw_emp_type,
    )

    # Extract salary + experience from description
    s_min, s_max, s_cur, s_per, s_eur = _extract_salary_fields(desc_text, rates)
    exp_min, exp_max = _extract_experience_fields(desc_text)

    # Stage R2 pending data (pure computation, no I/O)
    staged = _stage_r2_pending(
        title=title_text,
        description=desc_text,
        language=lang_text,
        locations=_coerce_locations(content.locations),
        localizations=None,
        extras=content.extras,
        metadata=content.metadata,
        date_posted=content.date_posted,
        base_salary=content.base_salary,
        employment_type=raw_emp_type,
        job_location_type=_coerce_text(content.job_location_type),
        current_hash=item.description_r2_hash,
        source="scrape",
        tech_ids=tech_ids,
    )
    # See _process_one_scrape for why title/locales are guarded with
    # ``or None`` / language-signal gates: COALESCE only treats SQL NULL
    # as null, so empty arrays would clobber existing values.
    all_titles = _build_titles(title_text, None) or None
    all_locales = (
        _build_locales(lang_text, None, detected_languages=detected_langs)
        if (lang_text or detected_langs)
        else None
    )
    params = (
        item.job_posting_id,
        norm_emp_type,
        all_titles,
        all_locales,
        loc_ids,
        loc_types,
        tech_ids,
        s_min,
        s_max,
        s_cur,
        s_per,
        s_eur,
        exp_min,
        exp_max,
        occ_id,
        sen_id,
    )

    return ScrapeResult(
        job_posting_id=item.job_posting_id,
        params=params,
        is_enrich=False,
        staged=staged,
    )


@dataclass
class _PipelineResult:
    succeeded: int = 0
    durations: list[float] = field(default_factory=list)


async def _scrape_pipeline(
    items: list[ScrapeItem],
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    board_scrapers: dict[str, BoardScraperConfig] | None = None,
) -> _PipelineResult:
    """Process scrape items for one domain serially."""
    # Check if any item in this pipeline needs a browser-based scraper
    need_browser = False
    needs_insecure = False
    needs_proxy = False
    for item in items:
        if not board_scrapers or item.board_id not in board_scrapers:
            continue
        bsc = board_scrapers[item.board_id]
        from src.core.scrapers import scraper_needs_browser

        if scraper_needs_browser(bsc.scraper_type, bsc.scraper_config):
            need_browser = True
        if not bsc.ssl_verify:
            needs_insecure = True
        if bsc.use_proxy:
            needs_proxy = True

    return await _run_scrape_items(
        items, pool, http, board_scrapers, need_browser, needs_insecure, needs_proxy
    )


async def _run_scrape_items(
    items: list[ScrapeItem],
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    board_scrapers: dict[str, BoardScraperConfig] | None,
    need_browser: bool,
    needs_insecure: bool = False,
    needs_proxy: bool = False,
) -> _PipelineResult:
    """Inner scrape loop, optionally wrapped in a shared Playwright context."""
    pw = None
    pw_ctx = None
    insecure_http = None
    proxy_http = None
    insecure_proxy_http = None

    if need_browser:
        try:
            from playwright.async_api import async_playwright

            pw_ctx = async_playwright()
            pw = await pw_ctx.start()
            log.info("batch.scrape.playwright_started")
        except Exception:
            log.warning("batch.scrape.playwright_unavailable", exc_info=True)

    if needs_insecure or needs_proxy:
        from src.shared.http import create_http_client

        if needs_insecure:
            insecure_http = create_http_client(verify=False)
        if needs_proxy:
            proxy_http = create_http_client(use_proxy=True)
        if needs_insecure and needs_proxy:
            insecure_proxy_http = create_http_client(verify=False, use_proxy=True)

    def _pick_http(use_insecure: bool, use_proxy: bool) -> httpx.AsyncClient:
        if use_insecure and use_proxy and insecure_proxy_http is not None:
            return insecure_proxy_http
        if use_insecure and insecure_http is not None:
            return insecure_http
        if use_proxy and proxy_http is not None:
            return proxy_http
        return http

    try:
        result = _PipelineResult()
        for item in items:
            try:
                scraper_type = "json-ld"
                scraper_config: dict | None = None
                use_insecure = False
                use_proxy = False
                if board_scrapers and item.board_id in board_scrapers:
                    cfg = board_scrapers[item.board_id]
                    scraper_type = cfg.scraper_type
                    scraper_config = cfg.scraper_config
                    use_insecure = not cfg.ssl_verify
                    use_proxy = cfg.use_proxy

                effective_http = _pick_http(use_insecure, use_proxy)
                ok, elapsed = await _batch._process_one_scrape(
                    item,
                    pool,
                    effective_http,
                    scraper_type,
                    scraper_config,
                    pw=pw,
                )
                result.durations.append(elapsed)
                if ok:
                    result.succeeded += 1
            except Exception:
                log.exception("batch.scrape.pipeline_error", url=item.url)
        return result
    finally:
        if pw_ctx is not None:
            with contextlib.suppress(Exception):
                await pw_ctx.__aexit__(None, None, None)
        for client in (insecure_http, proxy_http, insecure_proxy_http):
            if client is not None:
                await client.aclose()


async def process_scrape_batch(
    pool: asyncpg.Pool,
    http: httpx.AsyncClient,
    limit: int = 200,
    worker_id: str = "w",
) -> BatchResult:
    """Claim due job postings from Postgres and scrape with domain-parallel pipelines.

    Items targeting the same hostname run serially (respecting per-domain
    throttle).  Different hostnames run concurrently.
    """

    rows = await pool.fetch(_FETCH_DUE_JOB_POSTINGS, limit)

    if not rows:
        return BatchResult()

    all_items = [
        ScrapeItem(
            job_posting_id=str(row["id"]),
            url=row["source_url"],
            board_id=str(row["board_id"]) if row["board_id"] else "",
            description_r2_hash=int(row["description_r2_hash"])
            if row["description_r2_hash"] is not None
            else None,
        )
        for row in rows
    ]

    board_ids = {item.board_id for item in all_items if item.board_id}
    info = await _batch._load_board_scrapers(pool, board_ids)

    # Clear next_scrape_at for postings from rich monitors
    rich_posting_ids = [
        item.job_posting_id for item in all_items if item.board_id in info.rich_board_ids
    ]
    if rich_posting_ids:
        await pool.execute(_CLEAR_SCRAPE_FOR_RICH, rich_posting_ids)
        log.info("batch.scrape.cleared_rich", count=len(rich_posting_ids))

    # Filter out rich-monitor postings
    items = [item for item in all_items if item.board_id not in info.rich_board_ids]

    if not items:
        return BatchResult()

    # Group by scrape domain
    groups: defaultdict[str, list[ScrapeItem]] = defaultdict(list)
    for item in items:
        domain = urlparse(item.url).hostname or "unknown"
        groups[domain].append(item)

    log.info("batch.scrape.start", items=len(items), domains=len(groups))

    # Run domain pipelines concurrently
    t0 = monotonic()
    tasks: list[asyncio.Task[_PipelineResult]] = []
    async with asyncio.TaskGroup() as tg:
        for group_items in groups.values():
            tasks.append(
                tg.create_task(_batch._scrape_pipeline(group_items, pool, http, info.scrapers))
            )

    pipeline_results = [t.result() for t in tasks]
    succeeded = sum(r.succeeded for r in pipeline_results)
    all_durations = [d for r in pipeline_results for d in r.durations]
    elapsed = monotonic() - t0

    return BatchResult(
        processed=len(items),
        succeeded=succeeded,
        failed=len(items) - succeeded,
        duration_s=round(elapsed, 2),
        slow_items=sum(1 for d in all_durations if d >= _SLOW_SCRAPE_SECONDS),
        item_durations=all_durations,
    )
