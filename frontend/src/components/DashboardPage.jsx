import { useMemo, useState } from 'react';

import { clampMetricPercent } from '../lib/appUtils';
import { formatAgo, lastManualScanAt } from '../lib/dashboard';
import StatCard from './StatCard';
import { Badge, Btn, SectionCard, SectionTitle } from './ui';

const ATTENTION_LIMIT = 6;
const NOW_LIMIT = 6;
// 40px tall on phones, compact from sm up.
const TOUCH = 'min-h-10 sm:min-h-0';

const TONE_DOTS = { danger: 'bg-danger', warning: 'bg-warning' };

function AttentionRow({ item, busy, onAction }) {
  return (
    <li className="flex items-center gap-3 px-4 py-2.5">
      <span className={`mt-1.5 h-2 w-2 shrink-0 self-start rounded-full ${TONE_DOTS[item.tone]}`} aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
          <p className="wrap-break-word text-body font-medium text-fg">{item.title}</p>
          {item.kind && <Badge tone={item.tone}>{item.kind}</Badge>}
        </div>
        <p className="mt-0.5 wrap-break-word text-meta text-fg-secondary">{item.detail}</p>
      </div>
      <Btn
        size="sm"
        variant="secondary"
        className={`shrink-0 ${TOUCH}`}
        disabled={busy}
        aria-label={item.kind ? `${item.action.label}: ${item.title}` : undefined}
        onClick={() => onAction(item.action)}
      >
        {busy ? 'Working…' : item.action.label}
      </Btn>
    </li>
  );
}

function NeedsAttention({ items, pendingJobActions, pendingDownloadActions, onAction }) {
  const [showAll, setShowAll] = useState(false);
  if (items.length === 0) {
    return (
      <div className="flex items-center gap-2.5 px-1 text-body text-fg-secondary">
        <span className="h-2 w-2 shrink-0 rounded-full bg-success" aria-hidden="true" />
        Nothing needs you.
      </div>
    );
  }
  const shown = showAll ? items : items.slice(0, ATTENTION_LIMIT);
  const isBusy = ({ type, id }) => Boolean(
    type === 'retry-encode' ? pendingJobActions?.[id] : type === 'retry-download' && pendingDownloadActions?.[id],
  );
  return (
    <SectionCard className="p-0">
      <SectionTitle className="mb-0 px-4 py-3">
        Needs attention <span className="font-normal text-fg-muted tabular-nums">{items.length}</span>
      </SectionTitle>
      <ul className="divide-y divide-line border-t border-line">
        {shown.map((item) => (
          <AttentionRow key={item.key} item={item} busy={isBusy(item.action)} onAction={onAction} />
        ))}
      </ul>
      {items.length > ATTENTION_LIMIT && (
        <div className="border-t border-line px-2 py-1.5">
          <Btn variant="ghost" size="sm" className={TOUCH} aria-expanded={showAll} onClick={() => setShowAll((open) => !open)}>
            {showAll ? 'Show fewer' : `Show ${items.length - ATTENTION_LIMIT} more`}
          </Btn>
        </div>
      )}
    </SectionCard>
  );
}

function NowRow({ item }) {
  const facts = [item.step, item.speed, item.eta && `${item.eta} left`].filter(Boolean).join(' · ');
  const isEncode = item.type === 'encode';
  return (
    <li className="px-4 py-2.5">
      <div className="flex items-center gap-2">
        <Badge tone={isEncode ? 'accent' : 'info'} className="shrink-0">{isEncode ? 'Encode' : 'Download'}</Badge>
        <p className="min-w-0 flex-1 truncate text-body font-medium text-fg" title={item.path}>{item.title}</p>
        {item.progress != null && (
          <span className="shrink-0 text-body font-semibold tabular-nums text-fg">{item.progress}%</span>
        )}
      </div>
      {item.progress != null && (
        <div
          role="progressbar"
          aria-label={`${item.title} progress`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={item.progress}
          className="mt-2 h-1.5 overflow-hidden rounded-full bg-track"
        >
          <div className={`h-full rounded-full transition-[width] duration-300 ${isEncode ? 'bg-accent' : 'bg-info'}`} style={{ width: `${item.progress}%` }} />
        </div>
      )}
      <p className="mt-1 text-meta tabular-nums text-fg-secondary">{facts}</p>
    </li>
  );
}

function Now({ items, waiting, status, onViewQueue }) {
  return (
    <SectionCard className="p-0">
      <div className="flex items-center justify-between gap-3 py-2 pr-2 pl-4">
        <SectionTitle className="mb-0">Now</SectionTitle>
        <Btn variant="ghost" size="sm" className={TOUCH} onClick={onViewQueue}>View queue</Btn>
      </div>
      <div className="border-t border-line">
        {items.length === 0 ? (
          <div className="px-4 py-5">
            <p className="text-body font-medium text-fg">{status.title}</p>
            <p className="mt-0.5 text-meta text-fg-muted">{status.detail}</p>
          </div>
        ) : (
          <ul className="divide-y divide-line">
            {items.slice(0, NOW_LIMIT).map((item) => <NowRow key={item.key} item={item} />)}
          </ul>
        )}
      </div>
      {(waiting.length > 0 || items.length > NOW_LIMIT) && (
        <p className="border-t border-line px-4 py-2.5 text-meta text-fg-secondary">
          {[items.length > NOW_LIMIT && `${items.length - NOW_LIMIT} more running`, ...waiting].filter(Boolean).join(' · ')}
        </p>
      )}
    </SectionCard>
  );
}

function LibraryRow({ library, state, queue, lastScan, onScanLibrary, onEditLibrary }) {
  return (
    <li className="flex items-center gap-3 px-4 py-2.5">
      <div className="min-w-0 flex-1">
        <p className="truncate text-body font-medium text-fg" title={library.path}>{library.name}</p>
        <p className="text-meta text-fg-secondary">{state} · {queue} in queue</p>
        {lastScan && <p className="text-meta text-fg-muted">Last manual scan {lastScan}</p>}
      </div>
      <div className="flex shrink-0 gap-2">
        <Btn size="sm" variant="secondary" className={TOUCH} aria-label={`Scan ${library.name}`} disabled={Boolean(library.scanning)} onClick={() => onScanLibrary(library.id)}>
          {library.scanning ? 'Scanning…' : 'Scan'}
        </Btn>
        <Btn size="sm" variant="secondary" className={TOUCH} aria-label={`Edit ${library.name}`} onClick={() => onEditLibrary(library.id)}>Edit</Btn>
      </div>
    </li>
  );
}

function gpuPercent(metrics) {
  if (!metrics) return undefined;
  return Math.max(clampMetricPercent(metrics.gpu_video_percent), clampMetricPercent(metrics.gpu_render_percent));
}

/** Answers, in order: does anything need me, what is happening, is it healthy. */
export default function DashboardPage({
  status,
  metrics,
  attentionItems = [],
  nowItems = [],
  waitingCounts = [],
  libraryRuntimeStates,
  logs,
  pendingJobActions,
  pendingDownloadActions,
  onAttentionAction,
  onNavigate,
  onViewQueue,
  onScanLibrary,
  onEditLibrary,
}) {
  const hasLibraries = libraryRuntimeStates.length > 0;
  const lastScans = useMemo(
    () => Object.fromEntries(libraryRuntimeStates.map(({ library }) => [library.id, formatAgo(lastManualScanAt(library, logs))])),
    [libraryRuntimeStates, logs],
  );

  return (
    <section className="animate-fade-in space-y-4">
      {!hasLibraries && (
        <SectionCard className="px-4 py-8 text-center">
          <h2 className="text-title font-semibold text-fg">{status.title}</h2>
          <p className="mx-auto mt-1 max-w-md text-body text-fg-secondary">{status.detail}</p>
          <Btn className="mt-4" onClick={() => onNavigate('libraries')}>Add Library</Btn>
        </SectionCard>
      )}

      {(hasLibraries || attentionItems.length > 0) && (
        <NeedsAttention
          items={attentionItems}
          pendingJobActions={pendingJobActions}
          pendingDownloadActions={pendingDownloadActions}
          onAction={onAttentionAction}
        />
      )}

      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
        {(hasLibraries || nowItems.length > 0) && (
          <Now items={nowItems} waiting={waitingCounts} status={status} onViewQueue={onViewQueue} />
        )}
        <SectionCard className="p-0">
          <SectionTitle className="mb-0 px-4 py-3">System</SectionTitle>
          <div className="grid grid-cols-3 gap-4 border-t border-line px-4 py-3">
            <StatCard label="GPU" value={gpuPercent(metrics)} />
            <StatCard label="CPU" value={metrics?.cpu_percent} />
            <StatCard label="RAM" value={metrics?.ram_percent} />
          </div>
          {hasLibraries && (
            <ul aria-label="Libraries" className="divide-y divide-line border-t border-line">
              {libraryRuntimeStates.map(({ library, state, queue }) => (
                <LibraryRow
                  key={library.id}
                  library={library}
                  state={state}
                  queue={queue}
                  lastScan={lastScans[library.id]}
                  onScanLibrary={onScanLibrary}
                  onEditLibrary={onEditLibrary}
                />
              ))}
            </ul>
          )}
        </SectionCard>
      </div>
    </section>
  );
}
