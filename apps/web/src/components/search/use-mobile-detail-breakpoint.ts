"use client";

import { useSyncExternalStore } from "react";

const MOBILE_DETAIL_QUERY = "(width < 64rem)";

function subscribe(onChange: () => void) {
  const query = window.matchMedia?.(MOBILE_DETAIL_QUERY);
  query?.addEventListener("change", onChange);
  return () => query?.removeEventListener("change", onChange);
}

function getSnapshot() {
  return window.matchMedia?.(MOBILE_DETAIL_QUERY).matches ?? false;
}

function getServerSnapshot() {
  return null;
}

export function useMobileDetailBreakpoint() {
  return useSyncExternalStore<boolean | null>(subscribe, getSnapshot, getServerSnapshot);
}
