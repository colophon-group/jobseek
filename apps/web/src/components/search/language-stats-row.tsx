"use client";

import { LanguageNote } from "@/components/search/language-note";
import { ActivePostingCount } from "@/components/search/posting-count-labels";

type Props = {
  jobLanguages: string[];
  locale: string;
  activeCount: number;
  allowLanguageChange?: boolean;
};

export function LanguageStatsRow({
  jobLanguages,
  locale,
  activeCount,
  allowLanguageChange = true,
}: Props) {
  return (
    <div className="flex w-full flex-wrap items-center justify-between gap-x-4 gap-y-2">
      <LanguageNote
        jobLanguages={jobLanguages}
        locale={locale}
        allowChange={allowLanguageChange}
      />
      <p className="w-full whitespace-nowrap text-xs text-muted md:w-auto">
        <ActivePostingCount count={activeCount} />
      </p>
    </div>
  );
}
