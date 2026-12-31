const TOAST_TONES = {
  error: { edge: 'border-danger-line', dot: 'bg-danger' },
  warn: { edge: 'border-warning-line', dot: 'bg-warning' },
  success: { edge: 'border-success-line', dot: 'bg-success' },
  info: { edge: 'border-accent-line', dot: 'bg-accent' },
};

// Both float above the bottom tab bar on small screens.
export function ToastStack({ toasts, onDismiss }) {
  return (
    <div
      aria-label="Notifications"
      aria-live="polite"
      className="pointer-events-none fixed right-3 bottom-18 left-3 z-50 flex flex-col items-end gap-2 sm:left-auto sm:w-96 lg:right-4 lg:bottom-4"
    >
      {toasts.map((toast) => {
        const tone = TOAST_TONES[toast.tone] ?? TOAST_TONES.info;
        return (
          <div
            key={toast.id}
            role={toast.tone === 'error' ? 'alert' : 'status'}
            className={`animate-slide-in-right pointer-events-auto flex max-w-full items-start gap-2.5 rounded-control border bg-raised px-3 py-2.5 text-body text-fg shadow-overlay ${tone.edge}`}
          >
            <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${tone.dot}`} aria-hidden="true" />
            <span className="min-w-0 flex-1 wrap-break-word">{toast.message}</span>
            <button
              type="button"
              aria-label="Dismiss notification"
              className="shrink-0 rounded-sm px-1 leading-5 text-fg-muted hover:text-fg"
              onClick={() => onDismiss(toast.id)}
            >
              ✕
            </button>
          </div>
        );
      })}
    </div>
  );
}

const OPERATION_TONES = {
  error: { edge: 'border-danger-line', bar: 'bg-danger' },
  success: { edge: 'border-success-line', bar: 'bg-success' },
  running: { edge: 'border-accent-line', bar: 'bg-accent' },
};

/** The card for one long-running operation (library scan, duplicate cleanup). */
export function PinnedOperation({ operation }) {
  if (!operation) return null;
  const tone = OPERATION_TONES[operation.tone] ?? OPERATION_TONES.running;
  return (
    <div
      role="status"
      aria-live="polite"
      className={`fixed right-3 bottom-18 left-3 z-40 rounded-panel border bg-raised p-3 text-fg shadow-overlay sm:right-auto sm:w-96 lg:bottom-4 lg:left-56 ${tone.edge}`}
    >
      <div className="mb-2 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate text-body font-semibold">{operation.title}</p>
          <p className="mt-0.5 text-meta text-fg-secondary">{operation.detail}</p>
        </div>
        <span className="shrink-0 text-body font-semibold tabular-nums">
          {Math.round(operation.progress)}%
        </span>
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-track">
        <div
          className={`h-full rounded-full transition-all duration-500 ${tone.bar}`}
          style={{ width: `${Math.max(0, Math.min(100, operation.progress))}%` }}
        />
      </div>
    </div>
  );
}
