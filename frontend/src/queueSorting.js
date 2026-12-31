const ENCODE_WORKING_STATUSES = new Set(['starting', 'running', 'preflight', 'aborting']);
const DOWNLOAD_WORKING_STATUSES = new Set(['checking', 'searching', 'downloading', 'repairing', 'unpacking', 'moving', 'importing']);
const DOWNLOAD_WAITING_ENCODE_STATUSES = new Set(['waiting_encode']);

function queueItemPath(item) {
  return item._itemType === 'download' ? item.source_file_path : item.source_path;
}

export function normalizedPath(pathValue) {
  return String(pathValue || '').trim().replace(/\\/g, '/').replace(/\/+$/g, '').toLowerCase();
}

function queueItemYear(item, extractTitleYear) {
  return extractTitleYear(queueItemPath(item)).year;
}

function compareById(left, right, direction = 'asc') {
  const idDelta = direction === 'desc' ? right.id - left.id : left.id - right.id;
  if (idDelta !== 0) return idDelta;
  if (left._itemType !== right._itemType) return left._itemType.localeCompare(right._itemType);
  return queueItemPath(left).localeCompare(queueItemPath(right));
}

function compareByCreatedAt(left, right, direction = 'asc') {
  const leftTs = Date.parse(left.created_at || '') || 0;
  const rightTs = Date.parse(right.created_at || '') || 0;
  const tsDelta = direction === 'desc' ? rightTs - leftTs : leftTs - rightTs;
  if (tsDelta !== 0) return tsDelta;
  return compareById(left, right, direction);
}

function clientQueuePosition(item) {
  const rawPosition = item.client_queue_position;
  if (rawPosition === null || rawPosition === undefined || rawPosition === '') return null;
  const position = Number(rawPosition);
  return Number.isFinite(position) && position >= 0 ? position : null;
}

export function encodeStatusRank(statusValue) {
  const status = String(statusValue || '').toLowerCase();
  if (ENCODE_WORKING_STATUSES.has(status)) return 0;
  if (status === 'paused' || status === 'paused_schedule') return 1;
  if (status === 'queued') return 2;
  return 3;
}

export function downloadPreferenceScore(item) {
  const status = String(item.status || '').toLowerCase();
  const phaseScore = ['importing', 'moving', 'repairing', 'unpacking'].includes(status)
    ? 50
    : status === 'downloading'
      ? 40
      : DOWNLOAD_WORKING_STATUSES.has(status)
        ? 30
        : ['queued', 'paused'].includes(status)
          ? 20
          : status === 'pending' ? 10 : 0;
  return phaseScore + (item.progress_observed ? 4 : 0) + (item.download_hash ? 2 : 0);
}

function queuePinRank(item) {
  const status = String(item.status || '').toLowerCase();
  if (item._itemType === 'download') {
    if (DOWNLOAD_WORKING_STATUSES.has(status)) return 0;
    if (status === 'queued') return 2;
    if (DOWNLOAD_WAITING_ENCODE_STATUSES.has(status)) return 3;
  } else if (ENCODE_WORKING_STATUSES.has(status)) {
    return 1;
  }
  return 4;
}

function comparePinnedDownloadItems(left, right) {
  const leftPosition = clientQueuePosition(left);
  const rightPosition = clientQueuePosition(right);
  if (leftPosition !== null && rightPosition !== null && leftPosition !== rightPosition) {
    return leftPosition - rightPosition;
  }
  if (leftPosition !== null && rightPosition === null) return -1;
  if (rightPosition !== null && leftPosition === null) return 1;

  const leftTs = Date.parse(left.created_at || '') || 0;
  const rightTs = Date.parse(right.created_at || '') || 0;
  if (leftTs !== rightTs) return leftTs - rightTs;
  return compareById(left, right, 'asc');
}

export function compareQueueItemsBySortOption(left, right, sortOption, extractTitleYear) {
  if (sortOption === 'newest') {
    return compareByCreatedAt(left, right, 'desc');
  }

  if (sortOption === 'year_newest' || sortOption === 'year_oldest') {
    const leftYear = queueItemYear(left, extractTitleYear);
    const rightYear = queueItemYear(right, extractTitleYear);
    if (leftYear && rightYear) {
      return sortOption === 'year_newest'
        ? Number(rightYear) - Number(leftYear)
        : Number(leftYear) - Number(rightYear);
    }
    if (leftYear) return -1;
    if (rightYear) return 1;
    return compareByCreatedAt(left, right, sortOption === 'year_newest' ? 'desc' : 'asc');
  }

  return compareByCreatedAt(left, right, 'asc');
}

export function compareQueueItems(left, right, { sortOption, extractTitleYear, pinActiveFirst = true }) {
  if (pinActiveFirst) {
    const leftPinRank = queuePinRank(left);
    const rightPinRank = queuePinRank(right);
    if (leftPinRank !== rightPinRank) return leftPinRank - rightPinRank;
    if (leftPinRank === 0 || leftPinRank === 2) return comparePinnedDownloadItems(left, right);
    if (leftPinRank === 1 || leftPinRank === 3) return compareByCreatedAt(left, right, 'asc');
  }
  return compareQueueItemsBySortOption(left, right, sortOption, extractTitleYear);
}

export function buildUnifiedQueueItems({
  encodeItems,
  downloadItems,
  sortOption,
  extractTitleYear,
  pinActiveFirst = false,
  dedupeSourcePaths = undefined,
}) {
  // Multiple backend rows can briefly represent the same routed operation.
  // Collapse them before rendering and prefer the row furthest through the
  // client lifecycle, using the oldest id as a deterministic tie-breaker.
  const preferredDownloadByPath = new Map();
  for (const item of downloadItems) {
    const pathKey = normalizedPath(item.source_file_path) || `download:${item.id}`;
    const key = `${item.library_id ?? ''}:${pathKey}`;
    const existing = preferredDownloadByPath.get(key);
    if (
      !existing
      || downloadPreferenceScore(item) > downloadPreferenceScore(existing)
      || (downloadPreferenceScore(item) === downloadPreferenceScore(existing) && item.id < existing.id)
    ) {
      preferredDownloadByPath.set(key, item);
    }
  }
  const logicalDownloadItems = [...preferredDownloadByPath.values()];
  const logicalDownloadByPath = new Map(
    logicalDownloadItems.map((item) => [
      `${item.library_id ?? ''}:${normalizedPath(item.source_file_path)}`,
      item,
    ]),
  );
  const activeDownloadSources = new Set(
    logicalDownloadItems
      .map((item) => normalizedPath(item.source_file_path))
      .filter(Boolean),
  );
  const dedupeSources = new Set(activeDownloadSources);
  for (const sourcePath of dedupeSourcePaths ?? []) {
    const normalized = normalizedPath(sourcePath);
    if (normalized) dedupeSources.add(normalized);
  }

  const activeEncodePaths = new Set();
  const encodePathById = new Map(encodeItems.map((item) => [item.id, normalizedPath(item.source_path)]));
  for (const item of encodeItems) {
    if (!ENCODE_WORKING_STATUSES.has(String(item.status || '').toLowerCase())) continue;
    const sourcePath = String(item.source_path || '').trim();
    if (sourcePath) activeEncodePaths.add(normalizedPath(sourcePath));
  }

  const preferredEncodeByPath = new Map();
  for (const item of encodeItems) {
    const sourcePath = String(item.source_path || '').trim();
    if (!sourcePath) continue;
    const normalizedSourcePath = normalizedPath(sourcePath);
    const existing = preferredEncodeByPath.get(normalizedSourcePath);
    if (!existing) {
      preferredEncodeByPath.set(normalizedSourcePath, item);
      continue;
    }

    const statusDelta = encodeStatusRank(item.status) - encodeStatusRank(existing.status);
    if (statusDelta < 0) {
      preferredEncodeByPath.set(normalizedSourcePath, item);
      continue;
    }
    if (statusDelta > 0) continue;

    const createdDelta = compareByCreatedAt(item, existing, 'desc');
    if (createdDelta < 0) {
      preferredEncodeByPath.set(normalizedSourcePath, item);
      continue;
    }

    if (createdDelta === 0 && item.id > existing.id) {
      preferredEncodeByPath.set(normalizedSourcePath, item);
    }
  }

  const dedupedEncodeItems = encodeItems.filter((item) => {
    const sourcePath = String(item.source_path || '').trim();
    if (sourcePath) {
      const preferred = preferredEncodeByPath.get(normalizedPath(sourcePath));
      if (preferred && preferred.id !== item.id) return false;
    }
    if (!sourcePath || !dedupeSources.has(normalizedPath(sourcePath))) return true;
    // Keep truly active encode rows visible even if a download row exists.
    return ENCODE_WORKING_STATUSES.has(String(item.status || '').toLowerCase());
  });
  const dedupedDownloadItems = logicalDownloadItems.filter((item) => {
    const sourcePath = String(item.source_file_path || '').trim();
    if (sourcePath && activeEncodePaths.has(normalizedPath(sourcePath))) return false;
    if (!DOWNLOAD_WAITING_ENCODE_STATUSES.has(String(item.status || '').toLowerCase())) return true;
    // The encode that stands in for this download can belong to another copy of
    // the title, so follow the link. Title and year match whole TV shows.
    const linkedPath = encodePathById.get(item.encode_job_id);
    return linkedPath === undefined || linkedPath === normalizedPath(sourcePath);
  });

  const merged = [
    ...dedupedEncodeItems.map((item) => ({
      ...item,
      _itemType: 'encode',
      _logicalKey: `queue:${item.library_id ?? ''}:${normalizedPath(item.source_path) || `encode:${item.id}`}`,
      _routePhase: 'encoding',
      _downloadJob: logicalDownloadByPath.get(`${item.library_id ?? ''}:${normalizedPath(item.source_path)}`),
    })),
    ...dedupedDownloadItems.map((item) => ({
      ...item,
      _itemType: 'download',
      _logicalKey: `queue:${item.library_id ?? ''}:${normalizedPath(item.source_file_path) || `download:${item.id}`}`,
      _routePhase: String(item.status || 'pending').toLowerCase(),
    })),
  ];

  return merged.sort((left, right) => compareQueueItems(left, right, { sortOption, extractTitleYear, pinActiveFirst }));
}
