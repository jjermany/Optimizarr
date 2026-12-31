import { formatDownloadClient, getDisplayTitle, progressFromJob } from '../../lib/appUtils';
import { isActiveJob, statusOf } from './lifecycle';

// What a row's button does: either a command to run at once, or a question to
// ask first. Commands are carried out by JobsPage, which maps them onto the
// handlers in App.
//
// { command } | { confirm: { title, lines, choices: [{ label, variant, command }] } }

const LEAVES_LIST = 'The file leaves the list. A later library scan can add it again.';
const ORIGINAL_SAFE = 'The original file is not changed.';

function clientOf(download) {
  return formatDownloadClient(download?.client_type) ?? 'the download client';
}

function encodedSoFar(job) {
  const percent = job ? progressFromJob(job) : 0;
  return percent > 0 ? `The part encoded so far (${percent}%) is deleted.` : null;
}

// What the backend does to the download in the client: it removes what
// Optimizarr added there, but never a finished torrent, which keeps seeding.
function clientRemoval(download) {
  if (!download?.download_hash) return null;
  const client = clientOf(download);
  // A download that ended here may have finished in the client since.
  const mayHaveFinished = Number(download.progress_percent) >= 100
    || ['importing', 'stalled', 'failed', 'timed_out'].includes(statusOf(download));
  if (download.client_type === 'qbittorrent' && mayHaveFinished) {
    return 'If the torrent has finished, it stays in qBittorrent and keeps seeding; otherwise it is deleted there with its files, unless another app added it.';
  }
  return `The download and its files are deleted from ${client}, unless another app added it there.`;
}

/** Whether a download that ended without an import can still be deleted from its client. */
export function canDeleteInClient({ route, downloadJob }) {
  return route === 'download'
    && Boolean(downloadJob.download_hash)
    && !downloadJob.imported_file_path
    && ['failed', 'timed_out'].includes(statusOf(downloadJob));
}

/** What to tell the user after a removal; `result` is what the backend says became of the download. */
export function removalMessage(result, download) {
  const client = clientOf(download);
  switch (result) {
    case 'removed': return `Removed from the list and deleted from ${client}.`;
    case 'finished': return `Removed from the list. The torrent has finished, so it stays in ${client}.`;
    case 'left': return `Removed from the list. The download was left in ${client}.`;
    case 'gone': return `Removed from the list. The download was no longer in ${client}.`;
    default: return 'Removed from the list.';
  }
}

const ask = (title, lines, choices) => ({ confirm: { title, lines: lines.filter(Boolean), choices } });

function stopEncode(row, downloadEnabled) {
  const { job, downloadJob } = row;
  // A file that already has a download going cannot be searched for as well.
  const canSearch = downloadEnabled
    && (!downloadJob || ['waiting_encode', 'fallback_queued', 'failed', 'timed_out'].includes(statusOf(downloadJob)));
  const discard = { type: 'job', action: 'discard', id: job.id };
  return ask(
    'Stop this encode?',
    [encodedSoFar(job) ?? 'Anything encoded so far is deleted.', ORIGINAL_SAFE, 'The file moves to History, where you can retry it.'],
    [
      { label: 'Stop encode', variant: 'danger', command: { type: 'job', action: 'abort', id: job.id } },
      canSearch
        ? { label: 'Stop and search for a download', variant: 'secondary', command: discard }
        : { label: 'Stop and start over', variant: 'secondary', command: discard },
    ],
  );
}

function stopDownload(row) {
  const { downloadJob } = row;
  const inClient = Boolean(downloadJob.download_hash);
  const removeActive = { type: 'removeFile', jobIds: row.activeJobIds, downloadIds: row.activeDownloadIds };
  const staysInHistory = row.jobIds.length > row.activeJobIds.length || row.downloadIds.length > row.activeDownloadIds.length;
  return ask(
    inClient ? 'Stop this download?' : 'Stop this search?',
    [
      clientRemoval(downloadJob),
      ORIGINAL_SAFE,
      inClient && `“Remove from list only” leaves the download running in ${clientOf(downloadJob)}.`,
      staysInHistory ? 'The file goes back to its earlier entry in the list.' : LEAVES_LIST,
    ],
    [
      { label: inClient ? 'Stop download' : 'Stop search', variant: 'danger', command: { ...removeActive, stopInClient: true } },
      ...(inClient
        ? [{ label: 'Remove from list only', variant: 'secondary', command: removeActive }]
        : []),
    ],
  );
}

function retry(row, downloadEnabled) {
  const { job, downloadJob, route } = row;
  if (route === 'encode') {
    if (statusOf(job) === 'aborting') {
      return ask(
        'Retry this encode?',
        ['Anything encoded so far is deleted.', ORIGINAL_SAFE],
        [{ label: downloadEnabled ? 'Search for a download' : 'Start over', variant: 'danger', command: { type: 'job', action: 'discard', id: job.id } }],
      );
    }
    if (statusOf(job) === 'interrupted') return { command: { type: 'job', action: 'requeue', id: job.id } };
    if (job && !isActiveJob(job)) return { command: { type: 'job', action: 'retry', id: job.id } };
    // Waiting to encode because nothing was found: search once more.
    return { command: { type: 'searchAgain', id: downloadJob.id } };
  }

  const { id } = downloadJob;
  const status = statusOf(downloadJob);
  if (status === 'needs_review') {
    return ask(
      'Reject this download and retry?',
      [clientRemoval(downloadJob), 'Optimizarr then searches for a different release.'],
      [{ label: 'Reject and retry', variant: 'danger', command: { type: 'review', action: 'retry', id } }],
    );
  }
  if (status === 'file_deleted') return { command: { type: 'deleteFile', id, retry: true } };
  if (status === 'complete') {
    return ask(
      'Retry this download?',
      [
        `The imported file is deleted from the library: ${downloadJob.imported_file_path}`,
        'Optimizarr then searches for a different release.',
        downloadJob.client_type === 'qbittorrent' && 'The torrent stays in qBittorrent and keeps seeding.',
        ORIGINAL_SAFE,
      ],
      [{ label: 'Delete file and retry', variant: 'danger', command: { type: 'deleteFile', id, retry: true } }],
    );
  }
  const command = { type: ['failed', 'timed_out', 'stalled'].includes(status) ? 'retryDownload' : 'searchAgain', id };
  if (!downloadJob.download_hash) return { command };
  return ask(
    'Retry this download?',
    [clientRemoval(downloadJob), 'Optimizarr then searches for a release again.'],
    [{ label: 'Retry', variant: 'danger', command }],
  );
}

function encodeInstead({ downloadJob }) {
  const { id } = downloadJob;
  if (statusOf(downloadJob) !== 'needs_review') return { command: { type: 'encodeInstead', id } };
  return ask(
    'Encode the original instead?',
    [clientRemoval(downloadJob), 'Optimizarr then encodes the original file.'],
    [{ label: 'Encode instead', variant: 'danger', command: { type: 'review', action: 'fallback', id } }],
  );
}

function remove(row) {
  const { job, downloadJob, route, group } = row;
  const status = statusOf(route === 'download' ? downloadJob : job ?? downloadJob);
  const command = { type: 'removeFile', jobIds: row.jobIds, downloadIds: row.downloadIds };

  if (group === 'history') {
    const importedPath = status === 'complete' && route === 'download' ? downloadJob.imported_file_path : null;
    return ask(
      'Remove from History?',
      [
        'The history entry is deleted. Files in the library are not changed.',
        importedPath && `To delete the imported file instead (${importedPath}), choose “Delete file”. The entry then stays, so the file is not downloaded again.`,
        importedPath && downloadJob.client_type === 'qbittorrent' && 'The torrent stays in qBittorrent and keeps seeding either way.',
      ],
      [
        { label: 'Remove', variant: 'danger', command },
        ...(importedPath ? [{ label: 'Delete file', variant: 'secondary', command: { type: 'deleteFile', id: downloadJob.id, retry: false } }] : []),
      ],
    );
  }
  if (status === 'needs_review') {
    return ask(
      'Remove this download?',
      [clientRemoval(downloadJob), 'Nothing is imported.', ORIGINAL_SAFE, LEAVES_LIST],
      [{ label: 'Remove', variant: 'danger', command: { ...command, stopInClient: true } }],
    );
  }
  const deletable = canDeleteInClient(row);
  return ask(
    'Remove this file from the list?',
    [
      job && isActiveJob(job) ? encodedSoFar(job) : null,
      deletable && `“Remove” leaves the download in ${clientOf(downloadJob)}. “Remove and delete download” also deletes it there:`,
      deletable && clientRemoval(downloadJob),
      !deletable && route === 'download' && downloadJob.download_hash && `This does not remove the download from ${clientOf(downloadJob)}.`,
      ORIGINAL_SAFE,
      LEAVES_LIST,
    ],
    deletable
      ? [
        { label: 'Remove and delete download', variant: 'danger', command: { ...command, deleteInClient: downloadJob.id } },
        { label: 'Remove', variant: 'secondary', command },
      ]
      : [{ label: 'Remove', variant: 'danger', command }],
  );
}

/** Emptying History, which also takes the failed files off the queue. */
export function removeHistoryConfirm({ historyTotal, failedCount, deletableIds, onPurgeHistory }) {
  const files = (count, noun) => `${count} ${noun}${count === 1 ? '' : 's'}`;
  const choice = (label, variant, ids) => ({ label, variant, command: { type: 'bulk', run: () => onPurgeHistory(ids) } });
  const some = deletableIds.length > 0;
  return ask(
    `Remove ${files(historyTotal + failedCount, 'finished file')}?`,
    [
      failedCount > 0
        ? `This removes ${historyTotal} from History and ${failedCount} failed under Needs attention.`
        : 'This removes everything in History.',
      some
        ? 'Files in the library are not changed.'
        : 'Only the entries are deleted. Files in the library are not changed.',
      some && `“Remove all” leaves downloads in their client. “Remove all and delete failed downloads” also deletes ${files(deletableIds.length, 'failed download')} there with the files. Torrents that have finished keep seeding, and downloads added by another app are left alone.`,
    ],
    some
      ? [choice('Remove all and delete failed downloads', 'danger', deletableIds), choice('Remove all', 'secondary', [])]
      : [choice('Remove all', 'danger', [])],
  ).confirm;
}

/** The command or the confirmation behind one of the buttons fileLifecycle() put on a row. */
export function resolveRowAction(actionKey, row, { downloadEnabled = false } = {}) {
  const { job, downloadJob, route } = row;
  if (route === 'download' && ['pause', 'resume'].includes(actionKey)) {
    return { command: { type: 'pauseDownload', action: actionKey, id: downloadJob.id } };
  }
  switch (actionKey) {
    case 'pause': return { command: { type: 'job', action: 'pause', id: job.id } };
    case 'resume':
    case 'start': return { command: { type: 'job', action: 'start', id: job.id } };
    case 'encode': return encodeInstead(row);
    case 'review': return { command: { type: 'openReview' } };
    case 'stop': return route === 'encode' ? stopEncode(row, downloadEnabled) : stopDownload(row);
    case 'retry': return retry(row, downloadEnabled);
    case 'remove': return remove(row);
    default: return null;
  }
}

export function rowTitle(row) {
  return getDisplayTitle(row.path) || 'Unknown title';
}
