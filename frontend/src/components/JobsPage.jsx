import { memo, useEffect, useMemo, useState } from 'react';

import {
  ACTIVE_DL_STATUSES,
  ACTIVE_STATUSES,
  HISTORY_PAGE_SIZE,
  JOBS_PAGE_SIZE,
  JOBS_UI_PREFS_KEY,
  QUEUE_DEDUPE_DL_STATUSES,
  TERMINAL_DL_STATUSES,
  TERMINAL_STATUSES,
  buildFallbackHistoryByEncodeJobId,
  buildUnifiedHistoryItems,
  buildPaginationItems,
  compareActiveJobsDefault,
  compareHistoryItemsByOption,
  downloadJobMatchesSearch,
  extractTitleYear,
  formatDownloadClient,
  formatDownloadRetry,
  formatDownloadSpeed,
  formatElapsed,
  formatEta,
  formatHdrIndicator,
  formatHistoryCompletedAt,
  formatResolution,
  getDisplayTitle,
  getDownloadEtaSeconds,
  getElapsedSeconds,
  hasObservedDownloadProgress,
  loadJobsUiPrefs,
  progressFromJob,
  shouldShowDownloadElapsed,
  sortJobsByOption,
  formatJobError,
} from '../lib/appUtils';
import { buildUnifiedQueueItems } from '../queueSorting';
import {
  Btn,
  FallbackIndicator,
  HistoryTypeBadge,
  MobileActionMenu,
  Modal,
  SelectInput,
  TextInput,
} from './ui';

// ── Queue rows ───────────────────────────────────────────────────────────────
// Each row is memoized so per-job websocket updates re-render only the row
// whose job object changed, and the 1s elapsed-time tick only touches
// download rows (encode rows never receive nowMs).

function DownloadReviewActions({ dj, actionPending, onReview }) {
  const candidates = Array.isArray(dj.review_data?.candidates) ? dj.review_data.candidates : [];
  const [selectedPath, setSelectedPath] = useState(candidates[0]?.path ?? '');
  const reasons = Array.isArray(dj.review_data?.reasons) ? dj.review_data.reasons : [];
  return (
    <div className="mt-3 rounded-xl border border-warning-line bg-warning-soft p-3">
      <p className="text-xs font-semibold uppercase tracking-wide text-warning">
        {String(dj.review_data?.confidence ?? 'low')} confidence — approval required
      </p>
      {reasons.length > 0 && (
        <ul className="mt-2 list-disc space-y-1 pl-4 text-xs text-warning">
          {reasons.map((reason) => <li key={reason}>{reason}</li>)}
        </ul>
      )}
      {candidates.length > 0 && (
        <select
          className="mt-2 w-full rounded-lg border border-line-control bg-sunken px-2 py-1.5 text-xs text-fg"
          value={selectedPath}
          onChange={(event) => setSelectedPath(event.target.value)}
        >
          {candidates.map((candidate) => (
            <option key={candidate.path} value={candidate.path}>
              {candidate.name} · {candidate.height ? `${candidate.height}p` : 'resolution unknown'} · {candidate.codec ?? 'codec unknown'} · {candidate.duration_seconds ? formatElapsed(candidate.duration_seconds) : 'duration unknown'} · {candidate.size_bytes ? `${(candidate.size_bytes / 1073741824).toFixed(2)} GB` : 'size unknown'}
            </option>
          ))}
        </select>
      )}
      <div className="mt-2 flex flex-wrap gap-1.5">
        <Btn size="sm" variant="warning" disabled={Boolean(actionPending) || !selectedPath} onClick={() => onReview('import', dj.id, selectedPath)}>
          {actionPending === 'review_import' ? 'Importing…' : 'Import Selected'}
        </Btn>
        <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onReview('retry', dj.id)}>
          {actionPending === 'review_retry' ? 'Working…' : 'Reject & Retry'}
        </Btn>
        <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onReview('fallback', dj.id)}>
          {actionPending === 'review_fallback' ? 'Working…' : 'Encode Source'}
        </Btn>
      </div>
    </div>
  );
}

function DownloadProgress({ job, compact = false }) {
  const progress = Math.max(0, Math.min(100, Number(job.progress_percent) || 0));
  const known = hasObservedDownloadProgress(job);
  return (
    <div className={compact ? 'min-h-10' : 'min-h-9'}>
      <div
        role="progressbar"
        aria-label="Download progress"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={known ? progress : undefined}
        aria-valuetext={known ? `${progress}%` : 'Connecting to download client'}
        className={`${compact ? 'w-24 md:w-32' : 'w-full'} h-1.5 overflow-hidden rounded-full bg-track`}
      >
        {known ? (
          <div className="h-full rounded-full bg-info transition-[width] duration-300" style={{ width: `${progress}%` }} />
        ) : (
          <div className="progress-indeterminate h-full w-1/3 rounded-full bg-info" />
        )}
      </div>
      <div className="mt-1.5 text-xs text-fg-muted">{known ? `${progress}%` : 'Connecting…'}</div>
    </div>
  );
}

const RESETTABLE_DOWNLOAD_STATUSES = new Set(['checking', 'searching', 'queued', 'paused', 'downloading', 'repairing', 'unpacking', 'moving', 'stalled', 'importing', 'waiting_encode']);

function ResumeEncodeButton({ waitNote, actionPending, encodeActionPending, onJobAction }) {
  if (waitNote?.resumeJobId == null || !onJobAction) return null;
  return (
    <Btn
      size="sm"
      variant="success"
      disabled={Boolean(actionPending) || Boolean(encodeActionPending)}
      title="Resume the paused encode this download is waiting on"
      onClick={() => onJobAction('start', waitNote.resumeJobId)}
    >
      {encodeActionPending === 'start' ? 'Working…' : 'Resume Encode'}
    </Btn>
  );
}

// An encode that is running because the download search found nothing.
export function isEncodingAfterNoDownload(job, activeDj) {
  return activeDj?.status === 'waiting_encode'
    && ['queued', 'starting', 'preflight', 'running', 'paused'].includes(job?.status);
}

export const NO_DOWNLOAD_ENCODE_NOTE = 'No download found. Encoding this file instead.';
const STOP_AND_SEARCH_TITLE = 'Stops this encode and searches the indexers for a download';

function ResetSearchButton({ dj, actionPending, onCancel }) {
  // For a row already handed to the encoder, re-searching is a secondary
  // option, not the main action, so don't style it as a destructive primary.
  const handedToEncoder = dj.status === 'waiting_encode';
  return (
    <Btn
      size="sm"
      variant={handedToEncoder ? 'secondary' : 'danger'}
      disabled={Boolean(actionPending)}
      title={handedToEncoder
        ? 'Discard the encode fallback and search indexers for a new release'
        : 'Cancel this download attempt and search indexers again'}
      onClick={() => onCancel(dj.id)}
    >
      {actionPending === 'remove_reset' ? 'Working…' : handedToEncoder ? 'Search Again' : 'Reset Search'}
    </Btn>
  );
}

export function describeWaitingEncode(dj, jobsById, jobsBySource, workerStatus) {
  if (dj.status !== 'waiting_encode') return null;
  const linked = (dj.encode_job_id != null ? jobsById.get(dj.encode_job_id) : null)
    ?? jobsBySource.get(dj.source_file_path);
  if (!linked) {
    return { tone: 'warn', text: 'No encode job found. Automatic repair re-queues it within a minute.' };
  }
  const status = String(linked.status || '').toLowerCase();
  const holdReason = workerStatus?.hold_reasons?.[String(linked.id)];
  if (status === 'queued') {
    if (holdReason) return { tone: 'warn', text: `Encode #${linked.id} on hold: ${holdReason}` };
    if (workerStatus?.queue_paused) return { tone: 'warn', text: `Encode #${linked.id} queued. New jobs are paused.` };
    if (workerStatus && !workerStatus.workers_allowed) return { tone: 'warn', text: `Encode #${linked.id} queued. Optimizer is disabled.` };
    const activeCount = workerStatus?.active_job_ids?.length ?? 0;
    return { tone: 'info', text: activeCount > 0
      ? `Encode #${linked.id} queued; waiting for a free worker (${activeCount} busy).`
      : `Encode #${linked.id} queued; starting shortly.` };
  }
  if (['starting', 'preflight'].includes(status)) return { tone: 'info', text: `Encode #${linked.id} is starting…` };
  if (status === 'paused_schedule') return { tone: 'warn', text: `Encode #${linked.id} is paused by the library schedule; it resumes when the window opens.` };
  // The queue hides the paused encode row behind this one, so offer the
  // resume here; otherwise the row is a dead end.
  if (status === 'paused') return { tone: 'warn', text: `Encode #${linked.id} is paused.`, resumeJobId: linked.id };
  if (TERMINAL_STATUSES.has(status)) return { tone: 'warn', text: `Encode #${linked.id} ended (${status}). This row closes automatically.` };
  return { tone: 'info', text: `Encode #${linked.id}: ${status.replace(/_/g, ' ')}` };
}

function WorkerStatusBanner({ workerStatus, queuedEncodeCount }) {
  if (!workerStatus) return null;
  const messages = [];
  if (!workerStatus.manager_alive) {
    messages.push({ tone: 'error', text: 'The encode worker is not running. Queued encodes cannot start. Restart Optimizarr and check the logs.' });
  }
  if (workerStatus.last_error && workerStatus.last_error_at) {
    const ageMs = Date.now() - Date.parse(workerStatus.last_error_at);
    if (Number.isFinite(ageMs) && ageMs < 10 * 60 * 1000) {
      messages.push({ tone: 'warn', text: `Worker error ${Math.max(1, Math.round(ageMs / 60000))} min ago: ${workerStatus.last_error}` });
    }
  }
  if (workerStatus.low_disk) {
    messages.push({ tone: 'warn', text: 'Cache disk space is low; new encodes are paused until space is freed.' });
  }
  if (workerStatus.last_tick_at) {
    const tickAge = Date.now() - Date.parse(workerStatus.last_tick_at);
    if (workerStatus.manager_alive && Number.isFinite(tickAge) && tickAge > 2 * 60 * 1000) {
      messages.push({ tone: 'warn', text: `The worker hasn't checked the queue for ${Math.round(tickAge / 60000)} min. It may be blocked on a slow disk or network call.` });
    }
  }
  const heldCount = Object.keys(workerStatus.hold_reasons ?? {}).length;
  const activeCount = workerStatus.active_job_ids?.length ?? 0;
  const summary = `${activeCount} encoding · ${queuedEncodeCount} queued${heldCount ? ` · ${heldCount} on hold` : ''}`;
  const toneClass = {
    error: 'border-danger-line bg-danger-soft text-danger',
    warn: 'border-warning-line bg-warning-soft text-warning',
  };
  return (
    <div role="status" aria-live="polite" className="mt-3 space-y-1.5">
      <p className="text-xs text-fg-muted">Worker: {summary}</p>
      {messages.map((message) => (
        <p key={message.text} className={`rounded-lg border px-3 py-1.5 text-xs ${toneClass[message.tone]}`}>{message.text}</p>
      ))}
    </div>
  );
}

const QueueDownloadCard = memo(function QueueDownloadCard({ dj, libName, actionPending, encodeActionPending, nowMs, waitNote, onCancel, onRetry, onDelete, onReview, onJobAction }) {
  const { year } = extractTitleYear(dj.source_file_path);
  const title = getDisplayTitle(dj.source_file_path);
  const elapsedStart = dj.download_started_at ?? dj.created_at;
  const elapsedSeconds = getElapsedSeconds(elapsedStart, nowMs);
  const elapsedLabel = formatElapsed(elapsedSeconds);
  const showEta = ['checking', 'searching', 'downloading', 'repairing', 'unpacking', 'moving', 'importing'].includes(dj.status);
  const showElapsed = shouldShowDownloadElapsed(dj.status);
  const etaLabel = formatEta(getDownloadEtaSeconds(dj, nowMs)) ?? '—';
  const speedLabel = formatDownloadSpeed(dj.download_speed_bps);
  const retryLabel = formatDownloadRetry(dj);
  const clientLabel = formatDownloadClient(dj.client_type);
  const indexerLabel = dj.indexer_name || (dj.indexer_id != null ? `Indexer #${dj.indexer_id}` : null);
  const statusLabel = dj.status === 'searching' && retryLabel ? 'retrying' : dj.status.replace(/_/g, ' ');
  return (
    <div className="rounded-panel border border-line bg-sunken p-3.5">
      <div className="mb-2 flex items-center justify-between">
        <span className="rounded-full border border-line bg-panel px-2 py-0.5 text-label font-semibold uppercase tracking-wide text-fg-muted">Download</span>
        <span className="rounded-full border border-line bg-panel px-2 py-0.5 text-label text-fg-muted">ID {dj.id}</span>
      </div>
      <div className="flex items-start justify-between gap-2">
        <p className="min-w-0 truncate text-sm font-semibold leading-5 text-fg" title={dj.source_file_path}>{title || 'Unknown Title'}</p>
        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-label font-medium capitalize ${dj.status === 'importing' ? 'border-info-line bg-info-soft text-info' : ['checking', 'searching'].includes(dj.status) ? 'border-info-line bg-info-soft text-info' : ['queued', 'paused'].includes(dj.status) ? 'border-warning-line bg-warning-soft text-warning' : dj.status === 'downloading' ? 'border-accent-line bg-accent-soft text-accent' : dj.status === 'repairing' ? 'border-success-line bg-success-soft text-success' : dj.status === 'unpacking' ? 'border-success-line bg-success-soft text-success' : dj.status === 'moving' ? 'border-info-line bg-info-soft text-info' : dj.status === 'stalled' ? 'border-warning-line bg-warning-soft text-warning' : dj.status === 'waiting_encode' ? 'border-info-line bg-info-soft text-info' : 'border-line bg-raised text-fg-secondary'}`}>
          {statusLabel}
        </span>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span>{year ?? '—'}</span>
        <span>{libName}</span>
      </div>
      <div className="mt-2.5 flex min-h-11 flex-wrap content-start items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        {showEta && <span>ETA: {etaLabel}</span>}
        {dj.status === 'queued' && <span>Elapsed: waiting</span>}
        {dj.status === 'paused' && <span>Elapsed: paused</span>}
        {showElapsed && <span>Elapsed: {elapsedLabel}</span>}
        {speedLabel && <span>Speed: {speedLabel}</span>}
        {retryLabel && <span>{retryLabel}</span>}
        {clientLabel && <span>Client: {clientLabel}</span>}
        {indexerLabel && <span>Indexer: {indexerLabel}</span>}
      </div>
      {['paused', 'downloading', 'repairing', 'unpacking', 'moving'].includes(dj.status) && (
        <div className="mt-2">
          <DownloadProgress job={dj} />
        </div>
      )}
      {waitNote && <p className={`mt-2.5 text-xs ${waitNote.tone === 'warn' ? 'text-warning' : 'text-info'}`}>{waitNote.text}</p>}
      {dj.error_message && <p className="mt-2.5 text-xs text-danger">{dj.error_message}</p>}
      {dj.status === 'needs_review' && <DownloadReviewActions dj={dj} actionPending={actionPending} onReview={onReview} />}
      <MobileActionMenu>
        <ResumeEncodeButton waitNote={waitNote} actionPending={actionPending} encodeActionPending={encodeActionPending} onJobAction={onJobAction} />
        {RESETTABLE_DOWNLOAD_STATUSES.has(dj.status) && (
          <ResetSearchButton dj={dj} actionPending={actionPending} onCancel={onCancel} />
        )}
        {['failed', 'timed_out', 'stalled'].includes(dj.status) && (
          <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onRetry(dj.id)}>
            {actionPending === 'retry' ? 'Working…' : (dj.manual_search ? 'Search again' : 'Retry Search')}
          </Btn>
        )}
        {dj.status !== 'needs_review' && (
        <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onDelete(dj.id)}>
          {actionPending === 'delete' ? 'Working…' : 'Delete'}
        </Btn>
        )}
      </MobileActionMenu>
    </div>
  );
});

const QueueEncodeCard = memo(function QueueEncodeCard({ job, libName, actionPending, activeDj, downloadEnabled, holdReason, onJobAction }) {
  const progress = progressFromJob(job);
  const isRunning = job.status === 'running';
  const eta = formatEta(job.eta_seconds);
  const { year } = extractTitleYear(job.source_path);
  const title = getDisplayTitle(job.source_path);
  const djIsActive = activeDj && ['checking', 'searching', 'queued', 'paused', 'downloading', 'repairing', 'unpacking', 'moving', 'importing'].includes(activeDj.status);
  const activeDownloadProgress = hasObservedDownloadProgress(activeDj) ? `${activeDj.progress_percent}%` : 'Connecting…';
  const fallbackEncode = isEncodingAfterNoDownload(job, activeDj);
  const queueWaitingForRoute = downloadEnabled
    && !djIsActive
    && !fallbackEncode
    && (
      ['queued', 'pending', 'created', 'starting', 'preflight'].includes(job.status)
      || (job.status === 'paused' && progress === 0)
    );
  const jobModeLabel = downloadEnabled ? 'Auto' : 'Encode';
  const jobStatusLabel = queueWaitingForRoute ? 'awaiting download route' : job.status;
  return (
    <div className="rounded-panel border border-line bg-sunken p-3.5">
      <div className="mb-2 flex items-center justify-between">
        <span className={`rounded-full border bg-panel px-2 py-0.5 text-label font-semibold uppercase tracking-wide ${downloadEnabled ? 'border-accent-line text-accent' : 'border-line text-fg-muted'}`}>{jobModeLabel}</span>
        <span className="rounded-full border border-line bg-panel px-2 py-0.5 text-label text-fg-muted">ID {job.id}</span>
      </div>
      <div className="flex items-start justify-between gap-2">
        <p className="min-w-0 truncate text-sm font-semibold leading-5 text-fg" title={job.source_path}>{title || 'Unknown Title'}</p>
        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-label font-medium ${queueWaitingForRoute ? 'border-info-line bg-info-soft text-info' : job.status === 'running' ? 'border-accent-line bg-accent-soft text-accent' : job.status === 'failed' ? 'border-danger-line bg-danger-soft text-danger' : job.status === 'paused' ? 'border-warning-line bg-warning-soft text-warning' : 'border-line bg-raised text-fg-secondary'}`}>{jobStatusLabel}</span>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span>{year ?? '—'}</span>
        <span>{libName}</span>
      </div>
      {fallbackEncode && <p className="mt-1.5 text-xs text-info">{NO_DOWNLOAD_ENCODE_NOTE}</p>}
      {holdReason && job.status === 'queued' && <p className="mt-1.5 text-xs text-warning">On hold: {holdReason}</p>}
      <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span>{formatResolution(job.source_resolution)} · {formatHdrIndicator(job.source_is_hdr)}</span>
        {job.encoder_used && <span>{job.encoder_used}{job.hwaccel_used ? ' (HW)' : ''}</span>}
        {isRunning && job.fps != null && <span>{job.fps.toFixed(1)} fps</span>}
        {isRunning && eta && <span>{eta}</span>}
      </div>
      {job.status === 'failed' && job.error_message && <p className="mt-2.5 text-xs text-danger">{formatJobError(job.error_message)}</p>}
      {queueWaitingForRoute && <p className="mt-2.5 text-xs text-info">Auto-routing: download first, encode fallback.</p>}
      {djIsActive && activeDj.status === 'searching' && <p className="mt-2.5 text-xs text-info">Searching…</p>}
      {djIsActive && activeDj.status === 'queued' && <p className="mt-2.5 text-xs text-warning">Queued in client</p>}
      {djIsActive && activeDj.status === 'paused' && <p className="mt-2.5 text-xs text-warning">Paused in client</p>}
      {djIsActive && activeDj.status === 'downloading' && (
        <p className="mt-2.5 text-xs text-info">
          Downloading {activeDownloadProgress}
          {formatDownloadSpeed(activeDj.download_speed_bps) ? ` • ${formatDownloadSpeed(activeDj.download_speed_bps)}` : ''}
          {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
          {activeDj.indexer_name ? ` • ${activeDj.indexer_name}` : ''}
        </p>
      )}
      {djIsActive && activeDj.status === 'moving' && (
        <p className="mt-2.5 text-xs text-info">
          Moving {activeDownloadProgress}
          {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
        </p>
      )}
      {djIsActive && activeDj.status === 'repairing' && (
        <p className="mt-2.5 text-xs text-success">
          Repairing {activeDownloadProgress}
          {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
        </p>
      )}
      {djIsActive && activeDj.status === 'unpacking' && (
        <p className="mt-2.5 text-xs text-success">
          Unpacking {activeDownloadProgress}
          {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
        </p>
      )}
      {djIsActive && activeDj.status === 'importing' && <p className="mt-2.5 text-xs text-info">Importing…</p>}
      <div className="mt-2.5">
        <div className="h-1.5 w-full rounded-full bg-track">
          <div className="h-full rounded-full bg-accent transition-all duration-500" style={{ width: `${progress}%` }} />
        </div>
        <div className="mt-1 text-xs text-fg-muted">{progress}%</div>
      </div>
      <MobileActionMenu>
        {job.status === 'running' && <Btn size="sm" variant="warning" disabled={Boolean(actionPending)} onClick={() => onJobAction('pause', job.id)}>{actionPending === 'pause' ? 'Working…' : 'Pause Encode'}</Btn>}
        {job.status === 'paused' && progress > 0 && <Btn size="sm" variant="success" disabled={Boolean(actionPending)} onClick={() => onJobAction('start', job.id)}>{actionPending === 'start' ? 'Working…' : 'Resume Now'}</Btn>}
        {(job.status === 'queued' || (job.status === 'paused' && progress === 0)) && !downloadEnabled && <Btn size="sm" variant="success" disabled={Boolean(actionPending)} onClick={() => onJobAction('start', job.id)}>{actionPending === 'start' ? 'Working…' : 'Start Now'}</Btn>}
        {job.status === 'interrupted' && <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onJobAction('requeue', job.id)}>{actionPending === 'requeue' ? 'Working…' : 'Requeue'}</Btn>}
        {(ACTIVE_STATUSES.has(job.status) || (job.status === 'paused' && progress > 0)) && (
          <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} title={downloadEnabled ? STOP_AND_SEARCH_TITLE : undefined} onClick={() => onJobAction('discard', job.id)}>
            {actionPending === 'discard' ? 'Working…' : (downloadEnabled ? 'Stop and search again' : 'Restart From Beginning')}
          </Btn>
        )}
        {['queued', 'starting', 'running', 'paused', 'preflight'].includes(job.status) && (
          <Btn size="sm" variant="danger" disabled={Boolean(actionPending)} onClick={() => onJobAction('abort', job.id)}>
            {actionPending === 'abort' ? 'Working…' : 'Abort'}
          </Btn>
        )}
      </MobileActionMenu>
    </div>
  );
});

const QueueDownloadRow = memo(function QueueDownloadRow({ dj, libName, actionPending, encodeActionPending, nowMs, waitNote, onCancel, onRetry, onDelete, onReview, onJobAction }) {
  const [reviewOpen, setReviewOpen] = useState(false);
  const { year } = extractTitleYear(dj.source_file_path);
  const title = getDisplayTitle(dj.source_file_path);
  const statusColor =
    ['queued', 'paused'].includes(dj.status) ? 'text-warning' :
    dj.status === 'downloading' ? 'text-accent' :
    dj.status === 'repairing' ? 'text-success' :
    dj.status === 'unpacking' ? 'text-success' :
    dj.status === 'moving' ? 'text-info' :
    dj.status === 'importing' ? 'text-info' :
    dj.status === 'needs_review' ? 'text-warning' :
    ['checking', 'searching'].includes(dj.status) ? 'text-info' :
    dj.status === 'stalled' ? 'text-warning' :
    dj.status === 'waiting_encode' ? 'text-info' :
    'text-fg-muted';
  const elapsedStart = dj.download_started_at ?? dj.created_at;
  const elapsedSeconds = getElapsedSeconds(elapsedStart, nowMs);
  const elapsedLabel = formatElapsed(elapsedSeconds);
  const showEta = ['checking', 'searching', 'downloading', 'repairing', 'unpacking', 'moving', 'importing'].includes(dj.status);
  const showElapsed = shouldShowDownloadElapsed(dj.status);
  const etaLabel = formatEta(getDownloadEtaSeconds(dj, nowMs)) ?? '—';
  const speedLabel = formatDownloadSpeed(dj.download_speed_bps);
  const retryLabel = formatDownloadRetry(dj);
  const clientLabel = formatDownloadClient(dj.client_type);
  const indexerLabel = dj.indexer_name || (dj.indexer_id != null ? `Indexer #${dj.indexer_id}` : null);
  const statusLabel = dj.status === 'searching' && retryLabel ? 'retrying' : dj.status.replace(/_/g, ' ');
  const downloadMetaParts = [
    clientLabel,
    indexerLabel,
    showElapsed ? `Elapsed: ${elapsedLabel}` : null,
    dj.status === 'queued' ? 'Waiting in client queue' : null,
    dj.status === 'paused' ? 'Paused in client' : null,
  ].filter(Boolean);
  return (
    <tr className="h-28 transition-colors duration-100 odd:bg-sunken/50 hover:bg-raised/50">
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">{dj.id}</td>
      <td className="max-w-[180px] truncate px-4 py-2.5 align-top text-sm text-fg" title={dj.source_file_path}>{title}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{year ?? '—'}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{libName}</td>
      <td className="px-4 py-2.5 align-top text-sm">
        <div className="min-h-18">
        <div className="flex items-center gap-1.5">
          {['checking', 'searching'].includes(dj.status) && <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />}
          {dj.status === 'repairing' && <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-success" />}
          {dj.status === 'unpacking' && <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-success" />}
          {dj.status === 'moving' && <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />}
          {dj.status === 'importing' && <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />}
          <span className={`rounded-full border px-2 py-0.5 text-xs font-medium capitalize ${statusColor === 'text-info' ? 'border-info-line bg-info-soft text-info' : statusColor === 'text-info' ? 'border-info-line bg-info-soft text-info' : statusColor === 'text-success' ? 'border-success-line bg-success-soft text-success' : statusColor === 'text-success' ? 'border-success-line bg-success-soft text-success' : statusColor === 'text-info' ? 'border-info-line bg-info-soft text-info' : statusColor === 'text-accent' ? 'border-accent-line bg-accent-soft text-accent' : statusColor === 'text-warning' ? 'border-warning-line bg-warning-soft text-warning' : statusColor === 'text-info' ? 'border-info-line bg-info-soft text-info' : 'border-line bg-raised text-fg-secondary'}`}>{statusLabel}</span>
        </div>
        {showEta && <p className="mt-0.5 text-xs text-fg-muted">ETA: {etaLabel}</p>}
        {speedLabel && <p className="mt-0.5 text-xs text-fg-muted">Speed: {speedLabel}</p>}
        {retryLabel && <p className="mt-0.5 text-xs text-warning">{retryLabel}</p>}
        {downloadMetaParts.length > 0 && (
          <p className="mt-0.5 text-xs text-fg-muted" title={elapsedSeconds == null ? undefined : `${elapsedSeconds}s elapsed`}>
            {downloadMetaParts.join(' · ')}
          </p>
        )}
        {waitNote && <p className={`mt-0.5 text-xs ${waitNote.tone === 'warn' ? 'text-warning' : 'text-info'}`}>{waitNote.text}</p>}
        {dj.error_message && <p className="mt-0.5 text-xs text-danger">{dj.error_message}</p>}
        </div>
      </td>
      <td className="hidden max-w-[180px] truncate px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell" title={dj.search_query}>
        {dj.status === 'searching' && !dj.search_query ? <span className="italic text-fg-muted">Building query…</span> : (dj.search_query ?? '—')}
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">—</td>
      <td className="px-4 py-2.5 align-top">
        {['paused', 'downloading', 'repairing', 'unpacking', 'moving'].includes(dj.status) ? (
          <DownloadProgress job={dj} compact />
        ) : <span className="text-xs text-fg-muted">—</span>}
      </td>
      <td className="px-4 py-2.5 align-top">
        <div className="flex flex-wrap gap-1.5">
          {dj.status === 'needs_review' && (
            <Btn size="sm" variant="warning" disabled={Boolean(actionPending)} onClick={() => setReviewOpen(true)}>
              Review Match
            </Btn>
          )}
          <ResumeEncodeButton waitNote={waitNote} actionPending={actionPending} encodeActionPending={encodeActionPending} onJobAction={onJobAction} />
          {RESETTABLE_DOWNLOAD_STATUSES.has(dj.status) && (
            <ResetSearchButton dj={dj} actionPending={actionPending} onCancel={onCancel} />
          )}
          {['failed', 'timed_out', 'stalled'].includes(dj.status) && (
            <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onRetry(dj.id)}>
              {actionPending === 'retry' ? 'Working…' : (dj.manual_search ? 'Search again' : 'Retry Search')}
            </Btn>
          )}
          {dj.status !== 'needs_review' && (
          <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onDelete(dj.id)}>
            {actionPending === 'delete' ? 'Working…' : 'Delete'}
          </Btn>
          )}
        </div>
        <Modal open={reviewOpen} title={`Review download match: ${title}`} onClose={() => setReviewOpen(false)}>
          <DownloadReviewActions
            dj={dj}
            actionPending={actionPending}
            onReview={(...args) => {
              setReviewOpen(false);
              onReview(...args);
            }}
          />
        </Modal>
      </td>
    </tr>
  );
});

const QueueEncodeRow = memo(function QueueEncodeRow({ job, libName, actionPending, activeDj, downloadEnabled, holdReason, onJobAction }) {
  const progress = progressFromJob(job);
  const isRunning = job.status === 'running';
  const eta = formatEta(job.eta_seconds);
  const { year } = extractTitleYear(job.source_path);
  const title = getDisplayTitle(job.source_path);
  const djIsActive = activeDj && ['checking', 'searching', 'queued', 'paused', 'downloading', 'repairing', 'unpacking', 'moving', 'importing'].includes(activeDj.status);
  const activeDownloadProgress = hasObservedDownloadProgress(activeDj) ? `${activeDj.progress_percent}%` : 'Connecting…';
  const fallbackEncode = isEncodingAfterNoDownload(job, activeDj);
  const queueWaitingForRoute = downloadEnabled
    && !djIsActive
    && !fallbackEncode
    && (
      ['queued', 'pending', 'created', 'starting', 'preflight'].includes(job.status)
      || (job.status === 'paused' && progress === 0)
    );
  const jobStatusLabel = queueWaitingForRoute ? 'awaiting download route' : job.status;
  return (
    <tr className="h-28 transition-colors duration-100 odd:bg-sunken/50 hover:bg-raised/50">
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">{job.id}</td>
      <td className="max-w-[180px] truncate px-4 py-2.5 align-top text-sm text-fg" title={job.source_path}>{title}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{year ?? '—'}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{libName}</td>
      <td className="px-4 py-3 text-sm capitalize">
        <span className={`rounded-full border px-2 py-0.5 text-xs font-medium ${queueWaitingForRoute ? 'border-info-line bg-info-soft text-info' : job.status === 'running' ? 'border-accent-line bg-accent-soft text-accent' : job.status === 'failed' ? 'border-danger-line bg-danger-soft text-danger' : job.status === 'paused' ? 'border-warning-line bg-warning-soft text-warning' : 'border-line bg-raised text-fg-secondary'}`}>{jobStatusLabel}</span>
        {queueWaitingForRoute && (
          <p className="mt-0.5 text-xs text-info">Auto-routing: download first, encode fallback.</p>
        )}
        {fallbackEncode && (
          <p className="mt-0.5 text-xs normal-case text-info">{NO_DOWNLOAD_ENCODE_NOTE}</p>
        )}
        {holdReason && job.status === 'queued' && (
          <p className="mt-0.5 text-xs normal-case text-warning">On hold: {holdReason}</p>
        )}
        {job.status === 'failed' && job.error_message && (
          <p className="mt-0.5 text-xs normal-case text-danger">{formatJobError(job.error_message)}</p>
        )}
        {djIsActive && activeDj.status === 'searching' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-info">
            <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />
            Searching…
          </p>
        )}
        {djIsActive && activeDj.status === 'queued' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-warning">
            <span className="inline-block h-1.5 w-1.5 rounded-full bg-warning" />
            Queued in client
          </p>
        )}
        {djIsActive && activeDj.status === 'paused' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-warning">
            <span className="inline-block h-1.5 w-1.5 rounded-full bg-warning" />
            Paused in client
          </p>
        )}
        {djIsActive && activeDj.status === 'downloading' && (
          <p className="mt-0.5 text-xs text-info">
            ↓ Downloading {activeDownloadProgress}
            {formatDownloadSpeed(activeDj.download_speed_bps) ? ` • ${formatDownloadSpeed(activeDj.download_speed_bps)}` : ''}
            {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
            {activeDj.indexer_name ? ` • ${activeDj.indexer_name}` : ''}
          </p>
        )}
        {djIsActive && activeDj.status === 'moving' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-info">
            <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />
            Moving {activeDownloadProgress}
            {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
          </p>
        )}
        {djIsActive && activeDj.status === 'repairing' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-success">
            <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-success" />
            Repairing {activeDownloadProgress}
            {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
          </p>
        )}
        {djIsActive && activeDj.status === 'unpacking' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-success">
            <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-success" />
            Unpacking {activeDownloadProgress}
            {formatDownloadClient(activeDj.client_type) ? ` • ${formatDownloadClient(activeDj.client_type)}` : ''}
          </p>
        )}
        {djIsActive && activeDj.status === 'importing' && (
          <p className="mt-0.5 flex items-center gap-1 text-xs text-info">
            <span className="inline-block h-1.5 w-1.5 animate-pulse rounded-full bg-info" />
            Importing…
          </p>
        )}
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">
        <span>{formatResolution(job.source_resolution)}</span>
        <span className="mx-1.5 text-fg-muted">·</span>
        <span>{formatHdrIndicator(job.source_is_hdr)}</span>
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">
        {job.encoder_used ? (
          <>
            <span className={job.hwaccel_used ? 'font-medium text-accent' : ''}>{job.encoder_used}</span>
            {job.hwaccel_used && (
              <span className="ml-1.5 rounded-sm bg-accent-soft px-1.5 py-0.5 text-accent">HW</span>
            )}
          </>
        ) : (
          <span className="text-fg-muted">—</span>
        )}
      </td>
      <td className="px-4 py-2.5 align-top">
        <div className="h-1.5 w-24 rounded-full bg-track md:w-32">
          <div
            className="h-full rounded-full bg-accent transition-all duration-500"
            style={{ width: `${progress}%` }}
          />
        </div>
        <div className="mt-1.5 flex items-center gap-2 text-xs text-fg-muted">
          <span>{progress}%</span>
          {isRunning && job.fps != null && <span>{job.fps.toFixed(1)} fps</span>}
          {isRunning && eta && <span>{eta}</span>}
        </div>
        {/* The Source and Encoder columns only appear on very wide screens;
            repeat them here so they are never hidden entirely. */}
        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-fg-muted 2xl:hidden">
          <span>{formatResolution(job.source_resolution)} · {formatHdrIndicator(job.source_is_hdr)}</span>
          {job.encoder_used && (
            <span className={job.hwaccel_used ? 'font-medium text-accent' : 'text-fg-muted'}>
              {job.encoder_used}{job.hwaccel_used ? ' (HW)' : ' (software)'}
            </span>
          )}
        </div>
      </td>
      <td className="px-4 py-2.5 align-top">
        <div className="flex flex-wrap gap-1.5">
          {job.status === 'running' && <Btn size="sm" variant="warning" disabled={Boolean(actionPending)} onClick={() => onJobAction('pause', job.id)}>{actionPending === 'pause' ? 'Working…' : 'Pause Encode'}</Btn>}
          {job.status === 'paused' && progress > 0 && <Btn size="sm" variant="success" disabled={Boolean(actionPending)} onClick={() => onJobAction('start', job.id)}>{actionPending === 'start' ? 'Working…' : 'Resume Now'}</Btn>}
          {(job.status === 'queued' || (job.status === 'paused' && progress === 0)) && !downloadEnabled && <Btn size="sm" variant="success" disabled={Boolean(actionPending)} onClick={() => onJobAction('start', job.id)}>{actionPending === 'start' ? 'Working…' : 'Start Now'}</Btn>}
          {job.status === 'interrupted' && <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onJobAction('requeue', job.id)}>{actionPending === 'requeue' ? 'Working…' : 'Requeue'}</Btn>}
          {(ACTIVE_STATUSES.has(job.status) || (job.status === 'paused' && progress > 0)) && (
            <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} title={downloadEnabled ? STOP_AND_SEARCH_TITLE : undefined} onClick={() => onJobAction('discard', job.id)}>
              {actionPending === 'discard' ? 'Working…' : (downloadEnabled ? 'Stop and search again' : 'Restart From Beginning')}
            </Btn>
          )}
          {['queued', 'starting', 'running', 'paused', 'preflight'].includes(job.status) && (
            <Btn size="sm" variant="danger" disabled={Boolean(actionPending)} onClick={() => onJobAction('abort', job.id)}>
              {actionPending === 'abort' ? 'Working…' : 'Abort'}
            </Btn>
          )}
        </div>
      </td>
    </tr>
  );
});

// ── History rows ─────────────────────────────────────────────────────────────

// Shown when the user stopped an encode to search and the search found
// nothing: the file is neither downloading nor encoding until they choose.
export function EncodeStoppedButton({ dj, actionPending, onEncode }) {
  if (!dj.manual_search || !['failed', 'timed_out'].includes(dj.status) || !onEncode) return null;
  return (
    <Btn
      size="sm"
      variant="success"
      disabled={Boolean(actionPending)}
      title="Encode this file as it is, without searching again"
      onClick={() => onEncode(dj.id)}
    >
      {actionPending === 'encode' ? 'Working…' : 'Encode'}
    </Btn>
  );
}

const HistoryDownloadCard = memo(function HistoryDownloadCard({ dj, libName, actionPending, onRetry, onEncode, onDelete, onDeleteFile }) {
  const { year } = extractTitleYear(dj.source_file_path);
  const title = getDisplayTitle(dj.source_file_path);
  const completedDate = formatHistoryCompletedAt(dj.completed_at);
  return (
    <div className="rounded-panel border border-line bg-sunken p-3.5">
      <div className="mb-2 flex items-center justify-between">
        <HistoryTypeBadge type="download" clientType={dj.client_type} />
        <span className="rounded-full border border-line bg-panel px-2 py-0.5 text-label text-fg-muted">ID {dj.id}</span>
      </div>
      <div className="flex items-start justify-between gap-2">
        <p className="min-w-0 truncate text-sm font-semibold leading-5 text-fg" title={dj.source_file_path}>{title || 'Unknown Title'}</p>
        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-label font-medium capitalize ${dj.status === 'complete' ? 'border-success-line bg-success-soft text-success' : dj.status === 'failed' || dj.status === 'timed_out' ? 'border-danger-line bg-danger-soft text-danger' : 'border-line bg-raised text-fg-secondary'}`}>{dj.status.replace(/_/g, ' ')}</span>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span>{year ?? '—'}</span>
        <span>{libName}</span>
      </div>
      <p className="mt-2.5 text-xs text-fg-muted">{completedDate}</p>
      {dj.error_message && <p className="mt-2.5 text-xs text-danger">{dj.error_message}</p>}
      <MobileActionMenu>
        {dj.status === 'complete' && dj.imported_file_path && (
          <>
            <Btn size="sm" variant="danger" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, false)}>
              {actionPending === 'delete_file' ? 'Deleting…' : 'Delete File'}
            </Btn>
            <Btn size="sm" variant="warning" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, true)}>
              {actionPending === 'delete_retry' ? 'Working…' : 'Delete & Retry'}
            </Btn>
          </>
        )}
        {dj.status === 'file_deleted' && (
          <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, true)}>
            {actionPending === 'delete_retry' ? 'Working…' : 'Retry Search'}
          </Btn>
        )}
        {['failed', 'timed_out', 'stalled'].includes(dj.status) && (
          <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onRetry(dj.id)}>
            {actionPending === 'retry' ? 'Working…' : (dj.manual_search ? 'Search again' : 'Retry Search')}
          </Btn>
        )}
        <EncodeStoppedButton dj={dj} actionPending={actionPending} onEncode={onEncode} />
        <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onDelete(dj.id)}>
          {actionPending === 'delete' ? 'Working…' : 'Remove'}
        </Btn>
      </MobileActionMenu>
    </div>
  );
});

const HistoryEncodeCard = memo(function HistoryEncodeCard({ job, libName, actionPending, downloadEnabled, hasFallback, onJobAction }) {
  const { year } = extractTitleYear(job.source_path);
  const title = getDisplayTitle(job.source_path);
  const completedDate = formatHistoryCompletedAt(job.completed_at);
  const encodeDuration = formatElapsed(job.encode_duration_seconds);
  return (
    <div className="rounded-panel border border-line bg-sunken p-3.5">
      <div className="mb-2 flex items-center justify-between">
        <HistoryTypeBadge
          type="encode"
          encoderUsed={job.encoder_used}
          hwaccelUsed={job.hwaccel_used}
        />
        <span className="rounded-full border border-line bg-panel px-2 py-0.5 text-label text-fg-muted">ID {job.id}</span>
      </div>
      <div className="flex items-start justify-between gap-2">
        <p className="min-w-0 truncate text-sm font-semibold leading-5 text-fg" title={job.source_path}>{title || 'Unknown Title'}</p>
        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-label font-medium ${job.status === 'complete' ? 'border-success-line bg-success-soft text-success' : job.status === 'failed' ? 'border-danger-line bg-danger-soft text-danger' : 'border-line bg-raised text-fg-secondary'}`}>{job.status}</span>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        <span>{year ?? '—'}</span>
        <span>{libName}</span>
      </div>
      <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-fg-muted">
        {hasFallback && <FallbackIndicator />}
        <span>{formatResolution(job.source_resolution)} · {formatHdrIndicator(job.source_is_hdr)}</span>
        {job.encoder_used && <span>{job.encoder_used}{job.hwaccel_used ? ' (HW)' : ''}</span>}
        <span>Encode: {encodeDuration}</span>
      </div>
      <p className="mt-2.5 text-xs text-fg-muted">{completedDate}</p>
      {['failed', 'skipped'].includes(job.status) && job.error_message && (
        <p className={`mt-2.5 text-xs ${job.status === 'failed' ? 'text-danger' : 'text-fg-muted'}`}>{formatJobError(job.error_message)}</p>
      )}
      <MobileActionMenu>
        {['failed', 'cancelled'].includes(job.status) && (
          <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onJobAction('retry', job.id)}>
            {actionPending === 'retry' ? 'Working…' : (downloadEnabled ? 'Search Again' : 'Retry Encode')}
          </Btn>
        )}
        <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onJobAction('remove', job.id)}>
          {actionPending === 'remove' ? 'Working…' : 'Remove'}
        </Btn>
      </MobileActionMenu>
    </div>
  );
});

const HistoryDownloadRow = memo(function HistoryDownloadRow({ dj, libName, actionPending, onRetry, onEncode, onDelete, onDeleteFile }) {
  const { year } = extractTitleYear(dj.source_file_path);
  const title = getDisplayTitle(dj.source_file_path);
  const completedDate = formatHistoryCompletedAt(dj.completed_at);
  return (
    <tr className="transition-colors duration-100 odd:bg-sunken/50 hover:bg-raised/50">
      <td className="px-4 py-2.5 align-top text-sm"><HistoryTypeBadge type="download" clientType={dj.client_type} /></td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">{dj.id}</td>
      <td className="max-w-[180px] truncate px-4 py-2.5 align-top text-sm text-fg" title={dj.source_file_path}>{title}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{year ?? '—'}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{libName}</td>
      <td className="px-4 py-2.5 align-top text-sm">
        <span className={`rounded-full border px-2 py-0.5 text-xs font-medium capitalize ${dj.status === 'complete' ? 'border-success-line bg-success-soft text-success' : dj.status === 'failed' || dj.status === 'timed_out' ? 'border-danger-line bg-danger-soft text-danger' : 'border-line bg-raised text-fg-secondary'}`}>{dj.status.replace(/_/g, ' ')}</span>
        {dj.error_message && <p className="mt-0.5 text-xs text-danger">{dj.error_message}</p>}
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">—</td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">—</td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">—</td>
      <td className="whitespace-nowrap px-4 py-2.5 align-top text-xs text-fg-muted">{completedDate}</td>
      <td className="px-4 py-2.5 align-top">
        <MobileActionMenu label="Manage">
          {dj.status === 'complete' && dj.imported_file_path && (
            <>
              <Btn size="sm" variant="danger" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, false)}>
                {actionPending === 'delete_file' ? 'Deleting…' : 'Delete File'}
              </Btn>
              <Btn size="sm" variant="warning" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, true)}>
                {actionPending === 'delete_retry' ? 'Working…' : 'Delete & Retry'}
              </Btn>
            </>
          )}
          {dj.status === 'file_deleted' && (
            <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onDeleteFile(dj.id, true)}>
              {actionPending === 'delete_retry' ? 'Working…' : 'Retry Search'}
            </Btn>
          )}
          {['failed', 'timed_out', 'stalled'].includes(dj.status) && (
            <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onRetry(dj.id)}>
              {actionPending === 'retry' ? 'Working…' : (dj.manual_search ? 'Search again' : 'Retry Search')}
            </Btn>
          )}
          <EncodeStoppedButton dj={dj} actionPending={actionPending} onEncode={onEncode} />
          <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onDelete(dj.id)}>
            {actionPending === 'delete' ? 'Working…' : 'Remove'}
          </Btn>
        </MobileActionMenu>
      </td>
    </tr>
  );
});

const HistoryEncodeRow = memo(function HistoryEncodeRow({ job, libName, actionPending, downloadEnabled, hasFallback, onJobAction }) {
  const { year } = extractTitleYear(job.source_path);
  const title = getDisplayTitle(job.source_path);
  const completedDate = formatHistoryCompletedAt(job.completed_at);
  const encodeDuration = formatElapsed(job.encode_duration_seconds);
  return (
    <tr className="transition-colors duration-100 odd:bg-sunken/50 hover:bg-raised/50">
      <td className="px-4 py-2.5 align-top text-sm">
        <HistoryTypeBadge
          type="encode"
          encoderUsed={job.encoder_used}
          hwaccelUsed={job.hwaccel_used}
        />
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">{job.id}</td>
      <td className="max-w-[180px] truncate px-4 py-2.5 align-top text-sm text-fg" title={job.source_path}>{title}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{year ?? '—'}</td>
      <td className="hidden px-4 py-2.5 align-top text-sm text-fg-muted lg:table-cell">{libName}</td>
      <td className="px-4 py-3 text-sm capitalize">
        <span className={`rounded-full border px-2 py-0.5 text-xs font-medium ${job.status === 'complete' ? 'border-success-line bg-success-soft text-success' : job.status === 'failed' ? 'border-danger-line bg-danger-soft text-danger' : 'border-line bg-raised text-fg-secondary'}`}>{job.status}</span>
        {['failed', 'skipped'].includes(job.status) && job.error_message && (
          <p className={`mt-0.5 text-xs normal-case ${job.status === 'failed' ? 'text-danger' : 'text-fg-muted'}`}>{formatJobError(job.error_message)}</p>
        )}
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            {hasFallback && <FallbackIndicator />}
            <span>{formatResolution(job.source_resolution)}</span>
            <span className="mx-1.5 text-fg-muted">·</span>
            <span>{formatHdrIndicator(job.source_is_hdr)}</span>
          </div>
        </div>
      </td>
      <td className="hidden px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">
        {job.encoder_used ? (
          <>
            <span className={job.hwaccel_used ? 'font-medium text-accent' : ''}>{job.encoder_used}</span>
            {job.hwaccel_used && (
              <span className="ml-1.5 rounded-sm bg-accent-soft px-1.5 py-0.5 text-accent">HW</span>
            )}
          </>
        ) : (
          <span className="text-fg-muted">—</span>
        )}
      </td>
      <td className="hidden whitespace-nowrap px-4 py-2.5 align-top text-xs text-fg-muted 2xl:table-cell">{encodeDuration}</td>
      <td className="whitespace-nowrap px-4 py-2.5 align-top text-xs text-fg-muted">{completedDate}</td>
      <td className="whitespace-nowrap px-4 py-2.5 align-top">
        <div className="flex flex-wrap gap-1.5">
          {['failed', 'cancelled'].includes(job.status) && (
            <Btn size="sm" variant="primary" disabled={Boolean(actionPending)} onClick={() => onJobAction('retry', job.id)}>
              {actionPending === 'retry' ? 'Working…' : (downloadEnabled ? 'Search Again' : 'Retry Encode')}
            </Btn>
          )}
          <Btn size="sm" variant="secondary" disabled={Boolean(actionPending)} onClick={() => onJobAction('remove', job.id)}>
            {actionPending === 'remove' ? 'Working…' : 'Remove'}
          </Btn>
        </div>
      </td>
    </tr>
  );
});

// ── Jobs page ────────────────────────────────────────────────────────────────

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
  onJobAction,
  onCancelDownloadJob,
  onRetryDownloadJob,
  onEncodeDownloadJob,
  onReviewDownloadJob,
  onDeleteDownloadJob,
  onDeleteDownloadedFile,
  onCancelAllQueued,
  onClearQueue,
  onAbortAllJobs,
  onQueueAction,
  onPurgeHistory,
  onPersistQueueSort,
}) {
  const [jobsUiPrefs] = useState(loadJobsUiPrefs);
  const [jobsView, setJobsView] = useState(() => (jobsUiPrefs.jobsView === 'history' ? 'history' : 'queue'));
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
  const [nowMs, setNowMs] = useState(() => Date.now());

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
      JSON.stringify({
        queueSearch,
        historySearch,
        queueSort,
        historySort,
        historyTypeFilter,
        jobsView,
      }),
    );
  }, [queueSearch, historySearch, queueSort, historySort, historyTypeFilter, jobsView]);

  const activeJobs = useMemo(
    () => jobs.filter((job) => !TERMINAL_STATUSES.has(job.status?.toLowerCase())),
    [jobs],
  );

  const historyJobs = useMemo(
    () => jobs.filter((job) => TERMINAL_STATUSES.has(job.status?.toLowerCase())),
    [jobs],
  );

  const waitNotesByDownloadId = useMemo(() => {
    const jobsById = new Map(jobs.map((job) => [job.id, job]));
    const jobsBySource = new Map();
    for (const job of activeJobs) {
      if (job.source_path && !jobsBySource.has(job.source_path)) jobsBySource.set(job.source_path, job);
    }
    const notes = {};
    for (const dj of downloadJobs) {
      const note = describeWaitingEncode(dj, jobsById, jobsBySource, workerStatus);
      if (note) notes[dj.id] = note;
    }
    return notes;
  }, [jobs, activeJobs, downloadJobs, workerStatus]);

  const sortedActiveJobs = useMemo(
    () => sortJobsByOption(activeJobs, queueSort, compareActiveJobsDefault),
    [activeJobs, queueSort],
  );

  function jobMatchesSearch(job, search) {
    if (!search) return true;
    const lower = search.toLowerCase();
    const { title, year } = extractTitleYear(job.source_path);
    const libName = job.library_id != null ? (libraryById[job.library_id]?.name ?? '') : '';
    return (
      title.toLowerCase().includes(lower)
      || (year && year.includes(lower))
      || libName.toLowerCase().includes(lower)
      || job.source_path?.toLowerCase().includes(lower)
      || String(job.id).includes(lower)
    );
  }

  const filteredActiveJobs = useMemo(
    () => sortedActiveJobs.filter((job) => jobMatchesSearch(job, queueSearch)),
    [sortedActiveJobs, queueSearch, libraryById],
  );

  const fallbackHistoryByEncodeJobId = useMemo(
    () => buildFallbackHistoryByEncodeJobId(downloadJobs),
    [downloadJobs],
  );

  const terminalDownloadHistoryJobs = useMemo(
    () => downloadJobs.filter((dj) => {
      const status = String(dj.status ?? '').toLowerCase();
      return TERMINAL_DL_STATUSES.has(status) && status !== 'fallback_queued';
    }),
    [downloadJobs],
  );

  const allHistoryItems = useMemo(
    () => buildUnifiedHistoryItems(historyJobs, terminalDownloadHistoryJobs),
    [historyJobs, terminalDownloadHistoryJobs],
  );

  const filteredHistoryItems = useMemo(() => {
    return allHistoryItems
      .filter((item) => historyTypeFilter === 'all' || item._historyType === historyTypeFilter)
      .filter((item) => (
        item._historyType === 'download'
          ? downloadJobMatchesSearch(item, historySearch, libraryById)
          : jobMatchesSearch(item, historySearch)
      ));
  }, [allHistoryItems, historyTypeFilter, historySearch, libraryById]);

  const sortedHistoryItems = useMemo(
    () => [...filteredHistoryItems].sort((a, b) => compareHistoryItemsByOption(a, b, historySort)),
    [filteredHistoryItems, historySort],
  );

  const totalHistoryCount = allHistoryItems.length;
  const visibleHistoryCount = sortedHistoryItems.length;

  const activeDlQueueItems = useMemo(
    () => downloadJobs.filter((dj) => ACTIVE_DL_STATUSES.has(String(dj.status ?? '').toLowerCase())),
    [downloadJobs],
  );

  const queueDedupeSourcePaths = useMemo(() => {
    const paths = new Set();
    for (const dj of downloadJobs) {
      const status = String(dj.status ?? '').toLowerCase();
      if (!QUEUE_DEDUPE_DL_STATUSES.has(status)) continue;
      const sourcePath = String(dj.source_file_path ?? '').trim();
      if (sourcePath) paths.add(sourcePath);
    }
    return paths;
  }, [downloadJobs]);

  // Active download jobs filtered by search, tagged as 'download' type for unified queue
  const filteredDlQueueItems = useMemo(() => {
    const dlSearch = queueSearch.toLowerCase();
    return activeDlQueueItems
      .filter((dj) => {
        if (!dlSearch) return true;
        const { title, year } = extractTitleYear(dj.source_file_path);
        const libName = dj.library_id != null ? (libraryById[dj.library_id]?.name ?? '') : '';
        return (
          title.toLowerCase().includes(dlSearch)
          || (year && year.includes(dlSearch))
          || libName.toLowerCase().includes(dlSearch)
          || dj.source_file_path?.toLowerCase().includes(dlSearch)
          || String(dj.id).includes(dlSearch)
        );
      });
  }, [activeDlQueueItems, queueSearch, libraryById]);

  const unifiedAllQueueItems = useMemo(
    () => buildUnifiedQueueItems({
      encodeItems: activeJobs,
      downloadItems: activeDlQueueItems,
      sortOption: queueSort,
      extractTitleYear,
      pinActiveFirst: true,
      dedupeSourcePaths: queueDedupeSourcePaths,
    }),
    [activeJobs, activeDlQueueItems, queueSort, queueDedupeSourcePaths],
  );

  // Unified queue: encoding jobs + active download jobs using one comparator path
  const unifiedQueueItems = useMemo(
    () => buildUnifiedQueueItems({
      encodeItems: filteredActiveJobs,
      downloadItems: filteredDlQueueItems,
      sortOption: queueSort,
      extractTitleYear,
      pinActiveFirst: true,
      dedupeSourcePaths: queueDedupeSourcePaths,
    }),
    [filteredActiveJobs, filteredDlQueueItems, queueSort, queueDedupeSourcePaths],
  );

  const queueCount = unifiedAllQueueItems.length;
  const queuedEncodeCount = activeJobs.filter((job) => job.status === 'queued').length;
  const allEncodeCount = activeJobs.length;
  const queueEmptyMessage = queueSearch
    ? 'No queue items match this search.'
    : queuePaused
      ? 'The queue is empty and new jobs are paused.'
      : 'The queue is empty. Optimizarr is watching enabled libraries for eligible media.';

  const totalJobPages = useMemo(
    () => Math.max(1, Math.ceil(unifiedQueueItems.length / JOBS_PAGE_SIZE)),
    [unifiedQueueItems.length],
  );

  const totalHistoryPages = useMemo(
    () => Math.max(1, Math.ceil(sortedHistoryItems.length / HISTORY_PAGE_SIZE)),
    [sortedHistoryItems.length],
  );

  const pagedJobs = useMemo(() => {
    const start = (jobsPage - 1) * JOBS_PAGE_SIZE;
    return unifiedQueueItems.slice(start, start + JOBS_PAGE_SIZE);
  }, [unifiedQueueItems, jobsPage]);

  const pagedHistoryItems = useMemo(() => {
    const start = (historyPage - 1) * HISTORY_PAGE_SIZE;
    return sortedHistoryItems.slice(start, start + HISTORY_PAGE_SIZE);
  }, [sortedHistoryItems, historyPage]);

  useEffect(() => {
    if (jobsPage > totalJobPages) setJobsPage(totalJobPages);
  }, [jobsPage, totalJobPages]);

  useEffect(() => {
    if (historyPage > totalHistoryPages) setHistoryPage(totalHistoryPages);
  }, [historyPage, totalHistoryPages]);

  // nowMs only feeds elapsed/ETA labels on active download rows in the queue
  // view; skip the 1s re-render tick whenever none are on screen.
  const hasActiveDownloadRows = activeDlQueueItems.length > 0;
  useEffect(() => {
    if (jobsView !== 'queue' || !hasActiveDownloadRows) return undefined;
    setNowMs(Date.now());
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [jobsView, hasActiveDownloadRows]);

  function libNameFor(libraryId) {
    return libraryId != null ? (libraryById[libraryId]?.name ?? '—') : '—';
  }

  function handleQueueSortChange(nextSort) {
    setQueueSort(nextSort);
    setJobsPage(1);
    onPersistQueueSort(nextSort);
  }

  return (
    <section className="animate-fade-in space-y-5">

      {/* Queue / History tab card */}
      <div className="overflow-hidden rounded-panel border border-line bg-panel">
        <div className="border-b border-line px-5 py-3">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <p className="text-sm font-semibold tracking-wide text-fg">Job Activity</p>
              <p className="text-xs text-fg-muted">Track current queue operations and historical processing outcomes.</p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {jobsView === 'queue' && (
                <span aria-label={`Queue status: ${queuePaused ? 'new jobs paused' : 'accepting new jobs'}`} className={`rounded-full border px-2.5 py-1 text-xs ${queuePaused ? 'border-warning-line bg-warning-soft text-warning' : 'border-success-line bg-success-soft text-success'}`}>
                  {queuePaused ? 'New Jobs Paused' : 'Queue Active'}
                </span>
              )}
            </div>
          </div>
          {jobsView === 'queue' && <WorkerStatusBanner workerStatus={workerStatus} queuedEncodeCount={queuedEncodeCount} />}
          <div className="flex flex-wrap items-center justify-between gap-3">
          {/* Tab switcher */}
          <div
            role="tablist"
            aria-label="Job activity view"
            onKeyDown={(event) => {
              if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
              event.preventDefault();
              const next = jobsView === 'queue' ? 'history' : 'queue';
              setJobsView(next);
              document.getElementById(`jobs-tab-${next}`)?.focus();
            }}
            className="flex gap-1 rounded-xl border border-line bg-sunken p-1">
            <button
              type="button"
              role="tab"
              id="jobs-tab-queue"
              tabIndex={jobsView === 'queue' ? 0 : -1}
              aria-selected={jobsView === 'queue'}
              onClick={() => setJobsView('queue')}
              className={`flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition-colors ${jobsView === 'queue' ? 'bg-accent text-accent-fg' : 'text-fg-muted hover:bg-raised hover:text-fg'}`}
            >
              Queue
              <span className={`rounded-full px-2 py-0.5 text-xs font-semibold ${jobsView === 'queue' ? 'bg-black/15 text-accent-fg' : 'bg-track text-fg-secondary'}`}>{queueCount}</span>
            </button>
            <button
              type="button"
              role="tab"
              id="jobs-tab-history"
              tabIndex={jobsView === 'history' ? 0 : -1}
              aria-selected={jobsView === 'history'}
              onClick={() => setJobsView('history')}
              className={`flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition-colors ${jobsView === 'history' ? 'bg-accent text-accent-fg' : 'text-fg-muted hover:bg-raised hover:text-fg'}`}
            >
              History
              <span
                className={`rounded-full px-2 py-0.5 text-xs font-semibold ${jobsView === 'history' ? 'bg-black/15 text-accent-fg' : 'bg-track text-fg-secondary'}`}
                title={historySearch ? `Showing ${visibleHistoryCount} filtered result(s)` : 'Total history entries'}
              >
                {totalHistoryCount}
              </span>
            </button>
          </div>
          {/* Action buttons for the active view */}
          {jobsView === 'queue' && (
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative">
                <TextInput
                  aria-label="Search queue"
                  type="text"
                  placeholder="Search queue…"
                  value={queueSearch}
                  onChange={(e) => { setQueueSearch(e.target.value); setJobsPage(1); }}
                  className="w-48 py-1.5 pr-8 text-xs"
                />
                {queueSearch && (
                  <button
                    type="button"
                    aria-label="Clear queue search"
                    onClick={() => { setQueueSearch(''); setJobsPage(1); }}
                    className="absolute right-2 top-1/2 -translate-y-1/2 rounded-sm p-0.5 text-xs font-semibold text-fg-muted transition-colors hover:text-fg"
                  >
                    <span aria-hidden="true">×</span>
                  </button>
                )}
              </div>
              <SelectInput
                aria-label="Sort queue"
                value={queueSort}
                onChange={(e) => { handleQueueSortChange(e.target.value); }}
                className="w-44 py-1.5 text-xs"
              >
                <option value="default">Date Added (Oldest)</option>
                <option value="newest">Date Added (Newest)</option>
                <option value="year_newest">Release Year (Newest)</option>
                <option value="year_oldest">Release Year (Oldest)</option>
              </SelectInput>
              <Btn size="sm" variant="warning" onClick={() => onQueueAction(queuePaused ? 'resume' : 'pause')}>
                {queuePaused ? 'Resume New Jobs' : 'Pause New Jobs'}
              </Btn>
              {/* Bulk actions are grouped and ordered from least to most destructive. */}
              <details className="group relative">
                <summary className="cursor-pointer list-none rounded-xl border border-line-strong bg-raised px-3 py-1.5 text-xs font-semibold text-fg transition-colors hover:bg-raised-hover">
                  Bulk actions <span aria-hidden="true" className="inline-block transition-transform group-open:rotate-180">▾</span>
                </summary>
                <div className="absolute left-0 z-20 mt-2 w-72 space-y-2 rounded-xl border border-line bg-panel p-3 shadow-overlay">
                  <div>
                    <Btn size="sm" variant="secondary" className="w-full" disabled={queuedEncodeCount === 0} onClick={onCancelAllQueued}>Cancel queued encodes ({queuedEncodeCount})</Btn>
                    <p className="mt-1 text-label text-fg-muted">Removes encodes that haven't started. Running encodes and downloads continue.</p>
                  </div>
                  <div>
                    <Btn size="sm" variant="danger" className="w-full" disabled={allEncodeCount === 0} onClick={onAbortAllJobs}>Stop all encodes ({allEncodeCount})</Btn>
                    <p className="mt-1 text-label text-fg-muted">Aborts running encodes and cancels queued ones.</p>
                  </div>
                  <div>
                    <Btn size="sm" variant="danger" className="w-full" disabled={queueCount === 0} onClick={onClearQueue}>Clear entire queue ({queueCount})</Btn>
                    <p className="mt-1 text-label text-fg-muted">Removes every queue item, including downloads.</p>
                  </div>
                </div>
              </details>
              <p className={`basis-full text-xs ${queuePaused ? 'text-warning' : 'text-fg-muted'}`}>
                {queuePaused
                  ? 'Paused: queued items remain in place, and current work may finish.'
                  : 'Pause New Jobs stops new queue starts without interrupting current work.'}
              </p>
            </div>
          )}
          {jobsView === 'history' && (
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex gap-1 rounded-xl border border-line bg-sunken p-1">
                {[
                  ['all', 'All'],
                  ['encode', 'Encodes'],
                  ['download', 'Downloads'],
                ].map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    aria-pressed={historyTypeFilter === value}
                    onClick={() => {
                      setHistoryTypeFilter(value);
                      setHistoryPage(1);
                    }}
                    className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
                      historyTypeFilter === value
                        ? 'bg-raised text-fg'
                        : 'text-fg-muted hover:bg-raised hover:text-fg'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <TextInput
                aria-label="Search history"
                type="text"
                placeholder="Search history…"
                value={historySearch}
                onChange={(e) => {
                  setHistorySearch(e.target.value);
                  setHistoryPage(1);
                }}
                className="w-48 py-1.5 text-xs"
              />
              <SelectInput
                aria-label="Sort history"
                value={historySort}
                onChange={(e) => {
                  setHistorySort(e.target.value);
                  setHistoryPage(1);
                }}
                className="w-48 py-1.5 text-xs"
              >
                <option value="completed_desc">Completed (Newest)</option>
                <option value="year_newest">Release Year (Newest)</option>
                <option value="year_oldest">Release Year (Oldest)</option>
              </SelectInput>
              <Btn size="sm" variant="danger" disabled={totalHistoryCount === 0} onClick={onPurgeHistory}>Clear History ({totalHistoryCount})</Btn>
            </div>
          )}
        </div>
        </div>
        {/* Queue tab content */}
        {jobsView === 'queue' && (
          <>
            <div className="space-y-3 p-3 xl:hidden">
              {pagedJobs.length === 0 && (
                <div className="rounded-xl border border-line bg-panel px-4 py-10 text-center text-sm text-fg-muted">
                  {queueEmptyMessage}
                </div>
              )}
              {pagedJobs.map((item) => (
                item._itemType === 'download' ? (
                  <QueueDownloadCard
                    key={item._logicalKey}
                    waitNote={waitNotesByDownloadId[item.id]}
                    encodeActionPending={pendingJobActions[waitNotesByDownloadId[item.id]?.resumeJobId]}
                    onJobAction={onJobAction}
                    dj={item}
                    libName={libNameFor(item.library_id)}
                    actionPending={pendingDownloadActions[item.id]}
                    nowMs={nowMs}
                    onCancel={onCancelDownloadJob}
                    onRetry={onRetryDownloadJob}
                    onDelete={onDeleteDownloadJob}
                    onReview={onReviewDownloadJob}
                  />
                ) : (
                  <QueueEncodeCard
                    key={item._logicalKey}
                    holdReason={workerStatus?.hold_reasons?.[String(item.id)]}
                    job={item}
                    libName={libNameFor(item.library_id)}
                    actionPending={pendingJobActions[item.id]}
                    activeDj={item._downloadJob}
                    downloadEnabled={!!libraryProfiles[item.library_id]?.download_enabled}
                    onJobAction={onJobAction}
                  />
                )
              ))}
            </div>
            <div className="hidden xl:block">
              <table className="w-full table-fixed divide-y divide-line">
                <thead className="sticky top-0 z-10 bg-panel">
                  <tr>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">ID</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Title</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted lg:table-cell">Year</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted lg:table-cell">Library</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Status</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">Details</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">Encoder</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Progress</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line">
                  {pagedJobs.length === 0 && (
                    <tr>
                      <td colSpan={9} className="px-4 py-10 text-center text-sm text-fg-muted">
                        {queueEmptyMessage}
                      </td>
                    </tr>
                  )}
                  {pagedJobs.map((item) => (
                    item._itemType === 'download' ? (
                      <QueueDownloadRow
                        key={item._logicalKey}
                        waitNote={waitNotesByDownloadId[item.id]}
                        encodeActionPending={pendingJobActions[waitNotesByDownloadId[item.id]?.resumeJobId]}
                        onJobAction={onJobAction}
                        dj={item}
                        libName={libNameFor(item.library_id)}
                        actionPending={pendingDownloadActions[item.id]}
                        nowMs={nowMs}
                        onCancel={onCancelDownloadJob}
                        onRetry={onRetryDownloadJob}
                      onDelete={onDeleteDownloadJob}
                        onReview={onReviewDownloadJob}
                      />
                    ) : (
                      <QueueEncodeRow
                        key={item._logicalKey}
                        holdReason={workerStatus?.hold_reasons?.[String(item.id)]}
                        job={item}
                        libName={libNameFor(item.library_id)}
                        actionPending={pendingJobActions[item.id]}
                        activeDj={item._downloadJob}
                        downloadEnabled={!!libraryProfiles[item.library_id]?.download_enabled}
                        onJobAction={onJobAction}
                      />
                    )
                  ))}
                </tbody>
              </table>
            </div>
            {totalJobPages > 1 && (
              <div className="flex items-center justify-between border-t border-line px-5 py-3 text-sm text-fg-muted">
                <p>Page {jobsPage} of {totalJobPages}</p>
                <div className="flex items-center gap-1">
                  {buildPaginationItems(jobsPage, totalJobPages).map((item) => (
                    typeof item === 'number' ? (
                      <button
                        key={item}
                        type="button"
                        aria-current={jobsPage === item ? 'page' : undefined}
                        aria-label={`Queue page ${item}`}
                        onClick={() => setJobsPage(item)}
                        className={`rounded-lg px-2.5 py-1 text-xs font-medium transition-colors ${jobsPage === item ? 'bg-accent text-accent-fg' : 'bg-raised text-fg-secondary hover:bg-raised-hover'}`}
                      >
                        {item}
                      </button>
                    ) : <span key={item} aria-hidden="true" className="px-1 text-fg-muted">…</span>
                  ))}
                </div>
              </div>
            )}
          </>
        )}

        {/* History tab content */}
        {jobsView === 'history' && (
          <>
            <div className="space-y-3 p-3 xl:hidden">
              {pagedHistoryItems.length === 0 && (
                <div className="rounded-xl border border-line bg-panel px-4 py-10 text-center text-sm text-fg-muted">
                  {historySearch ? 'No matching history.' : 'No completed jobs yet.'}
                </div>
              )}
              {pagedHistoryItems.map((item) => (
                item._historyType === 'download' ? (
                  <HistoryDownloadCard
                    key={`hist-mobile-download-${item.id}`}
                    dj={item}
                    libName={libNameFor(item.library_id)}
                    actionPending={pendingDownloadActions[item.id]}
                    onRetry={onRetryDownloadJob}
                    onEncode={onEncodeDownloadJob}
                    onDelete={onDeleteDownloadJob}
                    onDeleteFile={onDeleteDownloadedFile}
                  />
                ) : (
                  <HistoryEncodeCard
                    key={`hist-mobile-encode-${item.id}`}
                    job={item}
                    libName={libNameFor(item.library_id)}
                    actionPending={pendingJobActions[item.id]}
                    downloadEnabled={!!libraryProfiles[item.library_id]?.download_enabled}
                    hasFallback={Boolean(fallbackHistoryByEncodeJobId[item.id])}
                    onJobAction={onJobAction}
                  />
                )
              ))}
            </div>
            <div className="hidden xl:block">
              <table className="w-full table-fixed divide-y divide-line">
                <thead className="sticky top-0 z-10 bg-panel">
                  <tr>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Type</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">ID</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Title</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted lg:table-cell">Year</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted lg:table-cell">Library</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Status</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">Details</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">Encoder</th>
                    <th className="hidden px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted 2xl:table-cell">Encode Time</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Completed</th>
                    <th className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-fg-muted">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line">
                  {pagedHistoryItems.length === 0 && (
                    <tr>
                      <td colSpan={11} className="px-4 py-10 text-center text-sm text-fg-muted">
                        {historySearch ? 'No matching history.' : 'No completed jobs yet.'}
                      </td>
                    </tr>
                  )}
                  {pagedHistoryItems.map((item) => (
                    item._historyType === 'download' ? (
                      <HistoryDownloadRow
                        key={`hist-download-${item.id}`}
                        dj={item}
                        libName={libNameFor(item.library_id)}
                        actionPending={pendingDownloadActions[item.id]}
                        onRetry={onRetryDownloadJob}
                        onEncode={onEncodeDownloadJob}
                        onDelete={onDeleteDownloadJob}
                        onDeleteFile={onDeleteDownloadedFile}
                      />
                    ) : (
                      <HistoryEncodeRow
                        key={`hist-encode-${item.id}`}
                        job={item}
                        libName={libNameFor(item.library_id)}
                        actionPending={pendingJobActions[item.id]}
                        downloadEnabled={!!libraryProfiles[item.library_id]?.download_enabled}
                        hasFallback={Boolean(fallbackHistoryByEncodeJobId[item.id])}
                        onJobAction={onJobAction}
                      />
                    )
                  ))}
                </tbody>
              </table>
            </div>
            {totalHistoryPages > 1 && (
              <div className="flex items-center justify-between border-t border-line px-5 py-3 text-sm text-fg-muted">
                <p>Page {historyPage} of {totalHistoryPages}</p>
                <div className="flex items-center gap-1">
                  {buildPaginationItems(historyPage, totalHistoryPages).map((item) => (
                    typeof item === 'number' ? (
                      <button
                        key={item}
                        type="button"
                        aria-current={historyPage === item ? 'page' : undefined}
                        aria-label={`History page ${item}`}
                        onClick={() => setHistoryPage(item)}
                        className={`rounded-lg px-2.5 py-1 text-xs font-medium transition-colors ${historyPage === item ? 'bg-accent text-accent-fg' : 'bg-raised text-fg-secondary hover:bg-raised-hover'}`}
                      >
                        {item}
                      </button>
                    ) : <span key={item} aria-hidden="true" className="px-1 text-fg-muted">…</span>
                  ))}
                </div>
              </div>
            )}
          </>
        )}

      </div>

    </section>
  );
}

export default memo(JobsPage);
