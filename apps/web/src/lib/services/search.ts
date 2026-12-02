import "server-only";
import { measureSearchStage } from "@/lib/search/latency";

import { cacheLife } from "next/cache";
import { getSearchProvider } from "@/lib/search";
import type { SearchResponse, SearchResultPosting, HistogramFilters, WorkMode } from "@/lib/search";
import { cached } from "@/lib/cache";
import { CACHE_TTL_SHORT, CACHE_TTL_MEDIUM } from "@/lib/cache-ttl";
import { withDbRetry } from "@/lib/db-retry";
import { getSessionUserId } from "@/lib/sessionCache";
import { ANON_MAX_COMPANIES, ANON_MAX_CARD_POSTINGS } from "@/lib/search/constants";
import { canonicalStringCompare } from "@/lib/sort";
import { normalizeHistogramFilters, type NormalizedHistogramFilters } from "@/lib/search/histogram-filters";
import { fetchIndexedPostingDetail, type IndexedPostingDetail } from "@/lib/search/typesense-posting-detail";

// ── Posting detail ──────────────────────────────────────────────────

export interface PostingDetail {
  id: string;
  title: string | null;
  company: { id: string; name: string; slug: string; logo: string | null; icon: string | null };
  locations: IndexedPostingDetail["locations"];
  employmentType: string | null;
  experienceMin: number | null;
  experienceMax: number | null;
  technologies: IndexedPostingDetail["technologies"];
  salaryMin: number | null;
  salaryMax: number | null;
  salaryCurrency: string | null;
  salaryPeriod: string | null;
  seniority: { id: number; slug: string; name: string } | null;
  sourceUrl: string;
  firstSeenAt: string;
  descriptionHtml: string | null;
  descriptionUrl: string | null;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function getPostingDetail(
  params: { postingId: string; locale: string },
  { includeTechnologySlugs = false }: { includeTechnologySlugs?: boolean } = {},
): Promise<PostingDetail | null> {
  const { postingId, locale } = params;
  if (!UUID_RE.test(postingId)) return null;
  return _fetchPostingDetail(postingId, locale, includeTechnologySlugs);
}

// Per-region in-memory `'use cache'` (cacheLife({ revalidate: 300 })).
// Build ID is part of the key, so each deploy re-fetches. Migrated from
// Redis-backed `cached(..., { ttl: 300 })` in #2884 (bucket 5). Args
// `(postingId, locale, includeTechnologySlugs)` derive the cache key automatically; no manual
// key construction. `firstSeenAt` is converted to ISO string before the
// return, so the cached value is fully serializable (no `Date`).
async function _fetchPostingDetail(
  postingId: string,
  locale: string,
  includeTechnologySlugs: boolean,
): Promise<PostingDetail | null> {
  "use cache";
  cacheLife({ revalidate: CACHE_TTL_MEDIUM });
  const posting = await fetchIndexedPostingDetail(postingId, locale, { includeTechnologySlugs });
  if (!posting) return null;

  // Build R2 description URL for client-side fetch
  const r2Domain = process.env.R2_DOMAIN_URL;
  let descriptionUrl: string | null = null;
  if (r2Domain) {
    descriptionUrl = `${r2Domain.replace(/\/$/, "")}/job/${postingId}/${posting.descriptionLocale}/latest.html`;
  }

  return {
    id: posting.id,
    title: posting.title,
    company: posting.company,
    locations: posting.locations,
    employmentType: posting.employmentType,
    experienceMin: posting.experienceMin,
    experienceMax: posting.experienceMax,
    technologies: posting.technologies,
    salaryMin: posting.salaryMin,
    salaryMax: posting.salaryMax,
    salaryCurrency: posting.salaryCurrency,
    salaryPeriod: posting.salaryPeriod,
    seniority: posting.seniority?.slug && posting.seniority.name
      ? posting.seniority
      : null,
    sourceUrl: posting.sourceUrl,
    firstSeenAt: posting.firstSeenAt,
    descriptionHtml: null,
    descriptionUrl,
  };
}

export async function searchJobs(params: {
  /** REST/MCP omit yearly display counts; website callers keep the default. */
  includeYearCounts?: boolean;
  keywords: string[];
  locationIds?: number[];
  occupationIds?: number[];
  seniorityIds?: number[];
  technologyIds?: number[];
  employmentTypes?: string[];
  workMode?: WorkMode[];
  salaryMinEur?: number;
  salaryMaxEur?: number;
  experienceMin?: number;
  experienceMax?: number;
  languages: string[];
  locale: string;
  offset: number;
  limit: number;
}): Promise<SearchResponse> {
  const userId = await measureSearchStage("session", getSessionUserId);

  // Enforce truncation for unauthenticated users
  if (!userId && params.offset >= ANON_MAX_COMPANIES) {
    return { companies: [], totalCompanies: 0, truncated: true };
  }

  // No expansion needed — ancestor IDs are stored on each Typesense document
  const result = await getSearchProvider().search(params);

  // Mark as truncated if this is the last allowed page for anon
  if (!userId && params.offset + result.companies.length >= ANON_MAX_COMPANIES) {
    return { ...result, truncated: true };
  }

  return result;
}

type TopCompaniesParams = {
  includeYearCounts?: boolean;
  locationIds?: number[];
  occupationIds?: number[];
  seniorityIds?: number[];
  technologyIds?: number[];
  employmentTypes?: string[];
  workMode?: WorkMode[];
  salaryMinEur?: number;
  salaryMaxEur?: number;
  experienceMin?: number;
  experienceMax?: number;
  languages: string[];
  locale: string;
  offset: number;
  limit: number;
};

// Bump when the default anonymous ordering semantics change. The explore
// prerender embeds this payload, so old Redis values must be unreachable
// after ranking fixes even if a page cache revalidates before Redis expires.
const TOP_COMPANIES_DEFAULT_CACHE_VERSION = "v2";

/**
 * Session-free implementation shared by :func:`listTopCompanies` (which
 * reads ``getSessionUserId`` to enforce the anonymous truncation cap)
 * and :func:`listTopCompaniesAnonymous` (which skips the session read
 * for ISR-eligible call sites). Reading ``headers()`` / ``cookies()``
 * inside an ISR page render path silently downgrades the route to
 * dynamic — see #2640 + #2243.
 */
async function _listTopCompaniesImpl(
  params: TopCompaniesParams,
  userId: string | null,
): Promise<SearchResponse> {
  if (!userId && params.offset >= ANON_MAX_COMPANIES) {
    return { companies: [], totalCompanies: 0, truncated: true };
  }

  // Determine if this is a default/unfiltered request (cacheable).
  // The default has no language filter. Explicit language choices remain part
  // of the cache key below.
  const hasNoExplicitFilters =
    !params.locationIds?.length &&
    !params.occupationIds?.length &&
    !params.seniorityIds?.length &&
    !params.technologyIds?.length &&
    !params.employmentTypes?.length &&
    !params.workMode?.length &&
    params.salaryMinEur == null &&
    params.salaryMaxEur == null &&
    params.experienceMin == null &&
    params.experienceMax == null;

  const fetch = () => getSearchProvider().listTopCompanies(params);

  // Cache the default homepage (no user-specified filters). Include languages
  // in the key so explicit language preferences never share an unfiltered result.
  // `canonicalStringCompare` (locale-independent `Intl.Collator("en", {
  // sensitivity: "base" })`) avoids the UTF-16-code-unit-order bug class
  // from #3221 — for ASCII locale codes the orders coincide today, but the
  // canonical comparator is forwards-compatible if future locale codes
  // carry accented chars and keeps every cache-key call-site on one rule.
  const langKey = [...(params.languages ?? [])].sort(canonicalStringCompare).join(",");
  let result: SearchResponse;
  if (hasNoExplicitFilters) {
    const enrichmentKey = params.includeYearCounts === false ? ":without-year-counts" : "";
    result = await cached(
      `top-companies:${TOP_COMPANIES_DEFAULT_CACHE_VERSION}:${params.locale}:${langKey}:${params.offset}:${params.limit}${enrichmentKey}`,
      fetch,
      { ttl: CACHE_TTL_SHORT, skipIf: (r: SearchResponse) => !!r.degraded },
    );
  } else {
    result = await fetch();
  }

  if (!userId && params.offset + result.companies.length >= ANON_MAX_COMPANIES) {
    return { ...result, truncated: true };
  }

  return result;
}

export async function listTopCompanies(params: TopCompaniesParams): Promise<SearchResponse> {
  const userId = await measureSearchStage("session", getSessionUserId);
  return _listTopCompaniesImpl(params, userId);
}

/**
 * Anonymous variant of :func:`listTopCompanies` for ISR-eligible
 * server-render paths (#2640). Does NOT read the session — calling
 * ``getSessionUserId`` would await ``headers()`` and silently
 * downgrade the route to dynamic rendering. Always treats the
 * caller as anonymous, so the truncation cap is enforced at
 * ``ANON_MAX_COMPANIES``. Safe for use from a page render with
 * ``revalidate = N``.
 */
export async function listTopCompaniesAnonymous(
  params: TopCompaniesParams,
): Promise<SearchResponse> {
  return _listTopCompaniesImpl(params, null);
}

// ── Currency rates for salary filter ────────────────────────────────

export interface CurrencyRate {
  currency: string;
  toEur: number;
}

// Cold-build / transient-database fallback for the server-embedded table.
// Keep this aligned with drizzle/0063_add_salary_experience.sql. Returning the
// full seeded set matters now that app shells serialize these rates: an
// EUR-only fallback would remove every other currency from the selector and
// make non-EUR salary filters use an identity conversion until that route's
// shell revalidated.
const FALLBACK_CURRENCY_RATES: CurrencyRate[] = [
  { currency: "EUR", toEur: 1 },
  { currency: "USD", toEur: 0.87 },
  { currency: "GBP", toEur: 1.17 },
  { currency: "CHF", toEur: 1.04 },
  { currency: "CAD", toEur: 0.67 },
  { currency: "SEK", toEur: 0.089 },
  { currency: "NOK", toEur: 0.086 },
  { currency: "DKK", toEur: 0.134 },
  { currency: "PLN", toEur: 0.233 },
  { currency: "CZK", toEur: 0.04 },
  { currency: "HUF", toEur: 0.0025 },
  { currency: "RON", toEur: 0.201 },
  { currency: "AUD", toEur: 0.58 },
  { currency: "NZD", toEur: 0.53 },
  { currency: "JPY", toEur: 0.0061 },
  { currency: "ISK", toEur: 0.0068 },
  { currency: "TRY", toEur: 0.026 },
  { currency: "BGN", toEur: 0.511 },
  { currency: "BRL", toEur: 0.16 },
  { currency: "CNY", toEur: 0.126 },
  { currency: "HKD", toEur: 0.112 },
  { currency: "IDR", toEur: 0.000055 },
  { currency: "INR", toEur: 0.0103 },
  { currency: "KRW", toEur: 0.00065 },
  { currency: "MXN", toEur: 0.048 },
  { currency: "MYR", toEur: 0.2 },
  { currency: "PHP", toEur: 0.016 },
  { currency: "SGD", toEur: 0.68 },
  { currency: "THB", toEur: 0.025 },
  { currency: "ZAR", toEur: 0.05 },
  { currency: "ILS", toEur: 0.25 },
];

function fallbackCurrencyRates(): CurrencyRate[] {
  return FALLBACK_CURRENCY_RATES.map((rate) => ({ ...rate }));
}

// Per-region in-memory `'use cache'` (cacheLife('hours')). Migrated from
// Redis-backed `cached(..., { ttl: 3600 })` in #2884 (bucket 5). The
// fallback try/catch stays *outside* the cache boundary so that the
// `currency_rate` table-missing path returns the static seed uncached
// (preserving the original behaviour: don't cache the fallback shape).
async function _fetchCurrencyRates(): Promise<CurrencyRate[]> {
  "use cache";
  cacheLife("hours");
  // Currency rendering needs SQL; public search does not. Load it on demand.
  const [{ sql }, { db }] = await Promise.all([import("drizzle-orm"), import("@/db")]);
  const rows = await withDbRetry(
    () =>
      db.execute<{ [key: string]: unknown; currency: string; to_eur: string }>(
        sql`SELECT currency, to_eur FROM currency_rate ORDER BY currency`,
      ),
    { label: "currencyRates" },
  );
  return (rows as unknown as { currency: string; to_eur: string }[]).map((r) => ({
    currency: r.currency,
    toEur: parseFloat(r.to_eur),
  }));
}

export async function getCurrencyRates(): Promise<CurrencyRate[]> {
  // Secretless CI and local production builds prerender the shared app layout.
  // Avoid entering the cached database boundary when no database exists: Next
  // surfaces that build-time cache error outside ordinary userland catches.
  // Runtime deployments have DATABASE_URL and retain the hours-cached table.
  if (!process.env.DATABASE_URL) {
    return fallbackCurrencyRates();
  }
  try {
    return await _fetchCurrencyRates();
  } catch {
    // Table may not exist yet — return the complete static seed without
    // caching it inside `_fetchCurrencyRates`, so a later server call can
    // still recover the current ECB-backed values.
    return fallbackCurrencyRates();
  }
}

export type { SalaryBucket, ExperienceBucket } from "@/lib/search/types";
import type { SalaryBucket, ExperienceBucket } from "@/lib/search/types";

// Histograms are cached on a *normalized* filter object (sorted arrays,
// stable shape) so the auto-derived `'use cache'` key matches the legacy
// concatenated string-key behaviour. Migrated from Redis-backed
// `cached(..., { ttl: 3600 })` in #2884 (bucket 5). The try/catch stays
// *inside* the cache boundary so a Typesense blip caches `[]` for the
// TTL window (preserving the original behaviour — avoids hammering on
// failure). Returns plain arrays of `{ bucket, count }` shapes (already
// serializable; no Maps/Sets/Dates).

// `normalizeHistogramFilters` + `NormalizedHistogramFilters` extracted to
// `@/lib/search/histogram-filters` so the sync helper is unit-testable
// without booting the `"use server"` module surface. See #3276.

async function _fetchSalaryHistogram(f: NormalizedHistogramFilters): Promise<SalaryBucket[]> {
  "use cache";
  cacheLife("hours");
  try {
    // No expansion needed — ancestor IDs are stored on each Typesense document
    return await getSearchProvider().getSalaryHistogram(f);
  } catch {
    return [];
  }
}

async function _fetchExperienceHistogram(f: NormalizedHistogramFilters): Promise<ExperienceBucket[]> {
  "use cache";
  cacheLife("hours");
  try {
    return await getSearchProvider().getExperienceHistogram(f);
  } catch {
    return [];
  }
}

/**
 * Returns salary_eur distribution across fixed EUR buckets for the histogram.
 * Accepts optional filters to scope to a company / keyword / location context.
 */
export async function getSalaryHistogram(filters?: HistogramFilters): Promise<SalaryBucket[]> {
  return _fetchSalaryHistogram(normalizeHistogramFilters(filters));
}

/**
 * Returns experience_min distribution for the histogram.
 * Accepts optional filters to scope to a company / keyword / location context.
 */
export async function getExperienceHistogram(filters?: HistogramFilters): Promise<ExperienceBucket[]> {
  return _fetchExperienceHistogram(normalizeHistogramFilters(filters));
}

// ── Load more postings ─────────────────────────────────────────────

export async function getMorePostings(params: {
  companyId: string;
  keywords: string[];
  locationIds?: number[];
  occupationIds?: number[];
  seniorityIds?: number[];
  technologyIds?: number[];
  employmentTypes?: string[];
  workMode?: WorkMode[];
  salaryMinEur?: number;
  salaryMaxEur?: number;
  experienceMin?: number;
  experienceMax?: number;
  languages: string[];
  locale: string;
  offset: number;
  limit: number;
}): Promise<{ postings: SearchResultPosting[]; truncated?: boolean }> {
  const userId = await measureSearchStage("session", getSessionUserId);

  if (!userId && params.offset >= ANON_MAX_CARD_POSTINGS) {
    return { postings: [], truncated: true };
  }

  // No expansion needed — ancestor IDs are stored on each Typesense document
  const postings = await getSearchProvider().loadPostings(params);

  if (!userId && params.offset + postings.length >= ANON_MAX_CARD_POSTINGS) {
    return { postings, truncated: true };
  }

  return { postings };
}
