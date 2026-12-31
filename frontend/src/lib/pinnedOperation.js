// A finished card stays long enough to read, then goes away by itself.
const DISMISS_AFTER_MS = { success: 5000, error: 10000 };

/** How long to keep showing the card, or null while the operation runs. */
export function pinnedOperationTtl(operation) {
  return DISMISS_AFTER_MS[operation?.tone] ?? null;
}

/**
 * Keep a dismissed card dismissed while progress of the same run keeps
 * arriving. The operation itself stays known, so Settings still knows that a
 * cleanup is running.
 */
export function carryDismissal(previous, next) {
  if (!previous?.dismissed || !next || next === previous) return next;
  const sameRun = previous.operation === next.operation
    && String(previous.libraryId ?? '') === String(next.libraryId ?? '');
  return sameRun ? { ...next, dismissed: true } : next;
}
