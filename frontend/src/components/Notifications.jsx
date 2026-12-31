const TOAST_TONES = {
  error: { edge: 'border-danger-line', dot: 'bg-danger' },
  warn: { edge: 'border-warning-line', dot: 'bg-warning' },
  success: { edge: 'border-success-line', dot: 'bg-success' },
  info: { edge: 'border-accent-line', dot: 'bg-accent' },
};

function DismissButton({ label, onClick }) {
  return (
    <button
      type="button"
      aria-label={label}
      className="-my-2.5 -mr-3 flex h-10 w-10 shrink-0 items-center justify-center rounded-control text-fg-muted -outline-offset-4 hover:text-fg"
      onClick={onClick}
    >
      ✕
    </button>
  );
}

export function ToastStack({ toasts, onDismiss }) {
  return (
    <div
      aria-label="Notifications"
      aria-live="polite"
      className="flex flex-col items-end gap-2 lg:fixed lg:right-4 lg:bottom-4 lg:z-50 lg:w-96"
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
            <DismissButton label="Dismiss notification" onClick={() => onDismiss(toast.id)} />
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
export function PinnedOperation({ operation, onDismiss }) {
  if (!operation || operation.dismissed) return null;
  const tone = OPERATION_TONES[operation.tone] ?? OPERATION_TONES.running;
  return (
    <div
      role="status"
      aria-live="polite"
      className={`pointer-events-auto rounded-panel border bg-raised p-3 text-fg shadow-overlay lg:fixed lg:bottom-4 lg:left-56 lg:z-40 lg:w-96 ${tone.edge}`}
    >
      <div className="mb-2 flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <p className="truncate text-body font-semibold">{operation.title}</p>
          <p className="mt-0.5 wrap-break-word text-meta text-fg-secondary">{operation.detail}</p>
        </div>
        <span className="shrink-0 text-body font-semibold tabular-nums">
          {Math.round(operation.progress)}%
        </span>
        <DismissButton label={operation.tone === 'running' ? 'Hide this card; the work goes on' : 'Dismiss'} onClick={onDismiss} />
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

/**
 * Everything that floats over the page. Below lg it is one column above the
 * bottom tab bar, toasts on top of the operation card, so neither covers the
 * other; from lg the card sits left and the toasts right.
 */
export default function Notifications({ operation, onDismissOperation, toasts, onDismissToast }) {
  return (
    <div className="pointer-events-none fixed inset-x-3 bottom-[calc(4.5rem+env(safe-area-inset-bottom))] z-50 flex flex-col gap-2 sm:left-auto sm:w-96 lg:contents">
      <ToastStack toasts={toasts} onDismiss={onDismissToast} />
      <PinnedOperation operation={operation} onDismiss={onDismissOperation} />
    </div>
  );
}
