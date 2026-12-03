"use client";

import { useCallback, useRef } from "react";

/** Restore the opener for controlled Radix dialogs whose trigger is external. */
export function useDialogFocusRestore() {
  const restoreFocusElementRef = useRef<HTMLElement | null>(null);

  const rememberTriggerFocusOnOpen = useCallback(() => {
    const activeElement = document.activeElement;
    restoreFocusElementRef.current =
      activeElement instanceof HTMLElement && activeElement !== document.body
        ? activeElement
        : null;
  }, []);

  const restoreTriggerFocusOnClose = useCallback((event: Event) => {
    const restoreTarget = restoreFocusElementRef.current;
    restoreFocusElementRef.current = null;
    if (!restoreTarget?.isConnected) return;

    event.preventDefault();
    restoreTarget.focus();
  }, []);

  return { rememberTriggerFocusOnOpen, restoreTriggerFocusOnClose };
}

/** Focus the primary search input when a searchable Radix dialog opens. */
export function useSearchableDialogFocus() {
  const searchInputRef = useRef<HTMLInputElement>(null);
  const { rememberTriggerFocusOnOpen, restoreTriggerFocusOnClose } = useDialogFocusRestore();

  const focusSearchInputOnOpen = useCallback((event: Event) => {
    rememberTriggerFocusOnOpen();
    const input = searchInputRef.current;
    if (!input) return;
    event.preventDefault();
    input.focus();
  }, [rememberTriggerFocusOnOpen]);

  return {
    searchInputRef,
    focusSearchInputOnOpen,
    restoreTriggerFocusOnClose,
  };
}
