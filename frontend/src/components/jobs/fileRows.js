import { extractTitleYear } from '../../lib/appUtils';
import { downloadPreferenceScore, encodeStatusRank, normalizedPath } from '../../queueSorting';
import { currentRoute, endedAt, fileLifecycle, isActiveDownload, isActiveJob, statusOf } from './lifecycle';

// One row per file: its encode job and its download job, found by the path of
// the file. Never by title and year, which whole TV shows share.

// The record that stands for the file: one that is still going beats any that
// has ended, then the one furthest along, then the latest.
function pick(records, isActive, compareActive) {
  return records.reduce((best, record) => {
    if (!best) return record;
    if (isActive(record) !== isActive(best)) return isActive(record) ? record : best;
    const delta = isActive(record) ? compareActive(record, best) : endedAt(best) - endedAt(record);
    return (delta || best.id - record.id) < 0 ? record : best;
  }, null);
}

const downloadScore = (download) => (statusOf(download) === 'needs_review' ? 60 : downloadPreferenceScore(download));

/**
 * Groups all records into one row per file. Rows from `previousRows` (the Map
 * this returned last time) are reused when nothing about the file changed, so
 * memoized rows can skip rendering.
 */
export function buildFileRows(jobs, downloads, previousRows = new Map()) {
  const files = new Map();
  const pathByJobId = new Map();
  const fileFor = (path, fallbackKey) => {
    const key = normalizedPath(path) || fallbackKey;
    if (!files.has(key)) files.set(key, { path, jobs: [], downloads: [] });
    return files.get(key);
  };
  for (const job of jobs) {
    fileFor(job.source_path, `encode:${job.id}`).jobs.push(job);
    pathByJobId.set(job.id, job.source_path);
  }
  for (const download of downloads) {
    // The encode that replaced this download can belong to another copy of the same title.
    const handedOver = ['waiting_encode', 'fallback_queued'].includes(statusOf(download));
    const path = (handedOver && pathByJobId.get(download.encode_job_id)) || download.source_file_path;
    fileFor(path, `download:${download.id}`).downloads.push(download);
  }

  const rows = new Map();
  for (const [key, file] of files) {
    const job = pick(file.jobs, isActiveJob, (a, b) => encodeStatusRank(a.status) - encodeStatusRank(b.status));
    const downloadJob = pick(file.downloads, isActiveDownload, (a, b) => downloadScore(b) - downloadScore(a));
    // Closed on purpose when the encode took over; without that encode there is nothing to show.
    if (!job && statusOf(downloadJob) === 'fallback_queued') continue;

    const activeJobIds = file.jobs.filter(isActiveJob).map(({ id }) => id);
    const activeDownloadIds = file.downloads.filter(isActiveDownload).map(({ id }) => id);
    const jobIds = file.jobs.map(({ id }) => id);
    const downloadIds = file.downloads.map(({ id }) => id);
    const signature = JSON.stringify([jobIds, downloadIds, activeJobIds, activeDownloadIds]);
    const previous = previousRows.get(key);
    if (previous && previous.job === job && previous.downloadJob === downloadJob && previous.signature === signature) {
      rows.set(key, previous);
      continue;
    }

    const route = currentRoute(job, downloadJob);
    const record = route === 'download' ? downloadJob : (job ?? downloadJob);
    const isDownloadRecord = record === downloadJob;
    rows.set(key, {
      key,
      path: file.path,
      libraryId: record.library_id ?? job?.library_id ?? downloadJob?.library_id ?? null,
      route,
      group: fileLifecycle({ job, downloadJob }).group,
      job,
      downloadJob,
      jobIds,
      downloadIds,
      activeJobIds,
      activeDownloadIds,
      signature,
      // What the shared queue and history comparators need to know.
      sortItem: {
        id: record.id,
        status: record.status,
        created_at: record.created_at ?? downloadJob?.created_at,
        completed_at: record.completed_at,
        client_queue_position: record.client_queue_position,
        source_path: file.path,
        source_file_path: file.path,
        _itemType: isDownloadRecord ? 'download' : 'encode',
        _historyType: route,
      },
    });
  }
  return rows;
}

export function rowMatchesSearch(row, search, libraryName = '') {
  const needle = String(search ?? '').trim().toLowerCase();
  if (!needle) return true;
  const { title, year } = extractTitleYear(row.path);
  return [
    title,
    year,
    libraryName,
    row.path,
    ...row.jobIds,
    ...row.downloadIds,
    statusOf(row.sortItem).replace(/_/g, ' '),
    statusOf(row.sortItem),
    row.downloadJob?.release_name,
    row.route === 'download' ? row.downloadJob?.error_message : row.job?.error_message,
  ].some((value) => String(value ?? '').toLowerCase().includes(needle));
}
