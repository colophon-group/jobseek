import { Trans } from "@lingui/react/macro";
import { TrendingUp, Building2, Briefcase } from "lucide-react";
import { siteConfig } from "@/content/config";
import { CompanyRequestForm } from "./company-request-form";

type StatsData = { companyCount: number; jobPostingCount: number };

export function ProgressLoader({
  locale,
  lang,
  stats,
}: {
  locale: string;
  lang: string;
  stats: StatsData | null;
}) {
  return (
    <div className="flex flex-col items-center justify-center py-24 text-center">
      <TrendingUp className="mb-6 h-16 w-16 text-muted" />
      <h1 className="text-3xl font-bold">
        <Trans id="app.home.title" comment="Platform progress page heading">
          Job Seek keeps growing
        </Trans>
      </h1>
      <p className="mt-4 max-w-md text-muted">
        <Trans id="app.home.subtitle" comment="Platform progress page subtitle inviting company requests">
          Follow the companies you care about. Request a missing company below.
        </Trans>
      </p>

      <div className="mt-10 grid w-full max-w-md grid-cols-2 gap-3 sm:w-auto sm:max-w-none sm:gap-6">
        <div className="flex min-w-0 flex-col items-center rounded-md border border-divider bg-surface px-2 py-6 sm:px-8">
          <Building2 className="mb-2 h-6 w-6 text-muted" />
          <span className="text-3xl font-bold">{stats ? stats.companyCount.toLocaleString(locale) : "—"}</span>
          <span className="mt-1 max-w-full break-words text-sm text-muted">
            <Trans id="app.home.stats.companies" comment="Label for the company counter on the app home page">
              Companies Tracked
            </Trans>
          </span>
        </div>
        <div className="flex min-w-0 flex-col items-center rounded-md border border-divider bg-surface px-2 py-6 sm:px-8">
          <Briefcase className="mb-2 h-6 w-6 text-muted" />
          <span className="text-3xl font-bold">{stats ? stats.jobPostingCount.toLocaleString(locale) : "—"}</span>
          <span className="mt-1 max-w-full break-words text-sm text-muted">
            <Trans id="app.home.stats.jobPostings" comment="Label for the job postings counter on the app home page">
              Job Postings
            </Trans>
          </span>
        </div>
      </div>

      <div className="mt-10">
        <h2 id="progress-request-company" className="text-xl font-semibold">
          <Trans id="app.home.request.heading" comment="Heading above the company request input on the app home page">
            Which company should we track?
          </Trans>
        </h2>
        <p className="mt-2 max-w-md text-sm text-muted">
          <Trans id="app.home.request.description" comment="Description below the heading explaining users can request a company">
            Paste a careers page URL for best results, or just type a company name.
          </Trans>
        </p>

        <CompanyRequestForm locale={lang} labelId="progress-request-company" />
      </div>

      <a
        href={siteConfig.social.linkedin.href}
        target="_blank"
        rel="noopener noreferrer"
        className="mt-10 inline-flex max-w-full items-center justify-center rounded-full font-semibold border border-primary bg-primary text-primary-contrast transition-opacity hover:opacity-90 px-5 py-2"
      >
        <Trans id="app.home.followLinkedIn" comment="Link to follow Job Seek on LinkedIn">
          Follow us on LinkedIn
        </Trans>
      </a>
    </div>
  );
}
