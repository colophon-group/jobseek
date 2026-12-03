import { Plural } from "@lingui/react/macro";

export function ActivePostingCount({ count }: { count: number }) {
  return (
    <Plural
      id="common.stats.activeCount"
      comment="Locale-formatted active posting count"
      value={count}
      one="# active job"
      other="# active jobs"
    />
  );
}
