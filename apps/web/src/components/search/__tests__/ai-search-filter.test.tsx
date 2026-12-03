import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@/test-utils/lingui-mock";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  configureAiFilter: vi.fn(),
  createAiFilteredWatchlist: vi.fn(),
  disableAiFilter: vi.fn(),
  session: { isLoggedIn: true, isPending: false },
}));

vi.mock("next/link", () => ({
  default: ({ children, href, ...props }: Record<string, unknown>) => (
    <a href={href as string} {...props}>
      {children as React.ReactNode}
    </a>
  ),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mocks.push }),
}));

vi.mock("@/components/providers/SessionProvider", () => ({
  useSession: () => mocks.session,
}));

vi.mock("@/lib/actions/ai-filter", () => ({
  configureAiFilter: (...args: unknown[]) => mocks.configureAiFilter(...args),
  createAiFilteredWatchlist: (...args: unknown[]) =>
    mocks.createAiFilteredWatchlist(...args),
  disableAiFilter: (...args: unknown[]) => mocks.disableAiFilter(...args),
}));

vi.mock("@/lib/useLocalePath", () => ({
  useLocalePath: () => (path: string) => `/en${path}`,
}));

import { AiSearchFilter } from "../ai-search-filter";
import * as availability from "@/lib/service-availability";

describe("AiSearchFilter", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.sessionStorage.clear();
    Object.defineProperty(window, "scrollY", {
      configurable: true,
      value: 0,
    });
    mocks.session.isLoggedIn = true;
    mocks.session.isPending = false;
    mocks.disableAiFilter.mockResolvedValue({ ok: true });
    window.history.replaceState({}, "", "/en/explore?q=engineer");
  });

  it("shows maintenance for owners and shared viewers without hiding ordinary results or offering evaluation", () => {
    const maintenance = vi.spyOn(availability, "narrowedUnderMaintenance").mockReturnValue(true);
    const onDrawerOpenChange = vi.fn();
    try {
      render(<AiSearchFilter isSubscribed hasSearchFilters candidateCount={12} readOnly defaultOpen
        presentation="drawer" initialQuery="Work directly with users" onDrawerOpenChange={onDrawerOpenChange}
        drawerContent={<p>Recorded matching role</p>} />);
      expect(screen.getByText("Narrowed is under maintenance")).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Narrowed" })).toBeNull();
      expect(screen.queryByText("Recorded matching role")).toBeNull();
      expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
      expect(mocks.configureAiFilter).not.toHaveBeenCalled();
      expect(mocks.createAiFilteredWatchlist).not.toHaveBeenCalled();
    } finally { maintenance.mockRestore(); }
  });

  it("shows a read-only preview immediately without exposing mutation controls", () => {
    mocks.session.isLoggedIn = false;
    render(<AiSearchFilter isSubscribed={false} hasSearchFilters candidateCount={12} readOnly defaultOpen
      presentation="drawer" initialQuery="Work directly with users" narrowedResultCount={4}
      drawerContent={<p>Recorded matching role</p>} />);

    expect(screen.getByRole("region", { name: "Narrowed results" })).toBeTruthy();
    expect(screen.getByText("Work directly with users")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit matching criteria" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove matching criteria" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "All results" }));
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    expect(screen.getByRole("region", { name: "Narrowed results" })).toBeTruthy();
    expect(mocks.configureAiFilter).not.toHaveBeenCalled();
    expect(mocks.disableAiFilter).not.toHaveBeenCalled();
  });

  const ineligibleScopes = [
    { name: "removed filters", changes: { hasSearchFilters: false }, title: "Start with the job filters", body: "Choose a role, location, level, or another filter." },
    { name: "too many candidates", changes: { candidateCount: 10_001 }, title: "Narrow the search first", body: "10001 jobs match." },
    { name: "no candidates", changes: { candidateCount: 0 }, title: "No jobs to review", body: "Adjust the current filters until at least one job matches." },
    { name: "unknown count", changes: { candidateCount: undefined }, title: "Precise matching is temporarily unavailable", body: "We could not verify how many jobs are in this search." },
    { name: "pending search", changes: { isSearchPending: true }, title: "Precise matching is temporarily unavailable", body: "We could not verify how many jobs are in this search." },
    { name: "invalid count", changes: { candidateCount: NaN }, title: "Precise matching is temporarily unavailable", body: "We could not verify how many jobs are in this search." },
  ];

  it.each(ineligibleScopes)("blocks an open saved feed after $name and keeps its request for recovery", ({ changes, title, body }) => {
    const onDrawerOpenChange = vi.fn();
    const props = {
      isSubscribed: true,
      hasSearchFilters: true,
      candidateCount: 12,
      watchlistId: "11111111-1111-4111-8111-111111111111",
      initialQuery: "Backend roles",
      narrowedResultCount: 4,
      presentation: "drawer" as const,
      onDrawerOpenChange,
      drawerContent: <p>Saved narrowed match</p>,
    };
    const { rerender } = render(<AiSearchFilter {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    expect(screen.getByRole("region", { name: "Narrowed results" })).toBeTruthy();

    rerender(<AiSearchFilter {...props} {...changes} />);

    const trigger = screen.getByRole("button", { name: "Narrowed" }) as HTMLButtonElement;
    expect(trigger.disabled).toBe(true);
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    expect(trigger.getAttribute("aria-describedby")).toBe(screen.getByRole("status").id);
    expect(screen.getByText(title)).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain(body);
    expect(screen.queryByText("Saved narrowed match")).toBeNull();
    expect(screen.queryByText("4 matches")).toBeNull();
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    fireEvent.click(trigger);
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    expect(mocks.configureAiFilter).not.toHaveBeenCalled();
    expect(mocks.disableAiFilter).not.toHaveBeenCalled();

    rerender(<AiSearchFilter {...props} candidateCount={10_000} />);
    expect((screen.getByRole("button", { name: "Narrowed" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    expect(screen.getByText("Backend roles")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Narrowed results" })).toBeTruthy();
  });

  it.each(ineligibleScopes)("blocks saved and shared feeds on initial load with $name", ({ changes, title }) => {
    window.history.replaceState({}, "", "/en/watchlists/example?narrow=1");
    render(<AiSearchFilter
      isSubscribed={false} readOnly defaultOpen hasSearchFilters candidateCount={12}
      watchlistId="11111111-1111-4111-8111-111111111111"
      initialQuery="Backend roles" presentation="drawer"
      drawerContent={<p>Shared narrowed match</p>} {...changes}
    />);

    expect(screen.getByText(title)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Narrowed" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByText("Shared narrowed match")).toBeNull();
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
  });

  it("explains invalidation while setup is open and suppresses its reminder", () => {
    const props = { isSubscribed: true, hasSearchFilters: true, candidateCount: 12, presentation: "drawer" as const };
    const { rerender } = render(<AiSearchFilter {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    expect(screen.getByLabelText("What should make a job a match?")).toBeTruthy();

    rerender(<AiSearchFilter {...props} hasSearchFilters={false} />);
    expect(screen.getByText("Start with the job filters")).toBeTruthy();
    expect((screen.getByRole("button", { name: "Narrowed" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();
    Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
    fireEvent.scroll(window);
    expect(screen.queryByRole("dialog", { name: "Narrow results reminder" })).toBeNull();
  });

  it("keeps the collapsed trigger free of invisible subscription-badge spacing", () => {
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={12}
      />,
    );

    const trigger = screen.getByRole("button", { name: "Narrow down search" });
    expect(trigger.textContent).toBe("Narrow down search");
    expect(screen.queryByText("Pro")).toBeNull();
  });

  it("right-aligns and viewport-constrains the editor when requested", () => {
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={12}
        align="right"
        watchlistId="11111111-1111-4111-8111-111111111111"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    const editor = screen.getByRole("region", {
      name: "Narrow down this search",
    });
    expect(editor.className).toContain("sm:right-0");
    expect(editor.className).not.toContain("sm:left-0");
    expect(editor.className).toContain("sm:max-h-[calc(100vh-6rem)]");
    expect(editor.className).toContain("sm:overflow-y-auto");
    expect(screen.queryByText("Pro")).toBeNull();
  });

  it("never lets an eligible search bypass the paid entitlement", () => {
    mocks.session.isLoggedIn = false;
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={24}
        createsWatchlist
        watchlistDraft={{
          title: "Backend",
          companyIds: [],
          filters: { anyCompany: true },
          isPublic: false,
        }}
      />,
    );

    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    expect(screen.getByText("Narrowing is a Pro feature")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Create watchlist" })).toBeNull();
  });

  it("opens saved narrowed results by default in the in-page result stack", () => {
    const onDrawerOpenChange = vi.fn();
    render(
      <div className="grid">
        <AiSearchFilter
          isSubscribed
          hasSearchFilters
          candidateCount={12}
          watchlistId="11111111-1111-4111-8111-111111111111"
          initialQuery="Backend roles"
          narrowedResultCount={12}
          presentation="drawer"
          defaultOpen
          onDrawerOpenChange={onDrawerOpenChange}
          drawerContent={(isOpen) => (
            <div>{isOpen ? "Visible narrowed result" : "Paused narrowed result"}</div>
          )}
          onStateChange={vi.fn()}
        />
      </div>,
    );
    const control = screen.getByRole("complementary", { name: "Precise matching" });
    expect(control.textContent).toContain("Narrowed results");
    const editor = screen.getByRole("region", { name: "Narrowed results" });
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(true);
    expect(editor.className).not.toContain("fixed");
    expect(control.textContent).not.toContain("12 matches");
    expect(screen.getByRole("button", { name: "All results" })).toBeTruthy();
    expect(screen.getByText("Visible narrowed result")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Edit matching criteria" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Remove matching criteria" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "All results" }));
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
    expect(screen.getByText("Paused narrowed result")).toBeTruthy();
    expect(control.textContent).toContain("12 matches");
    expect(control.textContent).not.toContain("Backend roles");
    expect(screen.getByRole("button", { name: "Narrowed" }).className).not.toContain("fixed");

    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit matching criteria" }));
    expect((screen.getByLabelText(
      "What should make a job a match?",
    ) as HTMLTextAreaElement).value).toBe("Backend roles");
    expect(screen.getByText("Visible narrowed result")).toBeTruthy();
    expect(screen.getByRole("button", { name: "All results" })).toBeTruthy();
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(true);

    fireEvent.click(screen.getByRole("button", { name: "All results" }));
    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();
    expect(screen.getByRole("button", { name: "All results" })).toBeTruthy();
  });

  it.each([0, undefined, 10_001])(
    "keeps default-open saved results unavailable with candidate count %s",
    (candidateCount) => {
      const onDrawerOpenChange = vi.fn();
      render(
        <AiSearchFilter
          isSubscribed
          hasSearchFilters
          candidateCount={candidateCount}
          isSearchPending={candidateCount === undefined}
          initialQuery="Backend roles"
          presentation="drawer"
          defaultOpen
          onDrawerOpenChange={onDrawerOpenChange}
          drawerContent={<div>Saved narrowed results</div>}
        />,
      );

      expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
      expect(screen.queryByText("Saved narrowed results")).toBeNull();
      expect(screen.getByRole("status")).toBeTruthy();
      expect((screen.getByRole("button", { name: "Narrowed" }) as HTMLButtonElement).disabled).toBe(true);
      expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    },
  );

  it("shows shared narrowed results without owner mutation controls", () => {
    render(
      <AiSearchFilter
        isSubscribed={false}
        readOnly
        hasSearchFilters
        candidateCount={120}
        watchlistId="11111111-1111-4111-8111-111111111111"
        initialQuery="Backend roles"
        narrowedResultCount={12}
        presentation="drawer"
        drawerContent={<div>Shared narrowed match</div>}
      />,
    );

    const control = screen.getByRole("complementary", { name: "Precise matching" });
    expect(control.textContent).toContain("Narrowed results");
    expect(control.textContent).toContain("12 matches");
    expect(control.textContent).not.toContain("Pro");

    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));
    expect(screen.getByText("Shared narrowed match")).toBeTruthy();
    expect(screen.getByText("Backend roles")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Edit matching criteria" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove matching criteria" })).toBeNull();
  });

  it("keeps an existing narrowed feed closed after its owner loses Pro", () => {
    window.history.replaceState(
      {},
      "",
      "/en/watchlists/11111111-1111-4111-8111-111111111111?narrow=1",
    );
    const onDrawerOpenChange = vi.fn();
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={120}
        watchlistId="11111111-1111-4111-8111-111111111111"
        initialQuery="Backend roles"
        narrowedResultCount={12}
        presentation="drawer"
        onDrawerOpenChange={onDrawerOpenChange}
        defaultOpen
        drawerContent={<div>Locked narrowed match</div>}
      />,
    );

    const control = screen.getByRole("complementary", { name: "Precise matching" });
    expect(control.textContent).toContain("Narrowed results");
    expect(control.textContent).toContain("Pro");
    expect(screen.getByRole("button", { name: "Explore Pro" })).toBeTruthy();
    expect(screen.queryByText("Locked narrowed match")).toBeNull();
    expect(screen.queryByRole("region", { name: "Narrowed results" })).toBeNull();
    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    expect(window.location.search).toBe("");
  });

  it("keeps broad results active while the compact setup form is open", () => {
    const onDrawerOpenChange = vi.fn();
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={12}
        watchlistId="11111111-1111-4111-8111-111111111111"
        presentation="drawer"
        onDrawerOpenChange={onDrawerOpenChange}
        onStateChange={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrowed" }));

    expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
    expect(screen.getByRole("region", { name: "Narrow results precisely" })).toBeTruthy();
    expect(screen.getByLabelText("What should make a job a match?")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "All results" })).toBeTruthy();
    expect(screen.queryByText("Narrow down this search")).toBeNull();
    expect(screen.queryByText("Pro")).toBeNull();
    expect(screen.queryByRole("button", { name: "Close precise matching" })).toBeNull();
  });

  it.each([
    { reducedMotion: true, behavior: "instant" },
    { reducedMotion: false, behavior: "smooth" },
  ])("shows the reminder after sustained scrolling and uses $behavior scroll on action", async ({ reducedMotion, behavior }) => {
    const matchMedia = vi.spyOn(window, "matchMedia").mockReturnValue({ matches: reducedMotion } as MediaQueryList);
    const scrollIntoView = vi.spyOn(HTMLElement.prototype, "scrollIntoView").mockImplementation(() => {});
    const onDrawerOpenChange = vi.fn();
    try {
      render(
        <AiSearchFilter
          isSubscribed
          hasSearchFilters
          candidateCount={120}
          watchlistId="11111111-1111-4111-8111-111111111111"
          presentation="drawer"
          onDrawerOpenChange={onDrawerOpenChange}
          onStateChange={vi.fn()}
        />,
      );

      Object.defineProperty(window, "scrollY", { configurable: true, value: 300 });
      fireEvent.scroll(window);
      expect(screen.queryByRole("dialog", { name: "Narrow results reminder" })).toBeNull();

      Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
      fireEvent.scroll(window);
      const reminder = screen.getByRole("dialog", { name: "Narrow results reminder" });
      expect(reminder.textContent).toContain("Narrow these results");
      expect(reminder.textContent).toContain("Describe what matters and focus this feed.");

      fireEvent.click(within(reminder).getByRole("button", { name: "Narrow results" }));
      expect(screen.queryByRole("dialog", { name: "Narrow results reminder" })).toBeNull();
      expect(screen.getByLabelText("What should make a job a match?")).toBeTruthy();
      expect(onDrawerOpenChange).toHaveBeenLastCalledWith(false);
      await waitFor(() => expect(scrollIntoView).toHaveBeenCalledWith({ behavior, block: "start" }));
      expect(matchMedia).toHaveBeenCalledWith("(prefers-reduced-motion: reduce)");
    } finally {
      matchMedia.mockRestore();
      scrollIntoView.mockRestore();
    }
  });

  it("uses the scroll reminder as a compact Pro prompt for free accounts", () => {
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={120}
        watchlistId="11111111-1111-4111-8111-111111111111"
        presentation="drawer"
      />,
    );

    Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
    fireEvent.scroll(window);

    const reminder = screen.getByRole("dialog", { name: "Narrow results reminder" });
    expect(reminder.textContent).toContain("Narrow these results");
    expect(reminder.textContent).toContain("Pro");
    expect(reminder.textContent).toContain(
      "Your criteria. A shorter list with Narrowed.",
    );

    fireEvent.click(within(reminder).getByRole("button", { name: "Explore Pro" }));
    expect(mocks.push).toHaveBeenCalledWith(
      "/en/settings/billing?next=%2Fen%2Fexplore%3Fq%3Dengineer%26narrow%3D1",
    );
    expect(screen.queryByRole("dialog", { name: "Narrow results reminder" })).toBeNull();
  });

  it("does not show the floating setup reminder for an existing narrowed feed", () => {
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={120}
        watchlistId="11111111-1111-4111-8111-111111111111"
        initialQuery="Backend roles"
        narrowedResultCount={12}
        presentation="drawer"
        drawerContent={<div>Persisted narrowed result</div>}
      />,
    );

    Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
    fireEvent.scroll(window);

    expect(screen.queryByRole("dialog", { name: "Narrow results reminder" }))
      .toBeNull();
  });

  it("keeps a dismissed scroll reminder hidden for the browser session", () => {
    const props = {
      isSubscribed: true,
      hasSearchFilters: true,
      candidateCount: 120,
      watchlistId: "11111111-1111-4111-8111-111111111111",
      presentation: "drawer" as const,
      onStateChange: vi.fn(),
    };
    const { unmount } = render(<AiSearchFilter {...props} />);

    Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
    fireEvent.scroll(window);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss narrow results reminder" }));
    expect(window.sessionStorage.getItem(
      "jobseek:narrow-results-reminder:11111111-1111-4111-8111-111111111111",
    )).toBe("dismissed");

    unmount();
    Object.defineProperty(window, "scrollY", { configurable: true, value: 0 });
    render(<AiSearchFilter {...props} />);
    Object.defineProperty(window, "scrollY", { configurable: true, value: 700 });
    fireEvent.scroll(window);
    expect(screen.queryByRole("dialog", { name: "Narrow results reminder" })).toBeNull();
  });

  it("uses the compact watchlist strip as a Pro teaser for free accounts", () => {
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={12}
        watchlistId="11111111-1111-4111-8111-111111111111"
        presentation="drawer"
      />,
    );

    const teaser = screen.getByRole("complementary", { name: "Precise matching" });
    expect(teaser.textContent).toContain("Narrow results precisely");
    expect(teaser.textContent).toContain("Pro");
    expect(teaser.textContent).toContain("Your criteria. A shorter list with Narrowed.");
    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Explore Pro" }));
    expect(mocks.push).toHaveBeenCalledWith(
      "/en/settings/billing?next=%2Fen%2Fexplore%3Fq%3Dengineer%26narrow%3D1",
    );
  });

  it("shows the Pro gate instead of the Jev query field for free users", () => {
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={12}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    expect(screen.getByText("Find your focus with Narrowed")).toBeTruthy();
    expect(screen.queryByLabelText("What should make a job a match?")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Explore Pro" }));
    expect(mocks.push).toHaveBeenCalledWith(
      "/en/settings/billing?next=%2Fen%2Fexplore%3Fq%3Dengineer%26narrow%3D1",
    );
  });

  it("restores the focused search after a signed-out viewer logs in", () => {
    mocks.session.isLoggedIn = false;
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={24}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    expect(screen.getByText(/Log in to check your plan or upgrade/))
      .toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Log in" }));
    expect(mocks.push).toHaveBeenCalledWith(
      "/en/sign-in?next=%2Fen%2Fexplore%3Fq%3Dengineer%26narrow%3D1",
    );
  });

  it("stages the watchlist draft when a signed-out viewer continues", () => {
    mocks.session.isLoggedIn = false;
    const draft = {
      title: "Backend",
      companyIds: [],
      filters: { anyCompany: true },
      isPublic: false as const,
    };
    render(
      <AiSearchFilter
        isSubscribed={false}
        hasSearchFilters
        candidateCount={24}
        createsWatchlist
        watchlistDraft={draft}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    fireEvent.click(screen.getByRole("button", { name: "Log in" }));

    expect(mocks.push).toHaveBeenCalledWith(
      "/en/sign-in?next=%2Fen%2Fwatchlists",
    );
    expect(window.sessionStorage.length).toBe(1);
  });

  it("stays hidden until ordinary filters produce a bounded result set", () => {
    const { rerender } = render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters={false}
        candidateCount={120}
      />,
    );
    expect(screen.queryByRole("button", { name: "Narrow down search" })).toBeNull();

    rerender(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={10_001}
      />,
    );
    expect(screen.queryByRole("button", { name: "Narrow down search" })).toBeNull();

    rerender(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={10_000}
      />,
    );
    expect(screen.getByRole("button", { name: "Narrow down search" })).toBeTruthy();
  });

  it("creates a watchlist from a normalized prompt for an eligible focused search", async () => {
    mocks.createAiFilteredWatchlist.mockResolvedValue({
      id: "11111111-1111-4111-8111-111111111111",
      slug: "backend",
    });
    const draft = {
      title: "Backend",
      companyIds: [],
      filters: { anyCompany: true },
      isPublic: false as const,
    };
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={24}
        createsWatchlist
        watchlistDraft={draft}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    expect(screen.getByText(/create a watchlist from this search/i)).toBeTruthy();
    expect(
      screen.queryByText(/jobs in this feed will be evaluated/i),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Create watchlist" }).className,
    ).toContain("whitespace-nowrap");

    fireEvent.change(screen.getByLabelText("What should make a job a match?"), {
      target: { value: "  Backend roles   without management  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create watchlist" }));

    await waitFor(() => {
      expect(mocks.createAiFilteredWatchlist).toHaveBeenCalledWith({
        draft,
        query: "Backend roles without management",
      });
    });
  });

  it("creates, configures, and opens a precisely matched watchlist", async () => {
    mocks.createAiFilteredWatchlist.mockResolvedValue({
      id: "11111111-1111-4111-8111-111111111111",
      slug: "backend",
    });
    const draft = {
      title: "Backend",
      companyIds: [],
      filters: { anyCompany: true },
      isPublic: false as const,
    };
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={24}
        createsWatchlist
        watchlistDraft={draft}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrow down search" }));
    fireEvent.change(screen.getByLabelText("What should make a job a match?"), {
      target: { value: "Backend developer tools" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create watchlist" }));

    await waitFor(() => {
      expect(mocks.createAiFilteredWatchlist).toHaveBeenCalledWith({
        draft,
        query: "Backend developer tools",
      });
      expect(mocks.push).toHaveBeenCalledWith(
        "/en/watchlists/11111111-1111-4111-8111-111111111111",
      );
    });
  });

  it("restores, edits, and removes persisted matching criteria", async () => {
    const onStateChange = vi.fn();
    render(
      <AiSearchFilter
        isSubscribed
        hasSearchFilters
        candidateCount={24}
        watchlistId="11111111-1111-4111-8111-111111111111"
        initialQuery="Backend roles without management"
        onStateChange={onStateChange}
      />,
    );

    expect(screen.getByText("Backend roles without management")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Narrow down search" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Edit matching criteria" }));
    expect((screen.getByLabelText(
      "What should make a job a match?",
    ) as HTMLTextAreaElement).value).toBe("Backend roles without management");
    fireEvent.click(screen.getByRole("button", { name: "Close precise matching" }));

    fireEvent.click(screen.getByRole("button", { name: "Remove matching criteria" }));
    await waitFor(() => {
      expect(mocks.disableAiFilter).toHaveBeenCalledWith(
        "11111111-1111-4111-8111-111111111111",
      );
      expect(onStateChange).toHaveBeenCalledWith(null);
    });
  });
});
