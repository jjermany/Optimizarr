import { Fragment, memo } from 'react';

import {
  extractTitleYear,
  formatDownloadClient,
  formatHdrIndicator,
  formatHistoryCompletedAt,
  sourceResolution,
} from '../../lib/appUtils';
import { Btn } from '../ui';
import ReleaseDetails from './ReleaseDetails';
import { fileLifecycle } from './lifecycle';
import { rowTitle } from './rowActions';

// Each state has its own shape as well as its own colour.
const STEP_ICONS = {
  done: <path d="M3.5 8.5 6.5 11.5 12.5 5" />,
  current: <circle cx="8" cy="8" r="3.25" fill="currentColor" stroke="none" />,
  waiting: <path d="M8 4.75V8l2.25 1.5" />,
  paused: <path d="M6 5.25v5.5M10 5.25v5.5" />,
  attention: <path d="M8 4.5v4.25M8 11.25v.01" />,
  failed: <path d="M5.5 5.5l5 5M10.5 5.5l-5 5" />,
  stopped: <rect x="5.25" y="5.25" width="5.5" height="5.5" rx="0.75" fill="currentColor" stroke="none" />,
  skipped: <path d="M5 8h6" />,
  upcoming: null,
};

const STEP_TONES = {
  done: 'text-success',
  waiting: 'text-fg',
  paused: 'text-warning',
  attention: 'text-warning',
  failed: 'text-danger',
  stopped: 'text-fg-secondary',
  skipped: 'text-fg-muted',
  upcoming: 'text-fg-muted',
};

const STEP_WORDS = { done: 'finished', current: 'in progress', upcoming: 'not started' };

const NOTE_TONES = { info: 'text-info', warning: 'text-warning', danger: 'text-danger', muted: 'text-fg-muted' };

const ACTION_VARIANTS = {
  pause: 'secondary',
  resume: 'success',
  start: 'secondary',
  stop: 'danger',
  retry: 'secondary',
  encode: 'secondary',
  review: 'warning',
  remove: 'ghost',
};

function StepStrip({ steps }) {
  return (
    <ol aria-label="Steps" className="flex flex-wrap items-center gap-x-1 gap-y-1 sm:gap-x-1.5">
      {steps.map((step, index) => {
        const encoding = step.key === 'encode';
        const tone = step.state === 'current' ? (encoding ? 'text-accent' : 'text-info') : STEP_TONES[step.state];
        const isCurrent = !['done', 'upcoming'].includes(step.state) && step.text !== 'none found';
        return (
          <Fragment key={step.key}>
            {index > 0 && <li aria-hidden="true" className={`h-px min-w-1 max-w-8 flex-1 ${step.state === 'upcoming' ? 'bg-line-strong' : 'bg-fg-muted'}`} />}
            <li aria-current={isCurrent ? 'step' : undefined} className={`flex shrink-0 items-center gap-0.5 text-label sm:gap-1 sm:text-meta ${tone}`}>
              <svg viewBox="0 0 16 16" className="h-3.5 w-3.5 shrink-0 sm:h-4 sm:w-4" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <circle cx="8" cy="8" r="6.5" strokeWidth="1.25" strokeDasharray={step.state === 'upcoming' ? '2 2.1' : undefined} />
                {STEP_ICONS[step.state]}
              </svg>
              <span className={isCurrent ? 'font-semibold' : ''}>
                {step.label}
                {step.text ? <span className="font-normal">: {step.text}</span> : <span className="sr-only">: {STEP_WORDS[step.state] ?? step.state}</span>}
              </span>
            </li>
          </Fragment>
        );
      })}
    </ol>
  );
}

function StepProgress({ percent, tone, label }) {
  const known = percent != null;
  const fill = tone === 'accent' ? 'bg-accent' : 'bg-info';
  return (
    <div className="flex items-center gap-2">
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={known ? percent : undefined}
        aria-valuetext={known ? `${percent}%` : 'Connecting to download client'}
        className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-track"
      >
        {known
          ? <div className={`h-full rounded-full transition-[width] duration-500 ${fill}`} style={{ width: `${percent}%` }} />
          : <div className={`progress-indeterminate h-full w-1/3 rounded-full ${fill}`} />}
      </div>
      <span className="min-w-9 shrink-0 text-right text-meta font-medium tabular-nums text-fg">{known ? `${percent}%` : 'Connecting…'}</span>
    </div>
  );
}

function releaseIndexer(download) {
  return download.indexer_name || (download.indexer_id != null ? `Indexer #${download.indexer_id}` : null);
}

function shortDate(value) {
  const date = new Date(value);
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', ...(sameYear ? {} : { year: 'numeric' }),
  });
}

/**
 * One file: a table-like line from 1024px, a card below it. Memoized; `row`
 * keeps its identity while nothing about the file changes, and the other props
 * are primitives or stable, so a refresh only re-renders rows that changed.
 * `nowMs` is only passed to rows whose text depends on the clock.
 */
function FileRow({ row, libraryName, downloadEnabled, waitText = null, waitTone = null, pending = null, nowMs, onAction }) {
  const { job, downloadJob } = row;
  const { year } = extractTitleYear(row.path);
  const title = rowTitle(row);
  const life = fileLifecycle({
    job,
    downloadJob,
    downloadEnabled,
    wait: waitText ? { text: waitText, tone: waitTone } : null,
    nowMs,
  });
  const resolution = sourceResolution(job);
  const source = [
    resolution?.label,
    job?.source_is_hdr != null && formatHdrIndicator(job.source_is_hdr),
  ].filter(Boolean).join(' ');
  // Only the record the file is on now: "Download #" beside an encode reads as
  // if something were downloading. The other is named when that one is missing.
  const encodeId = job && `Encode #${job.id}`;
  const downloadId = downloadJob && `Download #${downloadJob.id}`;
  const ids = (life.route === 'download' ? downloadId || encodeId : encodeId || downloadId) || '';
  const release = life.route === 'download' ? downloadJob.release_name : null;
  const detailLine = (
    <>
      {life.detail.join(' · ')}
      {life.completedAt && ['history', 'attention'].includes(life.group) && (
        <>
          {life.detail.length > 0 && ' · '}
          <time dateTime={life.completedAt} title={formatHistoryCompletedAt(life.completedAt)}>{shortDate(life.completedAt)}</time>
        </>
      )}
    </>
  );

  return (
    <li className="rounded-panel border border-line bg-panel p-3 lg:grid lg:grid-cols-[minmax(0,1fr)_minmax(0,22rem)_11rem] lg:items-start lg:gap-4 lg:rounded-none lg:border-0 lg:border-t lg:px-4 lg:py-2.5 lg:first:rounded-t-panel lg:first:border-t-0 lg:last:rounded-b-panel lg:hover:bg-raised/40 xl:grid-cols-[minmax(0,1fr)_minmax(0,28rem)_16.5rem] xl:gap-6">
      <div className="min-w-0">
        <h3 className="flex min-w-0 items-baseline gap-1.5 text-body font-medium text-fg" title={row.path}>
          <span className="min-w-0 truncate max-lg:line-clamp-2 max-lg:whitespace-normal">{title}</span>
          {year && <span className="shrink-0 font-normal text-fg-muted">{year}</span>}
        </h3>
        <p className="mt-0.5 flex flex-wrap gap-x-2 text-meta text-fg-muted">
          <span>{libraryName}</span>
          {source && <span title={resolution?.detail ?? undefined}>{source}</span>}
          <span>{ids}</span>
        </p>
      </div>

      <div className="mt-2.5 min-w-0 space-y-1 lg:mt-0">
        <StepStrip steps={life.steps} />
        {life.progress && <StepProgress {...life.progress} label={life.route === 'download' ? 'Download progress' : 'Encode progress'} />}
        {(release || life.detail.length > 0 || (life.completedAt && life.group !== 'waiting' && life.group !== 'working')) && (
          release
            ? <ReleaseDetails release={release} indexer={releaseIndexer(downloadJob)} client={formatDownloadClient(downloadJob.client_type)}>{detailLine}</ReleaseDetails>
            : <p className="text-meta text-fg-muted">{detailLine}</p>
        )}
        {life.note && <p className={`text-meta wrap-anywhere ${NOTE_TONES[life.note.tone]}`}>{life.note.text}</p>}
      </div>

      <div className="mt-3 flex flex-wrap gap-2 lg:mt-0 lg:justify-end lg:gap-1.5" role="group" aria-label={`Actions for ${title}`}>
        {life.actions.map((item) => (
          <Btn
            key={item.key}
            size="sm"
            variant={ACTION_VARIANTS[item.key]}
            className={`px-2.5 max-lg:min-h-10 max-lg:px-4 ${item.key === 'remove' ? 'max-lg:border-line-strong' : ''}`}
            title={item.title}
            disabled={Boolean(pending)}
            onClick={() => onAction(item.key, row.key)}
          >
            {item.label}
          </Btn>
        ))}
        {pending && <span role="status" className="self-center text-meta text-fg-muted lg:order-first">Working…</span>}
      </div>
    </li>
  );
}

export default memo(FileRow);
