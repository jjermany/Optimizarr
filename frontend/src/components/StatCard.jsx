export default function StatCard({ label, value, subtext }) {
  return (
    <div className="min-w-0 rounded-panel border border-line bg-panel px-3 py-2.5">
      <p className="truncate text-meta text-fg-muted">{label}</p>
      <p className="mt-0.5 truncate text-stat font-semibold tabular-nums text-fg">{value}</p>
      {subtext && <p className="mt-0.5 text-meta text-fg-muted">{subtext}</p>}
    </div>
  );
}
