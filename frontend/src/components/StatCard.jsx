/** One machine reading with a bar, e.g. CPU 37%. `value` is 0-100. */
export default function StatCard({ label, value }) {
  const known = Number.isFinite(value);
  const percent = known ? Math.max(0, Math.min(100, Math.round(value))) : 0;
  const busy = percent >= 90;
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-meta text-fg-muted">{label}</span>
        <span className="text-body font-semibold tabular-nums text-fg">{known ? `${percent}%` : '—'}</span>
      </div>
      <div
        role="meter"
        aria-label={`${label} use`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        aria-valuetext={known ? `${percent}%` : 'Not known yet'}
        className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-track"
      >
        <div className={`h-full rounded-full transition-[width] duration-500 ${busy ? 'bg-warning' : 'bg-fg-muted'}`} style={{ width: `${percent}%` }} />
      </div>
    </div>
  );
}
