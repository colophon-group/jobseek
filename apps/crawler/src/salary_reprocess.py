#!/usr/bin/env python
"""One-shot reprocess of salary extraction over EU postings.

Re-runs ``_extract_salary_fields`` over each posting's primary-locale
description HTML for one of two country sets:

* ``scope-a`` (default; PR #3324 / issue #3324) — 7 non-Eurozone currencies
  added by PR #3269: PL, CZ, SE, DK, HU, RO, BG.
* ``scope-b`` (issue #3341) — EUR/GBP/CHF locale failures fixed by PR #3342:
  DE, AT, CH, FR, IT, ES, NL, BE, UK, IE, PT, GR.

By default the script touches **active postings only**. Pass
``--include-inactive`` (issue #3359) to drop the ``is_active = true``
predicate and reprocess inactive/closed postings too — useful for
retroactive analyses (e.g. the EU Pay Transparency blog) that need
consistent ``salary_eur`` coverage across the full timeline.

Writes back ``salary_min`` / ``salary_max`` / ``salary_currency`` /
``salary_period`` / ``salary_eur`` and bumps ``updated_at`` only when at
least one field actually changes — so the exporter's ``(updated_at, id)``
cursor reflows just the touched rows to Supabase + Typesense.

Idempotent: re-running produces no additional UPDATEs once values match.

Usage:
    # Recon + before counts only (scope-a)
    uv run crawler reprocess-salary-eu --stats

    # Dry-run (no writes; prints summary + N proposed changes per country)
    uv run crawler reprocess-salary-eu --dry-run [--samples 5]

    # Live run
    uv run crawler reprocess-salary-eu --live

    # Scope B (EUR/GBP/CHF locales)
    uv run crawler reprocess-salary-eu --countries-set scope-b --dry-run
    uv run crawler reprocess-salary-eu --countries-set scope-b --live

    # Both scopes together
    uv run crawler reprocess-salary-eu --countries-set all --dry-run

    # Issue #3359 — include inactive/closed postings (active + historical)
    uv run crawler reprocess-salary-eu --countries-set all \
        --include-inactive --dry-run
    uv run crawler reprocess-salary-eu --countries-set all \
        --include-inactive --live

The script connects via ``LOCAL_DATABASE_URL`` from the environment
(or from ``apps/crawler/.env.local`` if loaded).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import asyncpg

# Make ``src`` importable when running directly from apps/crawler/.
HERE = Path(__file__).resolve().parent
APP_DIR = HERE.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# GeoNames IDs for the 7 EU countries added in PR #3269 (Scope A).
SCOPE_A_COUNTRY_IDS: dict[str, int] = {
    "PL": 798544,  # Poland
    "CZ": 3077311,  # Czechia
    "SE": 2661886,  # Kingdom of Sweden
    "DK": 2623032,  # Denmark
    "HU": 719819,  # Hungary
    "RO": 798549,  # Romania
    "BG": 732800,  # Bulgaria
}

# GeoNames IDs for the 12 EU locale-aware countries from PR #3342 (Scope B):
# EUR/GBP/CHF currencies, locale-aware extraction templates.
SCOPE_B_COUNTRY_IDS: dict[str, int] = {
    "DE": 2921044,  # Germany
    "AT": 2782113,  # Austria
    "CH": 2658434,  # Switzerland
    "FR": 3017382,  # France
    "IT": 3175395,  # Italy
    "ES": 2510769,  # Spain
    "NL": 2750405,  # Netherlands
    "BE": 2802361,  # Belgium
    "UK": 2635167,  # United Kingdom
    "IE": 2963597,  # Ireland
    "PT": 2264397,  # Portugal
    "GR": 390903,  # Greece
}

# Backwards-compat alias; defaults to scope-a so prior CLI invocations
# (without --countries-set) keep their original behaviour.
COUNTRY_IDS: dict[str, int] = SCOPE_A_COUNTRY_IDS


def _resolve_country_ids(scope: str) -> dict[str, int]:
    """Return the country->GeoNames-id mapping for the requested scope."""
    if scope == "scope-a":
        return dict(SCOPE_A_COUNTRY_IDS)
    if scope == "scope-b":
        return dict(SCOPE_B_COUNTRY_IDS)
    if scope == "all":
        merged: dict[str, int] = {}
        merged.update(SCOPE_A_COUNTRY_IDS)
        merged.update(SCOPE_B_COUNTRY_IDS)
        return merged
    raise ValueError(f"unknown countries-set: {scope!r}")


FETCH_BATCH = 1000  # rows per fetch chunk


def _load_env_local() -> None:
    """Best-effort loader for apps/crawler/.env.local — KEY=VALUE lines."""
    env_path = APP_DIR / ".env.local"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k, v)


def _country_rows_sql(limit: int | None, include_inactive: bool = False) -> str:
    """Return the per-country candidate query."""
    postings = "public.job_posting_with_inactive_payload" if include_inactive else "job_posting"
    active_clause = "" if include_inactive else " AND jp.is_active"
    sql = f"""
        SELECT jp.id,
               jp.salary_min, jp.salary_max, jp.salary_currency,
               jp.salary_period, jp.salary_eur,
               jp.locales,
               jp.is_active,
               d.html
          FROM {postings} jp
          JOIN LATERAL (
              SELECT html
                FROM descriptions
               WHERE posting_id = jp.id
               ORDER BY (locale = jp.locales[1]) DESC NULLS LAST, updated_at DESC
               LIMIT 1
         ) d ON true
         WHERE jp.location_ids && $1::int[]{active_clause}
           AND NOT jp.tdm_reserved
           AND ($2::uuid IS NULL OR jp.id > $2::uuid)
         ORDER BY jp.id
    """
    if limit:
        sql += f" LIMIT {int(limit)}"
    return sql


async def _descendant_ids(conn: Any, country_id: int) -> list[int]:
    """Return all location ids in the subtree rooted at ``country_id``."""
    rows = await conn.fetch(
        """
        WITH RECURSIVE descendants AS (
            SELECT id, parent_id FROM location WHERE id = $1
            UNION ALL
            SELECT l.id, l.parent_id
              FROM location l
              JOIN descendants d ON l.parent_id = d.id
        )
        SELECT id FROM descendants
        """,
        country_id,
    )
    return [r["id"] for r in rows]


async def _currency_rates(conn: Any) -> dict[str, float]:
    rows = await conn.fetch("SELECT currency, to_eur FROM currency_rate")
    return {r["currency"]: float(r["to_eur"]) for r in rows}


async def _before_counts(
    conn: Any,
    descendants_by_label: dict[str, list[int]],
    include_inactive: bool = False,
) -> dict[str, dict[str, int]]:
    """Return per-country counts.

    When ``include_inactive`` is True (issue #3359) the row scope drops the
    ``is_active = true`` filter and the result dict also reports active vs
    inactive splits for reporting.
    """
    out: dict[str, dict[str, int]] = {}
    for label, ids in descendants_by_label.items():
        if include_inactive:
            rec = await conn.fetchrow(
                """
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE salary_eur > 0) AS covered,
                       COUNT(*) FILTER (WHERE is_active) AS active_total,
                       COUNT(*) FILTER (WHERE is_active AND salary_eur > 0)
                           AS active_covered,
                       COUNT(*) FILTER (WHERE NOT is_active) AS inactive_total,
                       COUNT(*) FILTER (WHERE NOT is_active AND salary_eur > 0)
                           AS inactive_covered
                  FROM public.job_posting_with_inactive_payload
                 WHERE location_ids && $1::int[]
                """,
                ids,
            )
        else:
            rec = await conn.fetchrow(
                """
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE salary_eur > 0) AS covered
                  FROM job_posting
                 WHERE is_active AND location_ids && $1::int[]
                """,
                ids,
            )
        assert rec is not None
        if include_inactive:
            out[label] = {
                "total": int(rec["total"]),
                "covered": int(rec["covered"]),
                "active_total": int(rec["active_total"]),
                "active_covered": int(rec["active_covered"]),
                "inactive_total": int(rec["inactive_total"]),
                "inactive_covered": int(rec["inactive_covered"]),
            }
        else:
            out[label] = {
                "total": int(rec["total"]),
                "covered": int(rec["covered"]),
            }
    return out


async def _iter_country_rows(
    read_conn: Any,
    ids: list[int],
    limit: int | None,
    include_inactive: bool = False,
):
    """Yield keyset batches without a transaction spanning client processing.

    Default scope is active postings only. ``include_inactive=True`` (issue
    #3359) adds inactive postings through the archive-aware view. Closed
    postings retain their ``descriptions`` rows, so the same LATERAL JOIN
    resolves the primary-locale HTML using the restored locale.
    """
    remaining = limit
    after_id = None
    while remaining is None or remaining > 0:
        batch_limit = FETCH_BATCH if remaining is None else min(FETCH_BATCH, remaining)
        sql = _country_rows_sql(limit=batch_limit, include_inactive=include_inactive)
        rows = await read_conn.fetch(sql, ids, after_id)
        if not rows:
            return
        for row in rows:
            yield row
        after_id = rows[-1]["id"]
        if remaining is not None:
            remaining -= len(rows)
        if len(rows) < batch_limit:
            return


def _diff_payload(row, new) -> dict | None:
    """Return dict of changes (db field -> new value) or None if identical."""
    s_min, s_max, s_cur, s_per, s_eur = new
    changes: dict[str, object | None] = {}
    if row["salary_min"] != s_min:
        changes["salary_min"] = s_min
    if row["salary_max"] != s_max:
        changes["salary_max"] = s_max
    if row["salary_currency"] != s_cur:
        changes["salary_currency"] = s_cur
    if row["salary_period"] != s_per:
        changes["salary_period"] = s_per
    if row["salary_eur"] != s_eur:
        changes["salary_eur"] = s_eur
    return changes or None


def _classify(row, new) -> str:
    """Bucket the kind of change for reporting."""
    s_min, s_max, s_cur, s_per, s_eur = new
    had = row["salary_eur"] is not None and row["salary_eur"] > 0
    has = s_eur is not None and s_eur > 0
    if not had and has:
        return "added_eur"
    if had and not has:
        return "lost_eur"
    if had and has and row["salary_eur"] != s_eur:
        return "changed_eur"
    if not had and not has and (row["salary_currency"] != s_cur or row["salary_min"] != s_min):
        # extracted raw values without EUR conversion (e.g. unknown rate)
        return "raw_only_change"
    return "other_change"


_UPDATE_SQL = """
UPDATE job_posting
   SET salary_min      = $2,
       salary_max      = $3,
       salary_currency = $4,
       salary_period   = $5,
       salary_eur      = $6,
       updated_at      = now()
 WHERE id = $1
"""


def add_salary_reprocess_arguments(parser: argparse.ArgumentParser) -> None:
    """Register salary reprocess options on ``parser``."""
    grp = parser.add_mutually_exclusive_group(required=True)
    grp.add_argument("--stats", action="store_true", help="Print before counts only")
    grp.add_argument("--dry-run", action="store_true", help="Compute changes; do not write")
    grp.add_argument("--live", action="store_true", help="Apply UPDATEs")
    parser.add_argument(
        "--samples",
        type=int,
        default=5,
        help="Sample changed posting ids per country (dry-run/live).",
    )
    parser.add_argument(
        "--limit-per-country", type=int, default=None, help="Cap rows per country (debug)"
    )
    parser.add_argument(
        "--countries-set",
        choices=("scope-a", "scope-b", "all"),
        default="scope-a",
        help=(
            "Country set to reprocess: scope-a (PL,CZ,SE,DK,HU,RO,BG — non-Eurozone "
            "currencies from PR #3269; default), scope-b (DE,AT,CH,FR,IT,ES,NL,BE,UK,"
            "IE,PT,GR — EUR/GBP/CHF locale-aware extraction from PR #3342), or all."
        ),
    )
    parser.add_argument(
        "--include-inactive",
        action="store_true",
        help=(
            "Reprocess inactive/closed postings too (issue #3359). Default is "
            "active-only for safety. Closed postings retain their descriptions "
            "rows so the LATERAL JOIN still resolves the HTML."
        ),
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=2000,
        help="Print scan progress every N candidate rows (default 2000).",
    )


async def run_from_args(args: argparse.Namespace) -> int:
    """Run the salary reprocess workflow from parsed CLI args."""
    if args.progress_every <= 0:
        print("ERROR: --progress-every must be positive", file=sys.stderr, flush=True)
        return 2

    country_ids = _resolve_country_ids(args.countries_set)
    print(
        f"[reprocess-salary-eu] countries_set={args.countries_set!r}"
        f" -> {len(country_ids)} countries: {sorted(country_ids)}",
        flush=True,
    )
    print(
        f"[reprocess-salary-eu] include_inactive={args.include_inactive}"
        f" ({'active + historical' if args.include_inactive else 'active only'})",
        flush=True,
    )

    _load_env_local()
    dsn = os.environ.get("LOCAL_DATABASE_URL")
    if not dsn:
        print("ERROR: LOCAL_DATABASE_URL not set", file=sys.stderr, flush=True)
        return 2

    print(f"[reprocess-salary-eu] connecting to {dsn.rsplit('@', 1)[-1]}", flush=True)
    pool = await asyncpg.create_pool(
        dsn,
        min_size=1,
        max_size=4,
        command_timeout=300,
        statement_cache_size=0,
        max_inactive_connection_lifetime=60,
        server_settings={
            "application_name": "jobseek:operator:salary-reprocess",
            "statement_timeout": "5min",
            "idle_in_transaction_session_timeout": "60s",
        },
    )
    try:
        async with pool.acquire() as conn:
            # Pre-compute per-country descendant id sets.
            descendants_by_label: dict[str, list[int]] = {}
            for label, cid in country_ids.items():
                descendants_by_label[label] = await _descendant_ids(conn, cid)
                print(
                    f"  {label}: {len(descendants_by_label[label])} location ids in subtree",
                    flush=True,
                )

            rates = await _currency_rates(conn)
            print(f"  currency rates loaded: {sorted(rates.keys())}", flush=True)

            before = await _before_counts(
                conn, descendants_by_label, include_inactive=args.include_inactive
            )
        print("\n== BEFORE ==", flush=True)
        for label, stats in before.items():
            if args.include_inactive:
                print(
                    f"  {label}: total={stats['total']:>6}"
                    f"  covered_eur>0={stats['covered']:>6}"
                    f"  | active={stats['active_total']:>6}"
                    f"/{stats['active_covered']:>6}"
                    f"  inactive={stats['inactive_total']:>6}"
                    f"/{stats['inactive_covered']:>6}",
                    flush=True,
                )
            else:
                print(
                    f"  {label}: total={stats['total']:>5}  covered_eur>0={stats['covered']:>5}",
                    flush=True,
                )

        if args.stats:
            return 0

        # Keep the CPU processing graph out of global CLI argument parsing.
        # It loads Polars and the taxonomy matchers, which the slim long-lived
        # claimant must not import merely because this operator subcommand is
        # registered on the shared parser.
        from src.processing.cpu import _extract_salary_fields

        # Process per country, accumulating proposed changes.
        bucket_counts: dict[str, Counter] = {label: Counter() for label in country_ids}
        # Per-country active-vs-inactive change counters (issue #3359).
        active_changes: Counter = Counter()
        inactive_changes: Counter = Counter()
        active_writes_total = 0
        inactive_writes_total = 0
        # Keep separate sample buckets so we surface both active and inactive
        # spot-checks when --include-inactive is set.
        per_country_samples: dict[str, list] = {label: [] for label in country_ids}
        per_country_samples_active: dict[str, list] = {label: [] for label in country_ids}
        per_country_samples_inactive: dict[str, list] = {label: [] for label in country_ids}
        total_seen = 0
        total_changes = 0
        total_writes = 0
        start = time.monotonic()

        for label, ids in descendants_by_label.items():
            read_conn = await pool.acquire()
            write_conn = await pool.acquire() if args.live else None
            try:
                async for row in _iter_country_rows(
                    read_conn,
                    ids,
                    args.limit_per_country,
                    include_inactive=args.include_inactive,
                ):
                    total_seen += 1
                    new = _extract_salary_fields(row["html"], rates)
                    changes = _diff_payload(row, new)
                    if changes is None:
                        continue
                    total_changes += 1
                    bucket = _classify(row, new)
                    bucket_counts[label][bucket] += 1
                    is_active = bool(row["is_active"])
                    if is_active:
                        active_changes[label] += 1
                    else:
                        inactive_changes[label] += 1
                    sample = {
                        "id": str(row["id"]),
                        "is_active": is_active,
                        "bucket": bucket,
                    }
                    if len(per_country_samples[label]) < args.samples:
                        per_country_samples[label].append(sample)
                    bucket_list = (
                        per_country_samples_active if is_active else per_country_samples_inactive
                    )
                    if len(bucket_list[label]) < args.samples:
                        bucket_list[label].append(sample)

                    if args.live and write_conn is not None:
                        await write_conn.execute(
                            _UPDATE_SQL, row["id"], new[0], new[1], new[2], new[3], new[4]
                        )
                        total_writes += 1
                        if is_active:
                            active_writes_total += 1
                        else:
                            inactive_writes_total += 1

                    if total_seen % args.progress_every == 0:
                        elapsed = time.monotonic() - start
                        rate = total_seen / elapsed if elapsed > 0 else 0
                        print(
                            f"  [progress] {label} seen={total_seen} changes={total_changes}"
                            f" writes={total_writes} elapsed={elapsed:.1f}s rate={rate:.0f}/s",
                            flush=True,
                        )
            finally:
                await pool.release(read_conn)
                if write_conn is not None:
                    await pool.release(write_conn)

        elapsed = time.monotonic() - start
        total_active_changes = sum(active_changes.values())
        total_inactive_changes = sum(inactive_changes.values())
        print(
            f"\n== SUMMARY ({'LIVE' if args.live else 'DRY-RUN'}) =="
            f"\n  rows scanned     : {total_seen}"
            f"\n  rows changed     : {total_changes}"
            f"\n    active         : {total_active_changes}"
            f"\n    inactive       : {total_inactive_changes}"
            f"\n  rows written     : {total_writes}"
            f"\n    active written : {active_writes_total}"
            f"\n    inactive written: {inactive_writes_total}"
            f"\n  elapsed_s        : {elapsed:.1f}",
            flush=True,
        )
        print("\n== CHANGE BUCKETS PER COUNTRY ==", flush=True)
        for label, c in bucket_counts.items():
            if c:
                a = active_changes.get(label, 0)
                i = inactive_changes.get(label, 0)
                print(f"  {label}: {dict(c)}  (active={a} inactive={i})", flush=True)
            else:
                print(f"  {label}: (no changes)", flush=True)

        if args.include_inactive:
            print("\n== SAMPLES (active) ==", flush=True)
            for label, samples in per_country_samples_active.items():
                if not samples:
                    continue
                print(f"--- {label} ---", flush=True)
                for s in samples:
                    print("  ", json.dumps(s, default=str), flush=True)
            print("\n== SAMPLES (inactive) ==", flush=True)
            for label, samples in per_country_samples_inactive.items():
                if not samples:
                    continue
                print(f"--- {label} ---", flush=True)
                for s in samples:
                    print("  ", json.dumps(s, default=str), flush=True)
        else:
            print("\n== SAMPLES ==", flush=True)
            for label, samples in per_country_samples.items():
                if not samples:
                    continue
                print(f"--- {label} ---", flush=True)
                for s in samples:
                    print("  ", json.dumps(s, default=str), flush=True)

        # Recompute after counts (cheap — same descendants)
        async with pool.acquire() as conn:
            after = await _before_counts(
                conn, descendants_by_label, include_inactive=args.include_inactive
            )
        print("\n== AFTER ==", flush=True)
        for label in country_ids:
            b = before[label]
            a = after[label]
            delta = a["covered"] - b["covered"]
            if args.include_inactive:
                a_delta = a["active_covered"] - b["active_covered"]
                i_delta = a["inactive_covered"] - b["inactive_covered"]
                print(
                    f"  {label}: total={a['total']:>6}  covered={a['covered']:>6}"
                    f"  delta={delta:+}"
                    f"  | active_delta={a_delta:+}  inactive_delta={i_delta:+}",
                    flush=True,
                )
            else:
                print(
                    f"  {label}: total={a['total']:>5}  covered={a['covered']:>5}  delta={delta:+}",
                    flush=True,
                )
        return 0
    finally:
        await pool.close()


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_salary_reprocess_arguments(parser)
    return await run_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
