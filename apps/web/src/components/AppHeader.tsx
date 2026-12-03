"use client";

import { Suspense, type ComponentProps } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Trans } from "@lingui/react/macro";
import { useLingui } from "@lingui/react/macro";
import * as Tooltip from "@radix-ui/react-tooltip";
import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import { Compass, Briefcase, Eye, Settings, LogIn, LogOut, RotateCw } from "lucide-react";
import { siteConfig } from "@/content/config";
import { ThemedImage } from "@/components/ThemedImage";
import { useLocalePath } from "@/lib/useLocalePath";
import { useSession } from "@/components/providers/SessionProvider";
import { authClient } from "@/lib/auth-client";
import { Button } from "@/components/ui/Button";
import { SearchBar } from "@/components/search/search-bar";
import { tooltipClass } from "@/components/ui/tooltip-styles";
import { UserAvatar } from "@/components/UserAvatar";

const iconBtnClass =
  "inline-flex items-center justify-center rounded-md p-1.5 text-foreground hover:bg-border-soft transition-colors cursor-pointer";

type SectionLinkProps = ComponentProps<typeof Link> & { href: string };

function CurrentSectionLink(props: SectionLinkProps) {
  const pathname = usePathname();
  const current = pathname === props.href
    ? "page"
    : pathname?.startsWith(`${props.href}/`)
      ? "location"
      : undefined;
  return <Link {...props} aria-current={current} />;
}

function SectionLink(props: SectionLinkProps) {
  return (
    <Suspense fallback={<Link {...props} />}>
      <CurrentSectionLink {...props} />
    </Suspense>
  );
}

function NavIcon({ href, label, children }: { href: string; label: string; children: React.ReactNode }) {
  return (
    <Tooltip.Root>
      <Tooltip.Trigger asChild>
        <SectionLink href={href} prefetch={false} className={`${iconBtnClass} aria-[current]:bg-border-soft aria-[current]:ring-1 aria-[current]:ring-inset aria-[current]:ring-divider`} aria-label={label}>
          {children}
        </SectionLink>
      </Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Content className={tooltipClass} sideOffset={6}>
          {label}
        </Tooltip.Content>
      </Tooltip.Portal>
    </Tooltip.Root>
  );
}

function BottomBarLink({ href, label, children }: { href: string; label: string; children: React.ReactNode }) {
  return (
    <SectionLink href={href} prefetch={false} className="flex h-full min-w-0 flex-1 flex-col items-center justify-center gap-0.5 px-0.5 py-1 text-foreground transition-colors hover:text-muted aria-[current]:bg-border-soft aria-[current]:font-semibold">
      {children}
      <span className="line-clamp-2 min-h-5 max-w-full text-center text-[9px] leading-[10px]">{label}</span>
    </SectionLink>
  );
}

export function AppHeader() {
  const { t } = useLingui();
  const lp = useLocalePath();
  const { isLoggedIn, user, isPending, accountStatus, isRefreshing, canRetry, retry, invalidate } = useSession();

  const appHref = lp(siteConfig.nav.app.href);

  const exploreLabel = t({ id: "app.header.nav.explore", comment: "Explore nav icon tooltip", message: "Explore" });
  const watchlistsLabel = t({ id: "app.header.nav.watchlists", comment: "Watchlists nav icon tooltip", message: "Watchlists" });
  const myJobsLabel = t({ id: "app.header.nav.myJobs", comment: "My Jobs nav icon tooltip", message: "My Jobs" });
  const settingsLabel = t({ id: "app.header.nav.settings", comment: "Settings nav icon tooltip", message: "Settings" });


  async function handleSignOut() {
    invalidate();
    await authClient.signOut();
    // Manually clear session cookies — better-auth's nextCookies() plugin
    // uses cookies().set(name, "", {maxAge:0}) which can silently fail in
    // route handlers, leaving the browser cookie intact.
    document.cookie = "better-auth.session_token=; Max-Age=0; Path=/";
    document.cookie = "__Secure-better-auth.session_token=; Max-Age=0; Path=/; Secure";
    document.cookie = "better-auth.session_data=; Max-Age=0; Path=/";
    document.cookie = "__Secure-better-auth.session_data=; Max-Age=0; Path=/; Secure";
    window.location.href = lp("/explore");
  }

  const retryLabel = t({
    id: "app.header.account.retry",
    comment: "Button to try loading the account again after a temporary failure",
    message: "Retry account",
  });
  const unavailableLabel = t({
    id: "app.header.account.unavailable",
    comment: "Account status when the account cannot currently be loaded",
    message: "Account unavailable",
  });
  const accountRetry = (
    <button
      type="button"
      onClick={() => { void retry(); }}
      disabled={!canRetry || isRefreshing}
      aria-label={retryLabel}
      title={unavailableLabel}
      className="flex min-w-0 flex-col items-center justify-center gap-0.5 rounded-md p-1.5 text-[9px] leading-[10px] text-foreground hover:bg-border-soft data-[highlighted]:bg-border-soft disabled:opacity-50 cursor-pointer disabled:cursor-default md:flex-row md:gap-1.5 md:text-xs md:leading-normal"
    >
      <RotateCw size={16} aria-hidden="true" />
      <span className="line-clamp-2 text-center">{retryLabel}</span>
    </button>
  );

  const avatarButton = (
    <button
      className="rounded-full transition-opacity hover:opacity-90 cursor-pointer"
      aria-label={t({
        id: "app.header.avatar.label",
        comment: "Aria label for user avatar menu",
        message: "Account menu",
      })}
    >
      <UserAvatar
        image={user?.image}
        name={user?.name}
        email={user?.email}
        size={32}
        initialsTextClass="text-xs"
      />
    </button>
  );

  const avatarDropdownContent = (
    <DropdownMenu.Content
      className="z-50 min-w-[200px] rounded-md border border-border-soft bg-surface p-1 shadow-lg"
      sideOffset={5}
      align="end"
    >
      <div className="px-2 py-1.5">
        {user?.name && <p className="text-sm font-semibold">{user.name}</p>}
        <p className="text-xs text-muted">{user?.email}</p>
      </div>
      {accountStatus === "unavailable" && (
        <div className="px-2 py-1.5">
          <p role="status" className="text-xs text-muted">{unavailableLabel}</p>
          <DropdownMenu.Item asChild disabled={!canRetry || isRefreshing}>
            {accountRetry}
          </DropdownMenu.Item>
        </div>
      )}
      <DropdownMenu.Separator className="my-1 h-px bg-border-soft" />
      <DropdownMenu.Item
        className="flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-sm outline-none hover:bg-border-soft data-[highlighted]:bg-border-soft"
        onSelect={handleSignOut}
      >
        <LogOut size={16} />
        <Trans id="app.header.signOut" comment="Sign out dropdown menu item">Sign out</Trans>
      </DropdownMenu.Item>
    </DropdownMenu.Content>
  );

  return (
    <Tooltip.Provider delayDuration={0} skipDelayDuration={300}>
      {/* ── Desktop top header ── */}
      <header className="fixed top-0 right-0 left-0 z-50 hidden border-b border-divider bg-surface-alpha backdrop-blur-md md:block">
        <div className="mx-auto flex h-12 max-w-[1200px] items-center gap-4 px-4">
          {/* Logo */}
          <Link href={appHref} prefetch={false} className="inline-flex shrink-0 items-center gap-2">
            <ThemedImage
              lightSrc={siteConfig.logoWide.light}
              darkSrc={siteConfig.logoWide.dark}
              alt="Job Seek"
              width={siteConfig.logoWide.width}
              height={siteConfig.logoWide.height}
              style={{ height: 36, width: "auto" }}
            />
          </Link>

          {/* Search bar (desktop only) */}
          <Suspense
            fallback={(
              <div
                aria-hidden="true"
                className="hidden h-8 flex-1 rounded-lg border border-border-soft md:block md:max-w-md"
              />
            )}
          >
            <SearchBar className="hidden flex-1 md:block md:max-w-md" />
          </Suspense>

          {/* Spacer pushes right-side items to the edge */}
          <div className="flex-1" />

          {/* Nav icons (desktop only) */}
          <nav className="hidden items-center gap-1 md:flex">
            <NavIcon href={appHref} label={exploreLabel}>
              <Compass size={18} aria-hidden="true" />
            </NavIcon>
            <NavIcon href={lp("/watchlists")} label={watchlistsLabel}>
              <Eye size={18} aria-hidden="true" />
            </NavIcon>
            <NavIcon href={lp("/my-jobs")} label={myJobsLabel}>
              <Briefcase size={18} aria-hidden="true" />
            </NavIcon>
            <NavIcon href={lp(siteConfig.nav.settings.href)} label={settingsLabel}>
              <Settings size={18} aria-hidden="true" />
            </NavIcon>
          </nav>

          {/* Auth area (desktop only) */}
          <div className="hidden items-center md:flex">
            {accountStatus === "unavailable" && !user ? (
              accountRetry
            ) : isPending ? (
              <div className="h-8 w-8 rounded-full bg-muted/30 animate-pulse" />
            ) : isLoggedIn && user ? (
              <DropdownMenu.Root>
                <DropdownMenu.Trigger asChild>
                  {avatarButton}
                </DropdownMenu.Trigger>
                <DropdownMenu.Portal>
                  {avatarDropdownContent}
                </DropdownMenu.Portal>
              </DropdownMenu.Root>
            ) : (
              <Button href={lp(siteConfig.nav.login.href)} variant="primary" size="sm" className="gap-2">
                <LogIn size={16} />
                {t({ id: "common.auth.login", comment: "Login button label", message: "Log in" })}
              </Button>
            )}
          </div>
        </div>
      </header>

      {/* ── Mobile bottom bar ── */}
      <nav className="fixed bottom-0 left-0 right-0 z-50 flex h-14 items-center border-t border-divider bg-surface-alpha backdrop-blur-md md:hidden">
        <BottomBarLink href={appHref} label={exploreLabel}>
          <Compass size={20} />
        </BottomBarLink>
        <BottomBarLink href={lp("/watchlists")} label={watchlistsLabel}>
          <Eye size={20} />
        </BottomBarLink>
        <BottomBarLink href={lp("/my-jobs")} label={myJobsLabel}>
          <Briefcase size={20} />
        </BottomBarLink>
        <BottomBarLink href={lp(siteConfig.nav.settings.href)} label={settingsLabel}>
          <Settings size={20} />
        </BottomBarLink>
        <span className="flex h-full min-w-0 flex-1">
          {accountStatus === "unavailable" && !user ? (
            <span className="flex h-full min-w-0 flex-1 items-center justify-center">{accountRetry}</span>
          ) : isPending ? (
            <span className="flex min-w-0 flex-1 flex-col items-center justify-center gap-0.5 py-1">
              <span className="size-6 rounded-full bg-muted/30 animate-pulse" />
              <span className="h-3 w-10 rounded bg-muted/30 animate-pulse" />
            </span>
          ) : isLoggedIn && user ? (
            <DropdownMenu.Root>
              <DropdownMenu.Trigger asChild>
                <button className="flex h-full min-w-0 flex-1 flex-col items-center justify-center gap-0.5 px-0.5 py-1 transition-colors cursor-pointer">
                  <UserAvatar
                    image={user.image}
                    name={user.name}
                    email={user.email}
                    size={24}
                    initialsTextClass="text-[10px]"
                  />
                  <span className="line-clamp-2 min-h-5 max-w-full text-center text-[9px] leading-[10px] text-foreground">
                    {t({ id: "app.header.nav.account", comment: "Account bottom bar label", message: "Account" })}
                  </span>
                </button>
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                {avatarDropdownContent}
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
          ) : (
            <Link href={lp(siteConfig.nav.login.href)} prefetch={false} className="flex h-full min-w-0 flex-1 flex-col items-center justify-center gap-0.5 px-0.5 py-1 text-foreground transition-colors hover:text-muted">
              <LogIn size={20} />
              <span className="line-clamp-2 min-h-5 max-w-full text-center text-[9px] leading-[10px]">
                {t({ id: "common.auth.login", comment: "Login button label", message: "Log in" })}
              </span>
            </Link>
          )}
        </span>
      </nav>
    </Tooltip.Provider>
  );
}
