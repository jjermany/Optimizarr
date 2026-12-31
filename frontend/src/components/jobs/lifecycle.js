import {
  ACTIVE_DL_STATUSES,
  TERMINAL_STATUSES,
  formatDownloadClient,
  formatDownloadRetry,
  formatDownloadSpeed,
  formatElapsed,
  formatEta,
  formatJobError,
  getDownloadEtaSeconds,
  getElapsedSeconds,
  hasObservedDownloadProgress,
  progressFromJob,
} from '../../lib/appUtils';
import { encodeStatusRank } from '../../queueSorting';

export const NO_DOWNLOAD_ENCODE_NOTE = 'No download found. Encoding this file instead.';
const SCHEDULE_PAUSE_NOTE = "Paused by the library's schedule. It resumes by itself when the schedule window opens.";

const QUEUED_ENCODE = new Set(['pending', 'queued', 'created']);
const LABELS = { search: 'Search', download: 'Download', import: 'Import', encode: 'Encode', done: 'Done' };
const DOWNLOAD_PATH = ['search', 'download', 'import', 'done'];

export function statusOf(record) {
  return String(record?.status ?? '').toLowerCase();
}

export const isActiveJob = (job) => !TERMINAL_STATUSES.has(statusOf(job));
export const isActiveDownload = (download) => ACTIVE_DL_STATUSES.has(statusOf(download));
export const endedAt = (record) => Date.parse(record?.completed_at || '') || 0;

/** Whether the row currently follows the 'download' or the 'encode' of the file. */
export function currentRoute(job, download) {
  if (!download) return 'encode';
  const downloadStatus = statusOf(download);
  if (!job) return downloadStatus === 'waiting_encode' ? 'encode' : 'download';
  const jobStatus = statusOf(job);
  if (isActiveJob(job)) {
    if (isActiveDownload(download) && downloadStatus !== 'waiting_encode') {
      return encodeStatusRank(jobStatus) === 0 ? 'encode' : 'download';
    }
    // A finished download with an encode that never started: a placeholder the worker is about to drop.
    return downloadStatus === 'complete' && QUEUED_ENCODE.has(jobStatus) ? 'download' : 'encode';
  }
  if (downloadStatus === 'waiting_encode' || downloadStatus === 'fallback_queued') return 'encode';
  if (isActiveDownload(download)) return 'download';
  // The backend closes a download with this message when the encode that replaced it ended.
  if (/^Fallback encode (?!missing)/.test(download.error_message ?? '')) return 'encode';
  return endedAt(job) > endedAt(download) ? 'encode' : 'download';
}

/** An encode that is running because the download search found nothing. */
export function isEncodingAfterNoDownload(job, download) {
  return statusOf(download) === 'waiting_encode'
    && ['queued', 'starting', 'preflight', 'running', 'paused', 'paused_schedule'].includes(statusOf(job));
}

/** Why a queued encode has not started: { tone, text }, or null when it is not queued. */
export function describeEncodeWait(job, workerStatus) {
  if (!QUEUED_ENCODE.has(statusOf(job))) return null;
  const holdReason = workerStatus?.hold_reasons?.[String(job.id)];
  if (holdReason) return { tone: 'warn', text: `On hold: ${holdReason}` };
  if (workerStatus?.queue_paused) return { tone: 'warn', text: 'Waiting: new jobs are paused.' };
  if (workerStatus && !workerStatus.workers_allowed) return { tone: 'warn', text: 'Waiting: the optimizer is disabled in Settings.' };
  if (!workerStatus || workerStatus.manager_alive === false) return { tone: 'info', text: 'Waiting to start' };
  const busy = workerStatus.active_job_ids?.length ?? 0;
  return { tone: 'info', text: busy > 0 ? `Waiting for a free worker (${busy} busy)` : 'Starting shortly' };
}

// Import errors reach the UI as "Manual import review required: File import
// failed: [Errno 28] No space left on device".
export function plainReason(reason) {
  const text = String(reason ?? '').replace(/^Manual import review required:\s*/i, '').trim();
  const failed = text.match(/^(?:File )?import failed:\s*(.*)$/i);
  if (failed) {
    const cause = failed[1].replace(/^\[Errno \d+\]\s*/i, '').replace(/\.$/, '');
    if (!cause) return 'The import failed.';
    return `The import failed: ${/^[A-Z][a-z]/.test(cause) ? cause[0].toLowerCase() + cause.slice(1) : cause}.`;
  }
  const files = text.match(/^(\d+) video files require a selection$/i);
  if (files) return `This download has ${files[1]} video files; pick the one to import.`;
  const resolution = text.match(/^Actual video resolution is (\S+); expected the (\S+) target box$/i);
  if (resolution) return `The video is ${resolution[1]}, but this library wants ${resolution[2]}.`;
  const known = {
    'Selected review candidate is missing or is not part of this download': 'That file is no longer in the download folder.',
    'No supported video file was found': 'No video file was found in this download.',
    'The completed release title does not confidently match the source title/year': 'The release name may be for a different title or year.',
    'The completed release title does not confidently match the source movie edition': 'The release may be a different edition of this movie.',
    'The downloaded video filename does not confidently match the source title/year': 'The video file name may be for a different title or year.',
    'The downloaded video path does not confidently match the source movie edition': 'The video may be a different edition of this movie.',
    'The downloaded video resolution could not be verified': "The video's resolution could not be read.",
  };
  return known[text] ?? text;
}

export function reviewReasons(download) {
  const reasons = Array.isArray(download?.review_data?.reasons) ? download.review_data.reasons : [];
  const texts = (reasons.length ? reasons : [download?.error_message]).filter(Boolean).map(plainReason);
  return texts.length ? [...new Set(texts)] : ['This download needs your approval before it is imported.'];
}

// Steps before `current` are finished, steps after it are still to come.
function buildSteps(path, current, state, stateText, overrides = {}) {
  const currentIndex = path.indexOf(current);
  return path.map((key, index) => ({
    key,
    label: LABELS[key],
    state: index === currentIndex ? state : index < currentIndex ? 'done' : 'upcoming',
    text: index === currentIndex ? stateText : '',
    ...overrides[key],
  }));
}

const ACTIONS = {
  pause: { label: 'Pause', title: 'Pause this encode. It continues from the same place later.' },
  resume: { label: 'Resume', title: 'Continue this encode from where it was paused' },
  start: { label: 'Start now', title: 'Start this encode now, ahead of the queue and its schedule' },
  stop: { label: 'Stop', title: 'End this work now' },
  retry: { label: 'Retry', title: 'Try again' },
  remove: { label: 'Remove', title: "Take this file out of Optimizarr's list" },
  encode: { label: 'Encode instead', title: 'Encode this file as it is, without searching again' },
  review: { label: 'Review', title: 'Choose which downloaded file to import' },
};
const action = (key, title) => ({ key, ...ACTIONS[key], ...(title && { title }) });

function downloadProgress(download) {
  const percent = Math.max(0, Math.min(100, Number(download.progress_percent) || 0));
  return { percent: hasObservedDownloadProgress(download) ? percent : null, tone: 'info' };
}

function describeDownload(download, nowMs) {
  const status = statusOf(download);
  const client = formatDownloadClient(download.client_type);
  const clientName = client ?? 'the download client';
  const indexer = download.indexer_name || (download.indexer_id != null ? `Indexer #${download.indexer_id}` : null);
  const retry = formatDownloadRetry(download);
  const elapsed = getElapsedSeconds(download.download_started_at ?? download.created_at, nowMs);
  const elapsedText = elapsed == null ? null : `${formatElapsed(elapsed)} so far`;
  const eta = formatEta(getDownloadEtaSeconds(download, nowMs));
  const source = [client, indexer];
  const base = { group: 'working', progress: null, note: null, actions: [action('stop'), action('retry', 'Drop this download and search again')] };
  // Until it has an id in the client there is nothing to pause.
  const withPause = download.download_hash
    ? [action('pause', `Pause this download in ${clientName}. It continues from the same place later.`), ...base.actions]
    : base.actions;
  const at = (current, state, stateText, rest) => ({
    ...base, steps: buildSteps(DOWNLOAD_PATH, current, state, stateText), current, ...rest,
  });
  const failure = (current, stateText, note) => at(current, 'failed', stateText, {
    group: 'attention',
    detail: source,
    note: { tone: 'danger', text: note },
    actions: [
      action('retry', 'Search for a download again'),
      // The user stopped the encode to search, so nothing else will encode this file.
      ...(download.manual_search ? [action('encode')] : []),
      action('remove'),
    ],
  });

  switch (status) {
    case 'pending':
      return at('search', 'waiting', 'waiting', {
        group: 'waiting', detail: ['Waiting to search for a download', retry], actions: [action('remove')],
      });
    case 'searching':
      return at('search', 'current', retry ? 'retrying' : '', {
        detail: [download.search_query ? `Searching for “${download.search_query}”` : 'Searching for a download', retry, elapsedText],
      });
    case 'checking':
      return at('download', 'current', '', { detail: [`Checking ${clientName}`, elapsedText] });
    case 'queued': {
      const position = Number(download.client_queue_position);
      const place = download.client_queue_position != null && position > 0 ? `number ${position + 1} in line` : null;
      return at('download', 'waiting', 'waiting', { group: 'waiting', detail: [`Queued in ${clientName}`, place, indexer, retry], actions: withPause });
    }
    case 'paused':
      return at('download', 'paused', 'paused', {
        group: 'waiting', progress: downloadProgress(download), detail: source,
        note: { tone: 'warning', text: `Paused in ${clientName}.` },
        actions: [
          ...(download.download_hash ? [action('resume', `Continue this download in ${clientName}`)] : []),
          ...base.actions,
        ],
      });
    case 'stalled':
      return at('download', 'paused', 'stalled', {
        group: 'waiting', progress: downloadProgress(download), detail: [...source, elapsedText],
        note: { tone: 'warning', text: `No data is arriving in ${clientName}. Retry searches for a different release.` },
        actions: withPause,
      });
    case 'downloading':
      return at('download', 'current', '', {
        progress: downloadProgress(download),
        detail: [formatDownloadSpeed(download.download_speed_bps), eta && `${eta} left`, ...source, retry],
        actions: withPause,
      });
    case 'repairing':
    case 'unpacking':
    case 'moving':
      return at('download', 'current', status, {
        progress: downloadProgress(download), detail: [eta && `${eta} left`, ...source, elapsedText],
      });
    case 'importing':
      return at('import', 'current', '', { detail: ['Moving the file into the library', client, elapsedText] });
    case 'needs_review':
      return at('import', 'attention', 'review', {
        group: 'attention',
        detail: source,
        note: { tone: 'warning', text: reviewReasons(download).join(' ') },
        actions: [action('review'), action('remove')],
      });
    case 'complete':
      return at('done', 'done', '', {
        group: 'history',
        detail: ['Downloaded', ...source],
        actions: [
          ...(download.imported_file_path ? [action('retry', 'Delete the imported file and search for a different release')] : []),
          action('remove'),
        ],
      });
    case 'file_deleted':
      return at('done', 'stopped', 'file deleted', {
        group: 'history',
        detail: source,
        note: { tone: 'muted', text: 'The imported file was deleted from the library.' },
        actions: [action('retry', 'Search for a download again'), action('remove')],
      });
    case 'timed_out':
      return failure('download', 'timed out', download.error_message || 'The download timed out.');
    default: {
      if (/^No download found\.?$/i.test(download.error_message ?? '')) {
        return failure('search', 'none found', download.manual_search
          ? 'No download found. This file is not being encoded: search again, or encode it instead.'
          : 'No download found.');
      }
      const found = Boolean(download.release_name || download.download_hash);
      return failure(found ? 'download' : 'search', 'failed', download.error_message || 'The download failed.');
    }
  }
}

function describeEncode(job, download, downloadEnabled, wait) {
  const status = job ? statusOf(job) : 'missing';
  const percent = job ? progressFromJob(job) : 0;
  const downloadStatus = statusOf(download);
  const searched = download && !['complete', 'file_deleted'].includes(downloadStatus);
  const path = searched ? ['search', 'encode', 'done'] : ['encode', 'done'];
  const noneFound = { search: { state: 'skipped', text: 'none found' } };
  const encoder = job?.encoder_used ? `${job.encoder_used}${job.hwaccel_used ? ' (hardware)' : ' (software)'}` : null;
  const fallback = isEncodingAfterNoDownload(job, download);
  const fallbackNote = fallback ? { tone: 'info', text: NO_DOWNLOAD_ENCODE_NOTE } : null;
  const at = (current, state, stateText, rest) => ({
    steps: buildSteps(path, current, state, stateText, noneFound), current, group: 'working', progress: null, note: fallbackNote, detail: [], ...rest,
  });
  const withFallback = (tone, text) => ({ tone, text: fallback ? `${NO_DOWNLOAD_ENCODE_NOTE} ${text}` : text });
  const progress = { percent, tone: 'accent' };

  switch (status) {
    case 'running':
      return at('encode', 'current', '', {
        progress,
        detail: [
          job.fps != null && `${job.fps.toFixed(1)} fps`,
          formatEta(job.eta_seconds) && `${formatEta(job.eta_seconds)} left`,
          encoder,
        ],
        actions: [action('pause'), action('stop')],
      });
    case 'starting':
    case 'preflight':
      return at('encode', 'current', 'starting', {
        progress: percent > 0 ? progress : null, detail: ['Checking the file', encoder], actions: [action('stop')],
      });
    case 'aborting':
      return at('encode', 'current', 'stopping', {
        detail: ['Stopping the encoder'], actions: [action('retry', 'Discard what is left of this encode and try again')],
      });
    case 'paused':
      return at('encode', 'paused', 'paused', {
        group: 'waiting', progress, detail: [encoder], actions: [action('resume'), action('stop')],
      });
    case 'paused_schedule':
      return at('encode', 'paused', 'paused', {
        group: 'waiting', progress, detail: [encoder], note: withFallback('warning', SCHEDULE_PAUSE_NOTE),
        actions: [action('resume', 'Continue this encode now from where it was paused, despite the schedule'), action('stop')],
      });
    case 'interrupted':
      return at('encode', 'attention', 'interrupted', {
        group: 'attention',
        progress: percent > 0 ? progress : null,
        note: { tone: 'warning', text: 'Optimizarr was restarted during this encode. Retry to continue it.' },
        actions: [action('retry', 'Put this encode back in the queue'), action('remove')],
      });
    case 'failed':
      return at('encode', 'failed', 'failed', {
        group: 'attention',
        detail: [encoder],
        note: { tone: 'danger', text: formatJobError(job.error_message) || 'The encode failed. Check the logs.' },
        actions: [action('retry', downloadEnabled ? 'Search for a download again; the file is encoded if there is none' : 'Encode this file again'), action('remove')],
      });
    case 'cancelled':
      return at('encode', 'stopped', 'stopped', {
        group: 'history',
        actions: [action('retry', downloadEnabled ? 'Search for a download again; the file is encoded if there is none' : 'Encode this file again'), action('remove')],
      });
    case 'skipped':
      return at('encode', 'skipped', 'skipped', {
        group: 'history',
        note: job.error_message ? { tone: 'muted', text: formatJobError(job.error_message) } : null,
        actions: [action('remove')],
      });
    case 'complete':
      return at('done', 'done', '', {
        group: 'history',
        detail: ['Encoded', encoder, job.encode_duration_seconds != null && `took ${formatElapsed(job.encode_duration_seconds)}`],
        note: job.used_fallback
          ? { tone: 'muted', text: `Used a fallback encoder${job.fallback_reason ? `: ${job.fallback_reason}` : '.'}` }
          : null,
        actions: [action('remove')],
      });
    case 'missing':
      return at('encode', 'waiting', 'waiting', {
        group: 'waiting',
        note: { tone: 'warning', text: `${NO_DOWNLOAD_ENCODE_NOTE} It is added to the encode queue within a minute.` },
        actions: [action('retry', 'Search for a download again'), action('remove')],
      });
    default: {
      // In a download library the search comes first, unless it already ran.
      const searchFirst = downloadEnabled && !searched;
      const waiting = {
        group: 'waiting',
        progress: percent > 0 ? progress : null,
        detail: [wait?.tone === 'warn' ? null : (wait?.text ?? 'Waiting to start')],
        note: wait?.tone === 'warn' ? withFallback('warning', wait.text) : fallbackNote,
        actions: [
          ...(downloadEnabled ? [] : [action('start')]),
          ...(downloadStatus === 'waiting_encode' ? [action('retry', 'Search for a download again')] : []),
          action('remove'),
        ],
      };
      if (!searchFirst) return at('encode', 'waiting', 'waiting', waiting);
      return {
        ...waiting,
        steps: buildSteps(DOWNLOAD_PATH, 'search', 'waiting', 'waiting'),
        current: 'search',
        detail: [...waiting.detail, 'Searches for a download first; encodes if there is none'],
      };
    }
  }
}

/**
 * Everything a row shows about one file, from its encode job and its download job.
 *
 * group: 'attention' | 'working' | 'waiting' | 'history'
 * steps: [{ key, label, state, text }], state being 'done' | 'current' | 'waiting' |
 *   'paused' | 'attention' | 'failed' | 'stopped' | 'skipped' | 'upcoming'
 * detail: short facts about the current step; note: { tone, text } when something needs saying.
 */
export function fileLifecycle({ job = null, downloadJob = null, downloadEnabled = false, wait = null, nowMs } = {}) {
  const route = currentRoute(job, downloadJob);
  const described = route === 'download'
    ? describeDownload(downloadJob, nowMs)
    : describeEncode(job, downloadJob, downloadEnabled, wait);
  return {
    route,
    completedAt: (route === 'download' ? downloadJob : job)?.completed_at ?? null,
    ...described,
    detail: (described.detail ?? []).filter(Boolean),
  };
}
