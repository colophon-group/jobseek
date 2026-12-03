"use client";

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import Link from "next/link";
import { BarChart3, CalendarDays, ChevronDown, ChevronUp, Clock, Code2, DollarSign, MapPin, X } from "lucide-react";
import { CompanyIcon } from "@/components/CompanyIcon";
import { Trans, useLingui } from "@lingui/react/macro";
import * as Tooltip from "@radix-ui/react-tooltip";
import { tooltipClass } from "@/components/ui/tooltip-styles";
import { useLocalePath } from "@/lib/useLocalePath";
import type { PostingDetail } from "@/lib/actions/search";
import { SaveButton } from "@/components/search/save-button";
import { useSavedJobs } from "@/components/providers/SavedJobsProvider";
import { PendingJobBanner } from "@/components/PendingJobWarning";
import { sanitizeJobHtml } from "@/lib/sanitize";
import { withUtmSource } from "@/lib/utm";
import { ScrollFade } from "@/components/ui/scroll-fade";
import { usePostingDetail } from "@/lib/use-posting-detail";
import { useMobileDetailBreakpoint } from "./use-mobile-detail-breakpoint";

import { InterviewList } from "@/components/my-jobs/interview-list";
import { reconcileInterviewMutation } from "@/components/my-jobs/reconcile-interview-mutation";
import { updateJobStatus, getMyJobDetail, addInterview, updateInterview, deleteInterview } from "@/lib/actions/my-jobs";
import type { ApplicationStatus, InterviewEntry, InterviewType, MyJobDetail } from "@/lib/actions/my-jobs-types";
import { usePageActions } from "@/components/providers/SearchStateProvider";
import { useSalaryDisplay } from "@/components/providers/SalaryDisplayProvider";
import { timeAgoShort } from "@/lib/time";

const TRACKING_SKELETON_CHIPS = ["saved", "applied", "interviewing", "offered"] as const;
const DETAIL_DESCRIPTION_SKELETON_LINES = [
  { id: "description-line-1", width: "94%" },
  { id: "description-line-2", width: "82%" },
  { id: "description-line-3", width: "88%" },
  { id: "description-line-4", width: "72%" },
  { id: "description-line-5", width: "97%" },
  { id: "description-line-6", width: "79%" },
] as const;

interface JobDetailPanelProps {
  postingId: string | null;
  savedJobId?: string;
  onClose: () => void;
  mobile?: boolean;
}

export function JobDetailPanel({ postingId, savedJobId, onClose, mobile = false }: JobDetailPanelProps) {
  const isMobile = useMobileDetailBreakpoint();
  if (postingId == null || isMobile !== mobile) return null;
  return <JobDetailPanelContent postingId={postingId} savedJobId={savedJobId} onClose={onClose} mobile={mobile} />;
}

function JobDetailPanelContent({
  postingId,
  savedJobId,
  onClose,
  mobile,
}: { postingId: string; savedJobId?: string; onClose: () => void; mobile: boolean }) {
  const { t } = useLingui();
  const { detail, loading, error, descriptionLoaded } = usePostingDetail(postingId);
  const headingId = useId();
  const panelRef = useRef<HTMLDivElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  useLayoutEffect(() => {
    if (mobile) return;
    const activeElement = document.activeElement;
    if (
      activeElement instanceof HTMLElement &&
      activeElement !== document.body &&
      !panelRef.current?.contains(activeElement)
    ) {
      openerRef.current = activeElement;
    }
    closeButtonRef.current?.focus({ preventScroll: true });
  }, [mobile, postingId]);

  function dismiss() {
    onClose();
    if (!mobile && openerRef.current?.isConnected) {
      openerRef.current.focus({ preventScroll: true });
    }
  }

  return (
    <div
      ref={panelRef}
      role={mobile ? undefined : "region"}
      aria-labelledby={mobile ? undefined : headingId}
      className="flex h-full flex-col overflow-hidden rounded-md border border-divider bg-surface"
      onKeyDown={mobile ? undefined : (event) => {
        if (event.key !== "Escape" || event.defaultPrevented || !event.currentTarget.contains(event.target as Node)) return;
        event.preventDefault();
        dismiss();
      }}
    >
      {/* Header */}
      <div className="flex shrink-0 items-center justify-between border-b border-divider px-4 py-2.5">
        <span id={headingId} className="text-xs font-semibold uppercase tracking-wide text-muted">
          <Trans id="search.detail.title" comment="Job detail panel title">Job Details</Trans>
        </span>
        <button
          ref={closeButtonRef}
          type="button"
          onClick={dismiss}
          className="rounded p-1 text-muted hover:bg-border-soft hover:text-foreground"
          aria-label={t({ id: "search.detail.close", comment: "Aria label for job detail panel close button", message: "Close job details" })}
        >
          <X size={14} aria-hidden="true" />
        </button>
      </div>

      {/* Body */}
      <ScrollFade wrapperClassName="flex-1 min-h-0" className="px-4 py-4">
        {loading && <DetailSkeleton />}
        {error && (savedJobId ? (
          <SavedJobDetailFallback key={savedJobId} savedJobId={savedJobId} error={error} />
        ) : (
          <PostingDetailError error={error} />
        ))}
        {detail && !loading && <DetailContent detail={detail} descriptionLoaded={descriptionLoaded} />}
      </ScrollFade>
    </div>
  );
}

function PostingDetailError({ error }: { error: "not_found" | "unavailable" }) {
  return (
    <p role="alert" className="py-12 text-center text-sm text-muted">
      {error === "not_found" ? (
        <Trans id="search.detail.notFound" comment="Posting not found message">Posting not found.</Trans>
      ) : (
        <Trans id="search.detail.unavailable" comment="Posting detail request failed, for example because of a temporary rate limit or network error">
          Couldn't load this posting. Please try again later.
        </Trans>
      )}
    </p>
  );
}

function SavedJobDetailFallback({
  savedJobId,
  error,
}: { savedJobId: string; error: "not_found" | "unavailable" }) {
  const [savedJob, setSavedJob] = useState<MyJobDetail | null>();

  useEffect(() => {
    let cancelled = false;
    void getMyJobDetail(savedJobId).then(
      (result) => { if (!cancelled) setSavedJob(result); },
      () => { if (!cancelled) setSavedJob(null); },
    );
    return () => { cancelled = true; };
  }, [savedJobId]);

  if (savedJob === undefined) return <DetailSkeleton />;
  if (!savedJob) return <PostingDetailError error={error} />;

  const detail: PostingDetail = {
    ...savedJob.posting,
    company: { ...savedJob.company, logo: null },
    locations: [],
    technologies: [],
    employmentType: null,
    experienceMin: null,
    experienceMax: null,
    seniority: null,
    descriptionHtml: null,
    descriptionUrl: null,
  };
  return <DetailContent detail={detail} descriptionLoaded={false} savedJob={savedJob} />;
}

function DetailContent({
  detail,
  descriptionLoaded,
  savedJob,
}: { detail: PostingDetail; descriptionLoaded: boolean; savedJob?: MyJobDetail }) {
  const { company } = detail;
  const lp = useLocalePath();
  const pageActions = usePageActions();
  const salary = useSalaryDisplay();
  const { t, i18n } = useLingui();
  const filterByPrefix = t({ id: "search.detail.filterByPrefix", comment: "Tooltip prefix for clickable filter pills, followed by the value name", message: "Filter by" });
  const { getStatus, getSavedJobId, setStatus: setTrackingStatus } = useSavedJobs();
  const trackingStatus = getStatus(detail.id) ?? savedJob?.status;
  const savedJobId = savedJob?.id ?? getSavedJobId(detail.id);

  const [interviews, setInterviews] = useState<InterviewEntry[]>(savedJob?.interviews ?? []);
  const [interviewsLoaded, setInterviewsLoaded] = useState(Boolean(savedJob));

  // Fetch interviews when the posting is saved
  useEffect(() => {
    if (!savedJobId || interviewsLoaded) return;
    getMyJobDetail(savedJobId).then((d) => {
      if (d) setInterviews(d.interviews);
      setInterviewsLoaded(true);
    });
  }, [savedJobId, interviewsLoaded]);

  function applyTrackedDetail(current: Awaited<ReturnType<typeof getMyJobDetail>>) {
    if (!current) return;
    setInterviews(current.interviews);
    setTrackingStatus(detail.id, current.status as ApplicationStatus);
  }

  async function handleStatusChange(newStatus: ApplicationStatus) {
    if (!savedJobId) return;
    setTrackingStatus(detail.id, newStatus);
    await updateJobStatus(savedJobId, newStatus);
  }

  async function handleAddInterview(type: InterviewType): Promise<boolean> {
    if (!savedJobId) return false;
    const previousIds = new Set(interviews.map((interview) => interview.id));

    return reconcileInterviewMutation({
      mutate: () => addInterview(savedJobId, type),
      refresh: () => getMyJobDetail(savedJobId),
      applyDetail: applyTrackedDetail,
      verify: (current) => current.interviews.some((interview) => !previousIds.has(interview.id)),
      applyFallback: (result) => {
        if (!result.interview) return false;
        setInterviews((previous) => previous.some((interview) => interview.id === result.interview!.id)
          ? previous
          : [...previous, result.interview!]);
        if (trackingStatus === "applied") {
          setTrackingStatus(detail.id, "interviewing");
        }
        return true;
      },
    });
  }

  async function handleUpdateInterview(id: string, updates: { type?: InterviewType; scheduledAt?: string | null }): Promise<boolean> {
    if (!savedJobId) return false;
    return reconcileInterviewMutation({
      mutate: () => updateInterview(id, updates),
      refresh: () => getMyJobDetail(savedJobId),
      applyDetail: applyTrackedDetail,
      verify: (current) => {
        const updated = current.interviews.find((interview) => interview.id === id);
        if (!updated) return false;
        if (updates.type !== undefined && updated.type !== updates.type) return false;
        if (updates.scheduledAt !== undefined && updated.scheduledAt !== updates.scheduledAt) return false;
        return true;
      },
      applyFallback: () => {
        setInterviews((previous) => previous.map((interview) => interview.id === id ? { ...interview, ...updates } : interview));
        return true;
      },
    });
  }

  async function handleDeleteInterview(id: string): Promise<boolean> {
    if (!savedJobId) return false;
    const fallbackRemaining = interviews.filter((interview) => interview.id !== id);
    return reconcileInterviewMutation({
      mutate: () => deleteInterview(id),
      refresh: () => getMyJobDetail(savedJobId),
      applyDetail: applyTrackedDetail,
      verify: (current) => current.interviews.every((interview) => interview.id !== id),
      applyFallback: () => {
        setInterviews(fallbackRemaining);
        if (fallbackRemaining.length === 0 && trackingStatus === "interviewing") {
          setTrackingStatus(detail.id, "applied");
        }
        return true;
      },
    });
  }

  return (
    <Tooltip.Provider delayDuration={300}>
    <div className="space-y-4">
      {descriptionLoaded && (!detail.title || !detail.descriptionHtml) && <PendingJobBanner />}

      {/* Company header */}
      <div className="flex items-center gap-3">
        <Link href={lp(`/company/${company.slug}`)} prefetch={false} className="flex items-center gap-3 transition-opacity hover:opacity-80">
          <CompanyIcon icon={company.icon} alt={company.name} size={36} />
          <span className="text-sm font-semibold">{company.name}</span>
        </Link>
        <div className="ml-auto flex shrink-0 items-center gap-2">
          <span suppressHydrationWarning className="text-[10px] tabular-nums text-muted">{timeAgoShort(detail.firstSeenAt, i18n.locale)}</span>
          <SaveButton postingId={detail.id} />
          <a
            href={withUtmSource(detail.sourceUrl)}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1.5 rounded-full border border-primary bg-primary px-3 py-1 text-xs font-semibold text-primary-contrast transition-opacity hover:opacity-90"
          >
            <Trans id="search.detail.viewPosting" comment="Link to the original job posting">View posting</Trans>
          </a>
        </div>
      </div>

      {/* Job title */}
      <h2 className="text-base font-bold leading-snug">{detail.title ?? "—"}</h2>

      {/* Info pills — clickable to add as search filter */}
      {(detail.employmentType || detail.seniority || detail.experienceMin != null || detail.salaryMin != null || detail.salaryMax != null) && (
        <div className="flex flex-wrap items-center gap-1.5">
          {detail.employmentType && (
            <FilterPill
              icon={<CalendarDays size={11} />}
              label={detail.employmentType.replace(/_/g, " ")}
              tooltip={`${filterByPrefix} ${detail.employmentType.replace(/_/g, " ")}`}
              capitalize
              onClick={pageActions?.addEmploymentType ? () => pageActions.addEmploymentType!(detail.employmentType!) : undefined}
            />
          )}
          {detail.seniority && (
            <FilterPill
              icon={<BarChart3 size={11} />}
              label={detail.seniority.name}
              tooltip={`${filterByPrefix} ${detail.seniority.name}`}
              onClick={pageActions ? () => pageActions.addSeniority(detail.seniority!) : undefined}
            />
          )}
          {(detail.experienceMin != null || detail.experienceMax != null) && (
            <FilterPill
              icon={<Clock size={11} />}
              label={formatExperience(detail.experienceMin, detail.experienceMax)}
              tooltip={`${filterByPrefix} ${formatExperience(detail.experienceMin, detail.experienceMax)}`}
              onClick={pageActions?.setExperienceFilter ? () => pageActions.setExperienceFilter!(detail.experienceMin ?? undefined, detail.experienceMax ?? undefined) : undefined}
            />
          )}
          {(detail.salaryMin != null || detail.salaryMax != null) && (
            <FilterPill
              icon={<DollarSign size={11} />}
              label={salary.format(detail.salaryMin, detail.salaryMax, detail.salaryCurrency, detail.salaryPeriod)}
              tooltip={t({ id: "search.detail.filterBySalary", comment: "Tooltip for salary filter pill", message: "Filter by this salary range" })}
              onClick={pageActions?.setSalaryFilter ? () => pageActions.setSalaryFilter!(detail.salaryCurrency ?? "EUR", detail.salaryMin ?? undefined, detail.salaryMax ?? undefined) : undefined}
            />
          )}
        </div>
      )}

      {/* Locations */}
      {detail.locations.length > 0 && (
        <LocationList
          locations={detail.locations}
          onClickLocation={pageActions ? (loc, slug) => pageActions.addLocation({
            id: loc.id,
            name: loc.name,
            slug,
            type: (loc.geoType ?? "city") as "city" | "region" | "country" | "macro",
            parentName: loc.parentName ?? null,
          }) : undefined}
        />
      )}

      {/* Extracted details (collapsed) */}
      {detail.technologies.length > 0 && (
        <ExtractedDetails technologies={detail.technologies} onAddTechnology={pageActions?.addTechnology} />
      )}

      {/* Application tracker — status selector + interviews */}
      {savedJobId && trackingStatus && (
        <div className="rounded-md border border-divider bg-surface-alt/50 px-3 py-2 space-y-2">
          <p className="text-[10px] font-medium uppercase tracking-wider text-muted">
            <Trans id="search.detail.applicationTracker" comment="Application tracker section heading in job detail">Application tracker</Trans>
          </p>
          {!interviewsLoaded ? (
            <div className="motion-safe:animate-pulse space-y-2">
              <div className="flex gap-1">
                {TRACKING_SKELETON_CHIPS.map((slot) => (
                  <div key={slot} className="h-5 w-16 rounded-full bg-border-soft" />
                ))}
              </div>
              <div className="h-4 w-24 rounded bg-border-soft" />
            </div>
          ) : (
            <>
              <StatusSelector status={trackingStatus as ApplicationStatus} hasInterviews={interviews.length > 0} onChange={handleStatusChange} />
              {trackingStatus !== "saved" && (
                <InterviewList
                  interviews={interviews}
                  onAdd={handleAddInterview}
                  onUpdate={handleUpdateInterview}
                  onDelete={handleDeleteInterview}
                />
              )}
            </>
          )}
        </div>
      )}

      {/* Description */}
      {detail.descriptionHtml ? (
        <>
          {!detail.technologies.length && !savedJobId && <hr className="border-divider" />}
          <div
            className="job-description max-w-none text-sm leading-relaxed [overflow-wrap:anywhere]"
            dangerouslySetInnerHTML={{ __html: sanitizeJobHtml(detail.descriptionHtml) }}
          />
        </>
      ) : !descriptionLoaded && detail.descriptionUrl ? (
        <div className="space-y-2 py-4">
          <div className="h-3 w-full motion-safe:animate-pulse rounded bg-border-soft" />
          <div className="h-3 w-5/6 motion-safe:animate-pulse rounded bg-border-soft" />
          <div className="h-3 w-4/6 motion-safe:animate-pulse rounded bg-border-soft" />
          <div className="h-3 w-full motion-safe:animate-pulse rounded bg-border-soft" />
          <div className="h-3 w-3/4 motion-safe:animate-pulse rounded bg-border-soft" />
        </div>
      ) : null}
    </div>
    </Tooltip.Provider>
  );
}

const LOCATIONS_COLLAPSED = 3;

function LocationList({
  locations,
  onClickLocation,
}: {
  locations: PostingDetail["locations"];
  onClickLocation?: (loc: PostingDetail["locations"][number], slug: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const listId = useId();
  const { t } = useLingui();
  const filterByPrefix = t({ id: "search.detail.filterByPrefix", comment: "Tooltip prefix for clickable filter pills, followed by the value name", message: "Filter by" });
  const collapsible = locations.length > LOCATIONS_COLLAPSED;
  const visible = collapsible && !expanded ? locations.slice(0, LOCATIONS_COLLAPSED) : locations;

  function formatLocation(loc: PostingDetail["locations"][number]) {
    if (loc.parentName) return `${loc.name}, ${loc.parentName}`;
    return loc.name;
  }

  return (
    <div className="space-y-1">
      <p className="text-[10px] font-medium uppercase tracking-wider text-muted">
        <Trans id="search.detail.locations" comment="Locations heading in job detail">Locations</Trans>
      </p>
      <ul id={listId} className="space-y-0.5">
        {visible.map((loc) => {
          const slug = loc.slug;
          return (
            <li key={loc.id} className="flex items-center gap-1.5 text-sm">
              <MapPin size={12} className="shrink-0 text-muted" />
              {onClickLocation && slug ? (
                <Tooltip.Root>
                  <Tooltip.Trigger asChild>
                    <button
                      type="button"
                      onClick={() => onClickLocation(loc, slug)}
                      className="cursor-pointer rounded px-0.5 text-left transition-colors hover:text-primary hover:underline"
                    >
                      {formatLocation(loc)}
                    </button>
                  </Tooltip.Trigger>
                  <Tooltip.Portal>
                    <Tooltip.Content className={tooltipClass} sideOffset={6}>
                      {filterByPrefix} {loc.name}
                    </Tooltip.Content>
                  </Tooltip.Portal>
                </Tooltip.Root>
              ) : (
                <span>{formatLocation(loc)}</span>
              )}
              {loc.type !== "onsite" && (
                <span className="rounded bg-border-soft px-1.5 py-0.5 text-[10px] capitalize text-muted">
                  {loc.type}
                </span>
              )}
            </li>
          );
        })}
      </ul>
      {collapsible && (
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={listId}
          onClick={() => setExpanded((v) => !v)}
          className="flex cursor-pointer items-center gap-1 text-xs text-muted transition-colors hover:text-foreground"
        >
          {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          {expanded ? (
            <Trans id="search.detail.showLessLocations" comment="Button to collapse location list">
              Show less
            </Trans>
          ) : (
            <Trans id="search.detail.showMoreLocations" comment="Button to show remaining collapsed locations">
              {locations.length - LOCATIONS_COLLAPSED} more
            </Trans>
          )}
        </button>
      )}
    </div>
  );
}

function ExtractedDetails({
  technologies,
  onAddTechnology,
}: {
  technologies: PostingDetail["technologies"];
  onAddTechnology?: (tech: { id: number; slug: string; name: string }) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const { t } = useLingui();
  const filterByPrefix = t({ id: "search.detail.filterByPrefix", comment: "Tooltip prefix for clickable filter pills, followed by the value name", message: "Filter by" });

  return (
    <div className="rounded-md border border-divider bg-surface-alt/50 px-3 py-2">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={expanded ? detailsId : undefined}
        onClick={() => setExpanded((v) => !v)}
        className="flex cursor-pointer items-center gap-1 text-[10px] font-medium uppercase tracking-wider text-muted transition-colors hover:text-foreground"
      >
        {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
        <Trans id="search.detail.details" comment="Collapsible section heading for extracted job details">
          Details
        </Trans>
      </button>
      {expanded && (
        <div id={detailsId} className="mt-2 space-y-2">
          {technologies.length > 0 && (
            <div>
              <p className="mb-1 flex items-center gap-1 text-[10px] font-medium uppercase tracking-wider text-muted">
                <Code2 size={10} />
                <Trans id="search.detail.technologies" comment="Technologies sub-heading in details section">
                  Technologies
                </Trans>
              </p>
              <div className="flex flex-wrap gap-1">
                {technologies.map((tech) => {
                  const { slug } = tech;
                  const tagClass = "rounded bg-border-soft px-1.5 py-0.5 text-[11px] text-muted";
                  if (!onAddTechnology || !slug) {
                    return <span key={tech.id} className={tagClass}>{tech.name}</span>;
                  }
                  return (
                    <Tooltip.Root key={tech.id}>
                      <Tooltip.Trigger asChild>
                        <button
                          type="button"
                          className={`${tagClass} cursor-pointer transition-colors hover:bg-primary/10 hover:text-primary`}
                          onClick={() => onAddTechnology({ id: tech.id, slug, name: tech.name })}
                        >
                          {tech.name}
                        </button>
                      </Tooltip.Trigger>
                      <Tooltip.Portal>
                        <Tooltip.Content className={tooltipClass} sideOffset={6}>
                          {filterByPrefix} {tech.name}
                        </Tooltip.Content>
                      </Tooltip.Portal>
                    </Tooltip.Root>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const statusBaseStyles = {
  saved: { dot: "bg-muted", active: "bg-muted/20 text-foreground" },
  applied: { dot: "bg-sky-400 dark:bg-sky-500", active: "bg-sky-100 text-sky-700 dark:bg-sky-900/40 dark:text-sky-300" },
  interviewing: { dot: "bg-amber-400 dark:bg-amber-500", active: "bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300" },
  offered: { dot: "bg-emerald-400 dark:bg-emerald-500", active: "bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300" },
  rejected: { dot: "bg-rose-400 dark:bg-rose-500", active: "bg-rose-100 text-rose-700 dark:bg-rose-900/40 dark:text-rose-300" },
};

function StatusSelector({ status, hasInterviews, onChange }: { status: ApplicationStatus; hasInterviews: boolean; onChange: (s: ApplicationStatus) => void }) {
  const { t } = useLingui();
  const statusLabels = {
    saved: t({ id: "search.tracker.notApplied", comment: "Application tracker status: not applied", message: "Not applied" }),
    applied: t({ id: "search.tracker.applied", comment: "Application tracker status: applied", message: "Applied" }),
    interviewing: t({ id: "search.tracker.interviewing", comment: "Application tracker status: interviewing", message: "Interviewing" }),
    offered: t({ id: "search.tracker.offer", comment: "Application tracker status: offer", message: "Offer" }),
    rejected: t({ id: "search.tracker.rejected", comment: "Application tracker status: rejected", message: "Rejected" }),
  };

  // Show "Interviewing" instead of "Applied" when interviews exist
  const appliedOption = hasInterviews
    ? { value: "applied" as ApplicationStatus, label: statusLabels.interviewing, ...statusBaseStyles.interviewing }
    : { value: "applied" as ApplicationStatus, label: statusLabels.applied, ...statusBaseStyles.applied };

  const options = [
    { value: "saved" as ApplicationStatus, label: statusLabels.saved, ...statusBaseStyles.saved },
    appliedOption,
    { value: "offered" as ApplicationStatus, label: statusLabels.offered, ...statusBaseStyles.offered },
    { value: "rejected" as ApplicationStatus, label: statusLabels.rejected, ...statusBaseStyles.rejected },
  ];

  return (
    <div className="flex items-center gap-1">
      {options.map((opt) => {
        const selected = status === opt.value || (opt.value === "applied" && status === "interviewing");
        return (
          <button
            key={opt.value}
            onClick={() => onChange(opt.value)}
            className={`inline-flex cursor-pointer items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-medium transition-colors ${
              selected
                ? opt.active
                : "text-muted hover:bg-border-soft"
            }`}
          >
            <span className={`inline-block size-1.5 rounded-full ${selected ? opt.dot : "bg-transparent"}`} />
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

function formatExperience(min: number | null, max: number | null): string {
  if (min != null && max != null) return `${min}–${max}y`;
  if (min != null) return `${min}y+`;
  if (max != null) return `≤${max}y`;
  return "";
}

function DetailSkeleton() {
  // WCAG 4.1.3 (status messages): the job-detail panel skeleton sits over the
  // previous posting body until the new description streams in. Without an
  // `aria-busy` / `aria-live` wrapper, an SR keeps reading the stale content
  // (closes #3190).
  return (
    <div
      role="status"
      aria-busy="true"
      aria-live="polite"
      className="motion-safe:animate-pulse space-y-4"
    >
      <span className="sr-only">
        <Trans
          id="search.detail.loading"
          comment="Screen-reader announcement while the job detail panel is loading"
        >
          Loading job details
        </Trans>
      </span>
      <div aria-hidden="true" className="flex items-center gap-3">
        <div className="size-9 rounded bg-border-soft" />
        <div className="h-4 w-28 rounded bg-border-soft" />
      </div>
      <div aria-hidden="true" className="h-5 w-3/4 rounded bg-border-soft" />
      <div aria-hidden="true" className="flex gap-3">
        <div className="h-3 w-16 rounded bg-border-soft" />
        <div className="h-3 w-10 rounded bg-border-soft" />
      </div>
      <div aria-hidden="true" className="space-y-1">
        <div className="h-2.5 w-16 rounded bg-border-soft" />
        <div className="h-3.5 w-40 rounded bg-border-soft" />
        <div className="h-3.5 w-36 rounded bg-border-soft" />
      </div>
      <div aria-hidden="true" className="h-3 w-32 rounded bg-border-soft" />
      <hr aria-hidden="true" className="border-divider" />
      <div aria-hidden="true" className="space-y-2">
        {DETAIL_DESCRIPTION_SKELETON_LINES.map((line) => (
          <div key={line.id} className="h-3 rounded bg-border-soft" style={{ width: line.width }} />
        ))}
      </div>
    </div>
  );
}

function FilterPill({
  icon,
  label,
  tooltip,
  capitalize,
  onClick,
}: {
  icon: React.ReactNode;
  label: string;
  tooltip: string;
  capitalize?: boolean;
  onClick?: () => void;
}) {
  const pillClass = `inline-flex items-center gap-1 rounded-full bg-border-soft px-2 py-0.5 text-[11px] text-muted ${capitalize ? "capitalize" : ""}`;
  const contents = (
    <>
      <span className="shrink-0">{icon}</span>
      {label}
    </>
  );

  if (!onClick) return <span className={pillClass}>{contents}</span>;

  return (
    <Tooltip.Root>
      <Tooltip.Trigger asChild>
        <button
          type="button"
          className={`${pillClass} cursor-pointer transition-colors hover:bg-primary/10 hover:text-primary active:bg-primary/15`}
          onClick={onClick}
        >
          {contents}
        </button>
      </Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Content className={tooltipClass} sideOffset={6}>
          {tooltip}
        </Tooltip.Content>
      </Tooltip.Portal>
    </Tooltip.Root>
  );
}
