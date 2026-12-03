import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import "@/test-utils/lingui-mock";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/components/providers/SessionProvider", () => ({
  useSession: () => ({ isLoggedIn: false, isPending: false }),
}));
vi.mock("@/lib/actions/ai-filter", () => ({
  configureAiFilter: vi.fn(), createAiFilteredWatchlist: vi.fn(), disableAiFilter: vi.fn(),
}));
vi.mock("@/lib/useLocalePath", () => ({ useLocalePath: () => (path: string) => `/en${path}` }));

import { ProPitch } from "../ProPitch";

describe("ProPitch Narrowed preview", () => {
  it("explains both accepted roles and excluded roles with description excerpts", () => {
    render(<ProPitch previewOnly />);
    fireEvent.click(screen.getByRole("button", { name: "All results" }));
    const preview = within(screen.getByRole("list"));
    const rows = preview.getAllByRole("listitem");
    expect(rows).toHaveLength(4);
    expect(rows.filter(row => within(row).queryByText("Match"))).toHaveLength(2);
    expect(rows.filter(row => within(row).queryByText("Filtered out"))).toHaveLength(2);

    const product = preview.getByText("Product Engineer").closest("li")!;
    expect(within(product).getByText("Match")).toBeTruthy();
    expect(product.textContent).toContain("Talk with users weekly");
    expect(product.textContent).toContain("no people management");

    const manager = preview.getByText("Engineering Manager").closest("li")!;
    expect(within(manager).getByText("Filtered out")).toBeTruthy();
    expect(manager.textContent).toContain("leading eight engineers");

    const infrastructure = preview.getByText("Infrastructure Engineer").closest("li")!;
    expect(within(infrastructure).getByText("Filtered out")).toBeTruthy();
    expect(infrastructure.textContent).toContain("No direct user or customer contact");
    expect(preview.queryByRole("link")).toBeNull();
  });

  it("switches between broad and narrowed results without enabling editing", () => {
    render(<ProPitch previewOnly />);
    const all = screen.getByRole("button", { name: "All results" });
    const narrowed = screen.getByRole("button", { name: "Narrowed" });
    expect(narrowed.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    fireEvent.click(all);
    expect(all.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("2 matches")).toBeTruthy();
    fireEvent.click(narrowed);
    expect(narrowed.getAttribute("aria-pressed")).toBe("true");
    const preview = within(screen.getByRole("region", { name: "Narrowed results" }));
    expect(preview.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByText("Filtered out")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit matching criteria" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove matching criteria" })).toBeNull();
  });
});
