"use client";

import { useState, useCallback, useEffect, useMemo } from "react";
import { SlidersHorizontal, ChevronDown, ChevronUp, MapPin, Briefcase, BarChart3, CalendarDays, DollarSign, Clock, Code2, Home } from "lucide-react";
import { useLingui } from "@lingui/react/macro";
import type { SelectedLocation } from "@/lib/search/types";
import { LocationSearchModal } from "./location-search-modal";
import { OccupationModal } from "./occupation-modal";
import { SeniorityModal } from "./seniority-modal";
import { TechnologyModal } from "./technology-modal";
import { SalaryModal } from "./salary-modal";
import { ExperienceModal } from "./experience-modal";
import { EmploymentTypeModal } from "./employment-type-modal";
import { WorkModeModal } from "./work-mode-modal";
import { getGlobalLocationsPage } from "@/lib/actions/locations";
import { prefetchLocationsFirstPage, type LocationModalFilters } from "@/lib/search/location-prefetch";
import type { HistogramFilters, WorkMode } from "@/lib/search";

type TaxonomyItem = { id: number; slug: string; name: string };

interface AdvancedSearchPanelProps {
  locale: string;
  userLat?: number;
  userLng?: number;
  locations: SelectedLocation[];
  occupations: TaxonomyItem[];
  seniorities: TaxonomyItem[];
  technologies?: TaxonomyItem[];
  salaryCurrency: string;
  salaryMin: number | undefined;
  salaryMax: number | undefined;
  experienceMin: number | undefined;
  experienceMax: number | undefined;
  onAddLocation: (loc: SelectedLocation) => void;
  onRemoveLocation: (id: number) => void;
  onAddOccupation: (occ: TaxonomyItem) => void;
  onRemoveOccupation: (id: number) => void;
  onAddSeniority: (sen: TaxonomyItem) => void;
  onRemoveSeniority: (id: number) => void;
  onAddTechnology?: (tech: TaxonomyItem) => void;
  onRemoveTechnology?: (id: number) => void;
  employmentTypes?: string[];
  onToggleEmploymentType?: (type: string) => void;
  workMode?: WorkMode[];
  onToggleWorkMode?: (mode: WorkMode) => void;
  onSalaryChange?: (currency: string, min: number | undefined, max: number | undefined) => void;
  onExperienceChange?: (min: number | undefined, max: number | undefined) => void;
  histogramFilters?: HistogramFilters;
}

export function AdvancedSearchPanel({
  locale,
  locations,
  occupations,
  seniorities,
  technologies,
  salaryCurrency,
  salaryMin,
  salaryMax,
  experienceMin,
  experienceMax,
  onAddLocation,
  onRemoveLocation,
  onAddOccupation,
  onRemoveOccupation,
  onAddSeniority,
  onRemoveSeniority,
  onAddTechnology,
  onRemoveTechnology,
  employmentTypes,
  onToggleEmploymentType,
  workMode,
  onToggleWorkMode,
  onSalaryChange,
  onExperienceChange,
  histogramFilters,
}: AdvancedSearchPanelProps) {
  const { t } = useLingui();
  const [expanded, setExpanded] = useState(false);
  const [locationModalOpen, setLocationModalOpen] = useState(false);
  const [occupationModalOpen, setOccupationModalOpen] = useState(false);
  const [seniorityModalOpen, setSeniorityModalOpen] = useState(false);
  const [technologyModalOpen, setTechnologyModalOpen] = useState(false);
  const [salaryModalOpen, setSalaryModalOpen] = useState(false);
  const [experienceModalOpen, setExperienceModalOpen] = useState(false);
  const [employmentTypeModalOpen, setEmploymentTypeModalOpen] = useState(false);
  const [workModeModalOpen, setWorkModeModalOpen] = useState(false);

  const handleToggleLocation = useCallback(
    (loc: { id: number; slug: string; name: string; type: string; parentName?: string | null }) => {
      const exists = locations.some((l) => l.id === loc.id);
      if (exists) {
        onRemoveLocation(loc.id);
      } else {
        onAddLocation({ ...loc, parentName: loc.parentName ?? null } as SelectedLocation);
      }
    },
    [locations, onAddLocation, onRemoveLocation],
  );

  const handleToggleOccupation = useCallback(
    (occ: TaxonomyItem) => {
      const exists = occupations.some((o) => o.id === occ.id);
      if (exists) {
        onRemoveOccupation(occ.id);
      } else {
        onAddOccupation(occ);
      }
    },
    [occupations, onAddOccupation, onRemoveOccupation],
  );

  const handleToggleSeniority = useCallback(
    (sen: TaxonomyItem) => {
      const exists = seniorities.some((s) => s.id === sen.id);
      if (exists) {
        onRemoveSeniority(sen.id);
      } else {
        onAddSeniority(sen);
      }
    },
    [seniorities, onAddSeniority, onRemoveSeniority],
  );

  const handleToggleTechnology = useCallback(
    (tech: TaxonomyItem) => {
      const exists = (technologies ?? []).some((t) => t.id === tech.id);
      if (exists) {
        onRemoveTechnology?.(tech.id);
      } else {
        onAddTechnology?.(tech);
      }
    },
    [technologies, onAddTechnology, onRemoveTechnology],
  );

  // #3031 perf: prefetch the LocationSearchModal's first page when the
  // panel expands, AND opportunistically when the user hovers the Location
  // button. The first signal shifts the slow ~1.5 s server-side facet
  // query off the click path entirely; the second covers the case where
  // the user was browsing for a while and the panel was already open. The
  // prefetch helper deduplicates: if a fetch is already in-flight or the
  // cache holds a fresh value, this is a cheap noop.
  const locationFilters = useMemo<LocationModalFilters | undefined>(
    () =>
      histogramFilters
        ? {
            companyId: histogramFilters.companyId,
            keywords: histogramFilters.keywords,
            occupationIds: histogramFilters.occupationIds,
            seniorityIds: histogramFilters.seniorityIds,
            technologyIds: histogramFilters.technologyIds,
            languages: histogramFilters.languages,
          }
        : undefined,
    [histogramFilters],
  );

  useEffect(() => {
    if (!expanded) return;
    // Fire-and-forget — errors surface only if the modal opens, and the
    // modal itself swallows them. We don't await; the goal is to use the
    // browser's idle bandwidth between expand and click.
    void prefetchLocationsFirstPage(locale, locationFilters, getGlobalLocationsPage);
  }, [expanded, locale, locationFilters]);

  const handleLocationHover = useCallback(() => {
    void prefetchLocationsFirstPage(locale, locationFilters, getGlobalLocationsPage);
  }, [locale, locationFilters]);

  const btnClass = "flex cursor-pointer items-center gap-2 whitespace-nowrap rounded-md border border-dashed border-border-soft px-3 py-1.5 text-sm text-muted transition-colors hover:border-primary/30 hover:text-foreground";

  return (
    <>
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
        className="col-start-1 row-start-1 inline-flex cursor-pointer items-center gap-1.5 self-start justify-self-start text-xs text-muted transition-colors hover:text-foreground"
      >
        <SlidersHorizontal size={13} />
        {t({ id: "search.advanced.toggle", comment: "Toggle button for advanced search filters panel", message: "Filters" })}
        {expanded ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
      </button>

      {expanded && (
        <div className="col-span-full row-start-3 flex w-full flex-wrap items-center gap-2 md:row-start-2">
          <button
            type="button"
            aria-haspopup="dialog"
            onClick={() => setLocationModalOpen(true)}
            onMouseEnter={handleLocationHover}
            onFocus={handleLocationHover}
            onPointerDown={handleLocationHover}
            className={btnClass}
          >
            <MapPin size={14} className="shrink-0 text-muted" />
            {t({ id: "search.advanced.location", comment: "Label for location filter in advanced search", message: "Location" })}
          </button>
          <button type="button" aria-haspopup="dialog" onClick={() => setOccupationModalOpen(true)} className={btnClass}>
            <Briefcase size={14} className="shrink-0 text-muted" />
            {t({ id: "search.advanced.role", comment: "Label for role/occupation filter in advanced search", message: "Role" })}
          </button>
          <button type="button" aria-haspopup="dialog" onClick={() => setSeniorityModalOpen(true)} className={btnClass}>
            <BarChart3 size={14} className="shrink-0 text-muted" />
            {t({ id: "search.advanced.level", comment: "Label for seniority/level filter in advanced search", message: "Level" })}
          </button>
          {onAddTechnology && (
            <button type="button" aria-haspopup="dialog" onClick={() => setTechnologyModalOpen(true)} className={btnClass}>
              <Code2 size={14} className="shrink-0 text-muted" />
              {t({ id: "search.advanced.technology", comment: "Label for technology filter in advanced search", message: "Technology" })}
            </button>
          )}
          {onToggleEmploymentType && (
            <button type="button" aria-haspopup="dialog" onClick={() => setEmploymentTypeModalOpen(true)} className={btnClass}>
              <CalendarDays size={14} className="shrink-0 text-muted" />
              {t({ id: "search.advanced.employmentType", comment: "Label for employment type filter in advanced search", message: "Type" })}
            </button>
          )}
          {onToggleWorkMode && (
            <button type="button" aria-haspopup="dialog" onClick={() => setWorkModeModalOpen(true)} className={btnClass}>
              <Home size={14} className="shrink-0 text-muted" />
              {t({ id: "search.advanced.workMode", comment: "Label for work-mode (onsite/hybrid/remote) filter in advanced search", message: "Work mode" })}
            </button>
          )}
          {onSalaryChange && (
            <button type="button" aria-haspopup="dialog" onClick={() => setSalaryModalOpen(true)} className={btnClass}>
              <DollarSign size={14} className="shrink-0 text-muted" />
              {t({ id: "search.advanced.salary", comment: "Label for salary filter in advanced search", message: "Salary" })}
            </button>
          )}
          {onExperienceChange && (
            <button type="button" aria-haspopup="dialog" onClick={() => setExperienceModalOpen(true)} className={btnClass}>
              <Clock size={14} className="shrink-0 text-muted" />
              {t({ id: "search.advanced.experience", comment: "Label for experience filter in advanced search", message: "Experience" })}
            </button>
          )}
        </div>
      )}

      <LocationSearchModal
        open={locationModalOpen}
        onOpenChange={setLocationModalOpen}
        locale={locale}
        selected={locations}
        onToggle={handleToggleLocation}
        filters={locationFilters}
      />
      <OccupationModal
        open={occupationModalOpen}
        onOpenChange={setOccupationModalOpen}
        locale={locale}
        selected={occupations}
        onToggle={handleToggleOccupation}
        filters={histogramFilters ? {
          companyId: histogramFilters.companyId,
          keywords: histogramFilters.keywords,
          locationIds: histogramFilters.locationIds,
          seniorityIds: histogramFilters.seniorityIds,
          technologyIds: histogramFilters.technologyIds,
          languages: histogramFilters.languages,
        } : undefined}
      />
      <SeniorityModal
        open={seniorityModalOpen}
        onOpenChange={setSeniorityModalOpen}
        locale={locale}
        selected={seniorities}
        onToggle={handleToggleSeniority}
        filters={histogramFilters ? {
          companyId: histogramFilters.companyId,
          keywords: histogramFilters.keywords,
          locationIds: histogramFilters.locationIds,
          occupationIds: histogramFilters.occupationIds,
          technologyIds: histogramFilters.technologyIds,
          languages: histogramFilters.languages,
        } : undefined}
      />
      {onAddTechnology && (
        <TechnologyModal
          open={technologyModalOpen}
          onOpenChange={setTechnologyModalOpen}
          selected={technologies ?? []}
          onToggle={handleToggleTechnology}
          filters={histogramFilters ? {
            companyId: histogramFilters.companyId,
            keywords: histogramFilters.keywords,
            locationIds: histogramFilters.locationIds,
            occupationIds: histogramFilters.occupationIds,
            seniorityIds: histogramFilters.seniorityIds,
            languages: histogramFilters.languages,
          } : undefined}
        />
      )}
      {onSalaryChange && (
        <SalaryModal
          open={salaryModalOpen}
          onOpenChange={setSalaryModalOpen}
          currency={salaryCurrency}
          min={salaryMin}
          max={salaryMax}
          onApply={onSalaryChange}
          histogramFilters={histogramFilters}
        />
      )}
      {onExperienceChange && (
        <ExperienceModal
          open={experienceModalOpen}
          onOpenChange={setExperienceModalOpen}
          min={experienceMin}
          max={experienceMax}
          onApply={onExperienceChange}
          histogramFilters={histogramFilters}
        />
      )}
      {onToggleEmploymentType && (
        <EmploymentTypeModal
          open={employmentTypeModalOpen}
          onOpenChange={setEmploymentTypeModalOpen}
          selected={employmentTypes ?? []}
          onToggle={onToggleEmploymentType}
          filters={histogramFilters ? {
            companyId: histogramFilters.companyId,
            keywords: histogramFilters.keywords,
            locationIds: histogramFilters.locationIds,
            occupationIds: histogramFilters.occupationIds,
            seniorityIds: histogramFilters.seniorityIds,
            technologyIds: histogramFilters.technologyIds,
            workMode: histogramFilters.workMode,
            languages: histogramFilters.languages,
          } : undefined}
        />
      )}
      {onToggleWorkMode && (
        <WorkModeModal
          open={workModeModalOpen}
          onOpenChange={setWorkModeModalOpen}
          selected={workMode ?? []}
          onToggle={onToggleWorkMode}
          filters={histogramFilters ? {
            companyId: histogramFilters.companyId,
            keywords: histogramFilters.keywords,
            locationIds: histogramFilters.locationIds,
            occupationIds: histogramFilters.occupationIds,
            seniorityIds: histogramFilters.seniorityIds,
            technologyIds: histogramFilters.technologyIds,
            employmentTypes: histogramFilters.employmentTypes,
            languages: histogramFilters.languages,
          } : undefined}
        />
      )}
    </>
  );
}
