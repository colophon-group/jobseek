"use client";

import {
  searchJobs as serverSearchJobs,
  listTopCompanies as serverListTopCompanies,
} from "@/lib/actions/search";
import { getCompanyPostings as serverGetCompanyPostings } from "@/lib/actions/company";
import type { WatchlistPostingEntry } from "@/lib/actions/watchlists";
import type {
  SearchFilters,
  SearchResponse,
  SearchResultPosting,
} from "./types";
import {
  ANON_MAX_COMPANIES,
  ANON_MAX_POSTINGS,
  ANON_MAX_WATCHLIST_POSTINGS,
} from "./constants";
import { logExternalError } from "@/lib/safe-external-error";
import type { WatchlistCandidateFilters } from "@/lib/watchlist-matcher-contract";

type SearchInput = SearchFilters & { keywords: string[]; offset: number; limit: number };
type ListInput = SearchFilters & { offset: number; limit: number };
type CompanyPostingsInput = SearchFilters & {
  companyId: string;
  keywords: string[];
  offset: number;
  limit: number;
};
type CompanyPostingsResult = {
  postings: SearchResultPosting[];
  activeCount: number;
  truncated?: boolean;
};
type SimilarCompaniesResult = {
  companies: Array<{
    id: string;
    slug: string;
    name: string;
    icon: string | null;
    activeJobCount: number;
  }>;
  hasMore: boolean;
  truncated?: boolean;
};

const directEnabled = process.env.NEXT_PUBLIC_TYPESENSE_DIRECT === "1";

async function tryBrowserProvider() {
  const { getBrowserSearchProvider } = await import("./typesense-browser");
  return getBrowserSearchProvider();
}

function applyAnonCap(
  result: SearchResponse,
  offset: number,
  isLoggedIn: boolean,
): SearchResponse {
  if (isLoggedIn) return result;
  if (offset >= ANON_MAX_COMPANIES) {
    return { companies: [], totalCompanies: 0, truncated: true };
  }
  if (offset + result.companies.length >= ANON_MAX_COMPANIES) {
    return { ...result, truncated: true };
  }
  return result;
}

export async function runSearchJobs(
  params: SearchInput,
  isLoggedIn: boolean,
): Promise<SearchResponse> {
  const direct = await trySearchJobsDirect(params, isLoggedIn);
  if (direct) return direct;
  return serverSearchJobs(params);
}

/**
 * Search directly from a hydrated shell without falling through to a Server
 * Action. A null result lets mount-time callers keep or replace their SSR
 * snapshot explicitly, without accidentally consuming Fluid CPU.
 */
export async function trySearchJobsDirect(
  params: SearchInput,
  isLoggedIn: boolean,
): Promise<SearchResponse | null> {
  if (!directEnabled) return null;
  if (!isLoggedIn && params.offset >= ANON_MAX_COMPANIES) {
    return { companies: [], totalCompanies: 0, truncated: true };
  }
  try {
    const provider = await tryBrowserProvider();
    const result = await provider.search(params);
    if (!result.degraded) {
      return applyAnonCap(result, params.offset, isLoggedIn);
    }
  } catch (err) {
    logExternalError(
      "error",
      { service: "typesense", operation: "browser_search_jobs" },
      err,
    );
  }
  return null;
}

export async function runListTopCompanies(
  params: ListInput,
  isLoggedIn: boolean,
): Promise<SearchResponse> {
  const direct = await tryListTopCompaniesDirect(params, isLoggedIn);
  if (direct) return direct;
  return serverListTopCompanies(params);
}

/**
 * Revalidate a server-prerendered explore shell directly against Typesense.
 * Returns null when browser-direct search is disabled or degraded so mount-time
 * refreshes never create a duplicate Vercel Server Action invocation.
 */
export async function tryListTopCompaniesDirect(
  params: ListInput,
  isLoggedIn: boolean,
): Promise<SearchResponse | null> {
  if (!directEnabled) return null;
  if (!isLoggedIn && params.offset >= ANON_MAX_COMPANIES) {
    return { companies: [], totalCompanies: 0, truncated: true };
  }
  try {
    const provider = await tryBrowserProvider();
    const result = await provider.listTopCompanies(params);
    if (!result.degraded) return applyAnonCap(result, params.offset, isLoggedIn);
  } catch (err) {
    logExternalError(
      "error",
      { service: "typesense", operation: "browser_list_top_companies" },
      err,
    );
  }
  return null;
}

type WatchlistPostingsInput = WatchlistCandidateFilters & {
  offset: number;
  limit: number;
};

type WatchlistRefreshResult = {
  postings: WatchlistPostingEntry[];
  total: number;
};

/**
 * Refresh an anonymous public watchlist shell directly from Typesense.
 * A failure returns null so callers preserve SSR data without consuming a
 * mount-time Server Action invocation.
 */
export async function tryGetWatchlistSnapshotDirect(
  params: Omit<WatchlistPostingsInput, "offset" | "limit">,
): Promise<WatchlistRefreshResult | null> {
  if (!directEnabled) return null;
  try {
    const browser = await import("./typesense-browser-watchlist");
    const { postings, total } = await browser.getWatchlistPostingsBrowser({ ...params, offset: 0, limit: 20 });
    return { postings, total };
  } catch (err) {
    logExternalError(
      "error",
      { service: "typesense", operation: "browser_watchlist_snapshot" },
      err,
    );
    return null;
  }
}

export async function runGetWatchlistPostings(
  params: WatchlistPostingsInput,
  isLoggedIn: boolean,
): Promise<{ postings: WatchlistPostingEntry[]; total: number; truncated?: boolean }> {
  if (!directEnabled) {
    throw new Error("Browser watchlist search is unavailable");
  }
  if (!isLoggedIn && params.offset >= ANON_MAX_WATCHLIST_POSTINGS) {
    return { postings: [], total: 0, truncated: true };
  }
  try {
    const m = await import("./typesense-browser-watchlist");
    const result = await m.getWatchlistPostingsBrowser(params);
    const truncated =
      !isLoggedIn && params.offset + params.limit >= ANON_MAX_WATCHLIST_POSTINGS
        ? true
        : undefined;
    return truncated ? { ...result, truncated } : result;
  } catch (err) {
    logExternalError(
      "warn",
      { service: "typesense", operation: "browser_watchlist_postings" },
      err,
    );
    throw err;
  }
}

export async function runGetCompanyPostings(
  params: CompanyPostingsInput,
  isLoggedIn: boolean,
): Promise<CompanyPostingsResult> {
  const direct = await tryGetCompanyPostingsDirect(params, isLoggedIn);
  if (direct) return direct;
  return serverGetCompanyPostings(params);
}

/**
 * Revalidate a server-prerendered company shell directly against Typesense.
 * The null result is deliberate: callers that are merely refreshing hydrated
 * data must keep the rendered snapshot instead of falling back to Fluid CPU.
 */
export async function tryGetCompanyPostingsDirect(
  params: CompanyPostingsInput,
  isLoggedIn: boolean,
): Promise<CompanyPostingsResult | null> {
  if (!directEnabled) return null;
  if (!isLoggedIn && params.offset >= ANON_MAX_POSTINGS) {
    return { postings: [], activeCount: 0, truncated: true };
  }
  try {
    const provider = await tryBrowserProvider();
    const result = await provider.loadPostingsWithCounts(params);
    if (!isLoggedIn && params.offset + result.postings.length >= ANON_MAX_POSTINGS) {
      return { ...result, truncated: true };
    }
    return result;
  } catch (err) {
    logExternalError(
      "error",
      { service: "typesense", operation: "browser_company_postings" },
      err,
    );
    return null;
  }
}

/**
 * Load globally ranked peers directly from the company collection. Failures
 * never fall through to a Server Action. Preserve the anonymous browsing cap.
 */
export async function tryGetSimilarCompaniesDirect(params: {
  companyId: string;
  industryId: number;
  limit: number;
  offset?: number;
}, isLoggedIn = false): Promise<SimilarCompaniesResult | null> {
  if (!directEnabled) return null;
  const offset = params.offset ?? 0;
  if (!isLoggedIn && offset >= ANON_MAX_COMPANIES) {
    return { companies: [], hasMore: false, truncated: true };
  }
  const limit = isLoggedIn
    ? params.limit
    : Math.min(params.limit, ANON_MAX_COMPANIES - offset);
  try {
    const provider = await tryBrowserProvider();
    const result = await provider.loadSimilarCompanies(
      params.companyId,
      params.industryId,
      limit,
      offset,
    );
    if (!isLoggedIn && result.hasMore && offset + result.companies.length >= ANON_MAX_COMPANIES) {
      return { ...result, hasMore: false, truncated: true };
    }
    return result;
  } catch (err) {
    logExternalError(
      "error",
      { service: "typesense", operation: "browser_similar_companies" },
      err,
    );
    return null;
  }
}
