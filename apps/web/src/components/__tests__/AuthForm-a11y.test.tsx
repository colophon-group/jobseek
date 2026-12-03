import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderToString } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import "@/test-utils/lingui-mock";

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  searchParams: new URLSearchParams(),
  signInEmail: vi.fn(),
  signInUsername: vi.fn(),
  signUpEmail: vi.fn(),
  getPreferences: vi.fn(),
  updatePreferences: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mocks.push }),
  useSearchParams: () => mocks.searchParams,
}));

vi.mock("@/lib/useLocalePath", () => ({
  useLocalePath: () => (path: string) => `/en${path}`,
}));

vi.mock("@/lib/auth-client", () => ({
  authClient: {
    signIn: {
      email: mocks.signInEmail,
      username: mocks.signInUsername,
      social: vi.fn(),
    },
    signUp: {
      email: mocks.signUpEmail,
    },
  },
}));

vi.mock("@/lib/actions/preferences", () => ({
  getPreferences: mocks.getPreferences,
  updatePreferences: mocks.updatePreferences,
}));

vi.mock("@/lib/preference-timestamps", () => ({
  localPrefs: {
    themeTimestamp: { get: vi.fn(), set: vi.fn() },
    localeTimestamp: { get: vi.fn(), set: vi.fn() },
    locale: { get: vi.fn(), set: vi.fn() },
  },
}));

import { AuthForm } from "../AuthForm";

beforeEach(() => {
  vi.clearAllMocks();
  mocks.searchParams.delete("next");
});

describe("AuthForm accessibility", () => {
  it("does not submit the server-rendered form before the client handler is ready", () => {
    const html = renderToString(<AuthForm mode="sign-up" />);
    const page = new DOMParser().parseFromString(html, "text/html");
    expect(page.querySelector("button[type=submit]")?.hasAttribute("disabled")).toBe(true);
    expect(page.querySelector("input[type=password]")?.hasAttribute("disabled")).toBe(true);
  });

  it.each([false, true])("keeps marketing optional and sends the explicit checkbox value %s on signup", async (optIn) => {
    const user = userEvent.setup({ delay: null });
    mocks.signUpEmail.mockResolvedValue({ error: null });
    render(<AuthForm mode="sign-up" />);
    const checkbox = screen.getByRole("checkbox") as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    expect(checkbox.required).toBe(false);
    if (optIn) await user.click(checkbox);
    await user.type(screen.getByLabelText("Name"), "Alice");
    await user.type(screen.getByLabelText("Email"), "alice@example.com");
    await user.type(screen.getByLabelText("Password", { selector: "input" }), "password");
    await user.click(screen.getByRole("button", { name: "Sign up" }));
    await waitFor(() => expect(mocks.signUpEmail).toHaveBeenCalledWith(expect.objectContaining({
      productNews: optIn, productNewsLocale: "en", productNewsConsentVersion: "product-news-v1",
    })));
    expect(mocks.push).toHaveBeenCalledWith("/en/check-email");
  });
  it("focuses the error banner and marks missing fields invalid", async () => {
    const user = userEvent.setup({ delay: null });
    render(<AuthForm mode="sign-in" />);

    await user.click(screen.getByRole("button", { name: "Sign in" }));

    const alert = await screen.findByRole("alert");
    await waitFor(() => {
      expect(document.activeElement).toBe(alert);
    });

    const email = screen.getByLabelText("Email or username") as HTMLInputElement;
    const password = screen.getByLabelText("Password", { selector: "input" }) as HTMLInputElement;

    expect(email.autocomplete).toBe("username");
    expect(alert.textContent).toBe("Please fill in all fields");
    expect(email.getAttribute("aria-invalid")).toBe("true");
    expect(password.getAttribute("aria-invalid")).toBe("true");
    expect(email.getAttribute("aria-describedby")).toBeTruthy();
    expect(password.getAttribute("aria-describedby")).toBeTruthy();
    expect(mocks.signInEmail).not.toHaveBeenCalled();
    expect(mocks.signInUsername).not.toHaveBeenCalled();
  });

  it("carries the sign-up destination to the check-email page", async () => {
    const user = userEvent.setup({ delay: null });
    mocks.searchParams.set("next", "/en/settings/billing");
    mocks.signUpEmail.mockResolvedValue({ error: null });
    render(<AuthForm mode="sign-up" />);
    await user.type(screen.getByLabelText("Name"), "Alice");
    await user.type(screen.getByLabelText("Email"), "alice@example.com");
    await user.type(screen.getByLabelText("Password", { selector: "input" }), "password");
    await user.click(screen.getByRole("button", { name: "Sign up" }));

    expect(mocks.signUpEmail).toHaveBeenCalledWith(expect.objectContaining({ callbackURL: "/en/settings/billing" }));
    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith("/en/check-email?next=%2Fen%2Fsettings%2Fbilling"));
  });

  it("uses a safe next path for the auth callback and post-sign-in navigation", async () => {
    const user = userEvent.setup({ delay: null });
    mocks.searchParams.set("next", "/en/company/acme?q=safety&show=post-1");
    mocks.signInEmail.mockResolvedValue({ error: null });
    mocks.getPreferences.mockResolvedValue(null);

    render(<AuthForm mode="sign-in" />);

    await user.type(screen.getByLabelText("Email or username"), "person@example.com");
    await user.type(screen.getByLabelText("Password", { selector: "input" }), "password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    await waitFor(() => {
      expect(mocks.signInEmail).toHaveBeenCalledWith(expect.objectContaining({
        callbackURL: "/en/company/acme?q=safety&show=post-1",
      }));
      expect(mocks.push).toHaveBeenCalledWith("/en/company/acme?q=safety&show=post-1");
    });
  });
});
