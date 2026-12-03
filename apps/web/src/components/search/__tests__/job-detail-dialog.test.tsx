import { useState } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import "@/test-utils/lingui-mock";
import type { PostingDetail } from "@/lib/actions/search";
import type { MyJobDetail } from "@/lib/actions/my-jobs-types";

const mocks = vi.hoisted(() => ({
  usePostingDetail: vi.fn(),
  getMyJobDetail: vi.fn(),
  addLocation: vi.fn(),
  addTechnology: vi.fn(),
  addEmploymentType: vi.fn(),
  isMobile: false,
}));

vi.mock("../use-mobile-detail-breakpoint", () => ({
  useMobileDetailBreakpoint: () => mocks.isMobile,
}));
vi.mock("@/lib/use-posting-detail", () => ({
  usePostingDetail: mocks.usePostingDetail,
}));
vi.mock("@/lib/useLocalePath", () => ({
  useLocalePath: () => (path: string) => `/en${path}`,
}));
vi.mock("@/components/providers/SearchStateProvider", () => ({
  usePageActions: () => ({
    addLocation: mocks.addLocation,
    addTechnology: mocks.addTechnology,
    addEmploymentType: mocks.addEmploymentType,
  }),
}));
vi.mock("@/components/providers/SavedJobsProvider", () => ({
  useSavedJobs: () => ({ getStatus: () => null, getSavedJobId: () => null }),
}));
vi.mock("../save-button", () => ({ SaveButton: () => null }));
vi.mock("@/lib/actions/my-jobs", () => ({ getMyJobDetail: mocks.getMyJobDetail }));

import { JobDetailPanel } from "../job-detail-dialog";
import { MobileJobDetailDialog } from "../mobile-job-detail-dialog";

const posting: PostingDetail = {
  id: "posting-1",
  title: "Fixture Software Engineer",
  company: { id: "company-1", name: "Fixture Company", slug: "fixture", logo: null, icon: null },
  locations: [
    { id: 10, slug: "zurich-ch", name: "Zürich", parentName: "Switzerland", type: "onsite", geoType: "city" },
    { id: 20, name: "Bern", type: "onsite", geoType: "city" },
    { id: 30, slug: "basel-ch", name: "Basel", type: "onsite", geoType: "city" },
    { id: 40, slug: "geneva-ch", name: "Geneva", type: "onsite", geoType: "city" },
  ],
  employmentType: "contract",
  experienceMin: null,
  experienceMax: null,
  technologies: [{ id: 11, slug: "cplusplus", name: "C++" }, { id: 12, name: "Other technology" }],
  salaryMin: null,
  salaryMax: null,
  salaryCurrency: null,
  salaryPeriod: null,
  seniority: null,
  sourceUrl: "https://example.invalid/jobs/one",
  firstSeenAt: "2026-11-01T00:00:00Z",
  descriptionHtml: "<p>Build fixtures.</p>",
  descriptionUrl: null,
};

function DetailHarness() {
  const [postingId, setPostingId] = useState<string | null>(null);
  const close = () => setPostingId(null);

  return (
    <>
      <button type="button" onClick={() => setPostingId(posting.id)}>Open posting</button>
      <JobDetailPanel postingId={postingId} onClose={close} />
      <MobileJobDetailDialog postingId={postingId} onClose={close} />
    </>
  );
}

describe("responsive job details", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.isMobile = false;
    mocks.usePostingDetail.mockReturnValue({
      detail: posting, loading: false, error: null, descriptionLoaded: true,
    });
  });

  it("moves desktop focus into the panel and restores the opener after Escape", async () => {
    const user = userEvent.setup();
    render(<DetailHarness />);
    const opener = screen.getByRole("button", { name: "Open posting" });
    opener.focus();

    await user.keyboard("{Enter}");

    expect(screen.getByRole("region", { name: "Job Details" })).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Close job details" }));
    expect(mocks.usePostingDetail).toHaveBeenCalledTimes(1);

    await user.keyboard("{Escape}");

    expect(screen.queryByRole("region", { name: "Job Details" })).toBeNull();
    expect(document.activeElement).toBe(opener);
  });

  it("loads only one panel at the mobile breakpoint", async () => {
    mocks.isMobile = true;
    render(<DetailHarness />);

    await userEvent.click(screen.getByRole("button", { name: "Open posting" }));

    await waitFor(() => expect(screen.getByRole("dialog", { name: "Job Details" })).toBeTruthy());
    expect(screen.queryByRole("region", { name: "Job Details" })).toBeNull();
    expect(mocks.usePostingDetail).toHaveBeenCalledTimes(1);
  });

  it("uses native keyboard activation and only adds locations with a canonical slug", async () => {
    const user = userEvent.setup();
    render(<JobDetailPanel postingId={posting.id} onClose={() => {}} />);

    screen.getByRole("button", { name: "Zürich, Switzerland" }).focus();
    await user.keyboard(" ");

    expect(mocks.addLocation).toHaveBeenCalledWith({
      id: 10, slug: "zurich-ch", name: "Zürich", parentName: "Switzerland", type: "city",
    });
    expect(screen.queryByRole("button", { name: "Bern" })).toBeNull();
    expect(screen.getByText("Bern")).toBeTruthy();

    const locationDisclosure = screen.getByRole("button", { name: "1 more" });
    expect(locationDisclosure.getAttribute("aria-expanded")).toBe("false");
    await user.click(locationDisclosure);
    expect(locationDisclosure.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("button", { name: "Geneva" })).toBeTruthy();

    const detailsDisclosure = screen.getByRole("button", { name: /^Details$/ });
    expect(detailsDisclosure.getAttribute("aria-expanded")).toBe("false");
    await user.click(detailsDisclosure);
    expect(detailsDisclosure.getAttribute("aria-expanded")).toBe("true");

    screen.getByRole("button", { name: "C++" }).focus();
    await user.keyboard(" ");
    expect(mocks.addTechnology).toHaveBeenCalledWith({ id: 11, slug: "cplusplus", name: "C++" });
    expect(screen.queryByRole("button", { name: "Other technology" })).toBeNull();

    screen.getByRole("button", { name: "contract" }).focus();
    await user.keyboard(" ");
    expect(mocks.addEmploymentType).toHaveBeenCalledWith("contract");
  });

  it("returns the existing unavailable detail when a public posting is archived", () => {
    mocks.usePostingDetail.mockReturnValue({
      detail: null, loading: false, error: "not_found", descriptionLoaded: false,
    });

    render(<JobDetailPanel postingId={posting.id} onClose={() => {}} />);

    expect(screen.getByRole("alert").textContent).toContain("Posting not found.");
    expect(mocks.getMyJobDetail).not.toHaveBeenCalled();
  });

  it.each(["desktop", "mobile"])("keeps archived saved details available on %s", async (viewport) => {
    mocks.isMobile = viewport === "mobile";
    mocks.usePostingDetail.mockReturnValue({
      detail: null, loading: false, error: "not_found", descriptionLoaded: false,
    });
    const savedJob: MyJobDetail = {
      id: "saved-1",
      savedAt: posting.firstSeenAt,
      status: "interviewing",
      statusChangedAt: posting.firstSeenAt,
      appliedAt: posting.firstSeenAt,
      offeredAt: null,
      rejectedAt: null,
      interviewCount: 1,
      posting: { ...posting, title: "Archived saved posting", isActive: false },
      company: posting.company,
      salaryOverride: { min: null, max: null, currency: null, period: null },
      interviews: [
        {
          id: "interview-1", round: 1, type: "technical",
          scheduledAt: null, createdAt: posting.firstSeenAt,
        },
      ],
    };
    mocks.getMyJobDetail.mockResolvedValue(savedJob);

    render(mocks.isMobile ? (
      <MobileJobDetailDialog postingId={posting.id} savedJobId={savedJob.id} onClose={() => {}} />
    ) : (
      <JobDetailPanel postingId={posting.id} savedJobId={savedJob.id} onClose={() => {}} />
    ));

    expect(await screen.findByRole("heading", { name: "Archived saved posting" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Interviews" })).toBeTruthy();
    expect(screen.getByText("Application tracker")).toBeTruthy();
    expect(screen.getByRole("link", { name: "View posting" }).getAttribute("href")).toContain(posting.sourceUrl);
    expect(mocks.getMyJobDetail).toHaveBeenCalledExactlyOnceWith(savedJob.id);
  });
});
