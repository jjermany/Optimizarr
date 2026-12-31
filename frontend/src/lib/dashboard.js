// What the Dashboard shows, worked out from data App already holds. Pure
// functions only, so each rule can be tested without rendering a page.
import {
  ACTIVE_DL_STATUSES,
  JOBS_UI_PREFS_KEY,
  PAUSED_STATUSES,
  QUEUED_STATUSES,
  TERMINAL_STATUSES,
  extractTitleYear,
  formatDownloadSpeed,
  formatEta,
  formatJobError,
  getDisplayTitle,
  getDownloadEtaSeconds,
  hasObservedDownloadProgress,
  isActiveEncodeStatus,
  loadJobsUiPrefs,
  progressFromJob,
} from './appUtils';

const DAY_MS = 24 * 60 * 60 * 1000;
const WORKER_ERROR_WINDOW_MS = 10 * 60 * 1000;
const WORKER_STALL_MS = 2 * 60 * 1000;

const statusOf = (item) => String(item?.status ?? '').toLowerCase();

export function itemTitle(filePath) {
  const title = getDisplayTitle(filePath);
  const { year } = extractTitleYear(filePath);
  return year && !title.includes(year) ? `${title} (${year})` : title;
}

const REVIEW_REASONS = [
  [/^No supported video file was found/i, () => 'The download has no video file in it.'],
  [/^(\d+) video files require a selection/i, (match) => `The download has ${match[1]} video files. Pick the right one.`],
  [/release title does not confidently match/i, () => 'The release name may be for something else.'],
  [/release title .*edition/i, () => 'The release may be a different edition.'],
  [/video filename does not confidently match/i, () => 'The video file name may be for something else.'],
  [/video path .*edition/i, () => 'The video may be a different edition.'],
  [/resolution could not be verified/i, () => "The video's resolution could not be read."],
  [/^Actual video resolution is (\S+); expected the (\S+) target box/i, (match) => `The video is ${match[1]}, but this library wants ${match[2]}.`],
  [/^File import failed:.*(No space left|Errno 28)/i, () => 'The disk is full, so the file could not be copied into the library.'],
  [/^File import failed:.*(Permission denied|Errno 13)/i, () => 'Optimizarr is not allowed to write to the library folder.'],
  [/^File import failed:\s*(?:\[Errno \d+\]\s*)?(.+)$/i, (match) => `The file could not be copied into the library: ${match[1]}`],
];

/** One backend review reason in plain words; unknown reasons pass through. */
export function reviewReasonText(reason) {
  const text = String(reason ?? '').trim();
  // The edition wording also contains "does not confidently match".
  const rules = /edition/i.test(text)
    ? REVIEW_REASONS.filter(([pattern]) => /edition/.test(pattern.source))
    : REVIEW_REASONS;
  for (const [pattern, describe] of rules) {
    const match = text.match(pattern);
    if (match) return describe(match);
  }
  return text;
}

function reviewDetail(download) {
  const reasons = Array.isArray(download.review_data?.reasons) ? download.review_data.reasons : [];
  const plain = [...new Set(reasons.map(reviewReasonText).filter(Boolean))];
  return plain.join(' ') || 'Check the finished download before it goes into the library.';
}

function systemProblems({ connectionStatus, workerStatus, queuePaused, manualScanRunning, optimizerEnabled, libraries, nowMs }) {
  const problems = [];
  if (connectionStatus === 'offline') {
    problems.push({
      key: 'offline', tone: 'danger', title: 'Live updates are offline',
      detail: 'What you see may be out of date. Optimizarr keeps trying to reconnect.',
      action: { type: 'reload', label: 'Reload' },
    });
  }
  if (workerStatus && !workerStatus.manager_alive) {
    problems.push({
      key: 'worker', tone: 'danger', title: 'The encode worker is not running',
      detail: 'Queued encodes cannot start. Restart Optimizarr; the logs say why it stopped.',
      action: { type: 'navigate', page: 'logs', label: 'View logs' },
    });
  } else if (workerStatus) {
    const errorAge = nowMs - Date.parse(workerStatus.last_error_at ?? '');
    const tickAge = nowMs - Date.parse(workerStatus.last_tick_at ?? '');
    if (workerStatus.last_error && errorAge < WORKER_ERROR_WINDOW_MS) {
      problems.push({
        key: 'worker-error', tone: 'warning', title: 'The encode worker hit an error',
        detail: workerStatus.last_error,
        action: { type: 'navigate', page: 'logs', label: 'View logs' },
      });
    }
    if (tickAge > WORKER_STALL_MS) {
      problems.push({
        key: 'worker-stalled', tone: 'warning', title: 'The encode worker has stopped responding',
        detail: `It last checked the queue ${Math.round(tickAge / 60000)} min ago. A slow disk or network share can cause this.`,
        action: { type: 'navigate', page: 'logs', label: 'View logs' },
      });
    }
  }
  if (workerStatus?.low_disk) {
    problems.push({
      key: 'low-disk', tone: 'warning', title: 'New jobs are paused: the cache disk is almost full',
      detail: 'They resume by themselves once space is free. The limit is in Settings.',
      action: { type: 'navigate', page: 'settings', label: 'Settings' },
    });
  } else if (queuePaused && !manualScanRunning) {
    // A scan started by hand pauses the queue itself and resumes it after.
    problems.push({
      key: 'queue-paused', tone: 'warning', title: 'New jobs are paused',
      detail: 'Work already running will finish, but nothing new starts until you resume.',
      action: { type: 'resume-queue', label: 'Resume' },
    });
  }
  if (optimizerEnabled === false) {
    problems.push({
      key: 'optimizer-off', tone: 'warning', title: 'The optimizer is turned off',
      detail: 'No encode starts until you turn it on in Settings.',
      action: { type: 'navigate', page: 'settings', label: 'Settings' },
    });
  }
  if (libraries.length > 0 && libraries.every((library) => !library.enabled)) {
    problems.push({
      key: 'libraries-off', tone: 'warning', title: 'Every library is turned off',
      detail: 'Optimizarr will not look for new work until you turn one on.',
      action: { type: 'navigate', page: 'libraries', label: 'Libraries' },
    });
  }
  return problems;
}

/** Failures from the last day that nothing has replaced or fixed since. */
function recentFailures(jobs, downloadJobs, nowMs) {
  const latestBySource = new Map();
  const settled = new Map();
  const markSettled = (path, at) => settled.set(path, Math.max(settled.get(path) ?? 0, at));

  const consider = (item, type, path, failed, active) => {
    const at = Date.parse(item.completed_at ?? '');
    if (active) markSettled(path, Infinity);
    else if (['complete', 'fallback_queued'].includes(statusOf(item))) markSettled(path, at || 0);
    if (!failed || !(nowMs - at <= DAY_MS)) return;
    const previous = latestBySource.get(path);
    if (!previous || previous.at < at) latestBySource.set(path, { item, type, path, at });
  };

  for (const job of jobs) {
    const status = statusOf(job);
    consider(job, 'encode', job.source_path, status === 'failed' && job.error_message !== 'Aborted by user', !TERMINAL_STATUSES.has(status));
  }
  for (const download of downloadJobs) {
    const status = statusOf(download);
    consider(download, 'download', download.source_file_path, status === 'failed' || status === 'timed_out', ACTIVE_DL_STATUSES.has(status));
  }
  return [...latestBySource.values()]
    .filter(({ path, at }) => !((settled.get(path) ?? -1) >= at))
    .sort((left, right) => right.at - left.at);
}

/**
 * Everything the owner may have to act on, most blocking first:
 * [{ key, tone, title, detail, action: { type, label, ... } }]
 */
export function buildAttentionItems({
  jobs = [],
  downloadJobs = [],
  libraries = [],
  queuePaused = false,
  manualScanRunning = false,
  workerStatus = null,
  connectionStatus = 'online',
  optimizerEnabled,
  nowMs = Date.now(),
} = {}) {
  const reviews = downloadJobs
    .filter((download) => statusOf(download) === 'needs_review')
    .map((download) => ({
      key: `review-${download.id}`,
      tone: 'warning',
      kind: 'Needs review',
      title: itemTitle(download.source_file_path),
      detail: reviewDetail(download),
      action: { type: 'review', id: download.id, path: download.source_file_path, label: 'Review' },
    }));

  const failures = recentFailures(jobs, downloadJobs, nowMs).map(({ item, type, path }) => ({
    key: `${type}-${item.id}`,
    tone: 'danger',
    kind: type === 'encode' ? 'Encode failed' : statusOf(item) === 'timed_out' ? 'Download timed out' : 'Download failed',
    title: itemTitle(path),
    detail: (type === 'encode' ? formatJobError(item.error_message) : item.error_message) || 'No reason was recorded. The logs may say more.',
    action: { type: type === 'encode' ? 'retry-encode' : 'retry-download', id: item.id, label: 'Retry' },
  }));

  return [
    ...systemProblems({ connectionStatus, workerStatus, queuePaused, manualScanRunning, optimizerEnabled, libraries, nowMs }),
    ...reviews,
    ...failures,
  ];
}

const DOWNLOAD_STEPS = {
  downloading: 'Downloading',
  importing: 'Importing',
  moving: 'Moving',
  unpacking: 'Unpacking',
  repairing: 'Repairing',
  checking: 'Checking',
  searching: 'Searching',
};

const ENCODE_STEPS = { running: 'Encoding', starting: 'Starting', preflight: 'Starting', aborting: 'Stopping' };

/** Rows for the work happening right now: encodes first, then downloads. */
export function buildNowItems({ jobs = [], downloadJobs = [], nowMs = Date.now() } = {}) {
  const encodes = jobs
    .filter((job) => isActiveEncodeStatus(job.status))
    .map((job) => ({
      key: `encode-${job.id}`,
      type: 'encode',
      title: itemTitle(job.source_path),
      path: job.source_path,
      step: ENCODE_STEPS[statusOf(job)] ?? 'Encoding',
      progress: progressFromJob(job),
      speed: Number(job.fps) > 0 ? `${Math.round(job.fps)} fps` : null,
      eta: job.eta_seconds > 0 ? formatEta(job.eta_seconds) : null,
    }));
  const order = Object.keys(DOWNLOAD_STEPS);
  const downloads = downloadJobs
    .filter((download) => statusOf(download) in DOWNLOAD_STEPS)
    .sort((left, right) => order.indexOf(statusOf(left)) - order.indexOf(statusOf(right)))
    .map((download) => {
      const downloading = statusOf(download) === 'downloading';
      return {
        key: `download-${download.id}`,
        type: 'download',
        title: itemTitle(download.source_file_path),
        path: download.source_file_path,
        step: DOWNLOAD_STEPS[statusOf(download)],
        // Later steps keep the client's 100%, which would read as finished.
        progress: downloading && hasObservedDownloadProgress(download)
          ? Math.max(0, Math.min(100, Math.round(Number(download.progress_percent) || 0)))
          : null,
        speed: downloading ? formatDownloadSpeed(download.download_speed_bps) : null,
        eta: downloading ? formatEta(getDownloadEtaSeconds(download, nowMs)) : null,
      };
    });
  return [...encodes, ...downloads];
}

/** Counts of work that is not running, as short phrases; empty ones left out. */
export function buildWaitingCounts({ jobs = [], downloadJobs = [] } = {}) {
  const countJobs = (test) => jobs.filter((job) => test(statusOf(job))).length;
  const countDownloads = (...statuses) => downloadJobs.filter((download) => statuses.includes(statusOf(download))).length;
  const paused = countJobs((status) => PAUSED_STATUSES.has(status) && status !== 'paused_schedule');
  return [
    [countJobs((status) => QUEUED_STATUSES.has(status)), (n) => `${n} ${n === 1 ? 'encode' : 'encodes'} queued`],
    [countDownloads('pending', 'queued'), (n) => `${n} ${n === 1 ? 'download' : 'downloads'} queued`],
    [paused, (n) => `${n} ${n === 1 ? 'encode' : 'encodes'} paused`],
    [countJobs((status) => status === 'paused_schedule'), (n) => `${n} waiting for the schedule`],
    [countDownloads('paused'), (n) => `${n} ${n === 1 ? 'download' : 'downloads'} paused`],
    [countDownloads('stalled'), (n) => `${n} ${n === 1 ? 'download' : 'downloads'} stalled`],
  ].filter(([count]) => count > 0).map(([count, phrase]) => phrase(count));
}

export function formatAgo(value, nowMs = Date.now()) {
  const at = Date.parse(value ?? '');
  if (!Number.isFinite(at)) return null;
  const minutes = Math.max(0, Math.floor((nowMs - at) / 60000));
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.floor(minutes / 60)} h ago`;
  return `${Math.floor(minutes / 1440)} days ago`;
}

/**
 * When this library was last scanned by hand, from the event log. Automatic
 * scans leave no event, so this is only ever "the last manual scan".
 */
export function lastManualScanAt(library, logs = []) {
  const times = logs
    .filter((log) => log.event_type === 'library_scan_summary' && (
      log.details?.library_name === library.name || log.details?.library_names?.includes?.(library.name)
    ))
    .map((log) => log.created_at)
    .filter((value) => Number.isFinite(Date.parse(value ?? '')));
  return times.sort((left, right) => Date.parse(right) - Date.parse(left))[0] ?? null;
}

/**
 * Make the Jobs page open on one file: it reads its view and search box from
 * these saved preferences when it mounts.
 */
export function showInJobsQueue(filePath) {
  const prefs = {
    ...loadJobsUiPrefs(),
    jobsView: 'queue',
    queueSearch: extractTitleYear(filePath).title,
  };
  window.localStorage.setItem(JOBS_UI_PREFS_KEY, JSON.stringify(prefs));
}
