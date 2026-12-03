"""DOM-based job URL discovery monitor.

Extracts job links from a career page's HTML.

By default (``render: false``), fetches via static HTTP and parses ``<a>``
tags.  Set ``render: true`` to render with Playwright for JS-heavy SPAs.

Requires playwright when ``render`` is true:
``uv run playwright install chromium``
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import io
import json
import random
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from html import unescape as html_unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import httpx
import structlog
from selectolax.lexbor import LexborHTMLParser, LexborNode, SelectolaxError

from src.core.monitors import BoardGoneError, DiscoveredJob, register
from src.core.monitors.raw import save_text_response
from src.shared.browser import BROWSER_KEYS, navigate, open_page, run_actions, safe_content
from src.shared.dom_selectors import select_css
from src.shared.fetch_url import transformed_fetch_url
from src.shared.navigation_errors import BrowserNavigationHTTPStatusError
from src.shared.public_request_headers import (
    same_origin,
    validated_public_request_headers,
)
from src.shared.response_fingerprint import (
    build_response_fingerprint_url,
    response_fingerprint_validators,
    same_origin_response,
)
from src.shared.tdm import check_response as check_tdm_response
from src.shared.truncation import truncated_rich_result

if TYPE_CHECKING:
    from src.core.monitor import MonitorResult

log = structlog.get_logger()

MAX_URLS = 50_000
_MAX_PAGINATION_PAGES = 10_000
_JSONLD_VERIFICATION_CONCURRENCY = 8
_MAX_JSONLD_VERIFICATION_URLS = 500
_PDF_EXPIRATION_VERIFICATION_CONCURRENCY = 4
_MAX_PDF_EXPIRATION_VERIFICATION_URLS = 100
_MAX_PDF_EXPIRATION_BYTES = 20 * 1024 * 1024
_MAX_PDF_EXPIRATION_PAGES = 200
_MAX_PDF_EXPIRATION_TEXT_CHARS = 2_000_000
_MAX_EXPLICIT_EMPTY_BODY_BYTES = 2 * 1024 * 1024
_MAX_MY_JOB_SHOP_BODY_BYTES = 2 * 1024 * 1024
_RESPONSE_FINGERPRINT_CONCURRENCY = 4
_MAX_RESPONSE_FINGERPRINT_URLS = 100
_MAX_RICH_ROWS_LIFECYCLE_URLS = 500
_MAX_SCRIPT_JSON_NAME_LENGTH = 128
_MAX_SCRIPT_JSON_FIELD_LENGTH = 128
_MAX_SCRIPT_JSON_TEMPLATE_LENGTH = 2_048
_MAX_SCRIPT_JSON_VALUE_LENGTH = 512
_NYC_COUNCIL_JOBS_USER_AGENT = "jobseek-crawler (+https://jseek.co/)"
_BOARD_GONE_STATUSES = frozenset({404, 410})

_ONCLICK_LOCATION_RE = re.compile(
    r"^\s*(?:javascript:\s*)?window\.location(?:\.href)?\s*=\s*"
    r"(?P<quote>['\"])(?P<url>[^'\"]{1,2048})(?P=quote)\s*;?\s*$",
    re.IGNORECASE,
)
_ERECRUIT_HOST_SUFFIX = ".erecruit.co"
_ERECRUIT_CATEGORIES_PATH = "/candidateapp/jobs/categories"
_ERECRUIT_ONCLICK_SELECTOR = "tr.item[onclick]"

_SCRIPT_JSON_NAME_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_MAX_ORACLE_ADF_JOB_IDS = 500
_MAX_ORACLE_ADF_ID_SCAN = 5_000
_MAX_TITLE_MATCHED_URL_SCAN = 500

_DEADLINE_MONTH_ALIASES = {
    "januar": "January",
    "februar": "February",
    "märz": "March",
    "mai": "May",
    "juni": "June",
    "juli": "July",
    "oktober": "October",
    "dezember": "December",
}

# Browser-pagination fetch budget. Playwright fetches are slower than
# httpx (the JS engine + page context add tens of ms), and the page is
# shared per-board — every retry holds the worker's browser slot. Keep
# this smaller than ``fetch_with_retry``'s default of 3.
_BROWSER_FETCH_RETRIES = 2
_BROWSER_FETCH_BASE_DELAY = 0.5
_BROWSER_FETCH_MAX_CHARS = 500_000
_MAX_TRANSPORT_ATTEMPTS = 5


def _validated_transport_attempts(value: object, *, owner: str) -> int | None:
    """Validate an optional bounded HTTP/browser attempt budget."""
    if value is None:
        return None
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 1 <= value <= _MAX_TRANSPORT_ATTEMPTS
    ):
        raise ValueError(
            f"{owner} transport_attempts must be an integer from 1 to {_MAX_TRANSPORT_ATTEMPTS}"
        )
    return value


# JS executed inside the Playwright page. Returns ``{status, headers, text}``
# so HTTP-level errors (which ``fetch`` doesn't reject on in JS) are
# observable on the Python side. ``r.text()`` rejects on a body decode
# error; that surfaces as a ``page.evaluate`` exception.
#
# ``headers`` is materialised into a plain object (``Headers`` is iterable
# but not directly serialisable across the page-evaluate bridge) with
# keys lower-cased so the Python TDM-Reservation check (#2842) can do a
# uniform case-insensitive lookup without re-walking the dict.
_BROWSER_FETCH_JS = (
    "async (url) => { "
    "const r = await fetch(url); "
    "const headers = {}; "
    "for (const [k, v] of r.headers.entries()) { headers[k.toLowerCase()] = v; } "
    "return { status: r.status, headers: headers, text: await r.text() }; "
    "}"
)

_JOB_KEYWORDS = frozenset(
    {
        "job",
        "career",
        "position",
        "posting",
        "opening",
        "role",
        "vacancy",
        "vacancies",
        "stellenangebot",
        "advertisement_display",
    }
)

_NUMBERED_LISTING_PATHS = frozenset(
    {
        "career",
        "careers",
        "job",
        "jobs",
        "opening",
        "openings",
        "position",
        "positions",
        "vacancies",
        "vacancy",
    }
)

_LINKEDIN_JOB_FILTER = r"linkedin\.com/jobs/view/"
_LINKEDIN_JOB_TRANSFORM = {
    "find": r".*(?:-|/)(\d+)(?:/?(?:\?.*)?)$",
    "replace": r"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/\1",
}

_KONTACT_MARKER = "kontactintelligence.com"
_KONTACT_URL_FILTER = r"/Physician_Job/Details/"
_KONTACT_RICH_ROWS = {
    "row_selector": "#accordion .panel.panel-default",
    "link_selector": "a[title='View this opportunity'][href*='/Physician_Job/Details/']",
    "title_selector": ".panel-heading .col-md-8",
    "title_regex": r"^\s*\*?\s*(.+?)\s*$",
    "location_selectors": [".panel-heading .col-md-4"],
    "description_selector": ".jobDropDownDesc",
}

_TALENTSOFT_MARKERS = ("ts-offer-list-item", "ts-search-engine-form__rss-cta")
_TALENTSOFT_PATH_FILTER = r"/(?:job/job|offre-de-emploi/emploi)-[^/?#]+_\d+\.aspx(?:[?#]|$)"
_TALENTSOFT_PARTITION_SELECTOR = "ul.facette-titre-niv1 a[href*='facet_Contract=']"
_TALENTSOFT_PARTITION_FALLBACK_SELECTOR = "ul.facette-titre-niv1 a[href*='facet_JobFamily=']"
_TALENTSOFT_PARTITION_COUNT_REGEX = r"\((\d+)\s+(?:vacancies|offres)"
_MAX_PAGINATION_PARTITIONS = 500
_PAGINATION_PARTITION_CONCURRENCY = 4
# Safran changes several counted facets during a typical minute-long crawl.
# Four whole-snapshot attempts keep the policy bounded while reducing the
# observed second-attempt terminal rate without accepting partial inventory.
_PARTITION_SNAPSHOT_ATTEMPTS = 4
_PARTITION_SNAPSHOT_RETRY_DELAY = 1.0

_JPOSTING_HOST_SUFFIX = ".jposting.net"
_JPOSTING_JOB_FILTER = r"[?&]job_code=[^&#]+"

_BUNGE_BIGREDSKY_HOST = "bunge.bigredsky.com"
_BIGREDSKY_RICH_ROWS = {
    "row_selector": "#brs_report_table_16 tr.oddrow, #brs_report_table_16 tr.evenrow",
    "link_selector": "a[href*='pageID=160'][href*='AdvertID=']",
    "location_selectors": ["td:nth-of-type(5)"],
    "location_separator": ";",
}


def _partition_sha256(partition_url: str) -> str:
    return hashlib.sha256(partition_url.encode("utf-8")).hexdigest()


class _PartitionSnapshotChanged(ValueError):
    """A counted facet changed while its paginated URLs were collected."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        observed: int,
        advertised: int,
        partition_url: str | None = None,
        pagination: _PaginationDiagnostics | None = None,
        union: _PartitionUnionDiagnostics | None = None,
    ) -> None:
        partition_sha256 = _partition_sha256(partition_url) if partition_url is not None else None
        suffix = f"; partition_sha256={partition_sha256}" if partition_sha256 else ""
        super().__init__(f"{message} ({observed} != {advertised}){suffix}")
        self.reason = reason
        self.observed = observed
        self.advertised = advertised
        self.partition_sha256 = partition_sha256
        self.pagination = pagination
        self.union = union

    def log_fields(self) -> dict[str, int | str | None]:
        fields: dict[str, int | str | None] = {
            "reason": self.reason,
            "observed": self.observed,
            "advertised": self.advertised,
            "gap": abs(self.observed - self.advertised),
            "direction": (
                "over"
                if self.observed > self.advertised
                else "under"
                if self.observed < self.advertised
                else "equal"
            ),
            "partition_sha256": self.partition_sha256,
        }
        if self.pagination is not None:
            fields.update(self.pagination.log_fields())
        if self.union is not None:
            fields.update(self.union.log_fields())
        return fields


@dataclass
class _PaginationDiagnostics:
    """Privacy-safe counts that explain URL loss during one partition pass."""

    pages: int = 0
    matching_links: int = 0
    unique_raw_urls: int = 0
    unique_identities: int = 0

    def log_fields(self) -> dict[str, int]:
        return {
            "pages": self.pages,
            "matching_links": self.matching_links,
            "unique_raw_urls": self.unique_raw_urls,
            "unique_identities": self.unique_identities,
            "repeated_raw_links": self.matching_links - self.unique_raw_urls,
            "identity_collisions": self.unique_raw_urls - self.unique_identities,
        }


@dataclass(frozen=True)
class _PartitionUnionDiagnostics:
    """Aggregate coverage evidence without retaining partition or job URLs."""

    partitions: int
    partition_memberships: int
    unique_raw_urls: int
    unique_identities: int

    def log_fields(self) -> dict[str, int]:
        return {
            "partitions": self.partitions,
            "partition_memberships": self.partition_memberships,
            "unique_raw_urls": self.unique_raw_urls,
            "unique_identities": self.unique_identities,
            "cross_partition_repetitions": (self.partition_memberships - self.unique_identities),
            "identity_collisions": self.unique_raw_urls - self.unique_identities,
        }


@dataclass(frozen=True)
class _ScriptJsonLinksConfig:
    variable: str | None
    function: str | None
    argument_index: int | None
    url_field: str
    url_template: str
    title_field: str | None
    locations_field: str | None
    html_unescape: bool


_YOUSTY_HOST = "www.yousty.ch"
_YOUSTY_ORGANIZATION_RE = re.compile(r"(?P<id>[1-9]\d{0,11})-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*)")
_YOUSTY_COMPANY_PATH_RE = re.compile(
    r"/de-CH/lehrstellen/firmen/(?P<identity>[1-9]\d{0,11}-[a-z0-9]+(?:-[a-z0-9]+)*)/?"
)
_YOUSTY_LINK_SELECTOR = "a[href*='/de-CH/lehrstellen/profile/']"


async def _filter_jsonld_job_urls(
    urls: set[str],
    client: httpx.AsyncClient,
    hiring_organization_pattern: re.Pattern[str] | None = None,
) -> set[str]:
    """Retain URLs whose current detail page contains allowed JobPosting JSON-LD.

    Detail fetch failures propagate so a transient provider outage cannot turn
    a partial inventory into a successful monitor cycle and tombstone jobs.
    Legitimate 404/410 responses and pages without JobPosting data are omitted.
    """
    if len(urls) > _MAX_JSONLD_VERIFICATION_URLS:
        raise ValueError(
            "JSON-LD detail verification supports at most "
            f"{_MAX_JSONLD_VERIFICATION_URLS} discovered URLs"
        )

    from src.core.scrapers.jsonld import contains_job_posting
    from src.shared.http_retry import fetch_with_retry

    semaphore = asyncio.Semaphore(_JSONLD_VERIFICATION_CONCURRENCY)

    async def verify(url: str) -> tuple[str, bool]:
        async with semaphore:
            html = await fetch_with_retry(
                client,
                url,
                transient_403=True,
                # Verification is authoritative for gone detection. A bounded
                # prefix can omit valid JSON-LD near the end of a large page
                # and make a live posting look stale.
                max_chars=None,
            )
        if html is None:
            return url, False
        _raise_if_bot_challenge(url, html)
        return url, contains_job_posting(
            html,
            hiring_organization_pattern=hiring_organization_pattern,
        )

    tasks = [asyncio.create_task(verify(url)) for url in sorted(urls)]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        # ``gather`` propagates the first failure without cancelling sibling
        # tasks. Stop and drain them so a failed monitor cycle cannot leave
        # hundreds of provider requests running in the worker.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return {url for url, is_job in results if is_job}


def _validated_response_fingerprint_config(value: object) -> str | None:
    """Validate opt-in response-validator URL fingerprinting.

    The expected media type is mandatory so a listing cannot silently start
    pointing at an HTML error page while still producing a plausible ETag.
    """
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"content_type"}:
        raise ValueError("DOM monitor fingerprint_response must contain only content_type")
    content_type = value.get("content_type")
    if (
        not isinstance(content_type, str)
        or not content_type.strip()
        or len(content_type) > 128
        or "\x00" in content_type
        or "/" not in content_type
    ):
        raise ValueError("DOM monitor fingerprint_response.content_type must be a media type")
    return content_type.strip().casefold()


async def _fingerprint_response_urls(
    urls: set[str],
    client: httpx.AsyncClient,
    expected_content_type: str,
    *,
    request_headers: dict[str, str] | None = None,
    allowed_origin_url: str | None = None,
) -> set[str]:
    """Turn mutable URLs into stable identities from strong HTTP validators.

    All validators are required. Any request or validation failure propagates,
    so a provider outage or header regression fails the whole monitor cycle
    instead of returning a partial inventory and marking live jobs gone.
    """
    if len(urls) > _MAX_RESPONSE_FINGERPRINT_URLS:
        raise ValueError(
            "DOM monitor fingerprint_response supports at most "
            f"{_MAX_RESPONSE_FINGERPRINT_URLS} discovered URLs"
        )

    semaphore = asyncio.Semaphore(_RESPONSE_FINGERPRINT_CONCURRENCY)

    async def fingerprint(url: str) -> str:
        if request_headers and allowed_origin_url and not same_origin(url, allowed_origin_url):
            raise ValueError(f"DOM fingerprint_response refused a cross-origin URL: {url}")
        async with semaphore:
            response = await same_origin_response(
                client,
                "HEAD",
                url,
                stream=True,
                headers=request_headers,
            )
        try:
            validators = response_fingerprint_validators(
                response,
                expected_content_type=expected_content_type,
                source_url=url,
            )
        finally:
            await response.aclose()
        return build_response_fingerprint_url(url, validators)

    tasks = [asyncio.create_task(fingerprint(url)) for url in sorted(urls)]
    try:
        return set(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@dataclass(frozen=True)
class _PdfDateRule:
    pattern: re.Pattern[str]
    date_format: str


@dataclass(frozen=True)
class _PdfDeadlineConfig:
    deadlines: tuple[_PdfDateRule, ...]
    active_window: _PdfDateRule | None = None


def _validated_pdf_date_rule(value: object, *, path: str) -> _PdfDateRule:
    if not isinstance(value, dict) or set(value) != {"pattern", "date_format"}:
        raise ValueError(f"{path} must contain only pattern and date_format")
    pattern = value.get("pattern")
    date_format = value.get("date_format")
    if not isinstance(pattern, str) or not pattern or len(pattern) > 1_024 or "\x00" in pattern:
        raise ValueError(f"{path}.pattern must be 1-1024 characters")
    if (
        not isinstance(date_format, str)
        or not date_format
        or len(date_format) > 128
        or "\x00" in date_format
    ):
        raise ValueError(f"{path}.date_format must be 1-128 characters")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"{path}.pattern is invalid") from exc
    if compiled.groups < 1:
        raise ValueError(f"{path}.pattern requires a capture group")
    return _PdfDateRule(compiled, date_format)


def _validated_unexpired_pdf_config(value: object) -> _PdfDeadlineConfig | None:
    """Validate one deadline rule or a bounded heterogeneous PDF rule set."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("DOM monitor require_unexpired_pdf must be an object")
    if set(value) <= {"pattern", "date_format"}:
        rule = _validated_pdf_date_rule(value, path="DOM monitor require_unexpired_pdf")
        return _PdfDeadlineConfig((rule,))
    if set(value) - {"rules", "active_window"}:
        raise ValueError(
            "DOM monitor require_unexpired_pdf must contain pattern/date_format or "
            "rules/active_window"
        )

    raw_rules = value.get("rules", [])
    if not isinstance(raw_rules, list) or len(raw_rules) > 16:
        raise ValueError("DOM monitor require_unexpired_pdf.rules must contain at most 16 rules")
    rules = tuple(
        _validated_pdf_date_rule(
            rule,
            path=f"DOM monitor require_unexpired_pdf.rules[{index}]",
        )
        for index, rule in enumerate(raw_rules)
    )

    active_window = None
    if (raw_window := value.get("active_window")) is not None:
        active_window = _validated_pdf_date_rule(
            raw_window,
            path="DOM monitor require_unexpired_pdf.active_window",
        )
        required_groups = {"month", "opens", "closes", "year"}
        if not required_groups <= set(active_window.pattern.groupindex):
            raise ValueError(
                "DOM monitor require_unexpired_pdf.active_window.pattern requires named "
                "month, opens, closes, and year groups"
            )
    if not rules and active_window is None:
        raise ValueError("DOM monitor require_unexpired_pdf requires rules or active_window")
    return _PdfDeadlineConfig(rules, active_window)


def _validated_pdf_text_config(
    value: object,
) -> tuple[re.Pattern[str], re.Pattern[str]] | None:
    """Validate the opt-in, exhaustive PDF ownership classifier."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"include", "exclude"}:
        raise ValueError("DOM monitor require_pdf_text requires include and exclude regexes")

    compiled: list[re.Pattern[str]] = []
    for name in ("include", "exclude"):
        pattern = value.get(name)
        if not isinstance(pattern, str) or not pattern or len(pattern) > 1_024 or "\x00" in pattern:
            raise ValueError(
                f"DOM monitor require_pdf_text.{name} must be a regex up to 1024 characters"
            )
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            raise ValueError(f"DOM monitor require_pdf_text.{name} is invalid") from exc
    return compiled[0], compiled[1]


def _extract_bounded_pdf_text(content: bytes) -> str:
    """Extract PDF text without allowing unbounded page or text expansion."""
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(content))
    if len(reader.pages) > _MAX_PDF_EXPIRATION_PAGES:
        raise ValueError(f"DOM PDF verification document exceeds {_MAX_PDF_EXPIRATION_PAGES} pages")

    parts: list[str] = []
    text_chars = 0
    for page in reader.pages:
        page_text = page.extract_text() or ""
        text_chars += len(page_text)
        if text_chars > _MAX_PDF_EXPIRATION_TEXT_CHARS:
            raise ValueError(
                "DOM PDF verification extracted text exceeds "
                f"{_MAX_PDF_EXPIRATION_TEXT_CHARS} characters"
            )
        parts.append(page_text)
    return "\n\n".join(parts).strip()


async def _fetch_bounded_pdf_text(
    url: str,
    client: httpx.AsyncClient,
    *,
    config_name: str,
    request_headers: dict[str, str] | None = None,
    allowed_origin_url: str | None = None,
) -> str | None:
    """Fetch one bounded PDF and return text, or ``None`` when it was removed."""
    source_is_pdf = urlsplit(url).path.lower().endswith(".pdf")
    if request_headers and allowed_origin_url and not same_origin(url, allowed_origin_url):
        raise ValueError(f"DOM {config_name} refused a cross-origin PDF URL: {url}")
    try:
        response = await same_origin_response(
            client,
            "GET",
            url,
            stream=True,
            headers=request_headers,
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {404, 410}:
            return None
        raise

    try:
        check_tdm_response(response)

        # Extensionless first-party document routes are accepted only after a
        # same-origin redirect resolves to a real PDF response.
        if not source_is_pdf:
            final_is_pdf = urlsplit(str(response.url)).path.lower().endswith(".pdf")
            content_type = response.headers.get("content-type", "").split(";", 1)[0]
            if not final_is_pdf or content_type.strip().casefold() != "application/pdf":
                raise ValueError(
                    f"DOM {config_name} extensionless URL did not resolve to a PDF: {url}"
                )

        raw_content_length = response.headers.get("content-length")
        if raw_content_length is not None:
            try:
                content_length = int(raw_content_length)
            except ValueError as exc:
                raise ValueError(
                    f"DOM {config_name} response has invalid Content-Length: {url}"
                ) from exc
            if content_length < 0:
                raise ValueError(f"DOM {config_name} response has invalid Content-Length: {url}")
            if content_length > _MAX_PDF_EXPIRATION_BYTES:
                raise ValueError(
                    f"DOM {config_name} document exceeds {_MAX_PDF_EXPIRATION_BYTES} bytes: {url}"
                )

        content = bytearray()
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > _MAX_PDF_EXPIRATION_BYTES:
                raise ValueError(
                    f"DOM {config_name} document exceeds {_MAX_PDF_EXPIRATION_BYTES} bytes: {url}"
                )
            content.extend(chunk)
    finally:
        await response.aclose()

    pdf_content = bytes(content)
    if not pdf_content.lstrip().startswith(b"%PDF"):
        raise ValueError(f"DOM {config_name} response is not a PDF: {url}")
    return await asyncio.to_thread(_extract_bounded_pdf_text, pdf_content)


def _normalize_deadline_text(value: str) -> str:
    """Normalize common ordinal and German date spellings for ``strptime``."""
    value = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", value, flags=re.IGNORECASE)
    value = re.sub(r"(?<=\d)\.(?=\s)", "", value)
    for source, target in _DEADLINE_MONTH_ALIASES.items():
        value = re.sub(rf"\b{re.escape(source)}\b", target, value, flags=re.IGNORECASE)
    return value


async def _filter_unexpired_pdf_urls(
    urls: set[str],
    client: httpx.AsyncClient,
    config: _PdfDeadlineConfig,
    *,
    required_text_pattern: re.Pattern[str] | None = None,
    raise_on_required_text_mismatch: bool = False,
    return_deadlines: bool = False,
    return_classified_currentness: bool = False,
    request_headers: dict[str, str] | None = None,
    allowed_origin_url: str | None = None,
) -> set[str] | tuple[set[str], dict[str, str]]:
    """Keep only linked PDFs whose captured application deadline has not passed.

    Every linked document must remain parseable and expose the configured date.
    That fail-closed contract prevents a PDF layout change from turning an
    expired, still-linked advert into a live posting. When
    ``required_text_pattern`` is supplied, documents that do not match the
    ownership/content marker are omitted before deadline parsing, or raise when
    ``raise_on_required_text_mismatch`` requests operator classification.
    ``return_deadlines`` additionally returns normalized ISO dates for active
    rich monitor metadata. ``return_classified_currentness`` instead returns
    dates for every document whose active/expired/window state was parsed. A
    removed 404/410 PDF is omitted because the listing can briefly retain stale
    document links.
    """
    if len(urls) > _MAX_PDF_EXPIRATION_VERIFICATION_URLS:
        raise ValueError(
            "DOM monitor require_unexpired_pdf supports at most "
            f"{_MAX_PDF_EXPIRATION_VERIFICATION_URLS} discovered URLs"
        )
    if return_deadlines and return_classified_currentness:
        raise ValueError("PDF currentness filter return modes are mutually exclusive")

    semaphore = asyncio.Semaphore(_PDF_EXPIRATION_VERIFICATION_CONCURRENCY)

    def parse_date(raw: str, date_format: str, url: str) -> date:
        raw = re.sub(r"\s+", " ", raw).strip()
        raw = _normalize_deadline_text(raw)
        try:
            return datetime.strptime(raw, date_format).date()
        except ValueError as exc:
            raise ValueError(
                f"DOM require_unexpired_pdf deadline {raw!r} did not match "
                f"date_format {date_format!r}: {url}"
            ) from exc

    async def verify(url: str) -> tuple[str, bool, str | None]:
        async with semaphore:
            text = await _fetch_bounded_pdf_text(
                url,
                client,
                config_name="require_unexpired_pdf",
                request_headers=request_headers,
                allowed_origin_url=allowed_origin_url,
            )
        if text is None:
            return url, False, None
        if required_text_pattern is not None and required_text_pattern.search(text) is None:
            if raise_on_required_text_mismatch:
                raise ValueError(f"linked PDF did not match the required ownership markers: {url}")
            return url, False, None
        today = datetime.now(UTC).date()
        if config.active_window is not None:
            windows = list(config.active_window.pattern.finditer(text))
            if windows:
                active_deadlines: list[date] = []
                classified_deadlines: list[date] = []
                for match in windows:
                    month = match.group("month")
                    year = match.group("year")
                    opens = parse_date(
                        f"{month} {match.group('opens')} {year}",
                        config.active_window.date_format,
                        url,
                    )
                    closes = parse_date(
                        f"{month} {match.group('closes')} {year}",
                        config.active_window.date_format,
                        url,
                    )
                    if closes < opens:
                        raise ValueError(
                            f"DOM require_unexpired_pdf found an invalid window: {url}"
                        )
                    classified_deadlines.append(closes)
                    if opens <= today <= closes:
                        active_deadlines.append(closes)
                deadline = max(active_deadlines) if active_deadlines else None
                classified = deadline or max(classified_deadlines)
                return url, deadline is not None, classified.isoformat()

        matches: list[tuple[_PdfDateRule, re.Match[str]]] = []
        for rule in config.deadlines:
            matches.extend((rule, match) for match in rule.pattern.finditer(text))
        if not matches:
            raise ValueError(f"DOM require_unexpired_pdf deadline was not found: {url}")
        if len(matches) != 1:
            raise ValueError(f"DOM require_unexpired_pdf deadline was ambiguous: {url}")
        rule, match = matches[0]
        raw_deadline = match.group(1)
        if raw_deadline is None:
            raise ValueError(f"DOM require_unexpired_pdf deadline was not found: {url}")
        deadline = parse_date(raw_deadline, rule.date_format, url)
        return url, deadline >= today, deadline.isoformat()

    tasks = [asyncio.create_task(verify(url)) for url in sorted(urls)]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    active_urls = {url for url, is_active, _deadline in results if is_active}
    if return_deadlines:
        deadlines = {
            url: deadline
            for url, is_active, deadline in results
            if is_active and deadline is not None
        }
        return active_urls, deadlines
    if return_classified_currentness:
        classified = {url: deadline for url, _active, deadline in results if deadline is not None}
        return active_urls, classified
    return active_urls


async def _filter_pdf_text_urls(
    urls: set[str],
    client: httpx.AsyncClient,
    config: tuple[re.Pattern[str], re.Pattern[str]],
    *,
    request_headers: dict[str, str] | None = None,
    allowed_origin_url: str | None = None,
) -> set[str]:
    """Classify every linked PDF as included or explicitly excluded.

    This scopes mixed first-party opportunity directories to the target
    employer without trusting filenames or sequential document IDs. A document
    that matches both classes or neither class fails the cycle, preventing an
    ownership-marker change from silently becoming a healthy zero inventory.
    Removed documents are omitted; transport, type, size, and parse failures
    fail the entire cycle closed.
    """
    if len(urls) > _MAX_PDF_EXPIRATION_VERIFICATION_URLS:
        raise ValueError(
            "DOM monitor require_pdf_text supports at most "
            f"{_MAX_PDF_EXPIRATION_VERIFICATION_URLS} discovered URLs"
        )

    include_pattern, exclude_pattern = config
    semaphore = asyncio.Semaphore(_PDF_EXPIRATION_VERIFICATION_CONCURRENCY)

    async def verify(url: str) -> tuple[str, bool]:
        async with semaphore:
            text = await _fetch_bounded_pdf_text(
                url,
                client,
                config_name="require_pdf_text",
                request_headers=request_headers,
                allowed_origin_url=allowed_origin_url,
            )
        if text is None:
            return url, False
        included = include_pattern.search(text) is not None
        excluded = exclude_pattern.search(text) is not None
        if included == excluded:
            classification = (
                "both include and exclude" if included else "neither include nor exclude"
            )
            raise ValueError(
                f"DOM require_pdf_text matched {classification} ownership markers: {url}"
            )
        return url, included

    tasks = [asyncio.create_task(verify(url)) for url in sorted(urls)]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return {url for url, matches in results if matches}


async def _exclude_urls_matching_detail_selector(
    urls: set[str],
    selector: str,
    client: httpx.AsyncClient,
) -> set[str]:
    """Omit mirrored postings whose detail page matches *selector*.

    First-party boards sometimes mix email-only opportunities with roles that
    are mirrored from an ATS. Keeping both boards without filtering creates
    duplicate postings, while dropping the first-party board misses future
    email-only roles. Fetch failures propagate so an ATS or origin outage
    cannot turn a partial inventory into a successful gone-detection cycle.
    """
    if len(urls) > _MAX_JSONLD_VERIFICATION_URLS:
        raise ValueError(
            "DOM monitor exclude_detail_selector supports at most "
            f"{_MAX_JSONLD_VERIFICATION_URLS} discovered URLs"
        )

    from src.shared.http_retry import fetch_text_page_with_retry

    semaphore = asyncio.Semaphore(_JSONLD_VERIFICATION_CONCURRENCY)

    async def inspect(url: str) -> tuple[str, bool]:
        async with semaphore:
            html = await fetch_text_page_with_retry(
                client,
                url,
                retryable_statuses={401, 403},
                end_of_pagination_statuses={404, 410},
                require_nonempty=True,
                max_chars=None,
            )
        if html is None:
            return url, True
        _raise_if_bot_challenge(url, html)
        return url, LexborHTMLParser(html).css_first(selector) is not None

    tasks = [asyncio.create_task(inspect(url)) for url in sorted(urls)]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return {url for url, excluded in results if not excluded}


async def _filter_inactive_detail_urls(
    urls: set[str],
    states: tuple[_InactiveDetailState, ...],
    client: httpx.AsyncClient,
) -> tuple[set[str], set[str]]:
    """Classify linked detail pages using exact, selector-scoped inactive text.

    Missing markers keep a role active. A configured selector whose text has
    drifted fails the entire cycle so an upstream redesign cannot silently
    publish an inactive/error page or delist a valid role.
    """
    if len(urls) > _MAX_JSONLD_VERIFICATION_URLS:
        raise ValueError(
            "DOM monitor inactive_detail_states supports at most "
            f"{_MAX_JSONLD_VERIFICATION_URLS} discovered URLs"
        )

    from src.shared.http_retry import fetch_text_page_with_retry

    semaphore = asyncio.Semaphore(_JSONLD_VERIFICATION_CONCURRENCY)

    async def inspect(url: str) -> tuple[str, bool]:
        async with semaphore:
            html = await fetch_text_page_with_retry(
                client,
                url,
                retryable_statuses={401, 403},
                end_of_pagination_statuses={404, 410},
                require_nonempty=True,
                max_chars=None,
            )
        if html is None:
            return url, True
        _raise_if_bot_challenge(url, html)
        tree = LexborHTMLParser(html)
        observed: list[str] = []
        for selector, exact_text in states:
            nodes = tree.css(selector)
            node_texts = [" ".join(node.text(separator=" ", strip=True).split()) for node in nodes]
            if exact_text in node_texts:
                return url, True
            observed.extend(node_texts)
        if observed:
            raise ValueError(
                f"DOM monitor inactive_detail_states selector matched unexpected text: {url}"
            )
        return url, False

    tasks = [asyncio.create_task(inspect(url)) for url in sorted(urls)]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    inactive = {url for url, is_inactive in results if is_inactive}
    return urls - inactive, inactive


_VAGAS_HOST = "trabalheconosco.vagas.com.br"
_VAGAS_TENANT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

_HOTELCAREER_HOSTS = frozenset(
    {
        "www.hotelcareer.at",
        "www.hotelcareer.ch",
        "www.hotelcareer.com",
        "www.hotelcareer.de",
    }
)
_HOTELCAREER_PROFILE_PATH_RE = re.compile(
    r"/jobs/(?P<profile>[^/?#]+-[1-9]\d{0,10})/?$",
    re.IGNORECASE,
)

_DUALOO_HOST = "jobs.dualoo.com"
_DUALOO_PORTAL_RE = re.compile(r"/portal/([a-z0-9]+)/*$", re.IGNORECASE)
_DUALOO_JOB_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

_LUCCA_HOST_SUFFIX = ".luccasoftware.com"
_LUCCA_TENANT_RE = re.compile(r"/[a-z0-9][a-z0-9-]*/?", re.IGNORECASE)
_LUCCA_JOB_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_LUCCA_RICH_ROWS = {
    "row_selector": ".jobBoard-offers-item",
    "link_selector": ".jobBoard-offers-item-link[href]",
    "location_selectors": [".jobBoard-offers-item-tags > .tag:first-child"],
}
_LUCCA_EMPTY_SELECTOR = ".jobBoard-offers-empty"
_LUCCA_EMPTY_TEXT = "There are no job vacancies at the moment."

_MY_JOB_SHOP_MARKER = "api.my-job-shop.com"
_MY_JOB_SHOP_BOOTSTRAP_MARKER = "https://cdn.job-shop.com/"
_MY_JOB_SHOP_LINK_SELECTOR = 'a[href*="/offer-redirect/"][href*="offerApiId="]'

_LG_HOST_SUFFIX = ".lg.com.br"
_LG_BOARD_PATH_RE = re.compile(
    r"(?P<prefix>/Vagas/c/[0-9A-Fa-f-]{36}/p/[A-Za-z0-9_-]+/"
    r"[a-z]{2}-[A-Z]{2})/Busca/Vagas/?$"
)
_LG_DETAIL_PATH = r"/Vaga/Divulgacao\?codigo=[^&#]+$"
_LG_LOCATION_PATTERN = (
    r"(?i)(?:\b(?:AC|AL|AP|AM|BA|CE|DF|ES|GO|MA|MT|MS|MG|PA|PB|PR|PE|PI|"
    r"RJ|RN|RS|RO|RR|SC|SP|TO|SPI)\b|^(?:sede\b|cd\b|local(?: de trabalho)?\s*:|"
    r"profarma\b|rua\b|lojas?\b.+(?:-|/)))"
)
_LG_RICH_ROWS = {
    "row_selector": ".vaga",
    "link_selector": "a[href*='/Vaga/Divulgacao?codigo=']",
    "title_selector": "h3.text-primary",
    "location_selectors": [
        ".info span[title='Localidade']",
        ".table-wrap-col > p:not(.info):not(.descricao-da-vaga)",
    ],
    "location_selector_mode": "first",
    "location_value_patterns": [None, _LG_LOCATION_PATTERN],
    "allow_missing_locations": True,
}

_PROSPECTIVE_CAREERCENTER_ASSET_RE = re.compile(
    r"/careercenter/(?P<medium_id>\d+)/assets/",
    re.IGNORECASE,
)
_PROSPECTIVE_CANONICAL_ASSET_HOSTS = frozenset({"ohws.prospective.ch"})
_PROSPECTIVE_JOB_UUID = (
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
_PROSPECTIVE_JOB_PATH_RE = re.compile(
    rf"/(?:[^/?#]+/)+(?P<uuid>{_PROSPECTIVE_JOB_UUID})/?$",
    re.IGNORECASE,
)
_PROSPECTIVE_RICH_ROWS = {
    "row_selector": "#jobs-list .job",
    "link_selector": "a.job-title[href]",
    "total_selector": ".jobs-total .total",
    "location_selectors": [".place-of-work"],
}
_PROSPECTIVE_OWN_REP_RICH_ROWS = {
    "row_selector": ".jobsList li",
    "link_selector": "a.job[href]",
    "title_selector": "a.job h2 > span:first-child",
    "total_selector": ".chips a.reset.active > span:last-child",
    "allow_missing_locations": True,
}
_REXX_PROVIDER_HOSTS = frozenset({"rexx-systems.com", "www.rexx-systems.com"})
_REXX_JOB_PATH_FILTER = (
    r"/(?:[^/?#]+/)*(?:[^/?#]+-j\d+\.html|"
    r"(?:job-offer|stellenangebot)\.html\?yid=\d+)(?:[&#].*)?$"
)
_REXX_SESSION_TRANSFORM = {"find": r"&sid=[^&#]*", "replace": ""}


def _rexx_url_filter(url: str) -> str | None:
    """Build a same-origin detail filter for a Rexx listing URL."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return rf"^{re.escape(origin)}{_REXX_JOB_PATH_FILTER}"


def _erecruit_probe_config(html: str, url: str) -> dict | None:
    """Return a strict row-action preset for eRecruit category listings."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or not host.endswith(_ERECRUIT_HOST_SUFFIX)
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.path.rstrip("/").casefold() != _ERECRUIT_CATEGORIES_PATH
        or parsed.query
        or parsed.fragment
    ):
        return None

    origin = f"https://{parsed.netloc}"
    detail_pattern = (
        rf"(?i)^{re.escape(origin)}/candidateapp/jobs/view/"
        r"[a-z0-9][a-z0-9._-]{0,127}/?$"
    )
    matcher = re.compile(detail_pattern)
    urls = _extract_onclick_links_static(
        html,
        url,
        _ERECRUIT_ONCLICK_SELECTOR,
        matcher,
    )
    if not urls:
        return None
    return {
        "urls": len(urls),
        "onclick_selector": _ERECRUIT_ONCLICK_SELECTOR,
        "url_filter": detail_pattern,
    }


def _vagas_probe_config(url: str) -> dict | None:
    """Return the proxy-routed preset for Vagas.com employer boards.

    Vagas.com rejects crawler-host geographies with Cloudflare error 1005,
    including before a browser context can be established.  The public
    employer route itself is a stable provider identifier, so recognize it
    before the generic probe fetch and route both listing pages and detail
    pages through the configured production proxy.

    Tenant home pages show only featured openings. When one is supplied as
    the board URL, pagination starts at page 1 of the canonical
    ``/oportunidades`` listing so discovery does not silently miss jobs.
    """

    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").casefold() != _VAGAS_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
    ):
        return None

    parts = [part for part in parsed.path.split("/") if part]
    if not parts or len(parts) > 2:
        return None
    tenant = parts[0].casefold()
    if not _VAGAS_TENANT_RE.fullmatch(tenant):
        return None
    if len(parts) == 2 and parts[1].casefold() != "oportunidades":
        return None

    listing_url = f"https://{_VAGAS_HOST}/{tenant}/oportunidades"
    pagination: dict = {
        "param_name": "pagina",
        "max_pages": 1_000,
    }
    if len(parts) == 1:
        pagination.update(
            {
                "url_template": f"{listing_url}?pagina={{page}}",
                "start": 0,
            }
        )

    return {
        "vagas_tenant": tenant,
        "proxy": True,
        "url_filter": (
            rf"(?i:^https://{re.escape(_VAGAS_HOST)}/{re.escape(tenant)}/"
            r"oportunidade/[^/?#]+/\d+/?(?:[?#].*)?$)"
        ),
        "pagination": pagination,
    }


def _hotelcareer_probe_config(url: str) -> dict | None:
    """Return the proxy-rendered preset for Hotelcareer employer boards.

    Hotelcareer employer and detail pages are protected by an Akamai policy
    that denies crawler-host egress before the document is rendered.  The
    canonical employer route contains a stable numeric profile identity, so
    recognize only that route before the generic probe fetch and keep both
    discovery and detail extraction on the configured production proxy.
    """

    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or host not in _HOTELCAREER_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
    ):
        return None

    match = _HOTELCAREER_PROFILE_PATH_RE.fullmatch(parsed.path)
    if match is None:
        return None

    profile_path = f"/jobs/{match.group('profile')}"
    origin = f"https://{host}"
    return {
        "hotelcareer_profile": match.group("profile"),
        "render": True,
        "proxy": True,
        "resource_policy": "none",
        "url_filter": (
            rf"(?i:^{re.escape(origin + profile_path)}/"
            r"[^/?#]+-[1-9]\d{0,15}/?(?:[?#].*)?$)"
        ),
    }


def _dualoo_probe_config(html: str, url: str) -> dict | None:
    """Return the stable DOM + JSON-LD preset for a Dualoo portal.

    Dualoo listing links are relative UUID routes without a job-related word
    before ``/detail``. The generic DOM heuristic therefore misses them even
    though the complete listing is present in static HTML. Scope discovery to
    Dualoo's job-card anchors and fail closed against stale/non-job links by
    requiring JobPosting JSON-LD on each detail page.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname != _DUALOO_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None

    match = _DUALOO_PORTAL_RE.fullmatch(parsed.path)
    if match is None:
        return None
    portal = match.group(1)
    # Provider identity must be present even for a legitimate empty board so
    # the probe can preserve a verified-empty source configuration.
    if f'href="/css/{portal}"' not in html and 'class="JobInfoBox"' not in html:
        return None

    # Preserve an explicitly supplied default port. ``urljoin`` retains it
    # on relative detail links, so dropping it here would make the generated
    # filter reject every live URL and report a false verified-empty board.
    origin = f"https://{parsed.netloc}"
    url_filter = (
        rf"^{re.escape(origin)}/portal/{re.escape(portal)}/"
        rf"{_DUALOO_JOB_UUID}/detail(?:\?[^#]*)?$"
    )
    link_selector = "a.jobElement[href]"
    urls = _extract_links_static(
        html,
        url,
        url_matcher=re.compile(url_filter, re.IGNORECASE),
        link_selector=link_selector,
    )
    return {
        "dualoo_portal": portal,
        "urls": len(urls),
        "link_selector": link_selector,
        "url_filter": url_filter,
        "require_jsonld_jobposting": True,
    }


def _my_job_shop_probe_config(html: str, url: str) -> dict | None:
    """Return a scoped static preset for TalentsConnect My Job Shop boards.

    My Job Shop server-renders the complete active result set into fallback
    anchors, but its detail links use ``offer-redirect`` rather than a generic
    job keyword. The generic DOM heuristic therefore ignores them. Keep the
    redirect URLs: the provider resolves them to canonical detail pages that
    publish complete JobPosting JSON-LD.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or _MY_JOB_SHOP_MARKER not in html
    ):
        return None

    origin = f"https://{parsed.netloc}"
    url_filter = (
        rf"^{re.escape(origin)}/(?:[^/?#]+/)*offer-redirect/\?"
        r"offerApiId=[A-Za-z0-9_+%/=-]{4,512}"
        r"(?:&showApplicationForm=(?:true|false))?$"
    )
    urls = _extract_links_static(
        html,
        url,
        url_matcher=re.compile(url_filter),
        link_selector=_MY_JOB_SHOP_LINK_SELECTOR,
    )
    if not urls:
        return None
    return {
        "my_job_shop": True,
        "urls": len(urls),
        "link_selector": _MY_JOB_SHOP_LINK_SELECTOR,
        "url_filter": url_filter,
        "require_jsonld_jobposting": True,
    }


def _yousty_probe_config(html: str, url: str) -> dict | None:
    """Return an employer-scoped static preset for Yousty apprenticeships.

    Yousty listing links use ``/lehrstellen/profile/`` rather than a generic
    job keyword, so the regular DOM heuristic does not recognize them.  Both
    supported board routes carry a stable employer slug: company pages put it
    in the path, while filtered search pages put it in the single
    ``organization_ids[]`` value.  Binding the detail suffix to that slug
    prevents a mixed or drifted listing from importing another employer.
    """

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").casefold() != _YOUSTY_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.fragment
    ):
        return None

    identity: str | None = None
    filtered_search = False
    company_match = _YOUSTY_COMPANY_PATH_RE.fullmatch(parsed.path)
    if company_match is not None and not parsed.query:
        identity = company_match.group("identity")
    elif parsed.path == "/de-CH/lehrstellen/apprenticeships":
        organization_ids = [
            value
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key == "organization_ids[]"
        ]
        if len(organization_ids) == 1:
            identity = organization_ids[0]
            filtered_search = True

    if identity is None:
        return None
    organization = _YOUSTY_ORGANIZATION_RE.fullmatch(identity)
    if organization is None:
        return None

    employer_slug = organization.group("slug")
    origin = f"https://{parsed.netloc}"
    url_filter = (
        rf"^{re.escape(origin)}/de-CH/lehrstellen/profile/"
        rf"[1-9]\d{{0,11}}-[^/?#]+-{re.escape(employer_slug)}/?(?:[?#].*)?$"
    )
    url_transform = {
        "find": (
            rf"^{re.escape(origin)}/de-CH/lehrstellen/profile/"
            rf"([1-9]\d{{0,11}})-[^/?#]+-{re.escape(employer_slug)}/?"
            r"(?:[?#].*)?$"
        ),
        "replace": rf"{origin}/de-CH/lehrstellen/profile/\1",
    }
    urls = _extract_links_static(
        html,
        url,
        url_matcher=re.compile(url_filter, re.IGNORECASE),
        link_selector=_YOUSTY_LINK_SELECTOR,
    )
    if not urls:
        return None
    config = {
        "yousty_organization": identity,
        "urls": len(urls),
        "link_selector": _YOUSTY_LINK_SELECTOR,
        "url_filter": url_filter,
        "url_allowlist": url_filter,
        "url_transform": url_transform,
        "require_jsonld_jobposting": True,
    }
    if filtered_search:
        query = urlencode(
            [
                ("locale", "de-CH"),
                ("organization_ids[]", identity),
            ]
        )
        config["pagination"] = {
            "url_template": f"{origin}/de-CH/lehrstellen/?{query}&page={{page}}",
            "start": 1,
            "max_pages": 100,
        }
    return config


def _lucca_probe_config(html: str, url: str) -> dict | None:
    """Return strict rich-row extraction for Lucca/Poplee job boards.

    Lucca listing URLs end in a UUID but contain no job keyword, so generic
    DOM discovery ignores them.  The board is server-rendered and exposes
    stable provider classes for each card and its ordered metadata tags.  The
    first tag is the location; later tags contain contract or salary labels.
    Scoping both the link and location selectors to each card gives the rich
    monitor authoritative titles and locations without scraping prose from
    inconsistent detail-page layouts.
    """

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or not host.endswith(_LUCCA_HOST_SUFFIX)
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
        or _LUCCA_TENANT_RE.fullmatch(parsed.path) is None
    ):
        return None

    tree = LexborHTMLParser(html)
    if tree.css_first("body.jobBoard #jobBoardOffers") is None:
        return None

    tenant_path = parsed.path.rstrip("/")
    origin = f"https://{parsed.netloc}"
    url_filter = (
        rf"^{re.escape(origin)}{re.escape(tenant_path)}/"
        rf"[^/?#]+-{_LUCCA_JOB_UUID}/?(?:[?#].*)?$"
    )
    rich_rows = dict(_LUCCA_RICH_ROWS)
    try:
        validated_rich_rows = _validated_rich_rows(rich_rows)
        if validated_rich_rows is None:
            return None
        jobs = _extract_rich_rows_static(
            html,
            url,
            validated_rich_rows,
            re.compile(url_filter, re.IGNORECASE),
            allow_empty=True,
        )
        _validate_explicit_empty_state(
            html,
            _LUCCA_EMPTY_SELECTOR,
            _LUCCA_EMPTY_TEXT,
            {job.url for job in jobs},
            url,
        )
    except ValueError:
        return None
    return {
        "lucca_board": True,
        "urls": len(jobs),
        "url_filter": url_filter,
        "rich_rows": rich_rows,
        "empty_selector": _LUCCA_EMPTY_SELECTOR,
        "empty_text": _LUCCA_EMPTY_TEXT,
    }


def _lg_portal_probe_config(html: str, url: str) -> dict | None:
    """Return the static rich-row preset for LG Lugar de Gente portals.

    LG listing pages use ordinary detail anchors, but their pagination controls
    carry only ``data-page`` values. The provider script translates those values
    into the sibling ``Busca?pagina=N`` route. Build that deterministic route
    here so a DOM monitor follows every page without browser interaction. Listing
    rows are also the only reliable source of location for some postings, so keep
    clean row locations and let the detail scraper enrich only descriptions.
    """

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    path_match = _LG_BOARD_PATH_RE.fullmatch(parsed.path)
    if (
        parsed.scheme != "https"
        or not host.endswith(_LG_HOST_SUFFIX)
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
        or path_match is None
    ):
        return None

    tree = LexborHTMLParser(html)
    if (
        'requirejs(["!domReady", "Busca/Index"]' not in html
        and "requirejs(['!domReady', 'Busca/Index']" not in html
    ) or tree.css_first(".pagination [data-page]") is None:
        return None

    origin = f"https://{parsed.netloc}"
    prefix = path_match.group("prefix")
    url_filter = rf"^{re.escape(origin + prefix)}{_LG_DETAIL_PATH}"
    rich_rows = dict(_LG_RICH_ROWS)
    try:
        validated_rich_rows = _validated_rich_rows(rich_rows)
        if validated_rich_rows is None:
            return None
        jobs = _extract_rich_rows_static(
            html,
            url,
            validated_rich_rows,
            re.compile(url_filter),
        )
    except ValueError:
        return None

    return {
        "lg_portal": True,
        "urls": len(jobs),
        "url_filter": url_filter,
        "rich_rows": rich_rows,
        "pagination": {
            "url_template": f"{origin}{prefix}/Busca/Busca?pagina={{page}}",
            "start": 1,
        },
    }


def _prospective_provider_medium(html: str, url: str) -> str | None:
    """Return the one trusted CareerCenter medium proved by a complete shell."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
    ):
        return None

    tree = LexborHTMLParser(html)
    standard_shell = (
        tree.css_first("body.career-center #jobs-list") is not None
        and tree.css_first(".jobs-total .total") is not None
    )
    own_rep_shell = (
        tree.css_first("body.ownRep form#careercenter-form") is not None
        and tree.css_first("body.ownRep .jobsList") is not None
        and tree.css_first("#careercenter-form input#offset[value='0']") is not None
        and tree.css_first("#careercenter-form input#limit[value]") is not None
        and tree.css_first(".chips a.reset.active > span:last-child") is not None
    )
    if not standard_shell and not own_rep_shell:
        return None

    board_origin = (parsed.scheme, parsed.hostname.casefold(), port or 443)
    medium_ids: set[str] = set()
    for node in tree.css("link[href], script[src], img[src]"):
        asset_url = node.attributes.get("href") or node.attributes.get("src") or ""
        try:
            asset = urlsplit(urljoin(url, asset_url))
            asset_port = asset.port
        except ValueError:
            continue
        if asset.username is not None or asset.password is not None:
            continue
        asset_host = (asset.hostname or "").casefold()
        asset_origin = (asset.scheme, asset_host, asset_port or 443)
        is_same_origin = asset_origin == board_origin
        is_canonical_origin = (
            asset.scheme == "https"
            and asset_host in _PROSPECTIVE_CANONICAL_ASSET_HOSTS
            and asset_port in {None, 443}
        )
        if not is_same_origin and not is_canonical_origin:
            continue
        match = _PROSPECTIVE_CAREERCENTER_ASSET_RE.search(asset.path)
        if match is not None:
            medium_ids.add(match.group("medium_id"))
    return medium_ids.pop() if len(medium_ids) == 1 else None


def _prospective_canonical_path_from_html(html: str, url: str) -> str | None:
    """Derive a stable locale route whose cosmetic slug is fixed to ``job``."""
    parsed_board = urlsplit(url)
    board_origin = (parsed_board.scheme, parsed_board.hostname, parsed_board.port or 443)
    tree = LexborHTMLParser(html)
    for link in tree.css("#jobs-list .job a.job-title[href], .jobsList li a.job[href]"):
        href = link.attributes.get("href") or ""
        try:
            parsed_job = urlsplit(urljoin(url, href))
            job_origin = (parsed_job.scheme, parsed_job.hostname, parsed_job.port or 443)
        except ValueError:
            continue
        match = _PROSPECTIVE_JOB_PATH_RE.fullmatch(parsed_job.path)
        if job_origin != board_origin or match is None:
            continue
        segments = [segment for segment in parsed_job.path.split("/") if segment]
        # Prospective routes are /<locale route>/<cosmetic slug>/<uuid>. A
        # shorter path does not prove a fetchable slug-independent route.
        if len(segments) < 3:
            continue
        return "/" + "/".join([*segments[:-2], "job"]) + "/"
    return None


def _validated_prospective_canonical_path(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 512 or "\x00" in value:
        raise ValueError("DOM monitor prospective_canonical_path must be a bounded path")
    parsed = urlsplit(value)
    segments = [segment for segment in parsed.path.split("/") if segment]
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.path != value
        or not value.startswith("/")
        or not value.endswith("/")
        or not segments
        or segments[-1] != "job"
        or any(segment in {".", ".."} for segment in segments)
    ):
        raise ValueError(
            "DOM monitor prospective_canonical_path must end in a relative /job/ route"
        )
    return value


def _canonicalize_prospective_job_url(
    url: str,
    board_url: str,
    canonical_path: str,
) -> str:
    """Map localized/cosmetic Prospective links onto one UUID identity URL."""
    try:
        parsed_board = urlsplit(board_url)
        parsed_job = urlsplit(url)
        board_origin = (
            parsed_board.scheme,
            (parsed_board.hostname or "").casefold(),
            parsed_board.port or 443,
        )
        job_origin = (
            parsed_job.scheme,
            (parsed_job.hostname or "").casefold(),
            parsed_job.port or 443,
        )
    except ValueError as exc:
        raise ValueError("DOM monitor Prospective row produced an invalid URL") from exc
    match = _PROSPECTIVE_JOB_PATH_RE.fullmatch(parsed_job.path)
    if job_origin != board_origin or match is None:
        raise ValueError("DOM monitor Prospective row violated its UUID URL identity contract")
    return urlunsplit(
        (
            parsed_board.scheme,
            parsed_board.netloc,
            f"{canonical_path}{match.group('uuid').lower()}",
            "",
            "",
        )
    )


def _prospective_probe_config(html: str, url: str) -> dict | None:
    """Return a static rich-row preset for Prospective CareerCenter pages.

    Some branded Prospective boards render their complete inventory on the
    server while rejecting the provider's historical public ``medium`` JSON
    endpoint. Their detail links end in UUIDs and therefore evade the generic
    job-keyword heuristic. Recognize the provider-owned CareerCenter assets,
    scope extraction to its stable listing rows, and preserve an exact zero-job
    contract so markup or transport failures cannot delist every posting.
    """

    medium_id = _prospective_provider_medium(html, url)
    if medium_id is None:
        return None

    parsed = urlsplit(url)
    origin = f"https://{parsed.netloc}"
    url_filter = (
        rf"^{re.escape(origin)}/(?:[^/?#]+/)+{_PROSPECTIVE_JOB_UUID}"
        r"/?(?:[?#].*)?$"
    )
    canonical_path = _prospective_canonical_path_from_html(html, url)
    tree = LexborHTMLParser(html)
    own_rep_shell = tree.css_first("body.ownRep form#careercenter-form") is not None
    rich_rows = dict(_PROSPECTIVE_OWN_REP_RICH_ROWS if own_rep_shell else _PROSPECTIVE_RICH_ROWS)
    asset_origins = {origin} | {f"https://{host}" for host in _PROSPECTIVE_CANONICAL_ASSET_HOSTS}
    asset_origin_pattern = "|".join(re.escape(candidate) for candidate in sorted(asset_origins))
    empty_states = [
        {
            "selector": (
                "body.ownRep:has(form#careercenter-form):has(.jobsList) "
                ".chips a.reset.active > span:last-child"
                if own_rep_shell
                else "body.career-center:has(#jobs-list) .jobs-total .total"
            ),
            "exact_text": "0",
            "required_link_selector": f"link[href*='careercenter/{medium_id}/assets/']",
            "required_link_url_pattern": (
                rf"^(?:{asset_origin_pattern})/(?:public/v[12]/)?careercenter/"
                rf"{re.escape(medium_id)}/assets/[^?#]+(?:[?#].*)?$"
            ),
            "forbidden_link_selector": (
                ".jobsList a.job[href]" if own_rep_shell else "#jobs-list a.job-title[href]"
            ),
        }
    ]
    try:
        validated_rich_rows = _validated_rich_rows(rich_rows)
        if validated_rich_rows is None:
            return None
        jobs = _extract_rich_rows_static(
            html,
            url,
            validated_rich_rows,
            re.compile(url_filter),
            allow_empty=True,
            url_canonicalizer=(
                None
                if canonical_path is None
                else lambda job_url: _canonicalize_prospective_job_url(
                    job_url,
                    url,
                    canonical_path,
                )
            ),
        )
        if jobs and canonical_path is None:
            return None
        _validate_explicit_empty_states(
            html,
            _validated_empty_state_list(empty_states),
            {job.url for job in jobs},
            url,
        )
    except ValueError:
        return None

    config = {
        "prospective_board": medium_id,
        "urls": len(jobs),
        "url_filter": url_filter,
        "rich_rows": rich_rows,
        "empty_states": empty_states,
    }
    if canonical_path is not None:
        config["prospective_canonical_path"] = canonical_path
    return config


def _rexx_probe_config(html: str, url: str) -> dict | None:
    """Return a clean DOM preset for Rexx Systems hosted talent portals.

    Modern Rexx boards use human-readable detail URLs ending in
    ``-j<ID>.html``. Legacy Portal7 tenants use ``job-offer.html?yid=<ID>``
    or localized equivalents such as ``stellenangebot.html?yid=<ID>`` and
    append a short-lived ``sid``. Their navigation also contains a prominent
    ``jobalert-<lang>.html`` link, which the generic job-keyword heuristic
    mistakes for a posting. Detecting the provider marker, applying its stable
    detail pattern, and removing the session token keeps probes complete and
    makes stored URLs independently fetchable by detail scrapers.
    """

    parser = _LinkExtractor()
    parser.feed(html)
    if not any(
        (urlparse(urljoin(url, href)).hostname or "").casefold() in _REXX_PROVIDER_HOSTS
        for href in parser.hrefs
    ):
        return None

    url_filter = _rexx_url_filter(url)
    if url_filter is None:
        return None
    matcher = _build_url_matcher(url_filter)
    urls = _extract_links_static(html, url, matcher)
    return {
        "urls": len(urls),
        "url_filter": url_filter,
        "url_transform": dict(_REXX_SESSION_TRANSFORM),
    }


_TALENTLINK_HOST_SUFFIX = ".tal.net"
_TALENTLINK_BOARD_PATH = re.compile(
    r"/candidate/jobboard/vacancy/\d+(?:/adv)?/?$",
)
_TALENTLINK_EMPTY_MARKER = re.compile(
    r"\bid=[\"']no_results_message[\"']",
    re.IGNORECASE,
)


def _talentlink_url_filter(url: str) -> str | None:
    """Build a same-origin opportunity filter for a TalentLink board."""
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return rf"^{re.escape(origin)}/[^?#]*/opp/[^?#]+(?:[?#].*)?$"


def _talentlink_probe_config(html: str, url: str) -> dict | None:
    """Return a stable DOM preset for Oleeo/TalentLink vacancy boards.

    TalentLink injects a per-render ``xf-<token>`` path segment and its
    generic link heuristic therefore sees the board switcher, talent bank,
    and the listing page itself as vacancies. Real opportunity links have a
    stable ``/opp/`` segment. Empty boards render the same first-party page
    with ``#no_results_message``, so the provider and route identify a
    healthy zero-job board without relying on noisy link counts.
    """

    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    is_talentlink_host = host == "tal.net" or host.endswith(_TALENTLINK_HOST_SUFFIX)
    if not is_talentlink_host or not _TALENTLINK_BOARD_PATH.search(parsed.path):
        return None

    # Provider markers prevent an unrelated page on the shared host from
    # being accepted solely because its path resembles a vacancy board.
    if "WCN.global_config" not in html or "candidate/jobboard/vacancy/" not in html:
        return None

    url_filter = _talentlink_url_filter(url)
    if url_filter is None:
        return None
    matcher = _build_url_matcher(url_filter)
    urls = _extract_links_static(html, url, matcher)
    if not urls and not _TALENTLINK_EMPTY_MARKER.search(html):
        # A provider shell without either opportunities or the explicit empty
        # marker may be a partial/error response. Let the generic probe treat
        # it conservatively instead of blessing a destructive empty cycle.
        return None
    return {
        "urls": len(urls),
        "url_filter": url_filter,
    }


def _jposting_probe_config(html: str, url: str) -> dict | None:
    """Return a stable DOM preset for Japan Job Posting listing pages.

    JPosting uses query-string detail links and legacy EUC-JP HTML. Empty
    boards contain only a ``#pagetop`` self-link, which the generic keyword
    heuristic previously misclassified as one live job. The first-party host
    and route are sufficient provider identity, and returning ``urls=0`` is
    intentional: JPosting renders an explicit authoritative empty listing.
    """

    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if not host.endswith(_JPOSTING_HOST_SUFFIX) or not parsed.path.endswith("/u/job.phtml"):
        return None
    if not html.strip():
        return None
    matcher = _build_url_matcher(_JPOSTING_JOB_FILTER)
    urls = _extract_links_static(html, url, matcher)
    return {
        "urls": len(urls),
        "url_filter": _JPOSTING_JOB_FILTER,
        "encoding": "euc_jp",
    }


def _kontact_probe_config(html: str, url: str) -> dict | None:
    """Return the complete DOM config for a KontactIntelligence board.

    These physician boards expose the title, location, and complete description
    in strict server-rendered rows and use a stable ``?pg=N`` contract. Detail
    routes are not consistently fetchable, so retain the authoritative listing
    fields instead of scheduling one request per job.
    """

    if _KONTACT_MARKER not in html.casefold():
        return None

    matcher = _build_url_matcher(_KONTACT_URL_FILTER)
    rich_rows = dict(_KONTACT_RICH_ROWS)
    try:
        config = _validated_rich_rows(rich_rows)
        if config is None:
            return None
        jobs = _extract_rich_rows_static(html, url, config, matcher)
    except ValueError:
        return None
    return {
        "urls": len(jobs),
        "url_filter": _KONTACT_URL_FILTER,
        "rich_rows": rich_rows,
        "pagination": {
            "param_name": "pg",
            "max_pages": 1_000,
        },
    }


def _talentsoft_probe_config(html: str, url: str) -> dict | None:
    """Return the complete static-listing config for Cegid Talentsoft.

    Talentsoft renders fifty authoritative detail links per page and exposes
    the remaining pages through a regular ``page=N`` query parameter. Its RSS
    endpoint is intentionally capped to the newest twenty vacancies, so it
    cannot be used for gone detection on larger boards.
    """

    if not all(marker in html for marker in _TALENTSOFT_MARKERS):
        return None
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
    ):
        return None
    url_filter = rf"^https://{re.escape(parsed.netloc)}{_TALENTSOFT_PATH_FILTER}"
    matcher = _build_url_matcher(url_filter)
    urls = _extract_links_static(html, url, matcher)
    if not urls:
        return None
    pagination = {
        "param_name": "page",
        "max_pages": 1_000,
    }
    tree = LexborHTMLParser(html)
    title = tree.css_first("title")
    title_text = title.text(strip=True) if title is not None else ""
    has_primary_facets = bool(
        _extract_links_static(html, url, link_selector=_TALENTSOFT_PARTITION_SELECTOR)
    )
    has_fallback_facets = bool(
        _extract_links_static(
            html,
            url,
            link_selector=_TALENTSOFT_PARTITION_FALLBACK_SELECTOR,
        )
    )
    if (
        has_primary_facets
        and has_fallback_facets
        and re.search(_TALENTSOFT_PARTITION_COUNT_REGEX, title_text, re.IGNORECASE)
    ):
        pagination.update(
            {
                "partition_selector": _TALENTSOFT_PARTITION_SELECTOR,
                "partition_fallback_selector": _TALENTSOFT_PARTITION_FALLBACK_SELECTOR,
                "partition_count_regex": _TALENTSOFT_PARTITION_COUNT_REGEX,
                "partition_result_limit": 1_000,
                "partition_validate_total": True,
                "partition_drop_params": ["changefacet"],
                "partition_stateless": True,
            }
        )

    return {
        "urls": len(urls),
        "url_filter": url_filter,
        "pagination": pagination,
    }


def _is_linkedin_job_url(url: str) -> bool:
    """Return whether *url* is a public LinkedIn job-detail link."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and parsed.path.startswith(
        "/jobs/view/"
    )


def _matches_default_job_url(url: str) -> bool:
    """Match job keywords outside the hostname.

    Career portals commonly live on ``careers.*`` or ``jobs.*`` hosts.  If
    the hostname participates in the fallback keyword check, every link on
    those sites looks job-like, including ``#`` placeholders, login links,
    filters, and application actions.  Restrict the heuristic to the URL
    components controlled by each link while keeping explicit
    ``url_filter`` configurations unchanged.
    """

    parsed = urlparse(url)
    candidate = f"{parsed.path}?{parsed.query}#{parsed.fragment}".casefold()
    return any(keyword in candidate for keyword in _JOB_KEYWORDS)


_SITEGROUND_CHALLENGE_PATHS = (
    "/.well-known/captcha",
    "/.well-known/sgcaptcha",
)

_CLOUDFLARE_CHALLENGE_PATH = "/cdn-cgi/challenge-platform/"
_CLOUDFLARE_CHALLENGE_TEXTS = (
    "enable javascript and cookies",
    "sorry, you have been blocked",
)
_VERIFICATION_CHALLENGE_TEXTS = (
    # Generic interstitial used by vacantescmr.mx. It is served as HTTP 200
    # with no listing links, so treating it as a healthy empty board would
    # tombstone every previously discovered posting.
    "please wait while your request is being verified",
)
_INCAPSULA_INTERSTITIAL_MARKERS = (
    'id="main-iframe"',
    "/_incapsula_resource?cwudnsai=",
)
_RADWARE_CHALLENGE_MARKERS = (
    "validate.perfdrive.com",
    "<title>radware captcha page",
    "botmanager_support@radware.com",
    "captcha.perfdrive.com/captcha-public/",
)
_BNI_VALIDATION_MARKERS = (
    "<title>validation request</title>",
    "user validation required to continue",
    'action="/captcha_resp"',
)
_LIEPIN_CHALLENGE_MARKERS = (
    "safe.liepin.com/",
    "captchapage_ip_pc",
)


class BotChallengeError(RuntimeError):
    """The board returned an anti-bot challenge instead of job listings.

    Returning an empty URL set for a challenge page records a healthy crawl
    and can tombstone every previously known posting.  Raising keeps the
    cycle on the normal failure/retry path until the configured proxy or
    origin recovers.
    """

    # ``shared.browser`` cannot import this module without creating a cycle.
    # The attribute is a small exception protocol that lets proxy-backed
    # browser sessions quarantine a slot when a target returns an HTTP-200
    # challenge body instead of a 403/429 response.
    proxy_failure_reason = "origin_block"


def _raise_if_bot_challenge(url: str, html: str) -> None:
    haystack = f"{url}\n{html}".lower()
    is_siteground = any(path in haystack for path in _SITEGROUND_CHALLENGE_PATHS)
    is_cloudflare = "<title>just a moment" in haystack or (
        _CLOUDFLARE_CHALLENGE_PATH in haystack
        and any(text in haystack for text in _CLOUDFLARE_CHALLENGE_TEXTS)
    )
    is_verification_interstitial = any(text in haystack for text in _VERIFICATION_CHALLENGE_TEXTS)
    # Imperva/Incapsula can return a full-page HTTP-200 interstitial whose
    # only body content is an iframe pointing at ``/_Incapsula_Resource``.
    # Do not match the ordinary Incapsula sensor script used by legitimate
    # pages (for example PeopleStrong); require both full-page markers.
    is_incapsula_interstitial = all(
        marker in haystack for marker in _INCAPSULA_INTERSTITIAL_MARKERS
    )
    is_radware = any(marker in haystack for marker in _RADWARE_CHALLENGE_MARKERS)
    # Barracuda/BNI can serve a CAPTCHA form as HTTP 200. Require the complete
    # form signature so an ordinary page mentioning validation or CAPTCHA does
    # not become a false positive.
    is_bni_validation = all(marker in haystack for marker in _BNI_VALIDATION_MARKERS)
    # Liepin redirects both listing and detail requests to a HTTP-200 safety
    # centre page when it blocks the current egress IP. Treat that response as
    # transient instead of accepting an empty board or scraping the challenge
    # title as job content.
    is_liepin = all(marker in haystack for marker in _LIEPIN_CHALLENGE_MARKERS)
    if (
        is_siteground
        or is_cloudflare
        or is_verification_interstitial
        or is_incapsula_interstitial
        or is_radware
        or is_bni_validation
        or is_liepin
    ):
        raise BotChallengeError(
            f"bot challenge detected for {url}; configure or verify proxy transport"
        )


def _build_url_matcher(url_filter) -> re.Pattern | None:
    """Compile *url_filter* config into a regex, or ``None`` to use keywords."""
    if not url_filter:
        return None
    if isinstance(url_filter, str):
        return re.compile(url_filter)
    include = url_filter.get("include")
    return re.compile(include) if include else None


def _build_url_identity_transform(url_transform) -> tuple[re.Pattern, str] | None:
    """Compile a URL rewrite for transformation-aware pagination dedupe.

    The dispatcher still performs the actual rewrite after discovery. During
    pagination we only use the eventual URL as a stable identity so tracking
    parameters cannot make one posting look new on every page.
    """
    if not isinstance(url_transform, dict):
        return None
    find = url_transform.get("find")
    if not isinstance(find, str) or not find:
        return None
    replace = url_transform.get("replace", "")
    if not isinstance(replace, str):
        return None
    try:
        return re.compile(find), replace
    except re.error as exc:
        log.warning("monitor.url_transform_invalid", error=str(exc))
        return None


def _url_identity(url: str, transform: tuple[re.Pattern, str] | None) -> str:
    if transform is None:
        return url
    pattern, replace = transform
    return pattern.sub(replace, url)


def _dedupe_by_identity(
    urls: set[str],
    transform: tuple[re.Pattern, str] | None,
) -> tuple[set[str], set[str]]:
    """Keep one raw representative for each eventual transformed URL."""
    representatives: set[str] = set()
    identities: set[str] = set()
    for url in sorted(urls):
        identity = _url_identity(url, transform)
        if identity in identities:
            continue
        representatives.add(url)
        identities.add(identity)
    return representatives, identities


# ---------------------------------------------------------------------------
# Static link extraction (no browser)
# ---------------------------------------------------------------------------


class _LinkExtractor(HTMLParser):
    """Extract href values from ``<a>`` tags."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            for key, value in attrs:
                if key == "href" and value:
                    self.hrefs.append(value)


def _extract_links_static(
    html: str,
    base_url: str,
    url_matcher: re.Pattern | None = None,
    link_selector: str | None = None,
) -> set[str]:
    """Parse ``<a href>`` links from raw HTML and filter for job URLs.

    When *url_matcher* is provided it is used instead of the default keyword
    filter, allowing non-English career pages to work. When *link_selector* is
    provided, only matching anchors are considered and they are treated as job
    links unless *url_matcher* narrows them further.
    """
    urls, _ = _extract_links_static_inventory(html, base_url, url_matcher, link_selector)
    return urls


def _extract_links_static_inventory(
    html: str,
    base_url: str,
    url_matcher: re.Pattern | None = None,
    link_selector: str | None = None,
) -> tuple[set[str], int]:
    """Return accepted URLs and the pre-deduplication matching-link count."""
    if link_selector is not None:
        tree = LexborHTMLParser(html)
        hrefs = [node.attributes.get("href") for node in tree.css(link_selector)]
    else:
        parser = _LinkExtractor()
        parser.feed(html)
        hrefs = parser.hrefs

    accepted: list[str] = []
    for href in hrefs:
        if not href:
            continue
        absolute = urljoin(base_url, href)
        if not absolute.startswith("http"):
            continue
        if url_matcher is not None:
            if url_matcher.search(absolute):
                accepted.append(absolute)
        elif link_selector is not None or _matches_default_job_url(absolute):
            accepted.append(absolute)
    return set(accepted), len(accepted)


def _extract_onclick_links_static(
    html: str,
    base_url: str,
    selector: str,
    url_matcher: re.Pattern | None = None,
) -> set[str]:
    """Extract fail-closed ``window.location`` URLs from selected elements.

    Some server-rendered job tables make the entire row clickable without
    emitting an anchor.  The selector is explicit and every matched row must
    use the bounded assignment shape below; drift fails the cycle instead of
    silently returning a partial inventory.  Inline targets are restricted to
    the listing origin because they are executable page content, not ordinary
    outbound links.
    """
    tree = LexborHTMLParser(html)
    urls: set[str] = set()
    for node in select_css(tree, selector):
        raw = node.attributes.get("onclick")
        if not raw:
            raise ValueError("DOM monitor onclick_selector matched a row without onclick")
        match = _ONCLICK_LOCATION_RE.fullmatch(html_unescape(raw))
        if match is None:
            raise ValueError("DOM monitor onclick_selector matched an unsupported action")
        absolute = urljoin(base_url, html_unescape(match.group("url")))
        parsed = urlsplit(absolute)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("DOM monitor onclick_selector produced an invalid URL")
        if not same_origin(absolute, base_url):
            raise ValueError("DOM monitor onclick_selector produced a cross-origin URL")
        if url_matcher is not None and url_matcher.search(absolute) is None:
            raise ValueError("DOM monitor onclick_selector URL failed url_filter")
        if absolute in urls:
            raise ValueError("DOM monitor onclick_selector produced duplicate URLs")
        urls.add(absolute)
    return urls


def _validated_script_json_links(value: object) -> _ScriptJsonLinksConfig | None:
    """Validate rich or URL-only discovery from one inline JSON array."""
    if value is None:
        return None
    required_keys = {"url_field", "url_template"}
    allowed_keys = required_keys | {
        "variable",
        "function",
        "argument_index",
        "title_field",
        "locations_field",
        "html_unescape",
    }
    if (
        not isinstance(value, dict)
        or not required_keys.issubset(value)
        or not set(value).issubset(allowed_keys)
    ):
        raise ValueError(
            "DOM monitor script_json_links requires url_field and url_template plus exactly "
            "one variable or function/argument_index source"
        )

    variable = value.get("variable")
    function = value.get("function")
    argument_index = value.get("argument_index")
    uses_variable = variable is not None
    uses_function = function is not None or argument_index is not None
    if uses_variable == uses_function:
        raise ValueError(
            "DOM monitor script_json_links requires exactly one variable or "
            "function/argument_index source"
        )
    if uses_variable:
        if (
            not isinstance(variable, str)
            or len(variable) > _MAX_SCRIPT_JSON_NAME_LENGTH
            or _SCRIPT_JSON_NAME_RE.fullmatch(variable) is None
        ):
            raise ValueError("DOM monitor script_json_links.variable must be a JS identifier")
        function = None
        argument_index = None
    else:
        if (
            not isinstance(function, str)
            or len(function) > _MAX_SCRIPT_JSON_NAME_LENGTH
            or _SCRIPT_JSON_NAME_RE.fullmatch(function) is None
        ):
            raise ValueError("DOM monitor script_json_links.function must be a JS identifier")
        if (
            not isinstance(argument_index, int)
            or isinstance(argument_index, bool)
            or not 0 <= argument_index <= 15
        ):
            raise ValueError(
                "DOM monitor script_json_links.argument_index must be an integer from 0 to 15"
            )

    url_field = value.get("url_field")
    if (
        not isinstance(url_field, str)
        or not url_field
        or len(url_field) > _MAX_SCRIPT_JSON_FIELD_LENGTH
        or "\x00" in url_field
    ):
        raise ValueError("DOM monitor script_json_links.url_field must be a bounded field name")

    url_template = value.get("url_template")
    if (
        not isinstance(url_template, str)
        or len(url_template) > _MAX_SCRIPT_JSON_TEMPLATE_LENGTH
        or url_template.count("{value}") != 1
        or "\x00" in url_template
    ):
        raise ValueError(
            "DOM monitor script_json_links.url_template must contain one {value} placeholder"
        )
    if url_template != "{value}":
        parsed_template = urlsplit(url_template.replace("{value}", "placeholder"))
        if parsed_template.scheme not in {"http", "https"} or not parsed_template.netloc:
            raise ValueError(
                "DOM monitor script_json_links.url_template must be an absolute HTTP URL or "
                "the direct {value} placeholder"
            )

    rich_fields: list[str | None] = []
    for name in ("title_field", "locations_field"):
        field = value.get(name)
        if field is not None and (
            not isinstance(field, str)
            or not field
            or len(field) > _MAX_SCRIPT_JSON_FIELD_LENGTH
            or "\x00" in field
        ):
            raise ValueError(f"DOM monitor script_json_links.{name} must be a bounded field name")
        rich_fields.append(field)
    if (rich_fields[0] is None) != (rich_fields[1] is None):
        raise ValueError(
            "DOM monitor script_json_links title_field and locations_field must be "
            "configured together"
        )

    decode_html_entities = value.get("html_unescape", False)
    if not isinstance(decode_html_entities, bool):
        raise ValueError("DOM monitor script_json_links.html_unescape must be a boolean")

    return _ScriptJsonLinksConfig(
        variable=variable if isinstance(variable, str) else None,
        function=function if isinstance(function, str) else None,
        argument_index=argument_index if isinstance(argument_index, int) else None,
        url_field=url_field,
        url_template=url_template,
        title_field=rich_fields[0],
        locations_field=rich_fields[1],
        html_unescape=decode_html_entities,
    )


def _script_call_argument_text(html: str, function: str, argument_index: int) -> str:
    """Return one bounded function-call argument without evaluating JavaScript."""
    call = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(function)}\s*\(")
    matches = list(call.finditer(html))
    if len(matches) != 1:
        raise ValueError("DOM monitor script_json_links expected exactly one function call")

    cursor = matches[0].end()
    current_argument = 0
    stack: list[str] = []
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    pairs = {")": "(", "]": "[", "}": "{"}

    while cursor < len(html):
        char = html[cursor]
        next_char = html[cursor + 1] if cursor + 1 < len(html) else ""
        if line_comment:
            if char in "\r\n":
                line_comment = False
            cursor += 1
            continue
        if block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                cursor += 2
            else:
                cursor += 1
            continue
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            cursor += 1
            continue
        if char == "/" and next_char == "/":
            line_comment = True
            cursor += 2
            continue
        if char == "/" and next_char == "*":
            block_comment = True
            cursor += 2
            continue
        if current_argument == argument_index:
            if char.isspace():
                cursor += 1
                continue
            return html[cursor:]
        if char in {'"', "'", "`"}:
            quote = char
            cursor += 1
            continue
        if char in "[{(":
            stack.append(char)
            cursor += 1
            continue
        if char in "]}":
            if not stack or stack.pop() != pairs[char]:
                raise ValueError("DOM monitor script_json_links function call is malformed")
            cursor += 1
            continue
        if char == ")":
            if stack:
                if stack.pop() != "(":
                    raise ValueError("DOM monitor script_json_links function call is malformed")
                cursor += 1
                continue
            raise ValueError(
                "DOM monitor script_json_links function call omitted its configured argument"
            )
        if char == "," and not stack:
            current_argument += 1
            cursor += 1
            continue
        cursor += 1

    raise ValueError("DOM monitor script_json_links function call is unterminated")


def _script_json_payload_text(html: str, config: _ScriptJsonLinksConfig) -> str:
    if config.html_unescape:
        # Some server-rendered boards keep their authoritative JSON array in
        # an HTML attribute (for example Alpine's ``x-data``). Decode entities
        # before locating the configured assignment/function call, without
        # evaluating any provider JavaScript.
        html = html_unescape(html)
    if config.variable is not None:
        assignment = re.compile(rf"(?:const|let|var)\s+{re.escape(config.variable)}\s*=\s*")
        matches = list(assignment.finditer(html))
        if len(matches) != 1:
            raise ValueError(
                "DOM monitor script_json_links expected exactly one variable assignment"
            )
        return html[matches[0].end() :].lstrip()
    assert config.function is not None and config.argument_index is not None
    return _script_call_argument_text(html, config.function, config.argument_index)


def _extract_script_json_links(
    html: str,
    board_url: str,
    config: _ScriptJsonLinksConfig,
    url_matcher: re.Pattern | None,
) -> set[str] | list[DiscoveredJob]:
    """Extract canonical jobs from an authoritative inline JSON array.

    The configured assignment or function call must occur exactly once and every
    array item must produce one unique, same-origin URL. Any provider drift
    therefore fails the monitor cycle instead of publishing a partial inventory.
    """
    payload_text = _script_json_payload_text(html, config)
    try:
        payload, _ = json.JSONDecoder().raw_decode(payload_text)
    except json.JSONDecodeError as exc:
        raise ValueError("DOM monitor script_json_links payload is not valid JSON") from exc
    if not isinstance(payload, list):
        raise ValueError("DOM monitor script_json_links payload must contain a JSON array")
    if len(payload) > MAX_URLS:
        raise ValueError("DOM monitor script_json_links array exceeds the URL cap")

    urls: set[str] = set()
    jobs: list[DiscoveredJob] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(f"DOM monitor script_json_links item {index} must be a JSON object")
        value = item.get(config.url_field)
        if (
            not isinstance(value, str)
            or not value
            or len(value) > _MAX_SCRIPT_JSON_VALUE_LENGTH
            or "\x00" in value
        ):
            raise ValueError(f"DOM monitor script_json_links item {index} omitted its URL field")
        url = config.url_template.replace("{value}", value)
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"DOM monitor script_json_links item {index} produced an invalid URL")
        if not same_origin(url, board_url):
            raise ValueError(
                f"DOM monitor script_json_links item {index} produced a cross-origin URL"
            )
        if url_matcher is not None and url_matcher.search(url) is None:
            raise ValueError(f"DOM monitor script_json_links item {index} failed the URL filter")
        if url in urls:
            raise ValueError("DOM monitor script_json_links produced duplicate URLs")
        urls.add(url)

        title: str | None = None
        if config.title_field is not None:
            raw_title = item.get(config.title_field)
            if (
                not isinstance(raw_title, str)
                or not raw_title.strip()
                or len(raw_title) > _MAX_SCRIPT_JSON_VALUE_LENGTH
                or "\x00" in raw_title
            ):
                raise ValueError(
                    f"DOM monitor script_json_links item {index} omitted its title field"
                )
            title = html_unescape(raw_title).strip()

        locations: list[str] | None = None
        if config.locations_field is not None:
            raw_locations = item.get(config.locations_field)
            if isinstance(raw_locations, str):
                raw_location_items = [raw_locations]
            elif isinstance(raw_locations, list) and 1 <= len(raw_locations) <= 32:
                raw_location_items = raw_locations
            else:
                raise ValueError(
                    f"DOM monitor script_json_links item {index} omitted its locations field"
                )
            locations = []
            for raw_location in raw_location_items:
                if (
                    not isinstance(raw_location, str)
                    or not raw_location.strip()
                    or len(raw_location) > _MAX_SCRIPT_JSON_VALUE_LENGTH
                    or "\x00" in raw_location
                ):
                    raise ValueError(
                        f"DOM monitor script_json_links item {index} has invalid location data"
                    )
                location = html_unescape(raw_location).strip()
                if location not in locations:
                    locations.append(location)

        if config.title_field is not None:
            jobs.append(DiscoveredJob(url=url, title=title, locations=locations))
    if config.title_field is not None:
        return jobs
    return urls


def _validate_link_selector(value: object) -> str | None:
    """Return a bounded valid CSS selector, or ``None`` when unset."""
    return _validate_css_selector(value, name="link_selector")


_ExplicitEmptyState = tuple[
    str,
    str | None,
    bool,
    str | None,
    re.Pattern[str] | None,
    str | None,
]

_InactiveDetailState = tuple[str, str]

_AdvertisedTotalConfig = tuple[str, re.Pattern[str]]


def _validated_advertised_total_config(value: object) -> _AdvertisedTotalConfig | None:
    """Validate an exact listing-total proof for static DOM discovery."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"selector", "regex"}:
        raise ValueError("DOM monitor advertised_total requires selector and regex")
    selector = _validate_css_selector(
        value.get("selector"),
        name="advertised_total.selector",
    )
    raw_regex = value.get("regex")
    if (
        selector is None
        or not isinstance(raw_regex, str)
        or not raw_regex
        or len(raw_regex) > 1_024
        or "\x00" in raw_regex
    ):
        raise ValueError(
            "DOM monitor advertised_total.regex must be a non-empty regex up to 1024 chars"
        )
    try:
        pattern = re.compile(raw_regex)
    except re.error as exc:
        raise ValueError("DOM monitor advertised_total.regex must be valid") from exc
    if pattern.groups != 1:
        raise ValueError(
            "DOM monitor advertised_total.regex must contain exactly one capture group"
        )
    return selector, pattern


def _validate_advertised_total(
    html: str,
    config: _AdvertisedTotalConfig,
    urls: set[str],
    board_url: str,
) -> int:
    """Require one consistent advertised total and exact discovered coverage."""
    selector, pattern = config
    totals: list[int] = []
    for node in LexborHTMLParser(html).css(selector):
        text = re.sub(r"\s+", " ", node.text(separator=" ", strip=True)).strip()
        match = pattern.fullmatch(text)
        if match is None:
            continue
        raw_total = match.group(1)
        if not raw_total.isdecimal():
            raise ValueError("DOM monitor advertised_total captured a non-decimal total")
        totals.append(int(raw_total))

    if not totals:
        raise ValueError("DOM monitor did not find its configured advertised total")
    if len(set(totals)) != 1:
        raise ValueError("DOM monitor found conflicting advertised totals")

    advertised = totals[0]
    discovered = len(_without_board_self_urls(urls, board_url))
    if discovered != advertised:
        raise ValueError(
            f"DOM monitor discovered {discovered} jobs but the listing advertised {advertised}"
        )
    return advertised


def _validated_empty_state_list(value: object) -> tuple[_ExplicitEmptyState, ...]:
    """Validate selector-specific explicit empty states."""
    if value is None:
        return ()
    if not isinstance(value, list) or not 1 <= len(value) <= 4:
        raise ValueError("DOM monitor empty_states must be a list of 1 to 4 mappings")

    states: list[_ExplicitEmptyState] = []
    for item in value:
        required_keys = {"selector"}
        text_keys = {"exact_text", "contains_text"}
        optional_keys = {
            "required_link_selector",
            "required_link_url_pattern",
            "forbidden_link_selector",
        }
        if (
            not isinstance(item, dict)
            or not required_keys.issubset(item)
            or len(text_keys & set(item)) != 1
            or not set(item).issubset(required_keys | text_keys | optional_keys)
        ):
            raise ValueError(
                "DOM monitor empty_states entries require selector and exactly one of "
                "exact_text or contains_text, with an "
                "optional required_link_selector and required_link_url_pattern pair, and an "
                "optional forbidden_link_selector"
            )
        selector = _validate_css_selector(item.get("selector"), name="empty_states.selector")
        text_key = next(iter(text_keys & set(item)))
        marker_text = item.get(text_key)
        if (
            selector is None
            or not isinstance(marker_text, str)
            or not marker_text.strip()
            or len(marker_text) > 256
            or "\x00" in marker_text
        ):
            raise ValueError(
                f"DOM monitor empty_states {text_key} must be non-empty text up to 256 chars"
            )
        required_link_selector_raw = item.get("required_link_selector")
        required_link_url_pattern_raw = item.get("required_link_url_pattern")
        if (required_link_selector_raw is None) != (required_link_url_pattern_raw is None):
            raise ValueError(
                "DOM monitor empty_states required_link_selector and "
                "required_link_url_pattern must be configured together"
            )
        required_link_selector = None
        required_link_url_pattern = None
        if required_link_selector_raw is not None:
            required_link_selector = _validate_css_selector(
                required_link_selector_raw,
                name="empty_states.required_link_selector",
            )
            if (
                not isinstance(required_link_url_pattern_raw, str)
                or not required_link_url_pattern_raw
                or len(required_link_url_pattern_raw) > 1_024
                or "\x00" in required_link_url_pattern_raw
            ):
                raise ValueError(
                    "DOM monitor empty_states required_link_url_pattern must be a non-empty "
                    "regex up to 1024 chars"
                )
            try:
                required_link_url_pattern = re.compile(required_link_url_pattern_raw)
            except re.error as exc:
                raise ValueError(
                    "DOM monitor empty_states required_link_url_pattern must be a valid regex"
                ) from exc
        forbidden_link_selector = _validate_css_selector(
            item.get("forbidden_link_selector"),
            name="empty_states.forbidden_link_selector",
        )
        states.append(
            (
                selector,
                marker_text.strip(),
                text_key == "exact_text",
                required_link_selector,
                required_link_url_pattern,
                forbidden_link_selector,
            )
        )
    return tuple(states)


def _validated_inactive_detail_states(value: object) -> tuple[_InactiveDetailState, ...]:
    """Validate exact detail-page markers that prove a linked role is inactive."""
    if value is None:
        return ()
    if not isinstance(value, list) or not 1 <= len(value) <= 4:
        raise ValueError("DOM monitor inactive_detail_states must be a list of 1 to 4 mappings")

    states: list[_InactiveDetailState] = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"selector", "exact_text"}:
            raise ValueError(
                "DOM monitor inactive_detail_states entries require selector and exact_text"
            )
        selector = _validate_css_selector(
            item.get("selector"),
            name="inactive_detail_states.selector",
        )
        exact_text = item.get("exact_text")
        if (
            selector is None
            or not isinstance(exact_text, str)
            or not exact_text.strip()
            or len(exact_text) > 512
            or "\x00" in exact_text
        ):
            raise ValueError(
                "DOM monitor inactive_detail_states exact_text must be non-empty text "
                "up to 512 chars"
            )
        states.append((selector, " ".join(exact_text.split())))
    return tuple(states)


def _validate_explicit_empty_states(
    html: str,
    empty_states: tuple[_ExplicitEmptyState, ...],
    urls: set[str],
    board_url: str,
) -> None:
    """Validate explicit zero evidence and reject contradictory linked states."""
    tree = LexborHTMLParser(html)

    def marker_matches(
        empty_selector: str,
        empty_text: str | None,
        exact_text: bool,
    ) -> bool:
        markers = tree.css(empty_selector)
        if not markers:
            return False
        expected_text = re.sub(r"\s+", " ", empty_text or "").strip()
        if empty_text is None:
            return True
        marker_texts = [
            re.sub(r"\s+", " ", marker.text(separator=" ", strip=True)).strip()
            for marker in markers
        ]
        if exact_text:
            return expected_text in marker_texts
        # Keep substring proofs tied to the first selected element so a broad
        # selector cannot succeed because a later, unrelated node contains the
        # expected phrase. This also preserves the legacy single-marker contract.
        return expected_text.casefold() in marker_texts[0].casefold()

    # A selector-specific state may declare links that contradict the marker.
    # Evaluate that invariant even when normal discovery found URLs; otherwise
    # the historical empty marker plus a newly linked vacancy bypasses the
    # empty-state check through the non-empty fast path.
    for (
        empty_selector,
        empty_text,
        exact_text,
        _required_link_selector,
        _required_link_url_pattern,
        forbidden_link_selector,
    ) in empty_states:
        if (
            forbidden_link_selector is not None
            and marker_matches(empty_selector, empty_text, exact_text)
            and tree.css_first(forbidden_link_selector)
        ):
            raise ValueError(
                "DOM monitor matched an explicit empty state with forbidden links present"
            )

    if _without_board_self_urls(urls, board_url):
        return

    for (
        empty_selector,
        empty_text,
        exact_text,
        required_link_selector,
        required_link_url_pattern,
        _forbidden_link_selector,
    ) in empty_states:
        if not marker_matches(empty_selector, empty_text, exact_text):
            continue
        if required_link_selector is None:
            return
        assert required_link_url_pattern is not None
        required_links = tree.css(required_link_selector)
        if not required_links:
            continue
        if all(
            (href := link.attributes.get("href"))
            and required_link_url_pattern.fullmatch(urljoin(board_url, href))
            for link in required_links
        ):
            return
    raise ValueError(
        "DOM monitor found no job links and did not match the configured explicit empty state"
    )


def _validate_explicit_empty_state(
    html: str,
    empty_selector: str,
    empty_text: str | None,
    urls: set[str],
    board_url: str,
) -> None:
    """Validate the legacy single-selector empty-state configuration."""
    _validate_explicit_empty_states(
        html,
        ((empty_selector, empty_text, False, None, None, None),),
        urls,
        board_url,
    )


def _without_board_self_urls(urls: set[str], board_url: str) -> set[str]:
    """Remove listing-page self links, including fragment-only anchors."""
    normalized_board = board_url.rstrip("/")

    def without_fragment(url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, "")).rstrip("/")

    return {url for url in urls if without_fragment(url) != normalized_board}


def _validate_css_selector(
    value: object, *, name: str, native_own_text: bool = False
) -> str | None:
    """Return one bounded CSS selector with a field-specific error."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise ValueError(f"DOM monitor {name} must be a CSS selector up to 256 chars")
    selector = value.strip()
    try:
        tree = LexborHTMLParser("<a href='/job'>job</a>")
        if native_own_text:
            select_css(tree, selector)
        else:
            tree.css(selector)
    except SelectolaxError as exc:
        raise ValueError(f"DOM monitor {name} is invalid: {selector!r}") from exc
    return selector


@dataclass(frozen=True, slots=True)
class _OracleAdfJobIdsConfig:
    max_items: int
    max_scan: int


@dataclass(frozen=True, slots=True)
class _TitleMatchedUrlScanConfig:
    listing_title_selector: str
    detail_title_selector: str
    url_template: str
    start: int
    max_scan: int


def _validated_oracle_adf_job_ids(value: object) -> _OracleAdfJobIdsConfig | None:
    """Validate the narrow Oracle ADF list-to-detail identity bridge."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"max_items", "max_scan"}:
        raise ValueError("DOM monitor oracle_adf_job_ids must contain only max_items and max_scan")

    max_items = value.get("max_items", 100)
    if (
        not isinstance(max_items, int)
        or isinstance(max_items, bool)
        or not 1 <= max_items <= _MAX_ORACLE_ADF_JOB_IDS
    ):
        raise ValueError(
            "DOM monitor oracle_adf_job_ids.max_items must be an integer from "
            f"1 to {_MAX_ORACLE_ADF_JOB_IDS}"
        )
    max_scan = value.get("max_scan", max_items * 10)
    if (
        not isinstance(max_scan, int)
        or isinstance(max_scan, bool)
        or not max_items <= max_scan <= _MAX_ORACLE_ADF_ID_SCAN
    ):
        raise ValueError(
            "DOM monitor oracle_adf_job_ids.max_scan must be an integer between "
            f"max_items and {_MAX_ORACLE_ADF_ID_SCAN}"
        )
    return _OracleAdfJobIdsConfig(max_items=max_items, max_scan=max_scan)


def _validated_title_matched_url_scan(value: object) -> _TitleMatchedUrlScanConfig | None:
    """Validate a bounded list-title to numbered-detail scan."""
    if value is None:
        return None
    allowed = {
        "listing_title_selector",
        "detail_title_selector",
        "url_template",
        "start",
        "max_scan",
    }
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(
            "DOM monitor title_matched_url_scan must contain only listing_title_selector, "
            "detail_title_selector, url_template, start, and max_scan"
        )
    listing_title_selector = _validate_css_selector(
        value.get("listing_title_selector"),
        name="title_matched_url_scan.listing_title_selector",
    )
    detail_title_selector = _validate_css_selector(
        value.get("detail_title_selector"),
        name="title_matched_url_scan.detail_title_selector",
    )
    if listing_title_selector is None or detail_title_selector is None:
        raise ValueError(
            "DOM monitor title_matched_url_scan requires listing_title_selector and "
            "detail_title_selector"
        )

    url_template = value.get("url_template")
    if (
        not isinstance(url_template, str)
        or len(url_template) > _MAX_SCRIPT_JSON_TEMPLATE_LENGTH
        or url_template.count("{index}") != 1
        or "\x00" in url_template
    ):
        raise ValueError(
            "DOM monitor title_matched_url_scan.url_template must contain one {index} placeholder"
        )
    start = value.get("start", 1)
    max_scan = value.get("max_scan", 20)
    for name, number in (("start", start), ("max_scan", max_scan)):
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ValueError(
                f"DOM monitor title_matched_url_scan.{name} must be a positive integer"
            )
    if max_scan > _MAX_TITLE_MATCHED_URL_SCAN:
        raise ValueError(
            "DOM monitor title_matched_url_scan.max_scan must be at most "
            f"{_MAX_TITLE_MATCHED_URL_SCAN}"
        )
    sample_url = url_template.replace("{index}", str(start))
    parsed = urlparse(sample_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            "DOM monitor title_matched_url_scan.url_template must produce an absolute HTTP URL"
        )
    return _TitleMatchedUrlScanConfig(
        listing_title_selector=listing_title_selector,
        detail_title_selector=detail_title_selector,
        url_template=url_template,
        start=start,
        max_scan=max_scan,
    )


_RichRowsConfig = tuple[
    str,
    str | None,
    str,
    str | None,
    str | None,
    str | None,
    tuple[str, ...],
    str,
    str,
    tuple[re.Pattern[str] | None, ...],
    tuple[tuple[str, str], ...],
    bool,
    tuple[str, str | None] | None,
    tuple[str, str | None] | None,
    frozenset[str],
    frozenset[str],
    str | None,
    re.Pattern[str] | None,
    str | None,
    re.Pattern[str] | None,
    str | None,
    tuple[str, ...],
    tuple[tuple[str, str], ...],
    str,
]


def _validated_rich_rows_boundary(value: object, *, name: str) -> tuple[str, str | None] | None:
    """Validate one authoritative DOM boundary for static rich rows."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"selector", "text"}:
        raise ValueError(f"DOM monitor rich_rows.{name} must contain selector and optional text")
    selector = _validate_css_selector(value.get("selector"), name=f"rich_rows.{name}.selector")
    if selector is None:
        raise ValueError(f"DOM monitor rich_rows.{name} requires selector")
    marker_text = value.get("text")
    if marker_text is not None and (
        not isinstance(marker_text, str)
        or not marker_text.strip()
        or len(marker_text) > 512
        or "\x00" in marker_text
    ):
        raise ValueError(f"DOM monitor rich_rows.{name}.text must be non-empty bounded text")
    return selector, " ".join(marker_text.split()) if marker_text is not None else None


def _validated_rich_rows_urls(
    value: object,
    *,
    name: str,
    allow_empty: bool,
) -> frozenset[str]:
    """Validate one bounded exact-URL side of a rich-row lifecycle partition."""
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ValueError(f"DOM monitor rich_rows.{name} must be a bounded URL list")
    if len(value) > _MAX_RICH_ROWS_LIFECYCLE_URLS:
        raise ValueError(f"DOM monitor rich_rows.{name} must be a bounded URL list")
    urls: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) > 2_048 or "\x00" in item:
            raise ValueError(f"DOM monitor rich_rows.{name} must contain absolute HTTP URLs")
        parsed = urlparse(item)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                f"DOM monitor rich_rows.{name} must contain undecorated absolute HTTP URLs"
            )
        urls.append(item)
    if len(urls) != len(set(urls)):
        raise ValueError(f"DOM monitor rich_rows.{name} must not contain duplicate URLs")
    return frozenset(urls)


def _validated_rich_rows(value: object) -> _RichRowsConfig | None:
    """Validate optional static listing-row extraction config."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {
        "row_selector",
        "link_selector",
        "link_attr",
        "url_template",
        "title_selector",
        "total_selector",
        "location_selectors",
        "location_selector_mode",
        "location_separator",
        "location_value_patterns",
        "metadata_selectors",
        "allow_missing_locations",
        "section_start",
        "section_end",
        "active_urls",
        "inactive_urls",
        "row_required_selector",
        "row_text_pattern",
        "description_selector",
        "description_next_selector",
        "default_locations",
        "title_regex",
        "title_replacements",
        "duplicate_url_policy",
    }:
        raise ValueError("DOM monitor rich_rows must be a bounded mapping")
    row_selector = _validate_css_selector(value.get("row_selector"), name="rich_rows.row_selector")
    link_selector = _validate_css_selector(
        value.get("link_selector"), name="rich_rows.link_selector"
    )
    link_attr = value.get("link_attr", "href")
    if (
        not isinstance(link_attr, str)
        or not link_attr.strip()
        or len(link_attr) > 64
        or not re.fullmatch(r"[A-Za-z_:][-A-Za-z0-9_:.]*", link_attr.strip())
    ):
        raise ValueError("DOM monitor rich_rows.link_attr must be a valid attribute name")
    link_attr = link_attr.strip()
    url_template = value.get("url_template")
    if url_template is not None:
        if (
            not isinstance(url_template, str)
            or len(url_template) > _MAX_SCRIPT_JSON_TEMPLATE_LENGTH
            or url_template.count("{value}") != 1
            or "\x00" in url_template
        ):
            raise ValueError(
                "DOM monitor rich_rows.url_template must contain one {value} placeholder"
            )
        parsed_template = urlsplit(url_template.replace("{value}", "placeholder"))
        if parsed_template.scheme not in {"http", "https"} or not parsed_template.netloc:
            raise ValueError("DOM monitor rich_rows.url_template must produce an absolute HTTP URL")
    title_selector = _validate_css_selector(
        value.get("title_selector"), name="rich_rows.title_selector"
    )
    total_selector = _validate_css_selector(
        value.get("total_selector"), name="rich_rows.total_selector"
    )
    if row_selector is None:
        raise ValueError("DOM monitor rich_rows requires row_selector")
    locations = value.get("location_selectors")
    if locations is None:
        locations = []
    if (
        not isinstance(locations, list)
        or len(locations) > 4
        or not all(isinstance(selector, str) and selector.strip() for selector in locations)
    ):
        raise ValueError("DOM monitor rich_rows.location_selectors must be a bounded list")
    location_selectors = tuple(
        _validate_css_selector(selector, name="rich_rows.location_selectors") or ""
        for selector in locations
    )
    location_selector_mode = value.get("location_selector_mode", "all")
    if location_selector_mode not in {"all", "first"}:
        raise ValueError("DOM monitor rich_rows.location_selector_mode must be 'all' or 'first'")
    location_separator = value.get("location_separator", " ")
    if location_separator not in {" ", ";"}:
        raise ValueError("DOM monitor rich_rows.location_separator must be a space or semicolon")
    location_value_patterns_raw = value.get("location_value_patterns")
    if location_value_patterns_raw is None:
        location_value_patterns = (None,) * len(location_selectors)
    else:
        if (
            not isinstance(location_value_patterns_raw, list)
            or len(location_value_patterns_raw) != len(location_selectors)
            or any(
                item is not None
                and (not isinstance(item, str) or not item or len(item) > 1_024 or "\x00" in item)
                for item in location_value_patterns_raw
            )
        ):
            raise ValueError(
                "DOM monitor rich_rows.location_value_patterns must match "
                "location_selectors and contain bounded regexes or null"
            )
        try:
            location_value_patterns = tuple(
                re.compile(item) if item is not None else None
                for item in location_value_patterns_raw
            )
        except re.error as exc:
            raise ValueError(
                "DOM monitor rich_rows.location_value_patterns must contain valid regexes"
            ) from exc
    metadata = value.get("metadata_selectors")
    if metadata is None:
        metadata = {}
    if (
        not isinstance(metadata, dict)
        or len(metadata) > 8
        or not all(
            isinstance(field, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", field)
            and isinstance(selector, str)
            and selector.strip()
            for field, selector in metadata.items()
        )
    ):
        raise ValueError("DOM monitor rich_rows.metadata_selectors must be a bounded mapping")
    metadata_selectors = tuple(
        (
            field,
            _validate_css_selector(selector, name="rich_rows.metadata_selectors") or "",
        )
        for field, selector in metadata.items()
    )
    allow_missing_locations = value.get("allow_missing_locations", False)
    if not isinstance(allow_missing_locations, bool):
        raise ValueError("DOM monitor rich_rows.allow_missing_locations must be a boolean")
    section_start = _validated_rich_rows_boundary(value.get("section_start"), name="section_start")
    section_end = _validated_rich_rows_boundary(value.get("section_end"), name="section_end")
    if (section_start is None) != (section_end is None):
        raise ValueError(
            "DOM monitor rich_rows.section_start and section_end must be configured together"
        )
    active_value = value.get("active_urls")
    inactive_value = value.get("inactive_urls")
    if (active_value is None) != (inactive_value is None):
        raise ValueError(
            "DOM monitor rich_rows.active_urls and inactive_urls must be configured together"
        )
    if active_value is None:
        active_urls = frozenset()
        inactive_urls = frozenset()
    else:
        active_urls = _validated_rich_rows_urls(
            active_value,
            name="active_urls",
            allow_empty=False,
        )
        inactive_urls = _validated_rich_rows_urls(
            inactive_value,
            name="inactive_urls",
            allow_empty=True,
        )
        if active_urls & inactive_urls:
            raise ValueError("DOM monitor rich_rows.active_urls and inactive_urls must be disjoint")
    row_required_selector = _validate_css_selector(
        value.get("row_required_selector"),
        name="rich_rows.row_required_selector",
    )
    row_text_pattern_raw = value.get("row_text_pattern")
    row_text_pattern = None
    if row_text_pattern_raw is not None:
        if (
            not isinstance(row_text_pattern_raw, str)
            or not row_text_pattern_raw
            or len(row_text_pattern_raw) > 2_048
            or "\x00" in row_text_pattern_raw
        ):
            raise ValueError(
                "DOM monitor rich_rows.row_text_pattern must be a non-empty regex up to 2048 chars"
            )
        try:
            row_text_pattern = re.compile(row_text_pattern_raw)
        except re.error as exc:
            raise ValueError(
                "DOM monitor rich_rows.row_text_pattern must be a valid regex"
            ) from exc
    description_selector = _validate_css_selector(
        value.get("description_selector"),
        name="rich_rows.description_selector",
    )
    description_next_selector = _validate_css_selector(
        value.get("description_next_selector"),
        name="rich_rows.description_next_selector",
    )
    if description_selector is not None and description_next_selector is not None:
        raise ValueError(
            "DOM monitor rich_rows description_selector and "
            "description_next_selector are mutually exclusive"
        )
    default_locations_raw = value.get("default_locations")
    if default_locations_raw is None:
        default_locations: tuple[str, ...] = ()
    elif (
        not isinstance(default_locations_raw, list)
        or not 1 <= len(default_locations_raw) <= 4
        or not all(
            isinstance(location, str)
            and location.strip()
            and len(location) <= 256
            and "\x00" not in location
            for location in default_locations_raw
        )
    ):
        raise ValueError(
            "DOM monitor rich_rows.default_locations must be a bounded list of place names"
        )
    else:
        default_locations = tuple(location.strip() for location in default_locations_raw)
    if default_locations and location_selectors:
        raise ValueError(
            "DOM monitor rich_rows.default_locations cannot be combined with location_selectors"
        )
    if default_locations and allow_missing_locations:
        raise ValueError(
            "DOM monitor rich_rows.default_locations cannot be combined with "
            "allow_missing_locations"
        )
    title_regex_raw = value.get("title_regex")
    title_regex = None
    if title_regex_raw is not None:
        if (
            not isinstance(title_regex_raw, str)
            or not title_regex_raw
            or len(title_regex_raw) > 2_048
            or "\x00" in title_regex_raw
        ):
            raise ValueError(
                "DOM monitor rich_rows.title_regex must be a non-empty regex up to 2048 chars"
            )
        try:
            title_regex = re.compile(title_regex_raw)
        except re.error as exc:
            raise ValueError("DOM monitor rich_rows.title_regex must be a valid regex") from exc
        if title_regex.groups != 1:
            raise ValueError(
                "DOM monitor rich_rows.title_regex must contain exactly one capture group"
            )
    if total_selector is not None and (
        row_required_selector is not None or row_text_pattern is not None
    ):
        raise ValueError("DOM monitor rich_rows row filters cannot be combined with total_selector")
    title_replacements_raw = value.get("title_replacements", {})
    if (
        not isinstance(title_replacements_raw, dict)
        or len(title_replacements_raw) > 8
        or any(
            not isinstance(source, str)
            or not source
            or len(source) > 128
            or "\x00" in source
            or not isinstance(replacement, str)
            or not replacement
            or len(replacement) > 128
            or "\x00" in replacement
            or source == replacement
            for source, replacement in title_replacements_raw.items()
        )
    ):
        raise ValueError(
            "DOM monitor rich_rows.title_replacements must be a bounded mapping of "
            "distinct non-empty strings"
        )
    title_replacements = tuple(title_replacements_raw.items())
    duplicate_url_policy = value.get("duplicate_url_policy", "error")
    if duplicate_url_policy not in {"error", "prefer_longer_title"}:
        raise ValueError(
            "DOM monitor rich_rows.duplicate_url_policy must be 'error' or 'prefer_longer_title'"
        )
    return (
        row_selector,
        link_selector,
        link_attr,
        url_template,
        title_selector,
        total_selector,
        location_selectors,
        location_selector_mode,
        location_separator,
        location_value_patterns,
        metadata_selectors,
        allow_missing_locations,
        section_start,
        section_end,
        active_urls,
        inactive_urls,
        row_required_selector,
        row_text_pattern,
        description_selector,
        title_regex,
        description_next_selector,
        default_locations,
        title_replacements,
        duplicate_url_policy,
    )


def _immediate_next_element(node: LexborNode) -> LexborNode | None:
    """Return the immediate following element sibling, ignoring text nodes."""

    current = node.next
    while current is not None and current.tag == "-text":
        current = current.next
    return current


def _rows_between_boundaries(tree, rows: list, start, end) -> list:
    """Limit selected rows to nodes strictly between two document markers."""
    if start is None:
        return rows
    ordered = list(tree.root.traverse())
    positions = {node.mem_id: index for index, node in enumerate(ordered)}

    def boundary_positions(boundary, *, after: int = -1) -> list[int]:
        selector, expected_text = boundary
        matches: list[int] = []
        for node in tree.css(selector):
            position = positions.get(node.mem_id)
            if position is None or position <= after:
                continue
            text = " ".join(node.text(separator=" ", strip=True).split())
            if expected_text is None or expected_text.casefold() in text.casefold():
                matches.append(position)
        return matches

    start_positions = boundary_positions(start)
    if not start_positions:
        raise ValueError("DOM monitor rich_rows.section_start did not match the page")
    if len(start_positions) != 1:
        raise ValueError("DOM monitor rich_rows.section_start matched multiple page elements")
    start_position = start_positions[0]
    end_positions = boundary_positions(end, after=start_position)
    if not end_positions:
        raise ValueError("DOM monitor rich_rows.section_end did not match after section_start")
    if len(end_positions) != 1:
        raise ValueError(
            "DOM monitor rich_rows.section_end matched multiple elements after section_start"
        )
    end_position = end_positions[0]
    return [row for row in rows if start_position < positions.get(row.mem_id, -1) < end_position]


def _extract_rich_rows_static(
    html: str,
    base_url: str,
    config: _RichRowsConfig,
    url_matcher: re.Pattern | None,
    *,
    allow_empty: bool = False,
    url_canonicalizer: Callable[[str], str] | None = None,
) -> list[DiscoveredJob]:
    """Extract stable URLs, titles, and joined locations from listing rows."""
    (
        row_selector,
        link_selector,
        link_attr,
        url_template,
        title_selector,
        total_selector,
        location_selectors,
        location_selector_mode,
        location_separator,
        location_value_patterns,
        metadata_selectors,
        allow_missing_locations,
        section_start,
        section_end,
        active_urls,
        inactive_urls,
        row_required_selector,
        row_text_pattern,
        description_selector,
        title_regex,
        description_next_selector,
        default_locations,
        title_replacements,
        duplicate_url_policy,
    ) = config
    tree = LexborHTMLParser(html)
    advertised_total: int | None = None
    if total_selector is not None:
        total_node = tree.css_first(total_selector)
        total_text = (
            re.sub(r"\s+", " ", total_node.text(separator=" ", strip=True)).strip()
            if total_node is not None
            else ""
        )
        if re.fullmatch(r"(?:0|[1-9]\d{0,5})", total_text) is None:
            raise ValueError("DOM monitor rich_rows total_selector omitted an exact job count")
        advertised_total = int(total_text)
        if advertised_total > MAX_URLS:
            raise ValueError(
                f"DOM monitor rich_rows advertised total exceeds the {MAX_URLS} URL cap"
            )
    rows = tree.css(row_selector)
    rows = _rows_between_boundaries(tree, rows, section_start, section_end)
    if not rows:
        if allow_empty and advertised_total in {None, 0}:
            return []
        raise ValueError("DOM monitor rich_rows matched no listing rows")

    jobs_by_url: dict[str, DiscoveredJob] = {}
    for index, row in enumerate(rows):
        row_text = re.sub(r"\s+", " ", row.text(separator=" ", strip=True)).strip()
        if row_required_selector is not None and row.css_first(row_required_selector) is None:
            continue
        if row_text_pattern is not None and row_text_pattern.search(row_text) is None:
            continue
        link = row.css_first(link_selector) if link_selector is not None else row
        href = link.attributes.get(link_attr) if link is not None else None
        title_node = row.css_first(title_selector) if title_selector is not None else link
        title = title_node.text(separator=" ", strip=True).strip() if title_node is not None else ""
        for source, replacement in title_replacements:
            title = title.replace(source, replacement)
        if title and title_regex is not None:
            match = title_regex.search(title)
            title = match.group(1).strip() if match is not None else ""
        if not href or not title:
            raise ValueError(f"DOM monitor rich_rows row {index} omitted its link or title")
        url = (
            url_template.replace("{value}", href)
            if url_template is not None
            else urljoin(base_url, href)
        )
        if not url.startswith("http"):
            raise ValueError(f"DOM monitor rich_rows row {index} produced an invalid URL")
        if url_template is not None and not same_origin(url, base_url):
            raise ValueError(f"DOM monitor rich_rows row {index} produced a cross-origin URL")
        if url_matcher is not None and not url_matcher.search(url):
            continue
        canonical_url = url_canonicalizer(url) if url_canonicalizer is not None else url
        if active_urls:
            parsed_url = urlsplit(canonical_url)
            canonical_url = urlunsplit(
                (parsed_url.scheme, parsed_url.netloc, parsed_url.path, "", "")
            )
            if canonical_url in inactive_urls:
                continue
            if canonical_url not in active_urls:
                raise ValueError(
                    "DOM monitor rich_rows encountered an unclassified lifecycle URL: "
                    f"{canonical_url}"
                )

        location_parts: list[str] = []
        for selector, location_value_pattern in zip(
            location_selectors, location_value_patterns, strict=True
        ):
            node = row.css_first(selector)
            value = (
                node.text(separator=location_separator, strip=True).strip()
                if node is not None
                else ""
            )
            values = (
                [value]
                if location_separator == " " and value
                else [part.strip() for part in value.split(location_separator) if part.strip()]
            )
            if location_value_pattern is not None:
                values = [
                    part for part in values if location_value_pattern.search(part) is not None
                ]
            if not values and location_selector_mode == "all" and not allow_missing_locations:
                raise ValueError(
                    f"DOM monitor rich_rows row {index} omitted configured location data"
                )
            for part in values:
                if part not in location_parts:
                    location_parts.append(part)
            if values and location_selector_mode == "first":
                break
        if location_selectors and not location_parts and not allow_missing_locations:
            raise ValueError(f"DOM monitor rich_rows row {index} omitted configured location data")

        metadata: dict[str, str] = {}
        for field, selector in metadata_selectors:
            node = row.css_first(selector)
            value = node.text(separator=" ", strip=True).strip() if node is not None else ""
            if not value:
                raise ValueError(
                    f"DOM monitor rich_rows row {index} omitted configured metadata {field!r}"
                )
            metadata[field] = value

        description: str | None = None
        if description_selector is not None:
            description_node = row.css_first(description_selector)
            if (
                description_node is None
                or not description_node.text(separator=" ", strip=True).strip()
            ):
                raise ValueError(
                    f"DOM monitor rich_rows row {index} omitted its configured description"
                )
            description_html = description_node.html
            if description_html is None:
                raise ValueError(
                    f"DOM monitor rich_rows row {index} omitted its configured description HTML"
                )
            description = description_html.strip()
        elif description_next_selector is not None:
            description_node = _immediate_next_element(row)
            if (
                description_node is None
                or not description_node.css_matches(description_next_selector)
                or not description_node.text(separator=" ", strip=True).strip()
            ):
                raise ValueError(
                    f"DOM monitor rich_rows row {index} omitted its configured adjacent description"
                )
            description_html = description_node.html
            if description_html is None:
                raise ValueError(
                    "DOM monitor rich_rows row "
                    f"{index} omitted its configured adjacent description HTML"
                )
            description = description_html.strip()
        locations = (
            (location_parts if location_separator != " " else [", ".join(location_parts)])
            if location_parts
            else list(default_locations) or None
        )
        job = DiscoveredJob(
            url=canonical_url,
            title=title,
            description=description,
            locations=locations,
            metadata=metadata or None,
        )
        existing = jobs_by_url.get(canonical_url)
        if existing is not None and existing != job and url_canonicalizer is None:
            if duplicate_url_policy == "prefer_longer_title":
                if len(title) <= len(existing.title or ""):
                    continue
            else:
                raise ValueError(
                    "DOM monitor rich_rows produced conflicting rows for one canonical URL: "
                    f"{canonical_url}"
                )
        jobs_by_url[canonical_url] = job

    if advertised_total is not None and len(jobs_by_url) != advertised_total:
        raise ValueError(
            "DOM monitor rich_rows accepted "
            f"{len(jobs_by_url)} rows but the page advertised {advertised_total}"
        )
    if not jobs_by_url:
        raise ValueError("DOM monitor rich_rows URL filter excluded every listing row")
    if url_canonicalizer is not None:
        return [jobs_by_url[url] for url in sorted(jobs_by_url)]
    return list(jobs_by_url.values())


async def _paginate_rich_rows(
    board_url: str,
    pagination: dict,
    initial_jobs: list[DiscoveredJob],
    client: httpx.AsyncClient,
    rich_rows: _RichRowsConfig,
    url_matcher: re.Pattern | None,
    encoding: str | None,
    page=None,
) -> list[DiscoveredJob]:
    """Fetch and merge strict rich listing rows across sequential pages."""
    from src.shared.api_sniff import set_url_param
    from src.shared.http_retry import fetch_with_retry

    url_template = pagination.get("url_template")
    param_name = pagination.get("param_name")
    start = pagination.get("start", pagination.get("start_value", 1))
    increment = pagination.get("increment", 1)
    max_pages = min(pagination.get("max_pages", _MAX_PAGINATION_PAGES), _MAX_PAGINATION_PAGES)
    transient_403 = pagination.get("transient_403", False)
    if not isinstance(transient_403, bool):
        raise ValueError("DOM pagination transient_403 must be a boolean")
    transport_attempts = _validated_transport_attempts(
        pagination.get("transport_attempts"), owner="DOM pagination"
    )
    use_browser = pagination.get("browser", False)
    if not isinstance(use_browser, bool):
        raise ValueError("DOM pagination browser must be a boolean")
    if pagination.get("partition_selector"):
        raise ValueError("DOM monitor rich_rows does not support partitioned pagination")
    if use_browser and page is None:
        raise ValueError("DOM monitor rich_rows browser pagination requires render=true")
    if not url_template and not isinstance(param_name, str):
        raise ValueError("DOM pagination requires param_name or url_template")

    jobs_by_url = {job.url: job for job in initial_jobs}
    value = start + increment

    for page_num in range(2, max_pages + 1):
        if url_template:
            page_url = url_template.format(page=value)
        else:
            assert isinstance(param_name, str)
            page_url = set_url_param(board_url, param_name, value)

        if use_browser:
            html = await _fetch_via_page(
                page,
                page_url,
                transient_403=transient_403,
                max_chars=None,
                retries=transport_attempts or _BROWSER_FETCH_RETRIES,
            )
        else:
            html = await fetch_with_retry(
                client,
                page_url,
                encoding=encoding,
                transient_403=transient_403,
                max_chars=None,
                retries=transport_attempts or 3,
            )
        if not html:
            log.info("dom.pagination.end", page=page_num, url=page_url)
            break

        _raise_if_bot_challenge(page_url, html)
        page_jobs = _extract_rich_rows_static(
            html,
            page_url,
            rich_rows,
            url_matcher,
            allow_empty=True,
        )
        added = 0
        for job in page_jobs:
            if job.url in jobs_by_url:
                continue
            jobs_by_url[job.url] = job
            added += 1
        if not added:
            log.info("dom.pagination.no_new_urls", page=page_num)
            break

        log.debug("dom.pagination.page", page=page_num, new=added, total=len(jobs_by_url))
        value += increment

    return list(jobs_by_url.values())


async def _extract_title_matched_url_scan(
    html: str,
    board_url: str,
    client: httpx.AsyncClient,
    config: _TitleMatchedUrlScanConfig,
    url_matcher: re.Pattern | None,
) -> set[str]:
    """Match authoritative listing titles to a bounded numbered detail space."""

    def normalize(value: str) -> str:
        return " ".join(value.split())

    tree = LexborHTMLParser(html)
    expected_titles = [
        normalize(node.text(separator=" ", strip=True))
        for node in tree.css(config.listing_title_selector)
    ]
    if not expected_titles or any(not title for title in expected_titles):
        raise ValueError("DOM monitor title_matched_url_scan matched no listing titles")
    if len(expected_titles) > _MAX_TITLE_MATCHED_URL_SCAN:
        raise ValueError("DOM monitor title_matched_url_scan listing exceeds its URL cap")
    if len(expected_titles) != len(set(expected_titles)):
        raise ValueError("DOM monitor title_matched_url_scan listing titles must be unique")
    if len(expected_titles) > config.max_scan:
        raise ValueError(
            "DOM monitor title_matched_url_scan listing has more titles than max_scan "
            f"({len(expected_titles)} > {config.max_scan})"
        )

    from src.shared.http_retry import fetch_text_page_with_retry

    semaphore = asyncio.Semaphore(8)

    async def fetch_candidate(index: int) -> tuple[str, str | None]:
        candidate_url = config.url_template.replace("{index}", str(index))
        if not same_origin(board_url, candidate_url):
            raise ValueError(
                "DOM monitor title_matched_url_scan generated a cross-origin detail URL"
            )
        if url_matcher is not None and url_matcher.search(candidate_url) is None:
            raise ValueError(
                "DOM monitor title_matched_url_scan generated a URL that failed url_filter: "
                f"{candidate_url}"
            )
        async with semaphore:
            candidate_html = await fetch_text_page_with_retry(
                client,
                candidate_url,
                follow_redirects=False,
                retryable_statuses={202, 401, 403},
                require_nonempty=True,
                max_bytes=_BROWSER_FETCH_MAX_CHARS,
            )
        return candidate_url, candidate_html

    candidates = await asyncio.gather(
        *(fetch_candidate(index) for index in range(config.start, config.start + config.max_scan))
    )
    expected = set(expected_titles)
    matched: dict[str, str] = {}
    for candidate_url, candidate_html in candidates:
        if candidate_html is None:
            continue
        _raise_if_bot_challenge(candidate_url, candidate_html)
        title_nodes = LexborHTMLParser(candidate_html).css(config.detail_title_selector)
        if not title_nodes:
            continue
        if len(title_nodes) != 1:
            raise ValueError(
                "DOM monitor title_matched_url_scan detail title selector must match exactly once: "
                f"{candidate_url}"
            )
        title = normalize(title_nodes[0].text(separator=" ", strip=True))
        if title not in expected:
            continue
        previous_url = matched.get(title)
        if previous_url is not None:
            raise ValueError(
                "DOM monitor title_matched_url_scan matched one listing title to multiple URLs: "
                f"{title!r} ({previous_url}, {candidate_url})"
            )
        matched[title] = candidate_url

    missing = [title for title in expected_titles if title not in matched]
    if missing:
        raise ValueError(
            "DOM monitor title_matched_url_scan could not match the complete listing within "
            f"max_scan={config.max_scan}; first unmatched title: {missing[0]!r}"
        )
    return set(matched.values())


# ---------------------------------------------------------------------------
# Playwright link extraction
# ---------------------------------------------------------------------------


async def _extract_oracle_adf_job_ids(
    page,
    client: httpx.AsyncClient,
    board_url: str,
    config: _OracleAdfJobIdsConfig,
    url_matcher: re.Pattern | None,
    *,
    timeout: int,
) -> set[str]:
    """Resolve Oracle ADF form rows to the board's stable numeric job IDs.

    ADF list rows publish title/location but no href.  Their PPR View action is
    reliable only for the active client window; the detail endpoint itself is
    stable and numeric.  Expand the complete list, capture its ordered
    title/location snapshot, obtain the newest ID from the first action, then
    scan descending IDs until every row is matched exactly.  This turns the
    provider's opaque form navigation into stable URLs while failing closed on
    ordering, pagination, or detail-layout drift.
    """
    row_selector = "[role='gridcell'][data-afrRK]"
    rows = page.locator(row_selector)
    row_count = await rows.count()
    if row_count == 0:
        raise ValueError("DOM monitor oracle_adf_job_ids matched no listing rows")

    for _ in range(config.max_items):
        load_more = page.locator("a[id*='::fchmrlnk']")
        if await load_more.count() == 0:
            break
        before = await rows.count()
        await load_more.first.click(timeout=timeout)
        deadline = asyncio.get_running_loop().time() + timeout / 1_000
        while await rows.count() <= before:
            if asyncio.get_running_loop().time() >= deadline:
                raise ValueError("DOM monitor oracle_adf_job_ids load-more action made no progress")
            await page.wait_for_timeout(100)
        if await rows.count() > config.max_items:
            raise ValueError(
                "DOM monitor oracle_adf_job_ids row count exceeds max_items "
                f"({await rows.count()} > {config.max_items})"
            )
    else:  # pragma: no cover - max_items also bounds the row count
        raise ValueError("DOM monitor oracle_adf_job_ids exceeded its load-more action bound")

    row_count = await rows.count()
    if row_count > config.max_items:
        raise ValueError(
            "DOM monitor oracle_adf_job_ids row count exceeds max_items "
            f"({row_count} > {config.max_items})"
        )

    def normalize(value: str) -> str:
        return " ".join(value.split())

    expected: list[tuple[str, str]] = []
    for index in range(row_count):
        row = rows.nth(index)
        title_nodes = row.locator("[id$='ol1']")
        location_nodes = row.locator("[id$='of4']")
        if await title_nodes.count() != 1 or await location_nodes.count() != 1:
            raise ValueError(
                f"DOM monitor oracle_adf_job_ids row {index} omitted title or location"
            )
        title = normalize(await title_nodes.first.inner_text())
        location = normalize(await location_nodes.first.inner_text())
        if not title or not location:
            raise ValueError(
                f"DOM monitor oracle_adf_job_ids row {index} had empty title or location"
            )
        expected.append((title, location))

    first_triggers = rows.first.locator("a[id$='l1_view']")
    if await first_triggers.count() != 1:
        raise ValueError("DOM monitor oracle_adf_job_ids first row omitted its View action")
    await first_triggers.first.click(timeout=timeout)
    detail_links = page.locator("a[href*='?jobId=']")
    await detail_links.first.wait_for(state="attached", timeout=timeout)
    if await detail_links.count() != 1:
        raise ValueError("DOM monitor oracle_adf_job_ids first detail omitted its permalink")
    href = await detail_links.first.get_attribute("href")
    seed_match = re.search(r"[?&]jobId=([1-9]\d{0,15})$", href or "")
    if seed_match is None:
        raise ValueError("DOM monitor oracle_adf_job_ids first permalink omitted numeric jobId")
    seed = int(seed_match.group(1))

    parts = urlsplit(board_url)
    canonical_board_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    from src.shared.http_retry import fetch_text_page_with_retry

    semaphore = asyncio.Semaphore(8)

    async def fetch_candidate(candidate_id: int) -> tuple[int, str, str | None]:
        candidate_url = f"{canonical_board_url}?jobId={candidate_id}"
        async with semaphore:
            html = await fetch_text_page_with_retry(
                client,
                candidate_url,
                # Oracle ADF binds the first ``jobId`` seen to its session.
                # These canonical detail URLs must be fetched statelessly or
                # later requests repeat the first job regardless of query.
                # Its loopback bootstrap also treats a browser User-Agent as
                # JavaScript-capable and returns only a short redirect shell.
                # Use an honest crawler UA to request the complete SSR detail.
                headers={"Cookie": "", "User-Agent": "jobseek-crawler/1.0"},
                retryable_statuses={401, 403},
                require_nonempty=True,
                max_bytes=_BROWSER_FETCH_MAX_CHARS,
            )
        return candidate_id, candidate_url, html

    urls: set[str] = set()
    expected_index = 0
    scan_floor = max(0, seed - config.max_scan)
    for batch_start in range(seed, scan_floor, -32):
        candidate_ids = range(batch_start, max(scan_floor, batch_start - 32), -1)
        candidates = await asyncio.gather(
            *(fetch_candidate(candidate_id) for candidate_id in candidate_ids)
        )
        for candidate_id, candidate_url, html in candidates:
            if html is None:
                continue
            _raise_if_bot_challenge(candidate_url, html)
            tree = LexborHTMLParser(html)
            id_nodes = tree.css("[id$='ot3']")
            if len(id_nodes) != 1:
                continue
            detail_id = normalize(id_nodes[0].text(separator=" ", strip=True)).split(" ", 1)[0]
            if detail_id != str(candidate_id):
                continue

            title_nodes = tree.css("[id$='ot1'] label")
            location_nodes = tree.css("[id$='ot5']")
            if len(title_nodes) != 1 or len(location_nodes) != 1:
                raise ValueError(
                    f"DOM monitor oracle_adf_job_ids detail {candidate_id} "
                    "omitted title or location"
                )
            fingerprint = (
                normalize(title_nodes[0].text(separator=" ", strip=True)),
                normalize(location_nodes[0].text(separator=" ", strip=True)),
            )
            if fingerprint != expected[expected_index]:
                continue
            if url_matcher is not None and url_matcher.search(candidate_url) is None:
                raise ValueError(
                    f"DOM monitor oracle_adf_job_ids permalink failed url_filter: {candidate_url}"
                )
            urls.add(candidate_url)
            expected_index += 1
            if expected_index == len(expected):
                break
        if expected_index == len(expected):
            break

    if expected_index != len(expected):
        missing_title, missing_location = expected[expected_index]
        raise ValueError(
            "DOM monitor oracle_adf_job_ids could not match the complete listing within "
            f"max_scan={config.max_scan}; first unmatched row: "
            f"{missing_title!r} @ {missing_location!r}"
        )
    return urls


async def _extract_links_rendered(
    page,
    metadata: dict,
    url_matcher: re.Pattern | None = None,
    client: httpx.AsyncClient | None = None,
) -> set[str]:
    """Navigate, run actions, and extract job links from a Playwright page."""
    from src.core.monitors.dom_capture import start_booking_capture

    board_url = metadata["_board_url"]
    browser_config = {k: v for k, v in metadata.items() if k in BROWSER_KEYS}
    capture = start_booking_capture(board_url, page)
    if capture is not None:
        page.on("response", capture.on_response)
    try:
        await _navigate_board_root(page, board_url, browser_config)
        await run_actions(page, browser_config.get("actions", []))

        # SiteGround returns HTTP 202 followed by a meta-refresh into
        # ``/.well-known/captcha``.  The page contains no job links, so without
        # this guard a WAF block is indistinguishable from a genuinely empty
        # board and the monitor reports a successful empty cycle.
        html = await safe_content(page)
        _raise_if_bot_challenge(page.url, html)

        oracle_adf_job_ids = _validated_oracle_adf_job_ids(metadata.get("oracle_adf_job_ids"))
        if oracle_adf_job_ids is not None:
            if client is None:
                raise ValueError("DOM monitor oracle_adf_job_ids requires an HTTP client")
            timeout = metadata.get("timeout", 30_000)
            if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
                raise ValueError("DOM monitor timeout must be a positive integer")
            return await _extract_oracle_adf_job_ids(
                page,
                client,
                board_url,
                oracle_adf_job_ids,
                url_matcher,
                timeout=timeout,
            )

        link_selector = metadata.get("link_selector")
        selector = link_selector or "a[href]"
        links = await page.evaluate(
            """
            (selector) => Array.from(document.querySelectorAll(selector))
                .map(a => a.href)
                .filter(h => h.startsWith('http'))
        """,
            selector,
        )
        urls: set[str] = set()
        for link in links:
            if url_matcher is not None:
                if url_matcher.search(link):
                    urls.add(link)
            elif link_selector is not None or _matches_default_job_url(link):
                urls.add(link)
        if capture is not None:
            await capture.finish(page=page, html=html, links=links, urls=urls)
        return urls
    finally:
        if capture is not None:
            with contextlib.suppress(Exception):
                page.remove_listener("response", capture.on_response)


async def _navigate_board_root(page, board_url: str, browser_config: dict) -> None:
    """Navigate a rendered board root with explicit retirement semantics."""
    try:
        await navigate(page, board_url, browser_config)
    except BrowserNavigationHTTPStatusError as exc:
        if exc.status in _BOARD_GONE_STATUSES:
            raise BoardGoneError(
                f"DOM board root returned HTTP {exc.status}",
                url=exc.response_url,
                status_code=exc.status,
            ) from exc
        raise


async def _extract_rich_rows_rendered(
    page,
    metadata: dict,
    rich_rows: _RichRowsConfig,
    url_matcher: re.Pattern | None,
    client: httpx.AsyncClient,
    configured_empty_states: tuple,
) -> list[DiscoveredJob]:
    """Render and extract authoritative rows, including browser-fetched tails."""
    board_url = metadata["_board_url"]
    browser_config = {k: v for k, v in metadata.items() if k in BROWSER_KEYS}
    await _navigate_board_root(page, board_url, browser_config)
    await run_actions(page, browser_config.get("actions", []))

    html = await safe_content(page)
    _raise_if_bot_challenge(page.url, html)
    jobs = _extract_rich_rows_static(
        html,
        page.url,
        rich_rows,
        url_matcher,
        allow_empty=bool(configured_empty_states),
    )
    if configured_empty_states:
        _validate_explicit_empty_states(
            html,
            configured_empty_states,
            {job.url for job in jobs},
            board_url,
        )
    pagination = metadata.get("pagination")
    if pagination and jobs:
        jobs = await _paginate_rich_rows(
            board_url,
            pagination,
            jobs,
            client,
            rich_rows,
            url_matcher,
            None,
            page=page,
        )
    return jobs


# ---------------------------------------------------------------------------
# Pagination — fetch additional pages and merge links
# ---------------------------------------------------------------------------


async def _fetch_via_page(
    page,
    url: str,
    *,
    retries: int = _BROWSER_FETCH_RETRIES,
    base_delay: float = _BROWSER_FETCH_BASE_DELAY,
    transient_403: bool = False,
    max_chars: int | None = _BROWSER_FETCH_MAX_CHARS,
) -> str | None:
    """Fetch ``url`` via Playwright ``page.evaluate(fetch(...))`` with bounded retries.

    Returns:
        - ``str`` (truncated to ``max_chars`` when it is not ``None``) on
          HTTP 200 with a **non-empty** body.
        - ``None`` on HTTP 404 / 410 (legitimate end-of-pagination), or
          any other non-retryable 4xx (lenient stop, mirrors the
          httpx-side ``fetch_with_retry``). When ``transient_403`` is true,
          HTTP 401/403 instead consume the retry budget and fail closed.

    Raises:
        :exc:`BotChallengeError` when the response body is a recognized
        anti-bot interstitial, including non-retryable HTTP 403 pages.
        :exc:`PaginationFetchError` when *retries* attempts have all
        hit a retryable failure (5xx including Cloudflare 520-526/530,
        408, 425, 429, **200-with-empty-body**, or a Playwright
        ``page.evaluate`` exception — timeout, network error, page
        closed). The caller is expected to propagate so
        ``_process_one_board_streaming`` records the run as a failure
        rather than a partial success — the fix for the silent-
        truncation bug from #2737, extended in #2739 to cover empty-200.

    Empty-200 handling (#2739). Symmetric with the static httpx path:
    a 200 with an empty body is transient (anti-bot challenge dropping
    the body, partial Cloudflare response, origin glitch) — retry,
    then raise. Returning ``""`` would cascade through
    ``_paginate_urls``'s ``if not html: break`` and tombstone the
    un-fetched tail.

    Backoff: ``base_delay × 2^attempt × (0.5 + random())`` between
    retries. Fewer retries than the static path (Playwright fetches
    are slower and share the per-board browser context).
    """
    from src.shared.http_retry import (
        END_OF_PAGINATION_STATUSES,
        PaginationFetchError,
        is_retryable_status,
    )
    from src.shared.tdm import (
        TDMReservedError,
        check_browser_response,
    )

    last_exc: BaseException | None = None
    last_status: int | None = None

    for attempt in range(retries):
        try:
            result = await page.evaluate(_BROWSER_FETCH_JS, url)
            # ``result`` is the JS object literal we constructed above —
            # ``{status, headers, text}``. If something upstream malformed
            # it (anti-bot script substituting a Promise rejection, page
            # navigation completing the evaluate with a non-dict value),
            # ``result["status"]`` raises ``AttributeError`` /
            # ``TypeError`` and falls through to the ``except Exception``
            # branch below — retried, then surfaced as
            # ``PaginationFetchError``. No defensive shape-check needed.
            status = result["status"]
            text = result.get("text") or ""
            resp_headers = result.get("headers") or {}
            last_status = status
            if text:
                _raise_if_bot_challenge(url, text)
            if status == 200:
                if text:
                    # TDM-Reservation respect (#2842). Symmetric with the
                    # static httpx path: a publisher emitting the W3C
                    # opt-out signal is honored even when the page is
                    # reached via a Playwright fetch (``pagination.browser=true``).
                    check_browser_response(resp_headers, text, url=url)
                    return text if max_chars is None else text[:max_chars]
                # Empty-200 (#2739): transient, fall through to backoff.
                last_exc = None
                log.info(
                    "dom.pagination.browser_fetch_empty_200",
                    url=url,
                    attempt=attempt + 1,
                )
            elif status in END_OF_PAGINATION_STATUSES:
                return None
            elif is_retryable_status(status) or (transient_403 and status in {401, 403}):
                last_exc = None  # status-only, no exception
            else:
                # Other 4xx (auth, forbidden, bad-request) — not
                # transient, not "end of pagination" canonically.
                # Mirror the httpx path: lenient stop, logged so
                # anomalies are observable.
                log.warning(
                    "dom.pagination.browser_fetch_non_retryable_status",
                    url=url,
                    status=status,
                )
                return None
        except (BotChallengeError, TDMReservedError):
            # Anti-bot interstitials and publisher policy declarations are
            # deterministic responses, not transport glitches. Propagate
            # them so the monitor run fails/skips instead of truncating.
            raise
        except Exception as exc:  # page.evaluate raised — timeout, navigation, page closed
            last_exc = exc
            last_status = None

        if attempt < retries - 1:
            delay = base_delay * (2**attempt) * (0.5 + random.random())
            log.info(
                "dom.pagination.browser_fetch_backoff",
                url=url,
                attempt=attempt + 1,
                delay_s=round(delay, 2),
                last_status=last_status,
                last_error=type(last_exc).__name__ if last_exc else None,
            )
            await asyncio.sleep(delay)

    raise PaginationFetchError(
        url,
        attempts=retries,
        last_status=last_status,
        last_error=type(last_exc).__name__ if last_exc else None,
    )


_PaginationAdvertisedRanges = tuple[str, re.Pattern[str]]


def _validated_pagination_advertised_ranges(
    pagination: object,
) -> _PaginationAdvertisedRanges | None:
    """Validate an exact, contiguous advertised-range pagination contract."""
    if pagination is None:
        return None
    if not isinstance(pagination, dict):
        raise ValueError("DOM pagination must be a mapping")
    value = pagination.get("advertised_ranges")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"selector", "pattern"}:
        raise ValueError("DOM pagination advertised_ranges requires exactly selector and pattern")
    selector = _validate_css_selector(
        value.get("selector"),
        name="pagination.advertised_ranges.selector",
    )
    pattern_raw = value.get("pattern")
    if (
        selector is None
        or not isinstance(pattern_raw, str)
        or not pattern_raw
        or len(pattern_raw) > 1_024
        or "\x00" in pattern_raw
    ):
        raise ValueError(
            "DOM pagination advertised_ranges pattern must be a non-empty regex up to 1024 chars"
        )
    try:
        pattern = re.compile(pattern_raw)
    except re.error as exc:
        raise ValueError("DOM pagination advertised_ranges pattern must be a valid regex") from exc
    if pattern.groups != 2:
        raise ValueError(
            "DOM pagination advertised_ranges pattern must contain exactly two capture groups"
        )
    return selector, pattern


def _extract_pagination_advertised_total(
    html: str,
    config: _PaginationAdvertisedRanges,
    initial_url_count: int,
) -> int:
    """Return a proven total from contiguous ``start-end`` navigation labels."""
    selector, pattern = config
    tree = LexborHTMLParser(html)
    ranges: set[tuple[int, int]] = set()
    for node in tree.css(selector):
        text = re.sub(r"\s+", " ", node.text(separator=" ", strip=True)).strip()
        match = pattern.fullmatch(text)
        if match is None:
            continue
        start, end = (int(value) for value in match.groups())
        if start < 1 or end < start or end > MAX_URLS:
            raise ValueError("DOM pagination advertised an invalid result range")
        ranges.add((start, end))
    ordered = sorted(ranges)
    if not ordered or ordered[0][0] != 1:
        raise ValueError("DOM pagination omitted an exact advertised range starting at 1")
    previous_end = 0
    for start, end in ordered:
        if start != previous_end + 1:
            raise ValueError("DOM pagination advertised non-contiguous result ranges")
        previous_end = end
    first_page_count = ordered[0][1]
    if initial_url_count != first_page_count:
        raise ValueError(
            "DOM pagination initial page accepted "
            f"{initial_url_count} URLs but advertised {first_page_count}"
        )
    return previous_end


async def _paginate_urls(
    board_url: str,
    pagination: dict,
    initial_urls: set[str],
    client: httpx.AsyncClient,
    page=None,
    url_matcher: re.Pattern | None = None,
    url_transform: dict | None = None,
    encoding: str | None = None,
    link_selector: str | None = None,
    request_headers: dict | None = None,
    public_headers: bool = False,
    request_semaphore: asyncio.Semaphore | None = None,
    expected_total: int | None = None,
    diagnostics: _PaginationDiagnostics | None = None,
    initial_matching_links: int | None = None,
) -> set[str]:
    """Fetch paginated pages and merge discovered links with *initial_urls*.

    Supports two URL modes:
    - ``param_name``: appends ``?param=value`` query parameter (default).
    - ``url_template``: formats a URL template containing ``{page}`` with the
      current page value — for path-based pagination.

    Failure semantics (#2722, #2737, #2739). Both fetch paths use
    bounded retries with exponential backoff and full jitter. Empty-200
    classification is symmetric across the two paths and treated as
    transient (retry, then raise) rather than end-of-pagination — the
    fix from #2739 closing the silent-truncation hole on empty bodies
    served as 200 (anti-bot challenge dropping body, partial CDN
    response, origin glitch).

    - Static httpx (``pagination.browser=false``) — :func:`fetch_with_retry`.
    - Browser (``pagination.browser=true``) — :func:`_fetch_via_page`, which
      runs ``fetch`` inside the Playwright page and inspects the response
      status. Smaller retry budget than the httpx path because Playwright
      fetches are slower and share the per-board browser context.

    Both fetchers:

    - Return ``None`` on 404/410 (legitimate end-of-pagination — break).
    - Return the body on 200 (continue).
    - Return ``None`` on other 4xx (e.g. 403) by default — lenient stop so
      misconfigured paginators don't poison the run as a failure. Boards with
      ``pagination.transient_403=true`` instead retry HTTP 401/403 and raise
      on exhaustion so a WAF-blocked tail cannot be accepted as complete.
    - **Raise** :exc:`PaginationFetchError` on persistent 5xx, 429,
      timeout, network error, or Playwright ``page.evaluate`` exception
      after the retry budget. The exception propagates out of
      ``dom_discover`` and lands in
      ``_process_one_board_streaming``'s generic ``except Exception``,
      which records the run as a failure (``_RECORD_FAILURE`` →
      consecutive_failures++ with exponential backoff). Critically,
      ``_MARK_GONE_BY_TIMESTAMP`` is **not** called, so a transient
      origin failure mid-pagination cannot tombstone the URLs that
      live on the unfetched pages — the fix for the 2026-04-26 NHS
      spike (#2722) and the matching ``pagination.browser=true``
      hole (#2737, ``lenovo-careers``).
    """
    from src.shared.api_sniff import set_url_param
    from src.shared.http_retry import fetch_with_retry

    url_template = pagination.get("url_template")
    param_name = pagination.get("param_name")
    start = pagination.get("start", pagination.get("start_value", 1))
    increment = pagination.get("increment", 1)
    max_pages = min(pagination.get("max_pages", _MAX_PAGINATION_PAGES), _MAX_PAGINATION_PAGES)
    use_browser = pagination.get("browser", False) and page is not None
    transient_403 = pagination.get("transient_403", False)
    if not isinstance(transient_403, bool):
        raise ValueError("DOM pagination transient_403 must be a boolean")
    transport_attempts = _validated_transport_attempts(
        pagination.get("transport_attempts"), owner="DOM pagination"
    )
    if not url_template and not isinstance(param_name, str):
        raise ValueError("DOM pagination requires param_name or url_template")

    identity_transform = _build_url_identity_transform(url_transform)
    all_urls, seen_identities = _dedupe_by_identity(initial_urls, identity_transform)
    seen_raw_urls = set(initial_urls)
    if diagnostics is not None:
        diagnostics.pages = 1
        diagnostics.matching_links = (
            len(initial_urls) if initial_matching_links is None else initial_matching_links
        )
        diagnostics.unique_raw_urls = len(seen_raw_urls)
        diagnostics.unique_identities = len(seen_identities)
    if expected_total is not None:
        if (
            not isinstance(expected_total, int)
            or isinstance(expected_total, bool)
            or not 0 <= expected_total <= MAX_URLS
        ):
            raise ValueError("DOM pagination expected_total must be a bounded integer")
        if len(all_urls) > expected_total:
            raise ValueError("DOM pagination exceeded its advertised total")
        if len(all_urls) == expected_total:
            return all_urls
    value = start + increment

    for page_num in range(2, max_pages + 1):
        if url_template:
            page_url = url_template.format(page=value)
        else:
            assert isinstance(param_name, str)
            page_url = set_url_param(board_url, param_name, value)

        if public_headers and not same_origin(page_url, board_url):
            raise ValueError(f"DOM pagination refused a cross-origin page URL: {page_url}")

        if use_browser:
            html = await _fetch_via_page(
                page,
                page_url,
                transient_403=transient_403,
                retries=transport_attempts or _BROWSER_FETCH_RETRIES,
            )
        else:
            if request_semaphore is None:
                html = await fetch_with_retry(
                    client,
                    page_url,
                    encoding=encoding,
                    transient_403=transient_403,
                    headers=request_headers,
                    public_headers=public_headers,
                    retries=transport_attempts or 3,
                )
            else:
                async with request_semaphore:
                    html = await fetch_with_retry(
                        client,
                        page_url,
                        encoding=encoding,
                        transient_403=transient_403,
                        headers=request_headers,
                        public_headers=public_headers,
                        retries=transport_attempts or 3,
                    )

        if not html:
            # Legitimate end-of-pagination (404/410, empty body, or
            # browser fetch returned None). Caller's contract: a
            # successful run with the URLs accumulated so far.
            log.info("dom.pagination.end", page=page_num, url=page_url)
            break

        _raise_if_bot_challenge(page_url, html)
        new_urls, matching_links = _extract_links_static_inventory(
            html,
            page_url,
            url_matcher,
            link_selector,
        )
        if diagnostics is not None:
            diagnostics.pages += 1
            diagnostics.matching_links += matching_links
            seen_raw_urls.update(new_urls)
            diagnostics.unique_raw_urls = len(seen_raw_urls)
        added: set[str] = set()
        for url in sorted(new_urls):
            identity = _url_identity(url, identity_transform)
            if identity in seen_identities:
                continue
            added.add(url)
            seen_identities.add(identity)
        if diagnostics is not None:
            diagnostics.unique_identities = len(seen_identities)
        if not added:
            log.info("dom.pagination.no_new_urls", page=page_num)
            break

        # Only retain the representatives that introduced a new transformed
        # identity.  Unioning every raw URL here reintroduced tracking/apply
        # variants that ``seen_identities`` had correctly classified as
        # duplicates.
        all_urls |= added
        log.debug("dom.pagination.page", page=page_num, new=len(added), total=len(all_urls))
        if expected_total is not None:
            if len(all_urls) > expected_total:
                raise ValueError("DOM pagination exceeded its advertised total")
            if len(all_urls) == expected_total:
                return all_urls
        value += increment

    if expected_total is not None and len(all_urls) != expected_total:
        raise ValueError(
            f"DOM pagination accepted {len(all_urls)} URLs but advertised {expected_total}"
        )
    return all_urls


async def _paginate_partitioned_urls_once(
    board_url: str,
    initial_html: str,
    pagination: dict,
    client: httpx.AsyncClient,
    url_matcher: re.Pattern | None,
    url_transform: dict | None,
    encoding: str | None,
    link_selector: str | None,
    public_request_headers: dict[str, str] | None = None,
) -> set[str]:
    """Paginate every bounded facet partition advertised by a listing.

    Cegid Talentsoft exposes at most 1,000 results from an unfiltered search,
    even when its result counter reports several thousand vacancies. Boards
    can opt into this helper with
    ``pagination.partition_selector`` so gone detection receives the union of
    every partition instead of a silently truncated first 1,000 URLs.
    Oversized primary facets can be split with ``partition_fallback_selector``
    or recursively with ``partition_fallback_selectors`` plus
    ``partition_result_limit``. ``partition_cover_paths`` can instead traverse
    redundant facet hierarchies whose individually incomplete URL sets must
    form an exact union matching their oversized parent.
    ``partition_drop_params`` removes state-changing query flags before page
    numbers are appended, while ``partition_stateless`` suppresses cookies so
    concurrent ASP.NET facet requests do not serialize on one server session.

    A missing selector, empty partition, or cross-origin facet fails the whole
    monitor cycle. Accepting a partial partition union would otherwise
    tombstone every job in the missing slice.
    """
    from src.shared.http_retry import PaginationFetchError, fetch_with_retry

    partition_selector = _validate_link_selector(pagination.get("partition_selector"))
    if partition_selector is None:
        raise ValueError("DOM partitioned pagination requires partition_selector")

    drop_params = pagination.get("partition_drop_params", [])
    if (
        not isinstance(drop_params, list)
        or len(drop_params) > 16
        or any(not isinstance(param, str) or not param for param in drop_params)
    ):
        raise ValueError("DOM partition_drop_params must be a list of at most 16 names")

    def canonicalize_partition_url(url: str, inherited_url: str = board_url) -> str:
        parts = urlsplit(url)
        inherited_parts = urlsplit(inherited_url)
        current_pairs = parse_qsl(parts.query, keep_blank_values=True)
        current_names = {name for name, _ in current_pairs}
        inherited_pairs = [
            (name, value)
            for name, value in parse_qsl(inherited_parts.query, keep_blank_values=True)
            if name not in current_names
        ]
        retained = [
            (name, value)
            for name, value in inherited_pairs + current_pairs
            if name not in drop_params
        ]
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(retained, doseq=True),
                parts.fragment,
            )
        )

    partition_urls = sorted(
        {
            canonicalize_partition_url(url)
            for url in _extract_links_static(
                initial_html,
                board_url,
                link_selector=partition_selector,
            )
        }
    )
    if not partition_urls:
        raise ValueError("DOM partitioned pagination found no partition links")
    if len(partition_urls) > _MAX_PAGINATION_PARTITIONS:
        raise ValueError(
            "DOM partitioned pagination found too many partitions "
            f"({len(partition_urls)} > {_MAX_PAGINATION_PARTITIONS})"
        )

    board_origin = urlsplit(board_url)[:2]
    if any(urlsplit(url)[:2] != board_origin for url in partition_urls):
        raise ValueError("DOM partitioned pagination requires same-origin partition links")

    transient_403 = pagination.get("transient_403", False)
    if not isinstance(transient_403, bool):
        raise ValueError("DOM pagination transient_403 must be a boolean")
    transport_attempts = _validated_transport_attempts(
        pagination.get("transport_attempts"), owner="DOM pagination"
    )
    partition_stateless = pagination.get("partition_stateless", False)
    if not isinstance(partition_stateless, bool):
        raise ValueError("DOM partition_stateless must be a boolean")
    fallback_selector_raw = pagination.get("partition_fallback_selector")
    fallback_selectors_raw = pagination.get("partition_fallback_selectors")
    cover_paths_raw = pagination.get("partition_cover_paths")
    configured_fallback_modes = sum(
        value is not None
        for value in (fallback_selector_raw, fallback_selectors_raw, cover_paths_raw)
    )
    if configured_fallback_modes > 1:
        raise ValueError(
            "DOM partition fallback requires at most one of partition_fallback_selector, "
            "partition_fallback_selectors, or partition_cover_paths"
        )
    if fallback_selectors_raw is not None:
        if (
            not isinstance(fallback_selectors_raw, list)
            or not 1 <= len(fallback_selectors_raw) <= 4
        ):
            raise ValueError("DOM partition_fallback_selectors requires one to four selectors")
        validated_fallback_selectors = [
            _validate_link_selector(value) for value in fallback_selectors_raw
        ]
        if any(value is None for value in validated_fallback_selectors):
            raise ValueError("DOM partition_fallback_selectors cannot contain null selectors")
        fallback_selectors = tuple(cast(str, value) for value in validated_fallback_selectors)
        if len(set(fallback_selectors)) != len(fallback_selectors):
            raise ValueError("DOM partition_fallback_selectors must be unique")
    elif fallback_selector_raw is not None:
        fallback_selector = _validate_link_selector(fallback_selector_raw)
        assert fallback_selector is not None
        fallback_selectors = (fallback_selector,)
    else:
        fallback_selectors = ()
    if cover_paths_raw is not None:
        if not isinstance(cover_paths_raw, list) or not 2 <= len(cover_paths_raw) <= 4:
            raise ValueError("DOM partition_cover_paths requires two to four selector paths")
        validated_cover_paths: list[tuple[str, ...]] = []
        for path in cover_paths_raw:
            if not isinstance(path, list) or not 1 <= len(path) <= 4:
                raise ValueError("DOM partition_cover_paths entries require one to four selectors")
            validated_path = [_validate_link_selector(value) for value in path]
            if any(value is None for value in validated_path):
                raise ValueError("DOM partition_cover_paths cannot contain null selectors")
            selector_path = tuple(cast(str, value) for value in validated_path)
            if len(set(selector_path)) != len(selector_path):
                raise ValueError("DOM partition_cover_paths paths must contain unique selectors")
            validated_cover_paths.append(selector_path)
        cover_paths = tuple(validated_cover_paths)
        if len(set(cover_paths)) != len(cover_paths):
            raise ValueError("DOM partition_cover_paths must be unique")
    else:
        cover_paths = ()
    count_regex_raw = pagination.get("partition_count_regex")
    if count_regex_raw is not None and not isinstance(count_regex_raw, str):
        raise ValueError("DOM partition_count_regex must be a string")
    count_regex = re.compile(count_regex_raw, re.IGNORECASE) if count_regex_raw else None
    result_limit = pagination.get("partition_result_limit")
    if result_limit is not None and (not isinstance(result_limit, int) or result_limit < 1):
        raise ValueError("DOM partition_result_limit must be a positive integer")
    validate_total = pagination.get("partition_validate_total", False)
    if not isinstance(validate_total, bool):
        raise ValueError("DOM partition_validate_total must be a boolean")
    if (fallback_selectors or cover_paths) and (count_regex is None or result_limit is None):
        raise ValueError(
            "DOM partition fallback requires partition_count_regex and partition_result_limit"
        )
    if cover_paths and not validate_total:
        raise ValueError("DOM partition_cover_paths requires partition_validate_total=true")
    if validate_total and count_regex is None:
        raise ValueError("DOM partition_validate_total requires partition_count_regex")

    request_headers = dict(public_request_headers or {})
    if partition_stateless:
        request_headers["Cookie"] = ""
    request_headers = request_headers or None
    semaphore = asyncio.Semaphore(_PAGINATION_PARTITION_CONCURRENCY)
    identity_transform = _build_url_identity_transform(url_transform)

    def extract_count(html: str, url: str) -> int:
        assert count_regex is not None
        tree = LexborHTMLParser(html)
        title = tree.css_first("title")
        match = count_regex.search(title.text(strip=True) if title is not None else "")
        if match is None:
            raise ValueError(
                f"DOM partition count not found; partition_sha256={_partition_sha256(url)}"
            )
        return int(match.group(1))

    async def fetch_partition(
        partition_url: str,
    ) -> tuple[str, set[str], int | None, int]:
        async with semaphore:
            html = await fetch_with_retry(
                client,
                partition_url,
                encoding=encoding,
                transient_403=transient_403,
                headers=request_headers,
                public_headers=bool(public_request_headers),
                retries=transport_attempts or 3,
            )
        if not html:
            raise PaginationFetchError(
                partition_url,
                attempts=1,
                last_error="empty partition",
            )
        _raise_if_bot_challenge(partition_url, html)
        initial_urls, matching_links = _extract_links_static_inventory(
            html,
            partition_url,
            url_matcher,
            link_selector,
        )
        count = extract_count(html, partition_url) if count_regex is not None else None
        if not initial_urls:
            if count is not None:
                raise _PartitionSnapshotChanged(
                    "DOM counted partition contains no job links",
                    reason="partition_empty",
                    observed=0,
                    advertised=count,
                    partition_url=partition_url,
                    pagination=_PaginationDiagnostics(pages=1, matching_links=matching_links),
                )
            raise ValueError(
                "DOM partition contains no job links; "
                f"partition_sha256={_partition_sha256(partition_url)}"
            )
        return html, initial_urls, count, matching_links

    async def gather_cancel_on_error(tasks):
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    primary_tasks = [asyncio.create_task(fetch_partition(url)) for url in partition_urls]
    primary_results = await gather_cancel_on_error(primary_tasks)

    if validate_total:
        expected_total = extract_count(initial_html, board_url)
        primary_total = sum(count or 0 for _, _, count, _ in primary_results)
        if primary_total != expected_total:
            raise _PartitionSnapshotChanged(
                "DOM primary partition counts do not match listing total",
                reason="primary_partition_total",
                observed=primary_total,
                advertised=expected_total,
            )
    else:
        expected_total = None

    partition_requests = len(partition_urls)

    async def paginate_partition(
        partition_url: str,
        initial_urls: set[str],
        initial_matching_links: int,
    ) -> tuple[set[str], _PaginationDiagnostics]:
        diagnostics = _PaginationDiagnostics()
        urls = await _paginate_urls(
            partition_url,
            pagination,
            initial_urls,
            client,
            url_matcher=url_matcher,
            url_transform=url_transform,
            encoding=encoding,
            link_selector=link_selector,
            request_headers=request_headers,
            public_headers=bool(public_request_headers),
            request_semaphore=semaphore,
            diagnostics=diagnostics,
            initial_matching_links=initial_matching_links,
        )
        return urls, diagnostics

    async def fetch_children(
        partition_url: str,
        html: str,
        selector: str,
    ) -> tuple[list[str], list[tuple[str, set[str], int | None, int]]]:
        nonlocal partition_requests
        child_urls = sorted(
            {
                canonicalize_partition_url(url, partition_url)
                for url in _extract_links_static(
                    html,
                    partition_url,
                    link_selector=selector,
                )
            }
        )
        if not child_urls:
            raise ValueError(
                "DOM oversized partition has no fallback links; "
                f"partition_sha256={_partition_sha256(partition_url)}"
            )
        if any(urlsplit(url)[:2] != board_origin for url in child_urls):
            raise ValueError("DOM partition fallback requires same-origin links")
        partition_requests += len(child_urls)
        if partition_requests > _MAX_PAGINATION_PARTITIONS:
            raise ValueError(
                "DOM partition fallback would exceed the global partition limit "
                f"({partition_requests} > {_MAX_PAGINATION_PARTITIONS})"
            )
        child_tasks = [asyncio.create_task(fetch_partition(url)) for url in child_urls]
        return child_urls, await gather_cancel_on_error(child_tasks)

    expanded: list[tuple[str, str, set[str], int | None, int]] = []

    async def expand_partition(
        partition_url: str,
        result: tuple[str, set[str], int | None, int],
        fallback_index: int,
    ) -> None:
        nonlocal partition_requests
        html, initial_urls, count, matching_links = result
        if result_limit is None or count is None or count <= result_limit:
            expanded.append((partition_url, html, initial_urls, count, matching_links))
            return
        if fallback_index >= len(fallback_selectors):
            raise ValueError(
                "DOM partition exceeds result limit without another fallback selector "
                f"({count} > {result_limit}); "
                f"partition_sha256={_partition_sha256(partition_url)}"
            )

        child_urls, child_results = await fetch_children(
            partition_url,
            html,
            fallback_selectors[fallback_index],
        )
        child_total = sum(child_count or 0 for _, _, child_count, _ in child_results)
        if child_total != count:
            raise _PartitionSnapshotChanged(
                "DOM fallback partition counts do not match parent total",
                reason="fallback_partition_total",
                observed=child_total,
                advertised=count,
                partition_url=partition_url,
            )
        for child_url, child_result in zip(child_urls, child_results, strict=True):
            await expand_partition(child_url, child_result, fallback_index + 1)

    async def collect_cover_path(
        partition_url: str,
        result: tuple[str, set[str], int | None, int],
        selectors: tuple[str, ...],
    ) -> tuple[set[str], int, int]:
        """Collect one independently incomplete path through a facet hierarchy."""
        html, initial_urls, count, matching_links = result
        if result_limit is None or count is None or count <= result_limit:
            urls, diagnostics = await paginate_partition(
                partition_url,
                initial_urls,
                matching_links,
            )
            if count is not None and len(urls) != count:
                raise _PartitionSnapshotChanged(
                    "DOM partition URL count does not match advertised count",
                    reason="partition_url_count",
                    observed=len(urls),
                    advertised=count,
                    partition_url=partition_url,
                    pagination=diagnostics,
                )
            return urls, len(urls), 1
        if not selectors:
            raise ValueError(
                "DOM partition cover path ended before reaching bounded leaves "
                f"({count} > {result_limit}); "
                f"partition_sha256={_partition_sha256(partition_url)}"
            )

        child_urls, child_results = await fetch_children(partition_url, html, selectors[0])
        child_tasks = [
            asyncio.create_task(collect_cover_path(child_url, child_result, selectors[1:]))
            for child_url, child_result in zip(child_urls, child_results, strict=True)
        ]
        collected = await gather_cancel_on_error(child_tasks)
        path_raw_urls: set[str] = set()
        memberships = 0
        leaves = 0
        for urls, child_memberships, child_leaves in collected:
            path_raw_urls.update(urls)
            memberships += child_memberships
            leaves += child_leaves
        path_urls, _ = _dedupe_by_identity(path_raw_urls, identity_transform)
        return path_urls, memberships, leaves

    async def collect_cover_partition(
        partition_url: str,
        result: tuple[str, set[str], int | None, int],
    ) -> tuple[set[str], int, int]:
        """Require redundant, independently incomplete facet paths to cover a parent."""
        count = result[2]
        assert count is not None
        path_tasks = [
            asyncio.create_task(collect_cover_path(partition_url, result, selectors))
            for selectors in cover_paths
        ]
        collected = await gather_cancel_on_error(path_tasks)
        covered_raw_urls: set[str] = set()
        memberships = 0
        leaves = 0
        for urls, path_memberships, path_leaves in collected:
            covered_raw_urls.update(urls)
            memberships += path_memberships
            leaves += path_leaves
        covered_urls, covered_identities = _dedupe_by_identity(
            covered_raw_urls,
            identity_transform,
        )
        if len(covered_identities) != count:
            raise _PartitionSnapshotChanged(
                "DOM redundant partition paths do not cover their parent total",
                reason="partition_cover_total",
                observed=len(covered_identities),
                advertised=count,
                partition_url=partition_url,
                union=_PartitionUnionDiagnostics(
                    partitions=leaves,
                    partition_memberships=memberships,
                    unique_raw_urls=len(covered_raw_urls),
                    unique_identities=len(covered_identities),
                ),
            )
        return covered_urls, memberships, leaves

    covered_partitions: list[tuple[set[str], int, int]] = []
    for partition_url, primary_result in zip(partition_urls, primary_results, strict=True):
        count = primary_result[2]
        if cover_paths and result_limit is not None and count is not None and count > result_limit:
            covered_partitions.append(await collect_cover_partition(partition_url, primary_result))
        else:
            await expand_partition(partition_url, primary_result, 0)

    covered_leaves = sum(leaves for _, _, leaves in covered_partitions)
    if len(expanded) + covered_leaves > _MAX_PAGINATION_PARTITIONS:
        raise ValueError(
            "DOM partition expansion found too many partitions "
            f"({len(expanded) + covered_leaves} > {_MAX_PAGINATION_PARTITIONS})"
        )

    tasks = [
        asyncio.create_task(paginate_partition(url, initial_urls, initial_matching_links))
        for url, _, initial_urls, _, initial_matching_links in expanded
    ]
    partition_results = await gather_cancel_on_error(tasks)

    all_raw_urls: set[str] = set()
    partition_memberships = 0
    partition_leaves = len(expanded)
    for covered_urls, covered_memberships, covered_leaf_count in covered_partitions:
        all_raw_urls.update(covered_urls)
        partition_memberships += covered_memberships
        partition_leaves += covered_leaf_count
    for partition_num, (expanded_partition, partition_result) in enumerate(
        zip(expanded, partition_results, strict=True), start=1
    ):
        partition_url, _, _, partition_count, _ = expanded_partition
        partition_urls_found, diagnostics = partition_result
        if partition_count is not None and len(partition_urls_found) != partition_count:
            raise _PartitionSnapshotChanged(
                "DOM partition URL count does not match advertised count",
                reason="partition_url_count",
                observed=len(partition_urls_found),
                advertised=partition_count,
                partition_url=partition_url,
                pagination=diagnostics,
            )
        partition_memberships += len(partition_urls_found)
        all_raw_urls.update(partition_urls_found)
        _, current_identities = _dedupe_by_identity(all_raw_urls, identity_transform)
        log.debug(
            "dom.pagination.partition",
            partition=partition_num,
            partitions=len(expanded),
            partition_urls=len(partition_urls_found),
            total=len(current_identities),
        )

    all_urls, all_identities = _dedupe_by_identity(all_raw_urls, identity_transform)
    if expected_total is not None and len(all_identities) != expected_total:
        raise _PartitionSnapshotChanged(
            "DOM partition union does not match listing total",
            reason="partition_union_total",
            observed=len(all_identities),
            advertised=expected_total,
            union=_PartitionUnionDiagnostics(
                partitions=partition_leaves,
                partition_memberships=partition_memberships,
                unique_raw_urls=len(all_raw_urls),
                unique_identities=len(all_identities),
            ),
        )

    return all_urls


async def _paginate_partitioned_urls(
    board_url: str,
    pagination: dict,
    client: httpx.AsyncClient,
    url_matcher: re.Pattern | None,
    url_transform: dict | None,
    encoding: str | None,
    link_selector: str | None,
    public_request_headers: dict[str, str] | None = None,
) -> set[str]:
    """Collect a counted facet snapshot with bounded convergence retries.

    The listing is part of the counted snapshot: it owns both the advertised
    total and the primary facet links. Refetch it on every attempt rather than
    comparing a fresh partition pass with the caller's earlier discovery
    fetch. At most four attempts use 1/2/4-second backoff between retries;
    repeated churn still fails closed.
    """
    from src.shared.http_retry import PaginationFetchError, fetch_with_retry

    for attempt in range(1, _PARTITION_SNAPSHOT_ATTEMPTS + 1):
        try:
            listing_html = await fetch_with_retry(
                client,
                board_url,
                transient_403=True,
                retryable_statuses={202},
                encoding=encoding,
                max_chars=500_000,
                headers=public_request_headers,
                public_headers=bool(public_request_headers),
            )
            if not listing_html:
                raise PaginationFetchError(
                    board_url,
                    attempts=1,
                    last_error="empty partition listing",
                )
            _raise_if_bot_challenge(board_url, listing_html)
            return await _paginate_partitioned_urls_once(
                board_url,
                listing_html,
                pagination,
                client,
                url_matcher,
                url_transform,
                encoding,
                link_selector,
                public_request_headers,
            )
        except _PartitionSnapshotChanged as exc:
            retrying = attempt < _PARTITION_SNAPSHOT_ATTEMPTS
            log.warning(
                "dom.pagination.partition_snapshot_changed",
                board_url=board_url,
                attempt=attempt,
                max_attempts=_PARTITION_SNAPSHOT_ATTEMPTS,
                retrying=retrying,
                error=str(exc),
                **exc.log_fields(),
            )
            if not retrying:
                raise
            await asyncio.sleep(_PARTITION_SNAPSHOT_RETRY_DELAY * 2 ** (attempt - 1))
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# can_handle — static probe for link discovery
# ---------------------------------------------------------------------------


def _is_nyc_council_jobs_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.casefold() == "https"
        and (parsed.hostname or "").casefold() == "council.nyc.gov"
        and parsed.username is None
        and parsed.password is None
        and port in {None, 443}
        and parsed.path in {"/jobs", "/jobs/"}
        and not parsed.query
        and not parsed.fragment
    )


def _nyc_council_jobs_probe_config(html: str, url: str) -> dict | None:
    """Return the fail-closed embedded-array preset for NYC Council jobs."""
    if not _is_nyc_council_jobs_url(url) or "let jobAdArray" not in html or "post_name" not in html:
        return None

    script_json_links = {
        "variable": "jobAdArray",
        "url_field": "post_name",
        "url_template": "https://council.nyc.gov/jobs/{value}/",
    }
    url_filter = r"^https://council\.nyc\.gov/jobs/[^/?#]+/$"
    try:
        config = _validated_script_json_links(script_json_links)
        assert config is not None
        urls = _extract_script_json_links(
            html,
            url,
            config,
            re.compile(url_filter),
        )
    except ValueError:
        return None
    return {
        "urls": len(urls),
        "script_json_links": script_json_links,
        "url_filter": url_filter,
        "request_headers": {"User-Agent": _NYC_COUNCIL_JOBS_USER_AGENT},
    }


def _jobtoolz_probe_config(html: str, url: str) -> dict | None:
    """Return a fail-closed preset for Jobtoolz's Alpine listing payload."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold()
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.casefold() != "https"
        or not host.endswith(".jobtoolz.com")
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or "window.jobComponent(" not in html
    ):
        return None

    script_json_links = {
        "function": "jobComponent",
        "argument_index": 0,
        "url_field": "url",
        "url_template": "{value}",
        "html_unescape": True,
    }
    try:
        config = _validated_script_json_links(script_json_links)
        assert config is not None
        urls = _extract_script_json_links(html, url, config, None)
    except ValueError:
        return None
    return {
        "urls": len(urls),
        "jobtoolz_tenant": host.removesuffix(".jobtoolz.com"),
        "script_json_links": script_json_links,
        "require_jsonld_jobposting": True,
    }


def _bigredsky_probe_config(html: str, url: str) -> dict | None:
    """Return the verified partial-rich preset for Bunge's BigRedSky board.

    BigRedSky tenants vary in table columns and detail templates, so this
    detector intentionally fails closed for every other tenant. Bunge's detail
    pages do not consistently repeat the authoritative listing locations.
    """

    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold()
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.casefold() != "https"
        or host != _BUNGE_BIGREDSKY_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.path.rstrip("/").casefold() != "/page.php"
        or "brs_report_table_16" not in html
        or "BigRedSky e-Recruitment" not in html
    ):
        return None

    origin = f"https://{parsed.netloc}"
    detail_pattern = (
        rf"^{re.escape(origin)}/page\.php\?pageID=160&"
        r"(?:windowUID=\d+&)?AdvertID=\d+$"
    )
    try:
        rich_rows = dict(_BIGREDSKY_RICH_ROWS)
        config = _validated_rich_rows(rich_rows)
        assert config is not None
        jobs = _extract_rich_rows_static(
            html,
            url,
            config,
            re.compile(detail_pattern),
        )
    except ValueError:
        return None
    return {
        "urls": len(jobs),
        "bunge_bigredsky_board": True,
        "rich_rows": rich_rows,
        "url_filter": detail_pattern,
        "pagination": {
            "param_name": "reload_data[firstRow]",
            "start": 0,
            "increment": 20,
            "max_pages": 50,
            "transient_403": True,
        },
        "empty_states": [
            {
                "selector": "#brs_jbcontent",
                "contains_text": "There are no positions available currently.",
                "forbidden_link_selector": (
                    "#brs_report_table_16 a[href*='pageID=160'][href*='AdvertID=']"
                ),
            }
        ],
    }


def _oracle_adf_probe_config(html: str, url: str) -> dict | None:
    """Recognize Oracle ADF job lists whose rows expose only PPR actions."""
    if "Created by Oracle ADF" not in html:
        return None
    tree = LexborHTMLParser(html)
    rows = tree.css("[role='gridcell'][data-afrRK]")
    if not rows or len(rows) > _MAX_ORACLE_ADF_JOB_IDS:
        return None
    for row in rows:
        if (
            row.css_first("a[id$='l1_view']") is None
            or row.css_first("[id$='ol1']") is None
            or row.css_first("[id$='of4']") is None
        ):
            return None

    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc or not parts.path:
        return None
    canonical_board_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    escaped = re.escape(canonical_board_url)
    job_url_pattern = rf"^{escaped}(?:;[^?#]+)?\?jobId=[1-9]\d{{0,15}}$"
    return {
        "urls": len(rows),
        "render": True,
        "wait": "domcontentloaded",
        "timeout": 30_000,
        "oracle_adf_job_ids": {
            "max_items": min(_MAX_ORACLE_ADF_JOB_IDS, max(100, len(rows) * 4)),
            "max_scan": min(_MAX_ORACLE_ADF_ID_SCAN, max(1_000, len(rows) * 40)),
        },
        "url_filter": job_url_pattern,
        "url_allowlist": job_url_pattern,
        "url_transform": {
            "find": rf"^{escaped}(?:;[^?#]+)?\?jobId=([1-9]\d{{0,15}})$",
            "replace": f"{canonical_board_url}?jobId=\\1",
        },
    }


def _numbered_listing_child_probe_config(html: str, url: str) -> dict | None:
    """Recognize numbered detail links nested directly below a listing URL.

    Some server-rendered career sites use plural listing paths such as
    ``/vacancies`` while their detail URLs are direct children ending in a
    stable numeric identifier.  The fallback keyword probe can miss those
    children (``vacancies`` is not a substring of ``vacancy``) and instead
    select an unrelated ``/career`` navigation link.  Restrict this preset to
    same-origin, direct-child URLs with a numeric identity so ordinary careers
    marketing pages are not treated as job inventories.
    """

    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 80, 443}
    ):
        return None

    board_path = parsed.path.rstrip("/")
    if not board_path or board_path.rsplit("/", 1)[-1].casefold() not in _NUMBERED_LISTING_PATHS:
        return None

    origin = f"{parsed.scheme.casefold()}://{parsed.netloc.casefold()}"
    detail_pattern = (
        rf"(?i)^{re.escape(origin + board_path)}/"
        r"[^/?#]*\d[^/?#]*/?(?:[?#].*)?$"
    )
    matcher = re.compile(detail_pattern)
    urls = _extract_links_static(html, url, matcher)
    if not urls:
        return None
    return {"urls": len(urls), "url_filter": detail_pattern}


async def can_handle(url: str, client: httpx.AsyncClient, pw=None) -> dict | None:
    """Probe whether *url* has discoverable job links via static fetch.

    Returns metadata dict when job links are found, None otherwise.
    """
    hotelcareer = _hotelcareer_probe_config(url)
    if hotelcareer is not None:
        return hotelcareer

    vagas = _vagas_probe_config(url)
    if vagas is not None:
        return vagas

    from src.core.monitors import fetch_page_text

    html = await fetch_page_text(url, client)
    is_nyc_council_jobs = _is_nyc_council_jobs_url(url)
    if not html and is_nyc_council_jobs:
        from src.shared.http_retry import fetch_with_retry

        html = await fetch_with_retry(
            client,
            url,
            headers={"User-Agent": _NYC_COUNCIL_JOBS_USER_AGENT},
            public_headers=True,
            transient_403=True,
            max_chars=None,
        )
    if not html:
        return None

    from src.core.monitors import tupu360_listing

    if tupu360_listing.is_listing_url(url):
        try:
            total, _ = tupu360_listing.parse_page(html, url)
        except ValueError:
            return None
        return {"tupu360_listing": True, "urls": total}

    if _MY_JOB_SHOP_BOOTSTRAP_MARKER in html:
        # Provider pages place a large inline design-system stylesheet before
        # their SSR job-link payload. The generic 500k probe preview ends in
        # that stylesheet, so stream the complete page through a finite cap
        # before deciding whether current offer links are present.
        from src.shared.http_retry import fetch_text_page_with_retry

        html = await fetch_text_page_with_retry(
            client,
            url,
            retryable_statuses={202, 401, 403},
            end_of_pagination_statuses=(),
            require_nonempty=True,
            max_bytes=_MAX_MY_JOB_SHOP_BODY_BYTES,
        )
        if not html:
            return None

    nyc_council_jobs = _nyc_council_jobs_probe_config(html, url)
    if nyc_council_jobs is not None:
        return nyc_council_jobs

    jobtoolz = _jobtoolz_probe_config(html, url)
    if jobtoolz is not None:
        return jobtoolz

    bigredsky = _bigredsky_probe_config(html, url)
    if bigredsky is not None:
        return bigredsky

    oracle_adf = _oracle_adf_probe_config(html, url)
    if oracle_adf is not None:
        return oracle_adf

    dualoo = _dualoo_probe_config(html, url)
    if dualoo is not None:
        return dualoo

    my_job_shop = _my_job_shop_probe_config(html, url)
    if my_job_shop is not None:
        return my_job_shop

    yousty = _yousty_probe_config(html, url)
    if yousty is not None:
        return yousty

    lucca = _lucca_probe_config(html, url)
    if lucca is not None:
        return lucca

    lg_portal = _lg_portal_probe_config(html, url)
    if lg_portal is not None:
        return lg_portal

    prospective = _prospective_probe_config(html, url)
    if prospective is not None:
        return prospective

    kontact = _kontact_probe_config(html, url)
    if kontact is not None:
        return kontact

    talentsoft = _talentsoft_probe_config(html, url)
    if talentsoft is not None:
        return talentsoft

    jposting = _jposting_probe_config(html, url)
    if jposting is not None:
        return jposting

    rexx = _rexx_probe_config(html, url)
    if rexx is not None:
        return rexx

    erecruit = _erecruit_probe_config(html, url)
    if erecruit is not None:
        return erecruit

    talentlink = _talentlink_probe_config(html, url)
    if talentlink is not None:
        return talentlink

    numbered_listing_child = _numbered_listing_child_probe_config(html, url)
    if numbered_listing_child is not None:
        return numbered_listing_child

    urls = _extract_links_static(html, url)
    linkedin_urls = {candidate for candidate in urls if _is_linkedin_job_url(candidate)}
    if linkedin_urls and len(linkedin_urls) * 2 >= len(urls):
        # Normal LinkedIn detail pages commonly return HTTP 999 or an authwall
        # to crawler traffic.  Their public guest endpoint serves the same job
        # content without authentication, so make that stable rewrite part of
        # the probe-generated DOM config.
        return {
            "urls": len(linkedin_urls),
            "url_filter": _LINKEDIN_JOB_FILTER,
            "url_transform": dict(_LINKEDIN_JOB_TRANSFORM),
        }
    if urls:
        return {"urls": len(urls)}
    return None


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


async def _dom_discover_once(
    board: dict,
    client: httpx.AsyncClient | None = None,
    pw=None,
) -> set[str] | list[DiscoveredJob] | MonitorResult:
    """Discover job URLs from a career page.

    ``include_board_url`` is an explicit escape hatch for boards whose URL
    is itself a job-detail document (for example, a directly linked PDF).
    The normal fetch still runs first, so a removed document enters the
    recoverable board-gone confirmation path.

    ``fetch_url_transform`` rewrites only the static single-page listing read
    URL. Extracted URLs retain their fetched representation until the normal
    dispatcher ``url_transform`` canonicalizes them. This keeps the official
    board URL as configuration identity when a read-only rendering gateway is
    required to reach the public page.
    """
    if client is None:
        raise ValueError("DOM monitor requires an HTTP client")
    metadata = board.get("metadata") or {}
    board_url = board["board_url"]
    if metadata.get("tupu360_listing") is True:
        from src.core.monitors.tupu360_listing import discover

        return await discover(board_url, client)
    transport_attempts = _validated_transport_attempts(
        metadata.get("transport_attempts"), owner="DOM monitor"
    )
    fetch_board_url = transformed_fetch_url(
        board_url,
        metadata.get("fetch_url_transform"),
        owner="DOM monitor",
    )

    yousty_organization = metadata.get("yousty_organization")
    if yousty_organization is not None and (
        not isinstance(yousty_organization, str)
        or _YOUSTY_ORGANIZATION_RE.fullmatch(yousty_organization) is None
    ):
        raise ValueError("DOM monitor yousty_organization must be a valid provider identity")

    prospective_board = metadata.get("prospective_board")
    if prospective_board is not None and (
        not isinstance(prospective_board, str)
        or re.fullmatch(r"[1-9]\d{0,11}", prospective_board) is None
    ):
        raise ValueError("DOM monitor prospective_board must be a valid medium identity")
    prospective_canonical_path = _validated_prospective_canonical_path(
        metadata.get("prospective_canonical_path")
    )
    if prospective_canonical_path is not None and prospective_board is None:
        raise ValueError("DOM monitor prospective_canonical_path requires prospective_board")

    request_headers = validated_public_request_headers(
        metadata.get("request_headers"), owner="DOM monitor"
    )

    render = metadata.get("render", False)
    if render and request_headers:
        raise ValueError("DOM monitor request_headers are supported only when render=false")
    actions = metadata.get("actions")
    pagination = metadata.get("pagination")
    advertised_ranges = _validated_pagination_advertised_ranges(pagination)
    url_matcher = _build_url_matcher(metadata.get("url_filter"))
    url_transform = metadata.get("url_transform")
    link_selector = _validate_link_selector(metadata.get("link_selector"))
    onclick_selector = _validate_css_selector(
        metadata.get("onclick_selector"), name="onclick_selector", native_own_text=True
    )
    if link_selector is not None and onclick_selector is not None:
        raise ValueError("DOM monitor link_selector and onclick_selector are mutually exclusive")
    oracle_adf_job_ids = _validated_oracle_adf_job_ids(metadata.get("oracle_adf_job_ids"))
    title_matched_url_scan = _validated_title_matched_url_scan(
        metadata.get("title_matched_url_scan")
    )
    empty_selector = _validate_css_selector(metadata.get("empty_selector"), name="empty_selector")
    empty_states = _validated_empty_state_list(metadata.get("empty_states"))
    empty_text = metadata.get("empty_text")
    if empty_text is not None and (
        not isinstance(empty_text, str)
        or not empty_text.strip()
        or len(empty_text) > 256
        or "\x00" in empty_text
    ):
        raise ValueError("DOM monitor empty_text must be non-empty text up to 256 chars")
    if isinstance(empty_text, str):
        empty_text = empty_text.strip()
    if empty_states and (empty_selector is not None or empty_text is not None):
        raise ValueError(
            "DOM monitor empty_states cannot be combined with empty_selector or empty_text"
        )
    configured_empty_states = empty_states
    if empty_selector is not None:
        configured_empty_states = ((empty_selector, empty_text, False, None, None, None),)
    empty_state_name = "empty_states" if empty_states else "empty_selector"
    advertised_total = _validated_advertised_total_config(metadata.get("advertised_total"))
    rich_rows = _validated_rich_rows(metadata.get("rich_rows"))
    script_json_links = _validated_script_json_links(metadata.get("script_json_links"))
    script_json_jobs: list[DiscoveredJob] | None = None
    if script_json_links is not None and (
        render
        or actions
        or pagination
        or rich_rows is not None
        or link_selector is not None
        or onclick_selector is not None
        or configured_empty_states
        or advertised_total is not None
        or metadata.get("include_board_url")
        or metadata.get("fetch_url_transform")
    ):
        raise ValueError("DOM monitor script_json_links supports static single-page discovery only")

    if oracle_adf_job_ids is not None:
        if not render:
            raise ValueError("DOM monitor oracle_adf_job_ids requires render=true")
        if (
            pagination
            or link_selector is not None
            or onclick_selector is not None
            or rich_rows is not None
            or configured_empty_states
            or metadata.get("include_board_url")
        ):
            raise ValueError(
                "DOM monitor oracle_adf_job_ids supports rendered single-page "
                "discovery only and cannot be combined with link_selector, "
                "onclick_selector, rich_rows, "
                "empty-state configuration, pagination, or include_board_url"
            )
    if onclick_selector is not None and (
        render
        or actions
        or pagination
        or rich_rows is not None
        or metadata.get("include_board_url")
        or metadata.get("fetch_url_transform")
    ):
        raise ValueError("DOM monitor onclick_selector supports static single-page discovery only")
    if title_matched_url_scan is not None and (
        render
        or actions
        or pagination
        or oracle_adf_job_ids is not None
        or rich_rows is not None
        or script_json_links is not None
        or link_selector is not None
        or configured_empty_states
        or advertised_total is not None
        or metadata.get("include_board_url")
        or metadata.get("fetch_url_transform")
    ):
        raise ValueError(
            "DOM monitor title_matched_url_scan supports static single-page discovery only"
        )
    if advertised_ranges is not None and (
        render
        or rich_rows is not None
        or (isinstance(pagination, dict) and pagination.get("partition_selector"))
    ):
        raise ValueError("DOM pagination advertised_ranges supports static URL pagination only")
    if rich_rows is not None and rich_rows[5] is not None and pagination:
        raise ValueError(
            "DOM monitor rich_rows total_selector supports single-page extraction only"
        )
    if prospective_board is not None and (
        render
        or rich_rows is None
        or rich_rows[5] is None
        or not configured_empty_states
        or pagination
    ):
        raise ValueError(
            "DOM monitor Prospective preset requires static single-page rich rows with "
            "an exact total and explicit zero proof"
        )
    require_jsonld_jobposting = metadata.get("require_jsonld_jobposting", False)
    if not isinstance(require_jsonld_jobposting, bool):
        raise ValueError("DOM monitor require_jsonld_jobposting must be a boolean")
    require_unexpired_pdf = _validated_unexpired_pdf_config(metadata.get("require_unexpired_pdf"))
    require_pdf_text = _validated_pdf_text_config(metadata.get("require_pdf_text"))
    exclude_detail_selector = _validate_css_selector(
        metadata.get("exclude_detail_selector"),
        name="exclude_detail_selector",
    )
    inactive_detail_states = _validated_inactive_detail_states(
        metadata.get("inactive_detail_states")
    )
    fingerprint_response = _validated_response_fingerprint_config(
        metadata.get("fingerprint_response")
    )
    encoding = metadata.get("encoding")
    if encoding is not None:
        if not isinstance(encoding, str) or not encoding:
            raise ValueError("DOM monitor encoding must be a non-empty codec name")
        codecs.lookup(encoding)

    if not render and actions:
        log.warning(
            "dom.misconfiguration",
            board_url=board_url,
            detail="actions require render=true; overriding render to true",
        )
        render = True

    if fetch_board_url != board_url and (
        render
        or pagination
        or rich_rows is not None
        or advertised_total is not None
        or prospective_board is not None
        or title_matched_url_scan is not None
        or require_jsonld_jobposting
        or require_unexpired_pdf is not None
        or require_pdf_text is not None
        or exclude_detail_selector is not None
        or inactive_detail_states
        or fingerprint_response is not None
    ):
        raise ValueError(
            "DOM monitor fetch_url_transform supports static single-page discovery only"
        )

    if rich_rows is not None and (
        metadata.get("include_board_url")
        or require_jsonld_jobposting
        or require_unexpired_pdf is not None
        or require_pdf_text is not None
        or exclude_detail_selector is not None
        or inactive_detail_states
        or fingerprint_response is not None
    ):
        raise ValueError(
            "DOM monitor rich_rows is incompatible with detail verification and direct-board mode"
        )

    if advertised_total is not None and (
        render
        or rich_rows is not None
        or metadata.get("include_board_url")
        or link_selector is None
    ):
        raise ValueError("DOM monitor advertised_total requires static link-selector discovery")

    if inactive_detail_states and (
        render or pagination or (link_selector is None and onclick_selector is None)
    ):
        raise ValueError(
            "DOM monitor inactive_detail_states requires static single-page selector discovery"
        )

    if configured_empty_states:
        if link_selector is None and onclick_selector is None and rich_rows is None:
            raise ValueError(
                f"DOM monitor {empty_state_name} requires link_selector, "
                "onclick_selector, or rich_rows"
            )
        if (
            (pagination and advertised_ranges is None and rich_rows is None)
            or metadata.get("include_board_url")
            or require_jsonld_jobposting
        ):
            raise ValueError(f"DOM monitor {empty_state_name} supports single-page extraction only")
        if encoding is not None:
            raise ValueError(
                f"DOM monitor {empty_state_name} does not support an encoding override"
            )
    elif empty_text is not None:
        raise ValueError("DOM monitor empty_text requires empty_selector")

    contract_html: str | None = None
    if render:
        combined = {**metadata, "_board_url": board_url}

        if pw is not None:
            async with open_page(
                pw,
                combined,
                use_proxy=bool(metadata.get("proxy")),
                target_url=board_url,
            ) as page:
                if rich_rows is not None:
                    jobs = await _extract_rich_rows_rendered(
                        page,
                        combined,
                        rich_rows,
                        url_matcher,
                        client,
                        configured_empty_states,
                    )
                else:
                    urls = await _extract_links_rendered(page, combined, url_matcher, client)
                    if configured_empty_states:
                        _validate_explicit_empty_states(
                            await safe_content(page), configured_empty_states, urls, board_url
                        )
                    if pagination:
                        browser_page = page if pagination.get("browser") else None
                        urls = await _paginate_urls(
                            board_url,
                            pagination,
                            urls,
                            client,
                            browser_page,
                            url_matcher,
                            url_transform,
                            encoding,
                            link_selector,
                        )
        else:
            try:
                from playwright.async_api import async_playwright
            except ImportError as err:
                raise RuntimeError(
                    "playwright is required for the dom monitor with render=true. "
                    "Install with: uv sync --group dev && uv run playwright install chromium"
                ) from err

            async with (
                async_playwright() as p,
                open_page(
                    p,
                    combined,
                    use_proxy=bool(metadata.get("proxy")),
                    target_url=board_url,
                ) as page,
            ):
                if rich_rows is not None:
                    jobs = await _extract_rich_rows_rendered(
                        page,
                        combined,
                        rich_rows,
                        url_matcher,
                        client,
                        configured_empty_states,
                    )
                else:
                    urls = await _extract_links_rendered(page, combined, url_matcher, client)
                    if configured_empty_states:
                        _validate_explicit_empty_states(
                            await safe_content(page), configured_empty_states, urls, board_url
                        )
                    if pagination:
                        browser_page = page if pagination.get("browser") else None
                        urls = await _paginate_urls(
                            board_url,
                            pagination,
                            urls,
                            client,
                            browser_page,
                            url_matcher,
                            url_transform,
                            encoding,
                            link_selector,
                        )
        if rich_rows is not None:
            log.info("dom.complete", board_url=board_url, urls_found=len(jobs), render=True)
            if len(jobs) > MAX_URLS:
                log.warning("dom.truncated", total=len(jobs), cap=MAX_URLS)
                return truncated_rich_result(jobs)
            return jobs
    else:
        from src.shared.http_retry import (
            PaginationFetchError,
            fetch_text_page_with_retry,
            fetch_with_retry,
        )

        try:
            if configured_empty_states or metadata.get("my_job_shop"):
                # Authoritative empty markers and My Job Shop's offer payload
                # may follow large inline assets, but the body still needs a
                # finite streaming cap before it is handed to the HTML parser.
                html = await fetch_text_page_with_retry(
                    client,
                    fetch_board_url,
                    headers=request_headers or None,
                    public_headers=bool(request_headers),
                    retryable_statuses={202, 401, 403},
                    end_of_pagination_statuses=(),
                    require_nonempty=True,
                    max_bytes=(
                        _MAX_MY_JOB_SHOP_BODY_BYTES
                        if metadata.get("my_job_shop")
                        else _MAX_EXPLICIT_EMPTY_BODY_BYTES
                    ),
                    retries=transport_attempts or 3,
                )
            else:
                html = await fetch_with_retry(
                    client,
                    fetch_board_url,
                    headers=request_headers or None,
                    public_headers=bool(request_headers),
                    transient_403=True,
                    retryable_statuses={202},
                    end_of_pagination_statuses=(),
                    fail_on_nonretryable_status=True,
                    encoding=encoding,
                    # Rich rows are authoritative structured input. The shared
                    # 500k listing-preview limit can cut a complete trailing row
                    # and make a partial inventory look healthy.
                    max_chars=None
                    if rich_rows is not None
                    or script_json_links is not None
                    or onclick_selector is not None
                    or title_matched_url_scan is not None
                    else 500_000,
                    retries=transport_attempts or 3,
                )
        except PaginationFetchError as exc:
            if exc.last_status in _BOARD_GONE_STATUSES:
                raise BoardGoneError(
                    f"DOM board root returned HTTP {exc.last_status}",
                    url=fetch_board_url,
                    status_code=exc.last_status,
                ) from exc
            raise

        if not html:
            log.warning("dom.fetch_failed", board_url=board_url)
            if configured_empty_states:
                raise ValueError(
                    "DOM monitor found no job links and did not match the configured explicit "
                    "empty state"
                )
            return set()
        contract_html = html
        _raise_if_bot_challenge(fetch_board_url, html)
        if prospective_board is not None:
            detected_medium = _prospective_provider_medium(html, board_url)
            if detected_medium is None:
                raise ValueError(
                    "DOM monitor Prospective provider identity proof is missing or ambiguous"
                )
            if detected_medium != prospective_board:
                raise ValueError(
                    "DOM monitor configured Prospective medium does not match listing assets"
                )
            if (
                prospective_canonical_path is None
                and LexborHTMLParser(html).css_first(
                    "#jobs-list .job a.job-title[href], .jobsList li a.job[href]"
                )
                is not None
            ):
                raise ValueError(
                    "DOM monitor Prospective positive inventory requires prospective_canonical_path"
                )
        if title_matched_url_scan is not None:
            urls = await _extract_title_matched_url_scan(
                html,
                board_url,
                client,
                title_matched_url_scan,
                url_matcher,
            )
        elif rich_rows is not None:
            jobs = _extract_rich_rows_static(
                html,
                board_url,
                rich_rows,
                url_matcher,
                allow_empty=bool(configured_empty_states),
                url_canonicalizer=(
                    None
                    if prospective_board is None or prospective_canonical_path is None
                    else lambda job_url: _canonicalize_prospective_job_url(
                        job_url,
                        board_url,
                        prospective_canonical_path,
                    )
                ),
            )
            if configured_empty_states:
                _validate_explicit_empty_states(
                    html,
                    configured_empty_states,
                    {job.url for job in jobs},
                    board_url,
                )
            if pagination and jobs:
                jobs = await _paginate_rich_rows(
                    board_url,
                    pagination,
                    jobs,
                    client,
                    rich_rows,
                    url_matcher,
                    encoding,
                )
            log.info("dom.complete", board_url=board_url, urls_found=len(jobs), render=False)
            if len(jobs) > MAX_URLS:
                log.warning("dom.truncated", total=len(jobs), cap=MAX_URLS)
                return truncated_rich_result(jobs)
            return jobs
        if script_json_links is not None:
            script_json_result = _extract_script_json_links(
                html,
                board_url,
                script_json_links,
                url_matcher,
            )
            if isinstance(script_json_result, list):
                script_json_jobs = script_json_result
                urls = {job.url for job in script_json_jobs}
            else:
                urls = script_json_result
        elif onclick_selector is not None:
            urls = _extract_onclick_links_static(
                html,
                fetch_board_url,
                onclick_selector,
                url_matcher,
            )
            if not urls and not configured_empty_states:
                raise ValueError("DOM monitor onclick_selector matched no rows")
        elif title_matched_url_scan is None:
            urls = _extract_links_static(html, fetch_board_url, url_matcher, link_selector)
        if configured_empty_states:
            _validate_explicit_empty_states(html, configured_empty_states, urls, board_url)
        expected_total = None
        if advertised_ranges is not None and urls:
            expected_total = _extract_pagination_advertised_total(
                html,
                advertised_ranges,
                len(urls),
            )
        if pagination and (urls or not configured_empty_states):
            if pagination.get("partition_selector"):
                urls = await _paginate_partitioned_urls(
                    board_url,
                    pagination,
                    client,
                    url_matcher,
                    url_transform,
                    encoding,
                    link_selector,
                    request_headers or None,
                )
            else:
                urls = await _paginate_urls(
                    board_url,
                    pagination,
                    urls,
                    client,
                    url_matcher=url_matcher,
                    url_transform=url_transform,
                    encoding=encoding,
                    link_selector=link_selector,
                    request_headers=request_headers or None,
                    public_headers=bool(request_headers),
                    expected_total=expected_total,
                )

    if advertised_total is not None:
        assert contract_html is not None
        _validate_advertised_total(
            contract_html,
            advertised_total,
            urls,
            board_url,
        )

    # Exclude the board URL itself by default — it is normally the listing
    # page, not a job. Direct document boards opt in after the successful
    # fetch above so the source URL is emitted as their one job URL.
    urls = _without_board_self_urls(urls, board_url)
    if fetch_board_url != board_url:
        urls = _without_board_self_urls(urls, fetch_board_url)
    if metadata.get("include_board_url"):
        urls.add(board_url)

    if require_jsonld_jobposting:
        urls = await _filter_jsonld_job_urls(urls, client)
    if require_unexpired_pdf is not None:
        currentness_candidates = set(urls)
        filtered_urls, classified_currentness = cast(
            tuple[set[str], dict[str, str]],
            await _filter_unexpired_pdf_urls(
                urls,
                client,
                require_unexpired_pdf,
                return_classified_currentness=True,
                request_headers=request_headers or None,
                allowed_origin_url=board_url,
            ),
        )
        urls = filtered_urls
        verified_currentness_empty = (
            bool(currentness_candidates)
            and not urls
            and (set(classified_currentness) == currentness_candidates)
        )
    else:
        verified_currentness_empty = False
    if require_pdf_text is not None:
        urls = await _filter_pdf_text_urls(
            urls,
            client,
            require_pdf_text,
            request_headers=request_headers or None,
            allowed_origin_url=board_url,
        )
    if fingerprint_response is not None:
        urls = await _fingerprint_response_urls(
            urls,
            client,
            fingerprint_response,
            request_headers=request_headers or None,
            allowed_origin_url=board_url,
        )

    if exclude_detail_selector is not None:
        urls = await _exclude_urls_matching_detail_selector(
            urls,
            exclude_detail_selector,
            client,
        )

    if inactive_detail_states:
        currentness_candidates = set(urls)
        urls, inactive_urls = await _filter_inactive_detail_urls(
            urls,
            inactive_detail_states,
            client,
        )
        verified_inactive_empty = (
            bool(currentness_candidates) and not urls and inactive_urls == currentness_candidates
        )
    else:
        verified_inactive_empty = False

    if len(urls) > MAX_URLS:
        log.warning("dom.truncated", total=len(urls), cap=MAX_URLS)
        urls = set(sorted(urls)[:MAX_URLS])

    log.info("dom.complete", board_url=board_url, urls_found=len(urls), render=render)
    if verified_currentness_empty or verified_inactive_empty:
        from src.core.monitor import MonitorResult

        return MonitorResult(
            urls=set(),
            verified_empty_reason=(
                "all discovered detail pages matched an explicit inactive state"
                if verified_inactive_empty
                else "all discovered PDF jobs are outside their verified active period"
            ),
        )
    if script_json_jobs is not None:
        return [job for job in script_json_jobs if job.url in urls]
    return urls


async def dom_discover(
    board: dict,
    client: httpx.AsyncClient | None = None,
    pw=None,
) -> set[str] | list[DiscoveredJob] | MonitorResult:
    """Discover jobs, rotating proxy exits after typed rendered blocks."""

    metadata = board.get("metadata") or {}
    if not (metadata.get("render") and metadata.get("proxy")):
        return await _dom_discover_once(board, client, pw=pw)

    from src.shared.browser import retry_proxy_origin_blocks

    return await retry_proxy_origin_blocks(
        lambda: _dom_discover_once(board, client, pw=pw),
        metadata,
        event="dom.monitor.origin_block_retry",
    )


async def save_raw(
    artifact_dir: Path,
    board_url: str,
    metadata: dict,
    client: httpx.AsyncClient,
) -> None:
    await save_text_response(
        artifact_dir,
        client,
        board_url,
        filename="page.html",
        follow_redirects=True,
    )


register("dom", dom_discover, cost=100, can_handle=can_handle, save_raw=save_raw)
