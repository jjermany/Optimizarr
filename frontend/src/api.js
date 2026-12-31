export const API_BASE = import.meta.env.VITE_API_BASE ?? '/api';

function getCookie(name) {
  if (typeof document === 'undefined') return null;
  const escaped = name.replace(/[$()*+./?[\\\]^{|}-]/g, '\\$&');
  const match = document.cookie.match(new RegExp(`(?:^|; )${escaped}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

export function formatErrorDetail(detail) {
  if (typeof detail === 'string') return detail.trim() || undefined;
  if (Array.isArray(detail)) {
    const parts = detail.map((item) => {
      if (typeof item === 'string') return item;
      if (!item || typeof item !== 'object') return '';
      const msg = item.msg ?? item.message ?? '';
      const loc = Array.isArray(item.loc)
        ? item.loc.filter((part) => part !== 'body' && part !== 'query').join('.')
        : '';
      return loc && msg ? `${loc}: ${msg}` : String(msg || loc);
    }).filter(Boolean);
    return parts.length ? parts.join('; ') : undefined;
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string' && detail.message.trim()) {
    return detail.message.trim();
  }
  return undefined;
}

async function request(path, options) {
  const { headers: extraHeaders, ...restOptions } = options || {};
  const method = String(restOptions.method || 'GET').toUpperCase();
  const headers = { 'Content-Type': 'application/json', ...(extraHeaders || {}) };
  if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
    const csrfToken = getCookie('optimizarr_csrf');
    if (csrfToken) headers['X-CSRF-Token'] = csrfToken;
  }

  const response = await fetch(`${API_BASE}${path}`, {
    credentials: 'include',
    ...restOptions,
    headers,
  });

  if (!response.ok) {
    let detail;
    const bodyText = await response.text().catch(() => '');
    const contentType = response.headers.get('content-type') ?? '';
    if (contentType.includes('application/json')) {
      try {
        const payload = JSON.parse(bodyText);
        detail = formatErrorDetail(payload?.detail);
      } catch {
        // not valid JSON, fall through to raw text
      }
    }

    if (!detail) {
      detail = bodyText.trim();
    }

    const error = new Error(detail || `Request failed: ${response.status}`);
    error.status = response.status;
    throw error;
  }

  if (response.status === 204) {
    return null;
  }

  const contentType = response.headers.get('content-type') ?? '';
  if (!contentType.includes('application/json')) {
    return null;
  }

  return response.json();
}

export function fetchMetrics() {
  return request('/metrics');
}

export function fetchAuthStatus() {
  return request('/auth/status');
}

export function fetchAccountSettings() {
  return request('/auth/account');
}

export function createTotpSecret(username) {
  return request('/auth/totp/secret', {
    method: 'POST',
    body: JSON.stringify({ username }),
  });
}

export function bootstrapAuth(payload) {
  return request('/auth/bootstrap', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function login(payload) {
  return request('/auth/login', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function logout() {
  return request('/auth/logout', { method: 'POST' });
}

export function updateAccountSettings(payload) {
  return request('/auth/account', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function enableAccountTwoFactor(payload) {
  return request('/auth/account/2fa/enable', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function disableAccountTwoFactor(payload) {
  return request('/auth/account/2fa/disable', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function fetchJobs() {
  return request('/jobs');
}

export function fetchQueueSnapshot() {
  return request('/queue/snapshot');
}

export function fetchLibraries() {
  return request('/libraries');
}

export function createLibrary(payload) {
  return request('/libraries', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function updateLibrary(libraryId, payload) {
  return request(`/libraries/${libraryId}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function deleteLibrary(libraryId) {
  return request(`/libraries/${libraryId}`, { method: 'DELETE' });
}

export function scanLibrary(libraryId) {
  return request(`/libraries/${libraryId}/scan`, { method: 'POST' });
}

export function fetchLibraryProfile(libraryId) {
  return request(`/libraries/${libraryId}/profile`);
}

export function fetchEncoders() {
  return request('/encoders');
}

export function updateLibraryProfile(libraryId, payload) {
  return request(`/libraries/${libraryId}/profile`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function cancelJob(jobId) {
  return request(`/jobs/${jobId}/cancel`, { method: 'POST' });
}

export function retryJob(jobId) {
  return request(`/jobs/${jobId}/retry`, { method: 'POST' });
}

export function requeueJob(jobId) {
  return request(`/jobs/${jobId}/requeue`, { method: 'POST' });
}

export function pauseJob(jobId) {
  return request(`/jobs/${jobId}/pause`, { method: 'POST' });
}

export function resumeJob(jobId) {
  return request(`/jobs/${jobId}/resume`, { method: 'POST' });
}

export function startJob(jobId) {
  return request(`/jobs/${jobId}/start`, { method: 'POST' });
}

export function abortJob(jobId) {
  return request(`/jobs/${jobId}/abort`, { method: 'POST' });
}

export function discardJobProgress(jobId) {
  return request(`/jobs/${jobId}/discard-progress`, { method: 'POST' });
}


export function deleteJob(jobId) {
  return request(`/jobs/${jobId}`, { method: 'DELETE' });
}

export function abortAllJobs() {
  return request('/jobs/abort-all', { method: 'POST' });
}

export function cancelAllQueued() {
  return request('/jobs/cancel-all-queued', { method: 'POST' });
}

export function purgeHistory() {
  return request('/jobs/remove-all', { method: 'POST' });
}

export function pauseQueue() {
  return request('/queue/pause', { method: 'POST' });
}

export function resumeQueue() {
  return request('/queue/resume', { method: 'POST' });
}

export function clearQueue() {
  return request('/queue/clear', { method: 'POST' });
}

export function fetchQueueStatus() {
  return request('/queue/status');
}

export function fetchSettings() {
  return request('/settings');
}

export function fetchLogs(limit = 200) {
  return request(`/logs?limit=${encodeURIComponent(limit)}`);
}

export function fetchAppLog(limit = 1000, level = '') {
  const levelQuery = level ? `&level=${encodeURIComponent(level)}` : '';
  return request(`/logs/app?limit=${encodeURIComponent(limit)}${levelQuery}`);
}

export const APP_LOG_DOWNLOAD_URL = `${API_BASE}/logs/app/download`;

export function clearLogs() {
  return request('/logs', { method: 'DELETE' });
}

export function updateSettings(payload) {
  return request('/settings', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}


export function fetchNotificationSettings() {
  return request('/notifications/settings');
}

export function updateNotificationSettings(payload) {
  return request('/notifications/settings', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function sendTestNotification(agent) {
  const path = agent ? `/notifications/test/${agent}` : '/notifications/test';
  return request(path, { method: 'POST' });
}

export function runRecovery() {
  return request('/recovery/run', { method: 'POST' });
}

export function runCleanup() {
  return request('/cleanup/run', { method: 'POST' });
}

export function runOptimizedCleanup() {
  return request('/cleanup/optimized', { method: 'POST' });
}

export function runDuplicateOptimizedCleanup() {
  return request('/cleanup/optimized/duplicates', { method: 'POST' });
}

export function fetchPlexSettings() {
  return request('/plex/settings');
}

export function fetchPlexLibraries() {
  return request('/plex/libraries');
}

export function updatePlexSettings(payload) {
  return request('/plex/settings', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function testPlexConnection() {
  return request('/plex/test', { method: 'POST' });
}

export function fetchProwlarrSettings() {
  return request('/prowlarr/settings');
}

export function updateProwlarrSettings(payload) {
  return request('/prowlarr/settings', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function testProwlarrConnection() {
  return request('/prowlarr/test', { method: 'POST' });
}

export function fetchQBittorrentSettings() {
  return request('/download-client/qbittorrent');
}

export function updateQBittorrentSettings(payload) {
  return request('/download-client/qbittorrent', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function testQBittorrentConnection() {
  return request('/download-client/qbittorrent/test', { method: 'POST' });
}

export function fetchSabnzbdSettings() {
  return request('/download-client/sabnzbd');
}

export function updateSabnzbdSettings(payload) {
  return request('/download-client/sabnzbd', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function testSabnzbdConnection() {
  return request('/download-client/sabnzbd/test', { method: 'POST' });
}

export function fetchDownloadJobs() {
  return request('/download-jobs');
}

export function fetchDirs(path) {
  const qs = path ? `?path=${encodeURIComponent(path)}` : '';
  return request(`/fs/dirs${qs}`);
}

export function removeAndResetDownloadJob(jobId) {
  return request(`/download-jobs/${jobId}/cancel`, { method: 'POST' });
}

export function deleteDownloadJob(jobId, removeFromClient = false) {
  return request(`/download-jobs/${jobId}${removeFromClient ? '?remove_from_client=true' : ''}`, { method: 'DELETE' });
}

export function deleteAllDownloadJobs() {
  return request('/download-jobs', { method: 'DELETE' });
}

export function pauseDownloadJob(jobId) {
  return request(`/download-jobs/${jobId}/pause`, { method: 'POST' });
}

export function resumeDownloadJob(jobId) {
  return request(`/download-jobs/${jobId}/resume`, { method: 'POST' });
}

export function retryDownloadJob(jobId) {
  return request(`/download-jobs/${jobId}/retry`, { method: 'POST' });
}

export function encodeStoppedDownloadJob(jobId) {
  return request(`/download-jobs/${jobId}/encode`, { method: 'POST' });
}

export function importReviewedDownload(jobId, selectedFilePath) {
  return request(`/download-jobs/${jobId}/review/import`, {
    method: 'POST',
    body: JSON.stringify({ selected_file_path: selectedFilePath }),
  });
}

export function retryReviewedDownload(jobId) {
  return request(`/download-jobs/${jobId}/review/retry`, { method: 'POST' });
}

export function fallbackReviewedDownload(jobId) {
  return request(`/download-jobs/${jobId}/review/fallback`, { method: 'POST' });
}

export function deleteDownloadedFile(jobId, retry = false) {
  return request(`/download-jobs/${jobId}/delete-file`, {
    method: 'POST',
    body: JSON.stringify({ retry }),
  });
}
