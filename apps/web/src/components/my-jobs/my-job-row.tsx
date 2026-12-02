"use client";

import { CompanyIcon } from "@/components/CompanyIcon";
import { timeAgoShort } from "@/lib/time";
import { TrackingDot } from "@/components/TrackingDot";
import { PendingJobIcon } from "@/components/PendingJobWarning";
import type { MyJobEntry } from "@/lib/actions/my-jobs";
import { useLingui } from "@lingui/react/macro";

interface MyJobRowProps {
  entry: MyJobEntry;
  isSelected: boolean;
  onSelect: () => void;
}

export function MyJobRow({
  entry,
  isSelected,
  onSelect,
}: MyJobRowProps) {
  const { i18n } = useLingui();

  return (
    <button
      type="button"
      aria-expanded={isSelected}
      onClick={onSelect}
      className={`flex w-full cursor-pointer items-center gap-2.5 rounded-md px-2 py-2 text-left transition-colors hover:bg-border-soft ${
        isSelected ? "bg-border-soft" : ""
      }`}
    >
      {/* Company icon */}
      <CompanyIcon icon={entry.company.icon} alt="" size={24} />

      {/* Company name */}
      <span className="max-w-[35%] shrink-0 truncate text-xs text-muted">{entry.company.name}</span>

      {/* Job title */}
      <span className="min-w-0 flex-1 truncate text-sm">
        {entry.posting.title ?? "—"}
      </span>

      {!entry.posting.title && <PendingJobIcon />}

      {/* Time ago */}
      <span
        suppressHydrationWarning
        className="w-8 shrink-0 text-right text-[10px] tabular-nums text-muted"
      >
        {timeAgoShort(entry.statusChangedAt, i18n.locale)}
      </span>

      <TrackingDot postingId={entry.posting.id} />
    </button>
  );
}
