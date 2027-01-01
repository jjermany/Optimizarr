import { memo, useEffect, useMemo, useRef, useState } from 'react';

import {
  HISTORY_PAGE_SIZE,
  JOBS_PAGE_SIZE,
  JOBS_UI_PREFS_KEY,
  buildPaginationItems,
  compareHistoryItemsByOption,
  extractTitleYear,
  loadJobsUiPrefs,
  shouldShowDownloadElapsed,
} from '../lib/appUtils';
import useEventCallback from '../lib/useEventCallback';
import { compareQueueItems } from '../queueSorting';
import FileRow from './jobs/FileRow';
import { ConfirmDialog, ReviewDialog } from './jobs/JobDialogs';
import { buildFileRows, rowMatchesSearch } from './jobs/fileRows';
import { describeEncodeWait, statusOf } from './jobs/lifecycle';
import { canDeleteInClient, removeHistoryConfirm, resolveRowAction, rowTitle } from './jobs/rowActions';
import { ChevronIcon } from './icons';
import { Btn, SelectInput, TextInput } from './ui';

// Failed files can pile up; more than this many are folded so they never push
// the work in progress off the screen.
const ATTENTION_PREVIEW = 5;

const plural = (count, noun) => `${count} ${noun}${count === 1 ? '' : 's'}`;

function WorkerStatus({ workerStatus, queuedEncodeCount, queuePaused }) {
  const messages = [];
  if (workerStatus && !workerStatus.manager_alive) {
    messages.push({ tone: 'error', text: 'The encode worker is not running. Queued encodes cannot start. Restart Optimizarr and check the logs.' });
  }
  if (workerStatus?.last_error && workerStatus.last_error_at) {
    const ageMs = Date.now() - Date.parse(workerStatus.last_error_at);
    if (Number.isFinite(ageMs) && ageMs < 10 * 60 * 1000) {
      messages.push({ tone: 'warn', text: `Worker error ${Math.max(1, Math.round(ageMs / 60000))} min ago: ${workerStatus.last_error}` });
    }
  }
  if (workerStatus?.low_disk) {
    messages.push({ tone: 'warn', text: 'Cache disk space is low; new encodes are paused until space is freed.' });
  }
  if (workerStatus?.manager_alive && workerStatus.last_tick_at) {
    const tickAge = Date.now() - Date.parse(workerStatus.last_tick_at);
    if (Number.isFinite(tickAge) && tickAge > 2 * 60 * 1000) {
      messages.push({ tone: 'warn', text: `The worker hasn't checked the queue for ${Math.round(tickAge / 60000)} min. It may be blocked on a slow disk or network call.` });
    }
  }
  if (queuePaused) {
    messages.push({ tone: 'warn', text: 'New jobs are paused. Queued files stay in place and current work may finish.' });
  }
  const heldCount = Object.keys(workerStatus?.hold_reasons ?? {}).length;
  const activeCount = workerStatus?.active_job_ids?.length ?? 0;
  const toneClass = {
    error: 'border-danger-line bg-danger-soft text-danger',
    warn: 'border-warning-line bg-warning-soft text-warning',
  };
  return (
    <div role="status" aria-live="polite" className="space-y-1.5">
      {messages.map((message) => (
        <p key={message.text} className={`rounded-control border px-3 py-2 text-meta ${toneClass[message.tone]}`}>{message.text}</p>
      ))}
      {workerStatus && (
        <p className="text-meta text-fg-muted">
          Encoder: {activeCount} running · {queuedEncodeCount} queued{heldCount ? ` · ${heldCount} on hold` : ''}
        </p>
      )}
    </div>
  );
}

function BulkMenu({ items }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event) => { if (!ref.current?.contains(event.target)) setOpen(false); };
    const onKeyDown = (event) => {
      if (event.key !== 'Escape') return;
      setOpen(false);
      ref.current?.querySelector('button')?.focus();
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  return (
    <div ref={ref} className="relative">
      <Btn size="sm" variant="secondary" className="gap-1 max-lg:min-h-10" aria-expanded={open} aria-controls="jobs-bulk-actions" onClick={() => setOpen(!open)}>
        Bulk actions
        <ChevronIcon className={`h-4 w-4 transition-transform ${open ? 'rotate-180' : ''}`} />
      </Btn>
      {open && (
        <div id="jobs-bulk-actions" className="absolute right-0 z-20 mt-1.5 w-64 rounded-panel border border-line-strong bg-raised p-1.5 shadow-overlay max-sm:right-auto max-sm:left-0">
          {items.map(({ label, count, onSelect }) => (
            <button
              key={label}
              type="button"
              disabled={count === 0}
              onClick={() => { setOpen(false); onSelect(); }}
              className="flex min-h-10 w-full items-center justify-between gap-3 rounded-control px-3 text-left text-body text-fg hover:bg-raised-hover disabled:cursor-not-allowed disabled:opacity-50"
            >
              {label}
              <span className="text-meta tabular-nums text-fg-secondary">{count}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function SearchBox({ label, value, onChange }) {
  return (
    <div className="relative min-w-0 flex-1 sm:max-w-72">
      <TextInput
        aria-label={label}
        type="text"
        placeholder={`${label}…`}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="w-full py-1.5 pr-9 max-lg:min-h-10"
      />
      {value && (
        <button
          type="button"
          aria-label="Clear search"
          onClick={() => onChange('')}
          className="absolute inset-y-0 right-0 flex w-9 items-center justify-center rounded-control text-body text-fg-muted hover:text-fg"
        >
          <span aria-hidden="true">×</span>
        </button>
      )}
    </div>
  );
}

function Pager({ label, page, pageCount, onPage }) {
  if (pageCount <= 1) return null;
  return (
    <nav aria-label={`${label} pages`} className="flex flex-wrap items-center justify-between gap-2 text-meta text-fg-muted">
      <p>Page {page} of {pageCount}</p>
      <div className="flex items-center gap-1">
        {buildPaginationItems(page, pageCount).map((item) => (
          typeof item === 'number' ? (
            <button
              key={item}
              type="button"
              aria-current={page === item ? 'page' : undefined}
              aria-label={`${label} page ${item}`}
              onClick={() => onPage(item)}
              className={`min-w-8 rounded-control px-2 py-1.5 font-medium max-lg:min-h-10 max-lg:min-w-10 ${page === item ? 'bg-accent-soft text-accent' : 'text-fg-secondary hover:bg-raised'}`}
            >
              {item}
            </button>
          ) : <span key={item} aria-hidden="true" className="px-1">…</span>
        ))}
      </div>
    </nav>
  );
}

function RowGroup({ id, title, count, tone = 'text-fg', children, footer = null }) {
  return (
    <section aria-labelledby={id} className="space-y-2">
      <h2 id={id} className={`flex items-baseline gap-2 text-body font-semibold ${tone}`}>
        {title}
        <span className="text-meta font-medium tabular-nums text-fg-muted">{count}</span>
      </h2>
      <ul className="space-y-2 lg:space-y-0 lg:rounded-panel lg:border lg:border-line lg:bg-panel">
        {children}
      </ul>
      {footer}
    </section>
  );
}

function EmptyState({ children }) {
  return <p className="rounded-panel border border-line bg-panel px-4 py-10 text-center text-body text-fg-muted">{children}</p>;
}

function JobsPage({
  jobs,
  downloadJobs,
  libraryById,
  libraryProfiles,
  queuePaused,
  workerStatus = null,
  pendingJobActions,
  pendingDownloadActions,
  settingsQueueSort,
  pageResetSignal,
  initialView,
  onJobAction,
  onCancelDownloadJob,
  onPauseDownloadJob,
  onRetryDownloadJob,
  onEncodeDownloadJob,
  onReviewDownloadJob,
  onRemoveFile,
  onDeleteDownloadedFile,
  onCancelAllQueued,
  onClearQueue,
  onAbortAllJobs,
  onQueueAction,
  onPurgeHistory,
  onPersistQueueSort,
}) {
  const [jobsUiPrefs] = useState(loadJobsUiPrefs);
  const [jobsView, setJobsView] = useState(() => {
    // A link that asks for a view wins over the view remembered from last time.
    if (initialView === 'queue' || initialView === 'history') return initialView;
    return jobsUiPrefs.jobsView === 'history' ? 'history' : 'queue';
  });
  const [jobsPage, setJobsPage] = useState(1);
  const [historyPage, setHistoryPage] = useState(1);
  const [queueSearch, setQueueSearch] = useState(() => String(jobsUiPrefs.queueSearch ?? ''));
  const [historySearch, setHistorySearch] = useState(() => String(jobsUiPrefs.historySearch ?? ''));
  const [queueSort, setQueueSort] = useState(() => {
    const val = String(jobsUiPrefs.queueSort ?? 'default');
    return val === 'oldest' ? 'default' : val;
  });
  const [historySort, setHistorySort] = useState(() => {
    const val = String(jobsUiPrefs.historySort ?? 'completed_desc');
    if (val === 'year_desc') return 'year_newest';
    if (val === 'year_asc') return 'year_oldest';
    return val;
  });
  const [historyTypeFilter, setHistoryTypeFilter] = useState(() => {
    const val = String(jobsUiPrefs.historyTypeFilter ?? 'all');
    return ['all', 'encode', 'download'].includes(val) ? val : 'all';
  });
  const [showAllAttention, setShowAllAttention] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  // Dialogs live here, not in a row: a row can change group while one is open.
  const [confirm, setConfirm] = useState(null);
  const [reviewKey, setReviewKey] = useState(null);

  // Follow the server-persisted sort option.
  useEffect(() => {
    if (!settingsQueueSort) return;
    setQueueSort((prev) => (prev === settingsQueueSort ? prev : settingsQueueSort));
    setJobsPage(1);
  }, [settingsQueueSort]);

  // App signals a jump back to page one when a job becomes active.
  useEffect(() => {
    setJobsPage(1);
  }, [pageResetSignal]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    window.localStorage.setItem(
      JOBS_UI_PREFS_KEY,
      JSON.stringify({ queueSearch, historySearch, queueSort, historySort, historyTypeFilter, jobsView }),
    );
  }, [queueSearch, historySearch, queueSort, historySort, historyTypeFilter, jobsView]);

  const previousRowsRef = useRef(undefined);
  const rowsByKey = useMemo(
    () => buildFileRows(jobs, downloadJobs, previousRowsRef.current),
    [jobs, downloadJobs],
  );
  useEffect(() => {
    previousRowsRef.current = rowsByKey;
  }, [rowsByKey]);

  const libraryNameOf = (row) => (row.libraryId != null ? (libraryById[row.libraryId]?.name ?? '—') : '—');
  const downloadEnabledFor = (row) => Boolean(libraryProfiles[row.libraryId]?.download_enabled);

  const groups = useMemo(() => {
    const result = { attention: [], working: [], waiting: [], history: [] };
    for (const row of rowsByKey.values()) result[row.group].push(row);
    return result;
  }, [rowsByKey]);

  const queue = useMemo(() => {
    const matching = (rows) => rows.filter((row) => rowMatchesSearch(row, queueSearch, libraryById[row.libraryId]?.name));
    const compare = (a, b) => compareQueueItems(a.sortItem, b.sortItem, { sortOption: queueSort, extractTitleYear });
    // Within "Needs attention", downloads to review come before failures; within
    // "Waiting", encodes that were already started come before the rest.
    const first = (test) => (a, b) => Number(test(b)) - Number(test(a)) || compare(a, b);
    return {
      attention: matching(groups.attention).sort(first((row) => statusOf(row.sortItem) === 'needs_review')),
      working: matching(groups.working).sort(compare),
      waiting: matching(groups.waiting).sort(first((row) => row.route === 'encode' && statusOf(row.job).startsWith('paused'))),
    };
  }, [groups, queueSearch, queueSort, libraryById]);

  const history = useMemo(
    () => groups.history
      .filter((row) => historyTypeFilter === 'all' || row.route === historyTypeFilter)
      .filter((row) => rowMatchesSearch(row, historySearch, libraryById[row.libraryId]?.name))
      .sort((a, b) => compareHistoryItemsByOption(a.sortItem, b.sortItem, historySort)),
    [groups, historyTypeFilter, historySearch, historySort, libraryById],
  );

  const visibleQueueCount = queue.attention.length + queue.working.length + queue.waiting.length;
  const failedCount = groups.attention.filter((row) => row.activeJobIds.length + row.activeDownloadIds.length === 0).length;
  // Files with work still open: the same number as "Queue" in the status bar.
  const queueCount = groups.attention.length - failedCount + groups.working.length + groups.waiting.length;
  const queuedEncodeCount = jobs.filter((job) => job.status === 'queued').length;
  const openEncodeCount = [...rowsByKey.values()].reduce((sum, row) => sum + row.activeJobIds.length, 0);
  const reviewCount = groups.attention.filter((row) => statusOf(row.sortItem) === 'needs_review').length;

  const jobPageCount = Math.max(1, Math.ceil(queue.waiting.length / JOBS_PAGE_SIZE));
  const historyPageCount = Math.max(1, Math.ceil(history.length / HISTORY_PAGE_SIZE));
  useEffect(() => {
    if (jobsPage > jobPageCount) setJobsPage(jobPageCount);
  }, [jobsPage, jobPageCount]);
  useEffect(() => {
    if (historyPage > historyPageCount) setHistoryPage(historyPageCount);
  }, [historyPage, historyPageCount]);

  // Only rows whose text depends on the clock get it, and it only ticks while
  // there are any.
  const usesClock = (row) => row.route === 'download' && shouldShowDownloadElapsed(row.downloadJob.status);
  const hasClockRows = [...groups.working, ...groups.waiting].some(usesClock);
  useEffect(() => {
    if (jobsView !== 'queue' || !hasClockRows) return undefined;
    setNowMs(Date.now());
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [jobsView, hasClockRows]);

  function runCommand(command) {
    switch (command.type) {
      case 'job': return onJobAction(command.action, command.id);
      case 'searchAgain': return onCancelDownloadJob(command.id);
      case 'pauseDownload': return onPauseDownloadJob(command.action, command.id);
      case 'retryDownload': return onRetryDownloadJob(command.id);
      case 'encodeInstead': return onEncodeDownloadJob(command.id);
      case 'deleteFile': return onDeleteDownloadedFile(command.id, command.retry);
      case 'removeFile': return onRemoveFile(command);
      case 'review': return onReviewDownloadJob(command.action, command.id);
      case 'bulk': return command.run();
      default: return undefined;
    }
  }

  const handleRowAction = useEventCallback((actionKey, rowKey) => {
    const row = rowsByKey.get(rowKey);
    const resolved = row && resolveRowAction(actionKey, row, { downloadEnabled: downloadEnabledFor(row) });
    if (!resolved) return;
    if (resolved.confirm) setConfirm({ ...resolved.confirm, subject: rowTitle(row) });
    else if (resolved.command.type === 'openReview') setReviewKey(rowKey);
    else runCommand(resolved.command);
  });

  function askBulk(title, lines, label, run) {
    setConfirm({ title, lines, choices: [{ label, variant: 'danger', command: { type: 'bulk', run } }] });
  }

  const bulkItems = [
    {
      label: 'Stop queued encodes',
      count: queuedEncodeCount,
      onSelect: () => askBulk(
        `Stop ${plural(queuedEncodeCount, 'queued encode')}?`,
        ['They move to History, where you can retry them. Encodes that are running or paused, and downloads, are not changed.'],
        'Stop queued encodes',
        onCancelAllQueued,
      ),
    },
    {
      label: 'Stop all encodes',
      count: openEncodeCount,
      onSelect: () => askBulk(
        `Stop ${plural(openEncodeCount, 'encode')}?`,
        ['This stops every running, paused and queued encode. Everything encoded so far is deleted; original files are not changed.', 'They move to History, where you can retry them. Downloads continue.'],
        'Stop all encodes',
        onAbortAllJobs,
      ),
    },
    {
      label: 'Remove all from queue',
      count: queueCount - reviewCount,
      onSelect: () => askBulk(
        'Remove everything from the queue?',
        [
          'Every encode is stopped and everything encoded so far is deleted. Original files are not changed.',
          'Downloads are only taken off this list: qBittorrent and SABnzbd keep the ones they already have.',
          'Files that need a review or have failed stay. A later library scan can add the removed files again.',
        ],
        'Remove all',
        onClearQueue,
      ),
    },
  ];

  function askRemoveHistory() {
    const historyTotal = groups.history.length;
    const deletableIds = groups.attention.filter(canDeleteInClient).map((row) => row.downloadJob.id);
    setConfirm(removeHistoryConfirm({ historyTotal, failedCount, deletableIds, onPurgeHistory }));
  }

  function renderRow(row) {
    const wait = row.route === 'encode' && row.job ? describeEncodeWait(row.job, workerStatus) : null;
    return (
      <FileRow
        key={row.key}
        row={row}
        libraryName={libraryNameOf(row)}
        downloadEnabled={downloadEnabledFor(row)}
        waitText={wait?.text}
        waitTone={wait?.tone}
        pending={pendingFor(row)}
        nowMs={usesClock(row) ? nowMs : undefined}
        onAction={handleRowAction}
      />
    );
  }

  function pendingFor(row) {
    return pendingDownloadActions[row.downloadJob?.id] ?? pendingJobActions[row.job?.id] ?? null;
  }

  const reviewRow = reviewKey ? rowsByKey.get(reviewKey) : null;
  // An approved import passes through "importing" and can come back for review.
  const canReview = ['needs_review', 'importing'].includes(statusOf(reviewRow?.downloadJob));
  useEffect(() => {
    // The download was dealt with elsewhere, or a choice in the dialog went through.
    if (reviewKey && !canReview) setReviewKey(null);
  }, [reviewKey, canReview]);

  // Downloads to review are always shown; folding one or two rows is not worth a button.
  const attentionPreview = Math.max(ATTENTION_PREVIEW, reviewCount);
  const foldAttention = queue.attention.length > attentionPreview + 2;
  const attentionRows = foldAttention && !showAllAttention ? queue.attention.slice(0, attentionPreview) : queue.attention;
  const tabs = [
    { key: 'queue', label: 'Queue', count: queueCount },
    { key: 'history', label: 'History', count: groups.history.length },
  ];

  return (
    <div className="animate-fade-in space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3">
        <div
          role="tablist"
          aria-label="Jobs view"
          onKeyDown={(event) => {
            if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
            event.preventDefault();
            const next = jobsView === 'queue' ? 'history' : 'queue';
            setJobsView(next);
            document.getElementById(`jobs-tab-${next}`)?.focus();
          }}
          className="flex gap-1 rounded-control border border-line bg-panel p-1"
        >
          {tabs.map(({ key, label, count }) => {
            const active = jobsView === key;
            return (
              <button
                key={key}
                type="button"
                role="tab"
                id={`jobs-tab-${key}`}
                aria-controls="jobs-tabpanel"
                tabIndex={active ? 0 : -1}
                aria-selected={active}
                onClick={() => setJobsView(key)}
                className={`flex items-center gap-2 rounded-control px-3.5 py-1.5 text-body font-medium max-lg:min-h-10 ${active ? 'bg-accent-soft text-accent' : 'text-fg-secondary hover:bg-raised hover:text-fg'}`}
              >
                {label}
                <span className="text-meta tabular-nums">{count}</span>
                {key === 'queue' && failedCount > 0 && (
                  <span title={`${plural(failedCount, 'failed file')}`} className="rounded-full border border-danger-line bg-danger-soft px-1.5 text-label tabular-nums text-danger">
                    {failedCount} failed
                  </span>
                )}
              </button>
            );
          })}
        </div>
        {jobsView === 'queue' ? (
          <div className="flex items-center gap-2">
            <Btn
              size="sm"
              variant={queuePaused ? 'success' : 'secondary'}
              className="max-lg:min-h-10"
              title={queuePaused ? 'Let queued files start again' : 'Stop new work from starting. Current work continues.'}
              onClick={() => onQueueAction(queuePaused ? 'resume' : 'pause')}
            >
              {queuePaused ? 'Resume new jobs' : 'Pause new jobs'}
            </Btn>
            <BulkMenu items={bulkItems} />
          </div>
        ) : (
          <Btn size="sm" variant="secondary" className="max-lg:min-h-10" disabled={groups.history.length === 0} onClick={askRemoveHistory}>Remove all</Btn>
        )}
      </div>

      <div id="jobs-tabpanel" role="tabpanel" aria-labelledby={`jobs-tab-${jobsView}`} className="space-y-5">
        {jobsView === 'queue' ? (
          <>
            <WorkerStatus workerStatus={workerStatus} queuedEncodeCount={queuedEncodeCount} queuePaused={queuePaused} />
            <div className="flex gap-2">
              <SearchBox label="Search queue" value={queueSearch} onChange={(value) => { setQueueSearch(value); setJobsPage(1); }} />
              <SelectInput
                aria-label="Sort queue"
                value={queueSort}
                onChange={(event) => {
                  setQueueSort(event.target.value);
                  setJobsPage(1);
                  onPersistQueueSort(event.target.value);
                }}
                className="w-40 shrink-0 py-1.5 max-lg:min-h-10 sm:w-48"
              >
                <option value="default">Added: oldest first</option>
                <option value="newest">Added: newest first</option>
                <option value="year_newest">Year: newest first</option>
                <option value="year_oldest">Year: oldest first</option>
              </SelectInput>
            </div>

            {visibleQueueCount === 0 && (
              <EmptyState>
                {queueSearch
                  ? 'No files in the queue match this search.'
                  : queuePaused
                    ? 'The queue is empty and new jobs are paused.'
                    : 'The queue is empty. Optimizarr is watching enabled libraries for eligible media.'}
              </EmptyState>
            )}
            {queue.attention.length > 0 && (
              <RowGroup
                id="jobs-attention"
                title="Needs attention"
                count={queue.attention.length}
                tone="text-warning"
                footer={foldAttention && (
                  <Btn size="sm" variant="ghost" className="max-lg:min-h-10" aria-expanded={showAllAttention} onClick={() => setShowAllAttention(!showAllAttention)}>
                    {showAllAttention ? 'Show fewer' : `Show all ${queue.attention.length}`}
                  </Btn>
                )}
              >
                {attentionRows.map(renderRow)}
              </RowGroup>
            )}
            {queue.working.length > 0 && (
              <RowGroup id="jobs-working" title="Working now" count={queue.working.length}>
                {queue.working.map(renderRow)}
              </RowGroup>
            )}
            {queue.waiting.length > 0 && (
              <RowGroup
                id="jobs-waiting"
                title="Waiting"
                count={queue.waiting.length}
                footer={<Pager label="Queue" page={jobsPage} pageCount={jobPageCount} onPage={setJobsPage} />}
              >
                {queue.waiting.slice((jobsPage - 1) * JOBS_PAGE_SIZE, jobsPage * JOBS_PAGE_SIZE).map(renderRow)}
              </RowGroup>
            )}
          </>
        ) : (
          <>
            <div className="flex flex-wrap gap-2">
              <div role="group" aria-label="Show in history" className="flex gap-1 rounded-control border border-line bg-panel p-1">
                {[['all', 'All'], ['encode', 'Encodes'], ['download', 'Downloads']].map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    aria-pressed={historyTypeFilter === value}
                    onClick={() => { setHistoryTypeFilter(value); setHistoryPage(1); }}
                    className={`rounded-control px-3 py-1 text-meta font-medium max-lg:min-h-10 ${historyTypeFilter === value ? 'bg-raised-hover text-fg' : 'text-fg-secondary hover:bg-raised hover:text-fg'}`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div className="flex min-w-0 flex-1 gap-2 max-sm:basis-full">
                <SearchBox label="Search history" value={historySearch} onChange={(value) => { setHistorySearch(value); setHistoryPage(1); }} />
                <SelectInput
                  aria-label="Sort history"
                  value={historySort}
                  onChange={(event) => { setHistorySort(event.target.value); setHistoryPage(1); }}
                  className="w-40 shrink-0 py-1.5 max-lg:min-h-10 sm:w-48"
                >
                  <option value="completed_desc">Finished: newest first</option>
                  <option value="year_newest">Year: newest first</option>
                  <option value="year_oldest">Year: oldest first</option>
                </SelectInput>
              </div>
            </div>
            {history.length === 0 ? (
              <EmptyState>{groups.history.length > 0 ? 'Nothing in History matches.' : 'Nothing has finished yet.'}</EmptyState>
            ) : (
              <RowGroup
                id="jobs-history"
                title="Finished"
                count={history.length}
                footer={<Pager label="History" page={historyPage} pageCount={historyPageCount} onPage={setHistoryPage} />}
              >
                {history.slice((historyPage - 1) * HISTORY_PAGE_SIZE, historyPage * HISTORY_PAGE_SIZE).map(renderRow)}
              </RowGroup>
            )}
          </>
        )}
      </div>

      {canReview && !confirm && (
        <ReviewDialog
          key={reviewKey}
          row={reviewRow}
          pending={pendingFor(reviewRow)}
          onImport={(path) => onReviewDownloadJob('import', reviewRow.downloadJob.id, path)}
          onAction={(actionKey) => handleRowAction(actionKey, reviewKey)}
          onClose={() => setReviewKey(null)}
        />
      )}
      <ConfirmDialog
        confirm={confirm}
        onClose={() => setConfirm(null)}
        onChoose={(command) => {
          setConfirm(null);
          setReviewKey(null);
          runCommand(command);
        }}
      />
    </div>
  );
}

export default memo(JobsPage);
