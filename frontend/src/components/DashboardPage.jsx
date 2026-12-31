import { formatGpuPercent } from '../lib/appUtils';
import StatCard from './StatCard';
import { Btn, SectionCard, SectionTitle } from './ui';

export default function DashboardPage({
  status,
  metrics,
  queuePaused,
  queueCount,
  libraries,
  libraryRuntimeStates,
  onResumeQueue,
  onNavigate,
  onScanLibrary,
  onEditLibrary,
}) {
  return (
    <section className="animate-fade-in space-y-4">
      <SectionCard className={`border-l-4 ${
        status.tone === 'paused'
          ? 'border-l-warning'
          : status.tone === 'working'
            ? 'border-l-accent'
            : status.tone === 'setup'
              ? 'border-l-info'
              : 'border-l-success'
      }`}>
        <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <p className="text-title font-semibold text-fg">{status.title}</p>
            <p className="text-body text-fg-muted">{status.detail}</p>
          </div>
          {queuePaused ? (
            <Btn variant="success" onClick={() => onResumeQueue()}>Resume New Jobs</Btn>
          ) : (
            <Btn variant="secondary" onClick={() => onNavigate(status.action)}>
              {status.action === 'jobs' ? 'View Queue' : libraries.length === 0 ? 'Add Library' : 'Manage Libraries'}
            </Btn>
          )}
        </div>
      </SectionCard>

      <div className="grid grid-cols-3 gap-2 lg:grid-cols-6">
        <StatCard label="GPU" value={formatGpuPercent(metrics)} />
        <StatCard label="CPU" value={`${metrics?.cpu_percent ?? 0}%`} />
        <StatCard label="RAM" value={`${metrics?.ram_percent ?? 0}%`} />
        <StatCard label="Active Jobs" value={metrics?.active_jobs ?? 0} />
        <StatCard label="Queue" value={queueCount} />
        <StatCard label="Libraries" value={libraries.length} />
      </div>

      <SectionCard className="p-0">
        <SectionTitle className="mb-0 px-4 py-3">Library Status</SectionTitle>
        <div className="divide-y divide-line border-t border-line">
          {libraryRuntimeStates.length === 0 && (
            <div className="px-4 py-8 text-center">
              <p className="text-sm font-medium text-fg-secondary">No libraries configured yet.</p>
              <p className="mt-1 text-xs text-fg-muted">Add a movie or TV library to begin discovering eligible media.</p>
              <Btn className="mt-4" size="sm" onClick={() => onNavigate('libraries')}>Add Library</Btn>
            </div>
          )}
          {libraryRuntimeStates.map(({ library, state, queue }) => (
            <div key={library.id} className="flex flex-col gap-2 px-4 py-2.5 sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                <p className="text-body font-medium text-fg">{library.name}</p>
                <p className="truncate text-meta text-fg-muted" title={library.path}>{library.path}</p>
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-2 sm:justify-end">
                <div className="mr-auto sm:mr-1 sm:text-right">
                  <p className="text-sm text-fg-secondary">{state}</p>
                  <p className="text-meta text-fg-muted">Queue: {queue}</p>
                </div>
                <Btn size="sm" variant="secondary" disabled={Boolean(library.scanning)} onClick={() => onScanLibrary(library.id)}>
                  {library.scanning ? 'Scanning…' : 'Scan'}
                </Btn>
                <Btn size="sm" variant="secondary" onClick={() => onEditLibrary(library.id)}>Edit</Btn>
              </div>
            </div>
          ))}
        </div>
      </SectionCard>
    </section>
  );
}
