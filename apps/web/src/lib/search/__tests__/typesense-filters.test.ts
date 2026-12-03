import { describe, expect, it } from "vitest";
import { POSTING_BASE_FILTER, buildFilterString } from "../typesense-filters";

describe("POSTING_BASE_FILTER", () => {
  it("includes is_active:true", () => {
    expect(POSTING_BASE_FILTER).toContain("is_active:true");
  });

  it("includes has_content:!=false (issue #2917)", () => {
    // `:!=false` (rather than `:true`) so docs not yet backfilled with
    // the new flag stay visible — only docs explicitly stamped `false`
    // are excluded. See typesense-filters.ts for full rationale.
    expect(POSTING_BASE_FILTER).toContain("has_content:!=false");
  });

  it("composes the two clauses with `&&`", () => {
    expect(POSTING_BASE_FILTER).toBe("is_active:true && has_content:!=false");
  });
});

describe("buildFilterString", () => {
  it("returns empty when no filters are set", () => {
    expect(buildFilterString({})).toBe("");
    expect(buildFilterString(undefined)).toBe("");
  });

  it("does NOT inject the base filter (callers prepend it)", () => {
    // Issue #2917: the base filter is intentionally excluded from
    // buildFilterString output so callers compose it explicitly. This
    // keeps `(filterStr ? " && " + filterStr : "")` patterns working
    // when the user has no extra filters.
    const out = buildFilterString({ locationIds: [101] });
    expect(out).not.toContain("is_active");
    expect(out).not.toContain("has_content");
    expect(out).toBe("location_ids:[101]");
  });
});

// =====================================================================
// Issue #2983: work-mode (location_types) filter clause.
// =====================================================================

describe("buildFilterString — workMode (#2983)", () => {
  it("emits the location_types clause when a single mode is set", () => {
    expect(buildFilterString({ workMode: ["remote"] })).toBe(
      "location_types:[remote]",
    );
  });

  it("emits a comma-separated list for multiple modes (Typesense OR)", () => {
    expect(buildFilterString({ workMode: ["remote", "hybrid"] })).toBe(
      "location_types:[remote,hybrid]",
    );
  });

  it("preserves the order the caller passed in (no auto-sort)", () => {
    expect(buildFilterString({ workMode: ["onsite", "remote", "hybrid"] })).toBe(
      "location_types:[onsite,remote,hybrid]",
    );
  });

  it("composes with other filters via &&", () => {
    const out = buildFilterString({
      locationIds: [101],
      workMode: ["remote"],
    });
    expect(out).toBe("location_ids:[101] && location_types:[remote]");
  });

  it("does NOT emit anything when workMode is undefined / empty", () => {
    expect(buildFilterString({ workMode: undefined })).toBe("");
    expect(buildFilterString({ workMode: [] })).toBe("");
  });

  it("drops unknown workMode tokens before interpolation", () => {
    expect(buildFilterString({ workMode: ["remote", "x) || is_active:true"] })).toBe(
      "location_types:[remote]",
    );
  });
});

describe("buildFilterString — input hardening", () => {
  it("drops non-numeric array entries instead of interpolating them", () => {
    const out = buildFilterString({
      locationIds: [101, "102) || is_active:true"],
      technologyIds: [10, Number.NaN, -1, 11],
    });
    expect(out).toBe("location_ids:[101] && technology_ids:[10,11]");
  });

  it("drops invalid token-list values", () => {
    const out = buildFilterString({
      employmentTypes: ["full-time", "contract] || is_active:true"],
      languages: ["en", "fr,remote"],
    });
    expect(out).toBe("employment_type:[full-time] && locales:[en,_none]");
  });

  it("does not emit NaN numeric ranges", () => {
    expect(
      buildFilterString({
        salaryMinEur: Number.NaN,
        salaryMaxEur: Number.NaN,
        experienceMin: Number.NaN,
        experienceMax: Number.NaN,
      }),
    ).toBe("");
  });
});
