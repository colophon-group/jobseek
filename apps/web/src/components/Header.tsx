"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { Trans } from "@lingui/react/macro";
import { useLingui } from "@lingui/react/macro";
import { siteConfig } from "@/content/config";
import { ThemeToggleButton } from "@/components/ThemeToggleButton";
import { LocaleSwitcher } from "@/components/LocaleSwitcher";
import { ThemedImage } from "@/components/ThemedImage";
import { useLocalePath } from "@/lib/useLocalePath";
import { scrollToTopOnNav } from "@/lib/scroll-on-nav";
import { Button } from "@/components/ui/Button";
import { Menu } from "lucide-react";

type HeaderProps = {
  onOpenMobileAction: () => void;
};

const navLinkClass =
  "whitespace-nowrap text-sm font-medium px-1.5 py-1 transition-colors hover:text-muted xl:px-3";

export function Header({ onOpenMobileAction }: HeaderProps) {
  const { t } = useLingui();
  const lp = useLocalePath();
  const pathname = usePathname();

  function ariaCurrent(href: string) {
    return pathname === href || pathname.startsWith(href + "/") ? ("page" as const) : undefined;
  }

  const appHref = lp(siteConfig.nav.app.href);
  const appLabel = t({ id: "home.hero.primaryCta", comment: "Hero primary call-to-action", message: "Find companies to follow" });

  return (
    <header className="border-b border-divider bg-background/95 backdrop-blur-md">
      <div className="mx-auto flex h-12 max-w-[1200px] items-center gap-4 px-4">
        <Link
          href={lp("/")}
          prefetch={false}
          onClick={() => scrollToTopOnNav(lp("/"))}
          className="inline-flex shrink-0 items-center gap-2"
        >
          <ThemedImage
            lightSrc={siteConfig.logoWide.light}
            darkSrc={siteConfig.logoWide.dark}
            alt="Job Seek"
            width={siteConfig.logoWide.width}
            height={siteConfig.logoWide.height}
            style={{ height: 36, width: "auto" }}
          />
        </Link>

        <div className="flex-1" />

        {/* All links use prefetch={false} to avoid phantom edge requests.
            Static pages (about, faq, etc.) are cheap CDN hits but still count
            toward Vercel's edge request quota. Dynamic pages (/explore, /sign-in)
            would trigger full SSR with DB queries on prefetch. */}
        <nav className="hidden items-center gap-2 lg:flex xl:gap-5">
          <Link href={lp(siteConfig.nav.about.href)} prefetch={false} onClick={() => scrollToTopOnNav(siteConfig.nav.about.href)} className={navLinkClass} aria-current={ariaCurrent(lp(siteConfig.nav.about.href))}>
            <Trans id="common.nav.about" comment="Nav link: About">About</Trans>
          </Link>
          <Link href={lp(siteConfig.nav.features.href)} prefetch={false} onClick={() => scrollToTopOnNav(siteConfig.nav.features.href)} className={navLinkClass} aria-current={ariaCurrent(lp(siteConfig.nav.features.href))}>
            <Trans id="common.nav.features" comment="Nav link: Features">Features</Trans>
          </Link>
          <Link href={lp(siteConfig.nav.pricing.href)} prefetch={false} onClick={() => scrollToTopOnNav(siteConfig.nav.pricing.href)} className={navLinkClass} aria-current={ariaCurrent(lp(siteConfig.nav.pricing.href))}>
            <Trans id="common.nav.pricing" comment="Nav link: Pricing">Pricing</Trans>
          </Link>
          <Link href={lp(siteConfig.nav.faq.href)} prefetch={false} onClick={() => scrollToTopOnNav(siteConfig.nav.faq.href)} className={navLinkClass} aria-current={ariaCurrent(lp(siteConfig.nav.faq.href))}>
            <Trans id="common.nav.faq" comment="Nav link: FAQ">FAQ</Trans>
          </Link>
          <Link href={lp(siteConfig.nav.blog.href)} prefetch={false} onClick={() => scrollToTopOnNav(siteConfig.nav.blog.href)} className={navLinkClass} aria-current={ariaCurrent(lp(siteConfig.nav.blog.href))}>
            <Trans id="common.nav.blog" comment="Nav link: Blog">Blog</Trans>
          </Link>
        </nav>

        <div className="hidden items-center gap-3 lg:flex">
          <LocaleSwitcher />
          <ThemeToggleButton />
          <Button href={appHref} variant="primary" size="sm">
            {appLabel}
          </Button>
        </div>

        <button
          onClick={onOpenMobileAction}
          className="inline-flex items-center justify-center rounded-md p-1.5 text-foreground hover:bg-border-soft cursor-pointer lg:hidden"
          aria-label={t({ id: "common.header.openMenu", comment: "Aria label for mobile menu button", message: "Open main menu" })}
        >
          <Menu size={20} aria-hidden="true" />
        </button>
      </div>
    </header>
  );
}
