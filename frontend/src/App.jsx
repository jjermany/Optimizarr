import { useEffect, useMemo, useRef, useState } from 'react';
import {
  abortAllJobs,
  abortJob,
  bootstrapAuth,
  cancelAllQueued,
  cancelJob,
  createTotpSecret,
  clearQueue,
  removeAndResetDownloadJob,
  deleteDownloadJob,
  deleteDownloadedFile,
  discardJobProgress,
  encodeStoppedDownloadJob,
  createLibrary,
  deleteJob,
  deleteLibrary,
  fetchQBittorrentSettings,
  fetchSabnzbdSettings,
  fetchLibraries,
  fetchEncoders,
  fetchAccountSettings,
  fetchAuthStatus,
  fetchLibraryProfile,
  fetchLogs,
  fetchMetrics,
  fetchNotificationSettings,
  fetchPlexLibraries,
  fetchPlexSettings,
  fetchProwlarrSettings,
  fetchQueueSnapshot,
  fetchQueueStatus,
  fetchSettings,
  fallbackReviewedDownload,
  importReviewedDownload,
  login as loginRequest,
  logout as logoutRequest,
  pauseDownloadJob,
  pauseJob,
  pauseQueue,
  purgeHistory,
  requeueJob,
  resumeDownloadJob,
  resumeJob,
  resumeQueue,
  retryDownloadJob,
  retryReviewedDownload,
  retryJob,
  startJob,
  runCleanup,
  runDuplicateOptimizedCleanup,
  runOptimizedCleanup,
  runRecovery,
  scanLibrary,
  updateLibrary,
  updateLibraryProfile,
  updateSettings,
} from './api';
import AppShell from './components/AppShell';
import Notifications from './components/Notifications';
import { AuthLoadingScreen, LoginScreen, SetupScreen, WorkspaceLoadingScreen } from './components/AuthScreens';
import DashboardPage from './components/DashboardPage';
import LibrariesPage from './components/LibrariesPage';
import LibraryProfileEditor from './components/LibraryProfileEditor';
import QrCodeModal from './components/QrCodeModal';
import JobsPage from './components/JobsPage';
import { removalMessage } from './components/jobs/rowActions';
import LogsPage from './components/LogsPage';
import SettingsPage from './components/SettingsPage';
import { buildAttentionItems, buildNowItems, buildWaitingCounts, showInJobsQueue } from './lib/dashboard';
import { detailsPayload, profilePayload, scrollToLibraryEditor, validateLibraryEditor } from './lib/libraryProfile';
import { carryDismissal, pinnedOperationTtl } from './lib/pinnedOperation';
import useEventCallback from './lib/useEventCallback';
import { buildUnifiedQueueItems } from './queueSorting';
import { isWithinWindow } from './scheduleWindow';

import {
  WS_PATH,
  FALLBACK_AFTER_MS,
  SOCKET_STALE_AFTER_MS,
  REALTIME_BATCH_MS,
  FALLBACK_POLL_MS,
  ACTIVE_QUEUE_POLL_MS,
  METRICS_POLL_MS,
  QUEUE_RECONCILE_POLL_MS,
  RECONNECT_BASE_DELAY_MS,
  RECONNECT_MAX_DELAY_MS,
  PAGE_KEYS,
  TARGET_RESOLUTION_PRESETS,
  MIN_SOURCE_RESOLUTION_PRESETS,
  TERMINAL_STATUSES,
  ACTIVE_DL_STATUSES,
  QUEUE_DEDUPE_DL_STATUSES,
  LOG_REFRESH_SYSTEM_EVENTS,
  isActiveEncodeStatus,
  reconcileQueueState,
  libraryQueueCount,
  buildQrCodeDataUrl,
  normalizeDownloadJob,
  extractTitleYear,
  validateLibraryForm,
  libraryDetailsHaveChanges,
  libraryProfileHasChanges,
  buildLibraryProfileOverview,
  buildDashboardOperationalStatus,
  mergeLibraryScanProgress,
} from './lib/appUtils';
export * from './lib/appUtils';

import { DirBrowserModal } from './components/ui';

// ── Main App ─────────────────────────────────────────────────────────────────

const VALID_PAGES = new Set(Object.keys(PAGE_KEYS));

function pageFromHash() {
  // Settings keeps its tab after a slash: "#settings/downloads".
  const hash = window.location.hash.slice(1).split('/')[0];
  return VALID_PAGES.has(hash) ? hash : 'dashboard';
}

const countOf = (count, noun, pluralNoun = `${noun}s`) => `${count} ${count === 1 ? noun : pluralNoun}`;

export default function App() {
  const [activePage, setActivePage] = useState(pageFromHash);
  // Set by a link that opens Jobs on a given view; cleared on leaving Jobs so
  // the sidebar link goes back to the view remembered from last time.
  const [jobsInitialView, setJobsInitialView] = useState(null);
  useEffect(() => {
    if (activePage !== 'jobs') setJobsInitialView(null);
  }, [activePage]);
  const [metrics, setMetrics] = useState();
  const [queueState, setQueueState] = useState({ jobs: [], downloadJobs: [], jobTombstones: {}, downloadTombstones: {} });
  const { jobs, downloadJobs } = queueState;
  const [libraries, setLibraries] = useState([]);
  const [libraryProfiles, setLibraryProfiles] = useState({});
  const [settings, setSettings] = useState();
  const [accountSettings, setAccountSettings] = useState();
  const [logs, setLogs] = useState([]);
  const [loadingLogs, setLoadingLogs] = useState(false);
  const [notificationSettings, setNotificationSettings] = useState();
  const [plexSettings, setPlexSettings] = useState();
  const [plexLibraries, setPlexLibraries] = useState([]);
  const [prowlarrSettings, setProwlarrSettings] = useState();
  const [qbtSettings, setQbtSettings] = useState();
  const [sabSettings, setSabSettings] = useState();
  const [dirBrowser, setDirBrowser] = useState({ open: false, target: null, initialPath: null });
  const [selectedLibraryId, setSelectedLibraryId] = useState(null);
  const [profileDraft, setProfileDraft] = useState(null);
  const [profileBaseline, setProfileBaseline] = useState(null);
  const [targetResolutionCustom, setTargetResolutionCustom] = useState(false);
  const [minimumResolutionCustom, setMinimumResolutionCustom] = useState(false);
  const [profileErrors, setProfileErrors] = useState({});
  const [librarySaveError, setLibrarySaveError] = useState(null);
  const [savingProfile, setSavingProfile] = useState(false);
  // Unsaved name, path and enabled edits for the selected library.
  const [libraryEdits, setLibraryEdits] = useState({});
  const [libraryDraft, setLibraryDraft] = useState({ name: '', path: '/data/', enabled: true });
  const [libraryFormErrors, setLibraryFormErrors] = useState({});
  const [savingLibrary, setSavingLibrary] = useState(false);
  const [deletingLibraryId, setDeletingLibraryId] = useState(null);
  const [initialDataLoaded, setInitialDataLoaded] = useState(false);
  const [initialDataError, setInitialDataError] = useState(null);
  const [refreshingData, setRefreshingData] = useState(false);
  const [connectionStatus, setConnectionStatus] = useState('connecting');
  const [fallbackPollingEnabled, setFallbackPollingEnabled] = useState(false);
  const [queuePaused, setQueuePaused] = useState(false);
  const [workerStatus, setWorkerStatus] = useState(null);
  const [toasts, setToasts] = useState([]);
  const [pinnedOperation, setPinnedOperation] = useState(null);
  const [authStatus, setAuthStatus] = useState({ loading: true, setup_required: false, authenticated: false, username: null, two_factor_enabled: false });
  const [setupForm, setSetupForm] = useState({
    username: 'admin',
    bootstrapToken: '',
    password: '',
    confirmPassword: '',
    enableTwoFactor: false,
    totpSecret: '',
    totpUri: '',
    totpCode: '',
  });
  const [setupBusy, setSetupBusy] = useState(false);
  const [setupError, setSetupError] = useState(null);
  const [setupSecretBusy, setSetupSecretBusy] = useState(false);
  const [qrModal, setQrModal] = useState({ open: false, title: '', subtitle: '', secret: '', otpauthUrl: '' });
  const [qrImageDataUrl, setQrImageDataUrl] = useState('');
  const [qrImageBusy, setQrImageBusy] = useState(false);
  const [qrImageError, setQrImageError] = useState(null);
  const [loginForm, setLoginForm] = useState({ username: '', password: '', otpCode: '' });
  const [loginBusy, setLoginBusy] = useState(false);
  const [loginError, setLoginError] = useState(null);
  const [availableEncodersByCodec, setAvailableEncodersByCodec] = useState({});
  const [queuePageResetSignal, setQueuePageResetSignal] = useState(0);
  const [nowHour, setNowHour] = useState(() => new Date().getHours());
  const [pendingJobActions, setPendingJobActions] = useState({});
  const [pendingDownloadActions, setPendingDownloadActions] = useState({});
  const [hasUnsavedSettings, setHasUnsavedSettings] = useState(false);

  const wsRef = useRef();
  const queueStateRef = useRef({ jobs: [], downloadJobs: [], jobTombstones: {}, downloadTombstones: {} });
  const pendingJobUpdatesRef = useRef([]);
  const pendingDownloadUpdatesRef = useRef([]);
  const realtimeFlushTimerRef = useRef();
  const lastRealtimeJobStatusRef = useRef(new Map());
  const lastRealtimeDownloadStatusRef = useRef(new Map());
  const logsRefreshTimerRef = useRef();
  const refreshAllRequestIdRef = useRef(0);
  const refreshAllInFlightCountRef = useRef(0);
  const liveRefreshInFlightRef = useRef(false);
  const reconnectAttemptsRef = useRef(0);
  const reconnectTimerRef = useRef();
  const fallbackTimerRef = useRef();
  const queueSnapshotTimerRef = useRef();
  const intentionallyClosedRef = useRef(false);
  const toastTimersRef = useRef({});
  const pinnedOperationTimerRef = useRef();
  // Library refreshes overlap; an older reply must not replace a newer one.
  const librariesRequestIdRef = useRef(0);
  const librariesAppliedIdRef = useRef(0);

  // Mirror of queue state for timer callbacks that need the latest list
  // without re-subscribing (realtime batch flush).
  useEffect(() => {
    queueStateRef.current = queueState;
  }, [queueState]);

  // Stable-identity handler wrappers so memoized page components skip
  // re-renders caused by App re-creating functions each render.
  const onPushToast = useEventCallback((message, tone, options) => pushToast(message, tone, options));
  const onAuthExpired = useEventCallback(() => refreshAuthStatus());
  const onRefreshLogs = useEventCallback((options) => refreshLogs(options));
  const onJobAction = useEventCallback((action, jobId) => handleJobAction(action, jobId));
  const onCancelDownloadJob = useEventCallback((jobId) => handleCancelDownloadJob(jobId));
  const onPauseDownloadJob = useEventCallback((action, jobId) => handlePauseDownloadJob(action, jobId));
  const onRetryDownloadJob = useEventCallback((jobId) => handleRetryDownloadJob(jobId));
  const onEncodeDownloadJob = useEventCallback((jobId) => handleEncodeDownloadJob(jobId));
  const onReviewDownloadJob = useEventCallback((action, jobId, selectedFilePath) => handleReviewDownloadJob(action, jobId, selectedFilePath));
  const onRemoveFile = useEventCallback((target) => handleRemoveFile(target));
  const onDeleteDownloadedFile = useEventCallback((jobId, retry) => handleDeleteDownloadedFile(jobId, retry));
  const onCancelAllQueued = useEventCallback(() => handleCancelAllQueued());
  const onClearQueue = useEventCallback(() => handleClearQueue());
  const onAbortAllJobs = useEventCallback(() => handleAbortAllJobs());
  const onQueueAction = useEventCallback((action) => handleQueueAction(action));
  const onPurgeHistory = useEventCallback((deleteInClient) => handlePurgeHistory(deleteInClient));
  const onPersistQueueSort = useEventCallback((nextSort) => persistQueueSort(nextSort));
  const onShowQrCode = useEventCallback((payload) => openQrModal(payload));
  const onRecoveryRun = useEventCallback(() => handleRecoveryRun());
  const onCleanupRun = useEventCallback(() => handleCleanupRun());
  const onOptimizedCleanupRun = useEventCallback(() => handleOptimizedCleanupRun());
  const onDuplicateOptimizedCleanupRun = useEventCallback(() => handleDuplicateOptimizedCleanupRun());
  const onSettingsDirtyChange = useEventCallback((dirty) => setHasUnsavedSettings(Boolean(dirty)));
  const onSettingsSaved = useEventCallback(() => { settingsSaveCountRef.current += 1; });

  // Build a lookup map: library id → library name
  const libraryById = useMemo(
    () => Object.fromEntries(libraries.map((lib) => [lib.id, lib])),
    [libraries],
  );

  // Active queue jobs (non-terminal)
  const activeJobs = useMemo(
    () => jobs.filter((job) => !TERMINAL_STATUSES.has(job.status?.toLowerCase())),
    [jobs],
  );

  const activeDlQueueItems = useMemo(
    () => downloadJobs.filter((dj) => ACTIVE_DL_STATUSES.has(String(dj.status ?? '').toLowerCase())),
    [downloadJobs],
  );
  const hasActiveQueueWork = activeJobs.length > 0 || activeDlQueueItems.length > 0;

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

  // Count-only unified queue view for the header badge and dashboard; the
  // sort option does not affect the count, so 'default' keeps this stable.
  const unifiedAllQueueItems = useMemo(
    () => buildUnifiedQueueItems({
      encodeItems: activeJobs,
      downloadItems: activeDlQueueItems,
      sortOption: 'default',
      extractTitleYear,
      pinActiveFirst: true,
      dedupeSourcePaths: queueDedupeSourcePaths,
    }),
    [activeJobs, activeDlQueueItems, queueDedupeSourcePaths],
  );

  const queueCount = unifiedAllQueueItems.length;
  const workingDownloadStatuses = new Set(['checking', 'searching', 'downloading', 'repairing', 'unpacking', 'moving', 'importing']);
  const dashboardStatus = buildDashboardOperationalStatus({
    queuePaused,
    libraries,
    queueCount,
    workingCount: activeJobs.filter((job) => isActiveEncodeStatus(job.status)).length
      + activeDlQueueItems.filter((job) => workingDownloadStatuses.has(String(job.status ?? '').toLowerCase())).length,
  });

  const manualScanRunning = pinnedOperation?.operation === 'library_scan' && pinnedOperation.tone === 'running';
  const dashboardWork = useMemo(() => (activePage !== 'dashboard' ? {} : {
    attentionItems: buildAttentionItems({
      jobs,
      downloadJobs,
      libraries,
      queuePaused,
      manualScanRunning,
      workerStatus,
      connectionStatus,
      optimizerEnabled: settings?.enable_optimizer,
    }),
    nowItems: buildNowItems({ jobs, downloadJobs }),
    waitingCounts: buildWaitingCounts({ jobs, downloadJobs }),
  }), [activePage, jobs, downloadJobs, libraries, queuePaused, manualScanRunning, workerStatus, connectionStatus, settings?.enable_optimizer]);

  const selectedLibrary = useMemo(
    () => libraries.find((library) => library.id === selectedLibraryId) ?? null,
    [libraries, selectedLibraryId],
  );

  const selectedLibraryProfile = selectedLibraryId ? libraryProfiles[selectedLibraryId] : null;
  const editedLibrary = useMemo(
    () => (selectedLibrary ? { ...selectedLibrary, ...libraryEdits } : null),
    [selectedLibrary, libraryEdits],
  );
  const libraryDetailsDirty = libraryDetailsHaveChanges(editedLibrary, selectedLibrary);
  const libraryProfileDirty = libraryProfileHasChanges(profileDraft, profileBaseline);
  const hasUnsavedLibraryChanges = libraryDetailsDirty || libraryProfileDirty;
  const libraryProfileOverview = useMemo(
    () => buildLibraryProfileOverview(profileDraft, {
      prowlarrEnabled: Boolean(prowlarrSettings?.enabled),
      qbittorrentEnabled: Boolean(qbtSettings?.enabled),
      sabnzbdEnabled: Boolean(sabSettings?.enabled),
    }),
    [profileDraft, prowlarrSettings?.enabled, qbtSettings?.enabled, sabSettings?.enabled],
  );
  const unsavedLibraryChangesRef = useRef(false);
  const unsavedSettingsRef = useRef(false);
  // Counts settings saves, so a refresh that began before one cannot bring the
  // old values back.
  const settingsSaveCountRef = useRef(0);
  const activePageRef = useRef(activePage);

  // Each page starts at its top; without this the next page opens at whatever
  // depth the previous one was scrolled to.
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [activePage]);
  activePageRef.current = activePage;
  const discardSelectedLibraryChangesRef = useRef(() => {});
  const selectedLibraryIdRef = useRef(null);

  useEffect(() => {
    unsavedLibraryChangesRef.current = hasUnsavedLibraryChanges;
  }, [hasUnsavedLibraryChanges]);

  useEffect(() => {
    unsavedSettingsRef.current = hasUnsavedSettings;
  }, [hasUnsavedSettings]);

  useEffect(() => {
    selectedLibraryIdRef.current = selectedLibraryId;
    setLibraryEdits({});
    setLibrarySaveError(null);
  }, [selectedLibraryId]);

  const libraryRuntimeStates = useMemo(() => {
    return libraries.map((library) => {
      const profile = libraryProfiles[library.id];
      let state = 'Active';
      if (!library.enabled) {
        state = 'Paused (library disabled)';
      } else if (queuePaused) {
        state = 'Paused (queue paused)';
      } else if (
        profile
        && profile.schedule_enabled !== false
        && !isWithinWindow(nowHour, profile.schedule_start_hour, profile.schedule_end_hour)
      ) {
        state = 'Paused by schedule';
      }
      return { library, state, queue: libraryQueueCount(library, jobs, downloadJobs) };
    });
  }, [jobs, downloadJobs, libraries, libraryProfiles, nowHour, queuePaused]);

  async function refreshAuthStatus() {
    try {
      const statusPayload = await fetchAuthStatus();
      setAuthStatus({ loading: false, ...statusPayload });
      if (statusPayload?.authenticated && statusPayload?.username) {
        setLoginForm((prev) => ({ ...prev, username: statusPayload.username }));
      }
      return statusPayload;
    } catch (error) {
      if (error?.status === 401) {
        setAuthStatus({ loading: false, setup_required: false, authenticated: false, username: null, two_factor_enabled: false });
      } else {
        setAuthStatus((prev) => ({ ...prev, loading: false }));
        pushToast("Can't reach server. Check your connection and try again.", 'error');
      }
      return null;
    }
  }

  async function handleGenerateSetupSecret() {
    const username = setupForm.username.trim();
    if (!username) {
      setSetupError('Username is required to generate a 2FA secret.');
      return;
    }
    setSetupSecretBusy(true);
    setSetupError(null);
    try {
      const payload = await createTotpSecret(username);
      setSetupForm((prev) => ({ ...prev, totpSecret: payload.secret, totpUri: payload.otpauth_url || '' }));
    } catch (error) {
      setSetupError(error.message || 'Failed to generate a TOTP secret.');
    } finally {
      setSetupSecretBusy(false);
    }
  }

  function openQrModal({ title, subtitle, secret, otpauthUrl }) {
    setQrModal({
      open: true,
      title,
      subtitle,
      secret: secret || '',
      otpauthUrl: otpauthUrl || '',
    });
  }

  function closeQrModal() {
    setQrModal({ open: false, title: '', subtitle: '', secret: '', otpauthUrl: '' });
    setQrImageDataUrl('');
    setQrImageError(null);
    setQrImageBusy(false);
  }

  async function openSetupQrCode() {
    const username = setupForm.username.trim();
    if (!username) {
      setSetupError('Username is required before creating a QR code.');
      return;
    }

    setSetupSecretBusy(true);
    setSetupError(null);
    try {
      const shouldGenerate = !setupForm.totpSecret.trim() || !setupForm.totpUri.trim();
      let secret = setupForm.totpSecret.trim();
      let otpauthUrl = setupForm.totpUri.trim();
      if (shouldGenerate) {
        const payload = await createTotpSecret(username);
        secret = payload.secret;
        otpauthUrl = payload.otpauth_url || '';
        setSetupForm((prev) => ({ ...prev, totpSecret: secret, totpUri: otpauthUrl }));
      }
      openQrModal({
        title: 'Scan QR Code',
        subtitle: 'Use your authenticator app to scan this code, then enter the current 6-digit code below.',
        secret,
        otpauthUrl,
      });
    } catch (error) {
      setSetupError(error.message || 'Failed to generate a 2FA QR code.');
    } finally {
      setSetupSecretBusy(false);
    }
  }

  async function handleBootstrapSubmit(event) {
    event.preventDefault();
    setSetupError(null);

    if (setupForm.password !== setupForm.confirmPassword) {
      setSetupError('Passwords do not match.');
      return;
    }
    if (!setupForm.bootstrapToken.trim()) {
      setSetupError('Enter the setup token from your server logs or OPTIMIZARR_BOOTSTRAP_TOKEN.');
      return;
    }
    if (setupForm.password.length < 12) {
      setSetupError('Password must be at least 12 characters.');
      return;
    }
    if (setupForm.enableTwoFactor && !setupForm.totpSecret.trim()) {
      setSetupError('Generate a 2FA secret before enabling dual-factor authentication.');
      return;
    }
    if (setupForm.enableTwoFactor && !setupForm.totpCode.trim()) {
      setSetupError('Enter a 2FA code from your authenticator app.');
      return;
    }

    setSetupBusy(true);
    try {
      await bootstrapAuth({
        username: setupForm.username.trim(),
        bootstrap_token: setupForm.bootstrapToken.trim(),
        password: setupForm.password,
        enable_two_factor: setupForm.enableTwoFactor,
        totp_secret: setupForm.enableTwoFactor ? setupForm.totpSecret.trim() : null,
        totp_code: setupForm.enableTwoFactor ? setupForm.totpCode.trim() : null,
      });
      await refreshAuthStatus();
      setSetupForm((prev) => ({ ...prev, password: '', confirmPassword: '', totpCode: '' }));
    } catch (error) {
      setSetupError(error.message || 'Failed to create admin account.');
    } finally {
      setSetupBusy(false);
    }
  }

  async function handleLoginSubmit(event) {
    event.preventDefault();
    setLoginError(null);
    setLoginBusy(true);
    try {
      await loginRequest({
        username: loginForm.username.trim(),
        password: loginForm.password,
        otp_code: loginForm.otpCode.trim() || undefined,
      });
      await refreshAuthStatus();
      setLoginForm((prev) => ({ ...prev, password: '', otpCode: '' }));
    } catch (error) {
      setLoginError(error.message || 'Login failed.');
    } finally {
      setLoginBusy(false);
    }
  }

  async function handleLogout() {
    try {
      await logoutRequest();
    } finally {
      clearPinnedOperationTimer();
      setPinnedOperation(null);
      setAuthStatus({ loading: false, setup_required: false, authenticated: false, username: null, two_factor_enabled: false });
      setConnectionStatus('offline');
      setFallbackPollingEnabled(false);
    }
  }

  async function refreshAll({ showToast = true, markRefreshing = true } = {}) {
    const requestId = refreshAllRequestIdRef.current + 1;
    refreshAllRequestIdRef.current = requestId;
    const saveCountAtStart = settingsSaveCountRef.current;
    if (markRefreshing) {
      refreshAllInFlightCountRef.current += 1;
      setRefreshingData(true);
    }
    try {
      const [nextMetrics, nextQueueSnapshot, nextSettings, nextAccountSettings, nextNotificationSettings, nextPlexSettings, nextEncoders, nextProwlarrSettings, nextQbtSettings, nextSabSettings, nextLogs] = await Promise.all([
        fetchMetrics(),
        fetchQueueSnapshot(),
        fetchSettings(),
        fetchAccountSettings(),
        fetchNotificationSettings(),
        fetchPlexSettings(),
        fetchEncoders(),
        fetchProwlarrSettings().catch(() => null),
        fetchQBittorrentSettings().catch(() => null),
        fetchSabnzbdSettings().catch(() => null),
        fetchLogs().catch(() => []),
      ]);
      if (requestId !== refreshAllRequestIdRef.current) return false;
      setMetrics(nextMetrics);
      setQueueState((previous) => reconcileQueueState(previous, {
        type: 'snapshot',
        revision: nextQueueSnapshot?.revision,
        jobs: nextQueueSnapshot?.jobs,
        downloadJobs: nextQueueSnapshot?.download_jobs,
      }));
      if (saveCountAtStart === settingsSaveCountRef.current) {
        setSettings(nextSettings);
        setAccountSettings(nextAccountSettings);
        setNotificationSettings(nextNotificationSettings);
        setPlexSettings(nextPlexSettings);
        if (nextProwlarrSettings) setProwlarrSettings(nextProwlarrSettings);
        if (nextQbtSettings) setQbtSettings(nextQbtSettings);
        if (nextSabSettings) setSabSettings(nextSabSettings);
      }
      setLogs(nextLogs ?? []);
      const encoderMap = Object.fromEntries((nextEncoders?.encoders ?? []).map((item) => [item.codec, item.available_encoders]));
      setAvailableEncodersByCodec(encoderMap);
      setQueuePaused(nextQueueSnapshot?.queue_status === 'paused');
      if (nextQueueSnapshot?.worker) setWorkerStatus(nextQueueSnapshot.worker);
      setAuthStatus((prev) => ({
        ...prev,
        username: nextAccountSettings?.username ?? prev.username,
        two_factor_enabled: !!nextAccountSettings?.two_factor_enabled,
      }));
      if (nextPlexSettings?.enabled && nextPlexSettings?.token) {
        fetchPlexLibraries().then((sections) => setPlexLibraries(sections ?? [])).catch(() => {});
      }
      return true;
    } catch (refreshError) {
      if (refreshError.status === 401) {
        await refreshAuthStatus();
        return false;
      }
      if (showToast) pushToast(refreshError.message || 'Could not refresh data.', 'error');
      return false;
    } finally {
      if (markRefreshing) {
        refreshAllInFlightCountRef.current = Math.max(0, refreshAllInFlightCountRef.current - 1);
        if (refreshAllInFlightCountRef.current === 0) setRefreshingData(false);
      }
    }
  }

  // Worker diagnostics change without emitting events (hold reasons, manager
  // heartbeat), so poll them while the Jobs page is open.
  useEffect(() => {
    if (activePage !== 'jobs' || !authStatus.authenticated) return undefined;
    let cancelled = false;
    const load = () => {
      fetchQueueStatus()
        .then((payload) => {
          if (cancelled || !payload) return;
          if (payload.worker) setWorkerStatus(payload.worker);
          setQueuePaused(payload.status === 'paused');
        })
        .catch(() => {});
    };
    load();
    const timer = setInterval(load, 10000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [activePage, authStatus.authenticated]);

  async function refreshQueueSnapshot() {
    if (liveRefreshInFlightRef.current) return false;
    liveRefreshInFlightRef.current = true;
    try {
      const [nextMetrics, nextQueueSnapshot] = await Promise.all([
        fetchMetrics().catch(() => null),
        fetchQueueSnapshot(),
      ]);
      if (nextMetrics) setMetrics(nextMetrics);
      setQueueState((previous) => reconcileQueueState(previous, {
        type: 'snapshot',
        revision: nextQueueSnapshot?.revision,
        jobs: nextQueueSnapshot?.jobs,
        downloadJobs: nextQueueSnapshot?.download_jobs,
      }));
      setQueuePaused(nextQueueSnapshot?.queue_status === 'paused');
      if (nextQueueSnapshot?.worker) setWorkerStatus(nextQueueSnapshot.worker);
      return true;
    } catch (refreshError) {
      if (refreshError.status === 401) {
        await refreshAuthStatus();
      }
      return false;
    } finally {
      liveRefreshInFlightRef.current = false;
    }
  }

  function scheduleQueueSnapshotRefresh(delayMs = 0) {
    if (queueSnapshotTimerRef.current) {
      window.clearTimeout(queueSnapshotTimerRef.current);
    }
    queueSnapshotTimerRef.current = window.setTimeout(() => {
      queueSnapshotTimerRef.current = undefined;
      refreshQueueSnapshot();
    }, delayMs);
  }

  async function refreshSettingsPanel() {
    try {
      const [
        nextSettings,
        nextAccountSettings,
        nextNotificationSettings,
        nextPlexSettings,
        nextProwlarrSettings,
        nextQbtSettings,
        nextSabSettings,
      ] = await Promise.all([
        fetchSettings(),
        fetchAccountSettings(),
        fetchNotificationSettings(),
        fetchPlexSettings(),
        fetchProwlarrSettings().catch(() => null),
        fetchQBittorrentSettings().catch(() => null),
        fetchSabnzbdSettings().catch(() => null),
      ]);
      setSettings(nextSettings);
      setAccountSettings(nextAccountSettings);
      setNotificationSettings(nextNotificationSettings);
      setPlexSettings(nextPlexSettings);
      if (nextProwlarrSettings) setProwlarrSettings(nextProwlarrSettings);
      if (nextQbtSettings) setQbtSettings(nextQbtSettings);
      if (nextSabSettings) setSabSettings(nextSabSettings);
    } catch (refreshError) {
      if (refreshError.status === 401) {
        await refreshAuthStatus();
        return;
      }
      pushToast(refreshError.message || 'Could not refresh settings.', 'error');
    }
  }


  async function refreshLogs(options = {}) {
    const silent = options?.silent === true;
    if (!silent) setLoadingLogs(true);
    try {
      const nextLogs = await fetchLogs();
      setLogs(nextLogs ?? []);
    } catch (refreshError) {
      if (refreshError.status === 401) {
        await refreshAuthStatus();
        return;
      }
      if (!silent) pushToast(refreshError.message || 'Could not refresh logs.', 'error');
    } finally {
      if (!silent) setLoadingLogs(false);
    }
  }


  async function persistQueueSort(nextSort) {
    try {
      const updated = await updateSettings({ queue_sort: nextSort });
      onSettingsSaved();
      setSettings((prev) => (prev ? { ...prev, queue_sort: updated.queue_sort } : updated));
    } catch (err) {
      pushToast(err.message || 'Failed to update queue sort order.', 'error');
    }
  }

  async function refreshLibrariesAndProfiles({ showToast = true } = {}) {
    librariesRequestIdRef.current += 1;
    const requestId = librariesRequestIdRef.current;
    try {
      const nextLibraries = await fetchLibraries();
      if (requestId < librariesAppliedIdRef.current) return true;
      librariesAppliedIdRef.current = requestId;
      setLibraries(nextLibraries);
      setSelectedLibraryId((prevSelectedLibraryId) => {
        if (nextLibraries.length === 0) return null;
        if (prevSelectedLibraryId == null) return nextLibraries[0].id;
        const stillExists = nextLibraries.some((library) => library.id === prevSelectedLibraryId);
        return stillExists ? prevSelectedLibraryId : nextLibraries[0].id;
      });
      const profileEntries = await Promise.all(
        nextLibraries.map(async (library) => {
          const profile = await fetchLibraryProfile(library.id);
          return [library.id, profile];
        }),
      );
      if (requestId < librariesAppliedIdRef.current) return true;
      const nextProfiles = Object.fromEntries(profileEntries);
      setLibraryProfiles((prev) => {
        const editedLibraryId = selectedLibraryIdRef.current;
        if (!unsavedLibraryChangesRef.current || !editedLibraryId || !prev[editedLibraryId]) return nextProfiles;
        return { ...nextProfiles, [editedLibraryId]: prev[editedLibraryId] };
      });
      return true;
    } catch (refreshError) {
      if (showToast) pushToast(refreshError.message || 'Could not refresh libraries.', 'error');
      return false;
    }
  }

  function navigate(page) {
    if (
      page !== activePage
      && activePage === 'settings'
      && unsavedSettingsRef.current
      && !window.confirm('Leave Settings with unsaved changes? Your edits will remain available until you reload Optimizarr.')
    ) return;
    if (
      page !== activePage
      && unsavedLibraryChangesRef.current
      && !window.confirm('Discard unsaved changes to this library?')
    ) return;
    if (page !== activePage && unsavedLibraryChangesRef.current) discardSelectedLibraryChanges();
    activePageRef.current = page;
    window.location.hash = page;
    setActivePage(page);
  }

  function discardSelectedLibraryChanges() {
    unsavedLibraryChangesRef.current = false;
    setLibraryEdits({});
    if (profileBaseline) {
      setProfileDraft({ ...profileBaseline });
      setTargetResolutionCustom(!TARGET_RESOLUTION_PRESETS.includes(Number(profileBaseline.target_resolution)));
      setMinimumResolutionCustom(!MIN_SOURCE_RESOLUTION_PRESETS.includes(Number(profileBaseline.minimum_source_resolution)));
    }
    setProfileErrors({});
    setLibrarySaveError(null);
  }
  discardSelectedLibraryChangesRef.current = discardSelectedLibraryChanges;

  function selectLibrary(libraryId) {
    if (libraryId === selectedLibraryId) return true;
    if (unsavedLibraryChangesRef.current && !window.confirm('Discard unsaved changes to this library?')) return false;
    if (unsavedLibraryChangesRef.current) discardSelectedLibraryChanges();
    setSelectedLibraryId(libraryId);
    return true;
  }

  function pushToast(messageText, tone = 'info', options = {}) {
    const id = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    setToasts((prev) => [...prev, { id, message: messageText, tone }]);
    const toneDurationMs = tone === 'error'
      ? 7000
      : tone === 'warn'
        ? 6500
        : tone === 'success'
          ? 6500
          : 5000;
    const durationMs = Number.isFinite(options.durationMs) ? Math.max(1500, options.durationMs) : toneDurationMs;
    const timer = window.setTimeout(() => {
      setToasts((prev) => prev.filter((toast) => toast.id !== id));
      delete toastTimersRef.current[id];
    }, durationMs);
    toastTimersRef.current[id] = timer;
  }

  function dismissToast(id) {
    window.clearTimeout(toastTimersRef.current[id]);
    delete toastTimersRef.current[id];
    setToasts((prev) => prev.filter((toast) => toast.id !== id));
  }

  function clearPinnedOperationTimer() {
    if (pinnedOperationTimerRef.current) {
      window.clearInterval(pinnedOperationTimerRef.current);
      pinnedOperationTimerRef.current = undefined;
    }
  }

  function startPinnedOperation({ title, detail, autoProgress = true, ...metadata }) {
    clearPinnedOperationTimer();
    setPinnedOperation({
      ...metadata,
      title,
      detail,
      progress: 1,
      tone: 'running',
    });
    if (!autoProgress) return;
    pinnedOperationTimerRef.current = window.setInterval(() => {
      setPinnedOperation((prev) => {
        if (!prev || prev.tone !== 'running') return prev;
        const nextProgress = prev.progress < 72
          ? prev.progress + 3
          : prev.progress < 88
            ? prev.progress + 1
            : Math.min(92, prev.progress + 0.25);
        return { ...prev, progress: Math.min(92, Math.round(nextProgress)) };
      });
    }, 1200);
  }

  function updatePinnedOperation(detail, progress, { force = false, operation, libraryId } = {}) {
    setPinnedOperation((prev) => {
      if (!prev) return prev;
      if (operation && prev.operation !== operation) return prev;
      if (libraryId != null && String(prev.libraryId) !== String(libraryId)) return prev;
      return {
        ...prev,
        detail,
        progress: force ? Math.min(100, progress) : Math.max(prev.progress ?? 0, Math.min(99, progress)),
      };
    });
  }

  function completePinnedOperation(detail, { operation, libraryId } = {}) {
    clearPinnedOperationTimer();
    setPinnedOperation((prev) => {
      if (!prev) return prev;
      if (operation && prev.operation !== operation) return prev;
      if (libraryId != null && String(prev.libraryId) !== String(libraryId)) return prev;
      return { ...prev, detail, progress: 100, tone: 'success' };
    });
  }

  function failPinnedOperation(detail, { operation, libraryId } = {}) {
    clearPinnedOperationTimer();
    setPinnedOperation((prev) => {
      if (!prev) return prev;
      if (operation && prev.operation !== operation) return prev;
      if (libraryId != null && String(prev.libraryId) !== String(libraryId)) return prev;
      return { ...prev, detail, tone: 'error' };
    });
  }

  function dismissPinnedOperation() {
    setPinnedOperation((prev) => (prev?.tone === 'running' ? { ...prev, dismissed: true } : null));
  }

  // However an operation ended (here or through a server event), its card goes
  // away by itself.
  useEffect(() => {
    const ttl = pinnedOperationTtl(pinnedOperation);
    if (ttl == null) return undefined;
    const timer = window.setTimeout(() => setPinnedOperation((prev) => (prev === pinnedOperation ? null : prev)), ttl);
    return () => window.clearTimeout(timer);
  }, [pinnedOperation]);

  function mergeJobUpdate(nextJob) {
    const previous = queueStateRef.current.jobs.find((job) => job.id === nextJob.id);
    setQueueState((state) => reconcileQueueState(state, { type: 'job_update', job: nextJob }));
    if (isActiveEncodeStatus(nextJob.status) && (!previous || !isActiveEncodeStatus(previous.status))) {
      setQueuePageResetSignal((n) => n + 1);
    }
  }

  // Realtime job/download events arrive one per row during bulk transitions
  // (queue pause/resume, schedule enforcement, cancel-all). Buffer them and
  // apply the whole batch in a single state update so the list re-sorts once
  // instead of rows visibly dropping in one at a time.
  function flushRealtimeUpdates() {
    realtimeFlushTimerRef.current = undefined;
    const jobUpdates = pendingJobUpdatesRef.current;
    pendingJobUpdatesRef.current = [];
    const downloadUpdates = pendingDownloadUpdatesRef.current;
    pendingDownloadUpdatesRef.current = [];

    if (jobUpdates.length > 0 || downloadUpdates.length > 0) {
      const prevById = new Map(queueStateRef.current.jobs.map((job) => [job.id, job]));
      const resetToFirstPage = jobUpdates.some(({ data: jobUpdate }) => {
        if (!isActiveEncodeStatus(jobUpdate.status)) return false;
        const previous = prevById.get(jobUpdate.id);
        return !previous || !isActiveEncodeStatus(previous.status);
      });
      setQueueState((previous) => {
        const withJobs = jobUpdates.reduce(
          (state, update) => reconcileQueueState(state, {
            type: 'job_update',
            job: update.data,
            revision: update.revision,
          }),
          previous,
        );
        return downloadUpdates.reduce(
          (state, update) => reconcileQueueState(state, {
            type: 'download_update',
            downloadJob: update.data,
            revision: update.revision,
          }),
          withJobs,
        );
      });
      if (resetToFirstPage) setQueuePageResetSignal((n) => n + 1);
    }
  }

  function scheduleRealtimeFlush() {
    if (realtimeFlushTimerRef.current) return;
    realtimeFlushTimerRef.current = window.setTimeout(flushRealtimeUpdates, REALTIME_BATCH_MS);
  }

  function queueRealtimeJobUpdate(jobPayload, revision) {
    if (jobPayload?.id == null) return;
    pendingJobUpdatesRef.current.push({ data: jobPayload, revision });
    scheduleRealtimeFlush();
    // Reconcile with a full snapshot only when a status actually changes;
    // progress-only ticks are already merged locally.
    const status = String(jobPayload.status ?? '').toLowerCase();
    if (lastRealtimeJobStatusRef.current.get(jobPayload.id) !== status) {
      lastRealtimeJobStatusRef.current.set(jobPayload.id, status);
      scheduleQueueSnapshotRefresh();
    }
  }

  function queueRealtimeDownloadUpdate(downloadPayload, revision) {
    if (downloadPayload?.id == null) return;
    const next = normalizeDownloadJob(downloadPayload);
    pendingDownloadUpdatesRef.current.push({ data: next, revision });
    scheduleRealtimeFlush();
    const status = String(next.status ?? '').toLowerCase();
    if (lastRealtimeDownloadStatusRef.current.get(next.id) !== status) {
      lastRealtimeDownloadStatusRef.current.set(next.id, status);
      scheduleQueueSnapshotRefresh();
    }
  }

  function scheduleLogsRefresh(delayMs = 600) {
    if (logsRefreshTimerRef.current) window.clearTimeout(logsRefreshTimerRef.current);
    logsRefreshTimerRef.current = window.setTimeout(() => {
      logsRefreshTimerRef.current = undefined;
      refreshLogs({ silent: true });
    }, delayMs);
  }

  function wsUrlWithToken() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = import.meta.env.VITE_API_BASE ?? '';
    if (base) {
      const normalizedBase = base.startsWith('http') ? base : `${window.location.origin}${base}`;
      const url = new URL(`${normalizedBase}${WS_PATH}`);
      return url.toString().replace(/^http/, 'ws');
    }
    const url = new URL(`${protocol}//${window.location.host}${WS_PATH}`);
    return url.toString();
  }


  useEffect(() => {
    refreshAuthStatus();
  }, []);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return;
    let active = true;
    setInitialDataLoaded(false);
    setInitialDataError(null);
    setConnectionStatus('connecting');

    async function loadInitialData() {
      const [dataOk, librariesOk] = await Promise.all([
        refreshAll({ showToast: false, markRefreshing: false }),
        refreshLibrariesAndProfiles({ showToast: false }),
      ]);
      if (!active) return;
      if (dataOk && librariesOk) {
        setInitialDataLoaded(true);
        setInitialDataError(null);
        return;
      }
      setInitialDataError('Could not load the Optimizarr workspace. Check that the API is reachable and try again.');
    }

    loadInitialData();
    return () => { active = false; };
  }, [authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  useEffect(() => {
    const timer = setInterval(() => setNowHour(new Date().getHours()), 60_000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    function onHashChange(event) {
      const nextPage = pageFromHash();
      const currentPage = activePageRef.current;
      if (nextPage === currentPage) return;
      if (
        currentPage === 'settings'
        && unsavedSettingsRef.current
        && !window.confirm('Leave Settings with unsaved changes? Your edits will remain available until you reload Optimizarr.')
      ) {
        // Back to the tab that was open, not just to the page.
        window.history.replaceState(null, '', new URL(event.oldURL).hash);
        return;
      }
      if (unsavedLibraryChangesRef.current) {
        if (!window.confirm('Discard unsaved changes to this library?')) {
          window.history.replaceState(null, '', `#${currentPage}`);
          return;
        }
        discardSelectedLibraryChangesRef.current();
      }
      activePageRef.current = nextPage;
      setActivePage(nextPage);
    }
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  useEffect(() => {
    if (!selectedLibraryId || !selectedLibraryProfile) {
      setProfileDraft(null);
      setProfileBaseline(null);
      setTargetResolutionCustom(false);
      setMinimumResolutionCustom(false);
      setProfileErrors({});
      return;
    }
    const nextDraft = {
      schedule_enabled: true,
      preferred_video_encoder: 'auto',
      hdr_only: true,
      tone_map_hdr: false,
      bitrate_mode: 'vbr_crf',
      crf: 23,
      minimum_source_resolution: 2160,
      download_codec: null,
      download_fallback_codec: null,
      ...selectedLibraryProfile,
    };
    if (nextDraft.bitrate_mode === 'vbr_crf' && !Number.isInteger(nextDraft.crf)) {
      nextDraft.crf = 23;
    }
    setProfileDraft(nextDraft);
    setProfileBaseline({ ...nextDraft });
    setTargetResolutionCustom(!TARGET_RESOLUTION_PRESETS.includes(Number(nextDraft.target_resolution)));
    setMinimumResolutionCustom(!MIN_SOURCE_RESOLUTION_PRESETS.includes(Number(nextDraft.minimum_source_resolution)));
    setProfileErrors({});
  }, [selectedLibraryId, selectedLibraryProfile]);

  useEffect(() => {
    function warnBeforeUnload(event) {
      if (!unsavedLibraryChangesRef.current && !unsavedSettingsRef.current) return;
      event.preventDefault();
      event.returnValue = '';
    }
    window.addEventListener('beforeunload', warnBeforeUnload);
    return () => window.removeEventListener('beforeunload', warnBeforeUnload);
  }, []);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return undefined;
    if (!fallbackPollingEnabled) return undefined;
    const timer = setInterval(refreshQueueSnapshot, FALLBACK_POLL_MS);
    return () => clearInterval(timer);
  }, [fallbackPollingEnabled, authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return undefined;
    const timer = setInterval(refreshQueueSnapshot, QUEUE_RECONCILE_POLL_MS);
    return () => clearInterval(timer);
  }, [authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return;
    if (activePage !== 'settings') return;
    if (settings && accountSettings && notificationSettings && plexSettings) return;
    refreshSettingsPanel();
  }, [
    activePage,
    settings,
    accountSettings,
    notificationSettings,
    plexSettings,
    authStatus.loading,
    authStatus.setup_required,
    authStatus.authenticated,
  ]);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return;
    if (activePage !== 'logs') return;
    refreshLogs();
  }, [activePage, authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  // While work is active, reconcile once per second so missed realtime events
  // self-heal without restarting the interval on every progress tick.
  // (e.g. queued → running) are visible quickly even if a WebSocket update
  // is missed or the connection is still establishing.
  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return undefined;
    if (!hasActiveQueueWork) return undefined;
    const timer = setInterval(refreshQueueSnapshot, ACTIVE_QUEUE_POLL_MS);
    return () => clearInterval(timer);
  }, [hasActiveQueueWork, authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return undefined;
    const timer = setInterval(async () => {
      try {
        const nextMetrics = await fetchMetrics();
        if (nextMetrics) setMetrics(nextMetrics);
      } catch {
        // WebSocket is still the primary path; polling is best-effort resilience.
      }
    }, METRICS_POLL_MS);

    return () => clearInterval(timer);
  }, [authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  useEffect(() => {
    if (authStatus.loading || authStatus.setup_required || !authStatus.authenticated) return undefined;
    intentionallyClosedRef.current = false;
    let lastSocketMessageAt = Date.now();

    function clearTimers() {
      if (reconnectTimerRef.current) { clearTimeout(reconnectTimerRef.current); reconnectTimerRef.current = undefined; }
      if (fallbackTimerRef.current) { clearTimeout(fallbackTimerRef.current); fallbackTimerRef.current = undefined; }
    }

    function scheduleFallbackPolling() {
      if (fallbackTimerRef.current) return;
      fallbackTimerRef.current = setTimeout(() => {
        setFallbackPollingEnabled(true);
        setConnectionStatus('offline');
      }, FALLBACK_AFTER_MS);
    }

    function scheduleReconnect(connectFn) {
      if (intentionallyClosedRef.current) return;
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
      reconnectAttemptsRef.current += 1;
      const delay = Math.min(RECONNECT_BASE_DELAY_MS * (2 ** (reconnectAttemptsRef.current - 1)), RECONNECT_MAX_DELAY_MS);
      setConnectionStatus('reconnecting');
      reconnectTimerRef.current = setTimeout(connectFn, delay);
    }

    async function connectWebSocket() {
      try {
        const websocket = new WebSocket(wsUrlWithToken());
        wsRef.current = websocket;

        websocket.onopen = () => {
          lastSocketMessageAt = Date.now();
          reconnectAttemptsRef.current = 0;
          setConnectionStatus('online');
          setFallbackPollingEnabled(false);
          if (fallbackTimerRef.current) { clearTimeout(fallbackTimerRef.current); fallbackTimerRef.current = undefined; }
          refreshQueueSnapshot();
          refreshLibrariesAndProfiles();
        };

        websocket.onmessage = (event) => {
          lastSocketMessageAt = Date.now();
          let payload;
          try {
            payload = JSON.parse(event.data);
          } catch {
            return;
          }
          if (!payload || typeof payload !== 'object') return;
          if (payload.type === 'job_update') {
            queueRealtimeJobUpdate(payload.data, payload.revision);
            return;
          }
          if (payload.type === 'download_job_update') {
            queueRealtimeDownloadUpdate(payload.data, payload.revision);
            return;
          }
          if (payload.type === 'metrics_update') { setMetrics(payload.data); return; }
          if (payload.type === 'library_update') {
            refreshLibrariesAndProfiles();
            scheduleQueueSnapshotRefresh();
            return;
          }
          if (payload.type === 'notification') {
            if (payload.data?.message === 'queue_paused_low_disk') pushToast('Queue paused due to low disk.', 'warn');
            return;
          }
          if (payload.type === 'system_event') {
            const systemEvent = payload.data?.event;
            if (systemEvent === 'manual_library_scan_progress') {
              setPinnedOperation((prev) => carryDismissal(prev, mergeLibraryScanProgress(prev, payload.data)));
              return;
            }
            if (systemEvent === 'duplicate_optimized_cleanup_progress') {
              const progress = Number(payload.data?.progress_percent);
              const detail = payload.data?.message || 'Duplicate cleanup is running...';
              if (Number.isFinite(progress)) {
                setPinnedOperation((prev) => {
                  const nextProgress = Math.max(0, Math.min(100, Math.round(progress)));
                  const previousProgress = prev?.title === 'Duplicate Output Cleanup' ? Number(prev.progress ?? 0) : 0;
                  const displayedProgress = Math.max(previousProgress, nextProgress);
                  return carryDismissal(prev, {
                    operation: 'duplicate_cleanup',
                    title: 'Duplicate Output Cleanup',
                    detail,
                    progress: displayedProgress,
                    tone: displayedProgress >= 100 ? 'success' : 'running',
                  });
                });
              }
              return;
            }
            if (LOG_REFRESH_SYSTEM_EVENTS.has(systemEvent)) scheduleLogsRefresh();
            // Whoever stopped it is told by the action itself; one per job would flood a bulk stop.
            if (systemEvent === 'job_aborted') return;
            if (systemEvent === 'download_search_stopped') {
              const name = payload.data?.name ? ` for ${payload.data.name}` : '';
              pushToast(`No download found${name}. The file is not being encoded: under Needs attention in Jobs, choose Retry or Encode instead.`, 'warn');
              scheduleQueueSnapshotRefresh();
              return;
            }
            if (systemEvent === 'job_removed') {
              pendingJobUpdatesRef.current = pendingJobUpdatesRef.current.filter((update) => update.data?.id !== payload.data?.job_id);
              setQueueState((previous) => reconcileQueueState(previous, {
                type: 'job_remove',
                id: payload.data?.job_id,
                revision: payload.revision,
              }));
              scheduleQueueSnapshotRefresh();
              return;
            }
            if (systemEvent === 'download_job_removed') {
              pendingDownloadUpdatesRef.current = pendingDownloadUpdatesRef.current.filter((update) => update.data?.id !== payload.data?.download_job_id);
              setQueueState((previous) => reconcileQueueState(previous, {
                type: 'download_remove',
                id: payload.data?.download_job_id,
                revision: payload.revision,
              }));
              scheduleQueueSnapshotRefresh();
              return;
            }
            if (systemEvent === 'queue_paused') {
              setQueuePaused(true);
              if (payload.data?.reason === 'low_disk') { pushToast('Queue paused due to low disk.', 'warn'); return; }
              // A manual pause is announced by the button, a scan's pause is momentary.
              if (!['manual', 'manual_scan'].includes(payload.data?.reason)) { pushToast('New jobs paused.', 'warn'); }
              return;
            }
            if (systemEvent === 'queue_resumed') {
              setQueuePaused(false);
              return;
            }
            if (systemEvent === 'library_scan_started') {
              setLibraries((prev) => prev.map((library) => (
                library.id === payload.data?.library_id ? { ...library, scanning: true } : library
              )));
              return;
            }
            if (systemEvent === 'library_scan_completed') {
              setLibraries((prev) => prev.map((library) => (
                library.id === payload.data?.library_id ? { ...library, scanning: false } : library
              )));
              scheduleQueueSnapshotRefresh();
              return;
            }
            if (systemEvent === 'optimized_cleanup_summary' || systemEvent === 'duplicate_optimized_cleanup_summary') {
              refreshAll();
              refreshLibrariesAndProfiles();
              scheduleQueueSnapshotRefresh();
              return;
            }
            if (systemEvent === 'cleanup_summary' || systemEvent === 'recovery_summary') {
              if (systemEvent === 'recovery_summary' && payload.data?.trigger === 'startup') pushToast('Recovery ran on startup.', 'info');
              return;
            }
          }
        };

        websocket.onerror = () => websocket.close();
        websocket.onclose = () => {
          if (intentionallyClosedRef.current) return;
          if (wsRef.current !== websocket) return;
          scheduleFallbackPolling();
          scheduleReconnect(connectWebSocket);
        };
      } catch {
        scheduleFallbackPolling();
        scheduleReconnect(connectWebSocket);
      }
    }

    connectWebSocket();

    // The server sends a keepalive every ~15s. A half-open socket never fires
    // onclose, so treat prolonged silence as a dead connection and reconnect
    // instead of showing stale data as "online".
    const staleSocketWatchdog = setInterval(() => {
      const socket = wsRef.current;
      if (!socket || socket.readyState !== WebSocket.OPEN) return;
      if (Date.now() - lastSocketMessageAt <= SOCKET_STALE_AFTER_MS) return;
      // Detach first: a half-open socket may never deliver onclose.
      wsRef.current = undefined;
      try { socket.close(); } catch { /* already closing */ }
      scheduleFallbackPolling();
      scheduleReconnect(connectWebSocket);
    }, 10000);

    return () => {
      intentionallyClosedRef.current = true;
      clearInterval(staleSocketWatchdog);
      clearTimers();
      if (queueSnapshotTimerRef.current) {
        window.clearTimeout(queueSnapshotTimerRef.current);
        queueSnapshotTimerRef.current = undefined;
      }
      if (realtimeFlushTimerRef.current) {
        window.clearTimeout(realtimeFlushTimerRef.current);
        realtimeFlushTimerRef.current = undefined;
      }
      pendingJobUpdatesRef.current = [];
      pendingDownloadUpdatesRef.current = [];
      if (logsRefreshTimerRef.current) {
        window.clearTimeout(logsRefreshTimerRef.current);
        logsRefreshTimerRef.current = undefined;
      }
      Object.values(toastTimersRef.current).forEach((timerId) => window.clearTimeout(timerId));
      toastTimersRef.current = {};
      clearPinnedOperationTimer();
      if (wsRef.current) { wsRef.current.close(); wsRef.current = undefined; }
    };
  }, [authStatus.loading, authStatus.setup_required, authStatus.authenticated]);

  async function handleJobAction(action, jobId) {
    if (pendingJobActions[jobId]) return;
    setPendingJobActions((prev) => ({ ...prev, [jobId]: action }));
    try {
      if (action === 'cancel') mergeJobUpdate(await cancelJob(jobId));
      else if (action === 'requeue' || action === 'retry') {
        const retried = await (action === 'retry' ? retryJob : requeueJob)(jobId);
        mergeJobUpdate(retried);
        // A job that stays as it was means the file went to the download search.
        if (retried?.status !== 'queued') await refreshQueueSnapshot();
        pushToast(retried?.status === 'queued' ? 'Encode queued again.' : 'Searching for a download again.', 'success');
      }
      else if (action === 'pause') mergeJobUpdate(await pauseJob(jobId));
      else if (action === 'resume') mergeJobUpdate(await resumeJob(jobId));
      else if (action === 'start') mergeJobUpdate(await startJob(jobId));
      else if (action === 'abort') {
        mergeJobUpdate(await abortJob(jobId));
        pushToast('Encode stopped.', 'success');
      }
      else if (action === 'discard') {
        const discarded = await discardJobProgress(jobId);
        mergeJobUpdate(discarded);
        // A cancelled job means the file went back to the download search.
        if (discarded?.status === 'cancelled') {
          await refreshQueueSnapshot();
          pushToast('Encode stopped. Searching for a download…', 'info');
        } else {
          pushToast('Encode stopped and queued to start over.', 'info');
        }
      }
      else if (action === 'remove') {
        await deleteJob(jobId);
        setQueueState((previous) => reconcileQueueState(previous, { type: 'job_remove', id: jobId }));
      }
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Job action failed.', 'error');
    } finally {
      setPendingJobActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handleAbortAllJobs() {
    try {
      const result = await abortAllJobs();
      pushToast(`Stopped ${countOf(result.aborted_job_ids.length, 'encode')}.`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Could not stop all encodes.', 'error');
    }
  }

  async function handleCancelAllQueued() {
    try {
      const result = await cancelAllQueued();
      pushToast(`Stopped ${countOf(result.cancelled_job_ids.length, 'queued encode')}.`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Could not stop the queued encodes.', 'error');
    }
  }

  // Each download in `deleteInClient` goes through the same checks as a single
  // removal. The first one that fails stops the rest, which then stay listed.
  async function handlePurgeHistory(deleteInClient = []) {
    let kept = 0;
    try {
      for (const id of deleteInClient) {
        const result = await deleteDownloadJob(id, true).catch((err) => { if (err.status !== 404) throw err; });
        if (['finished', 'left'].includes(result?.client_result)) kept += 1;
      }
      const result = await purgeHistory();
      // Remove terminal download jobs from local state immediately — the server
      // endpoint now clears both encode history and terminal download jobs.
      const removedEncodeCount = result?.removed_job_ids?.length ?? 0;
      const removedDownloadCount = result?.removed_download_job_ids?.length ?? 0;
      const removedCount = removedEncodeCount + removedDownloadCount + deleteInClient.length;
      const keptText = kept > 0 ? ` ${countOf(kept, 'download')} stayed in the download client.` : '';
      pushToast(`Removed ${countOf(removedCount, 'finished entry', 'finished entries')}.${keptText}`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Could not remove the finished entries.', 'error');
      if (deleteInClient.length > 0) await refreshAll();
    }
  }

  async function handleQueueAction(action) {
    try {
      if (action === 'pause') { await pauseQueue(); setQueuePaused(true); }
      else { await resumeQueue(); setQueuePaused(false); }
      pushToast(action === 'pause' ? 'New jobs paused.' : 'New jobs resumed.', 'success');
      await refreshAll();
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Could not change whether new jobs start.', 'error');
    }
  }

  async function handleClearQueue() {
    try {
      const result = await clearQueue();
      const totalReset = (result?.removed_job_ids?.length ?? 0) + (result?.removed_download_job_ids?.length ?? 0);
      pushToast(`Removed ${countOf(totalReset, 'entry', 'entries')} from the queue.`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (actionError) {
      pushToast(actionError.message || 'Could not remove everything from the queue.', 'error');
    }
  }

  async function handleCreateLibrary() {
    if (unsavedLibraryChangesRef.current && !window.confirm('Discard unsaved changes to the selected library and add a new library?')) return false;
    if (unsavedLibraryChangesRef.current) discardSelectedLibraryChanges();
    const nextErrors = validateLibraryForm(libraryDraft);
    setLibraryFormErrors(nextErrors);
    if (Object.keys(nextErrors).length > 0) return false;
    setSavingLibrary(true);
    try {
      const created = await createLibrary({ name: libraryDraft.name.trim(), path: libraryDraft.path.trim(), enabled: libraryDraft.enabled });
      await refreshLibrariesAndProfiles();
      setSelectedLibraryId(created.id);
      setLibraryDraft({ name: '', path: '/data/', enabled: true });
      setLibraryFormErrors({});
      pushToast(`Added library ${created.name}.`, 'success');
      return true;
    } catch (createError) {
      pushToast(createError.message || 'Could not create library.', 'error');
      return false;
    } finally {
      setSavingLibrary(false);
    }
  }

  async function handleDeleteLibrary(libraryId) {
    const libraryToDelete = libraries.find((library) => library.id === libraryId);
    if (!window.confirm(`Delete ${libraryToDelete?.name || 'this library'}? Jobs and media files will not be deleted.`)) return;
    setDeletingLibraryId(libraryId);
    try {
      await deleteLibrary(libraryId);
      const remaining = libraries.filter((library) => library.id !== libraryId);
      setLibraries(remaining);
      if (libraryId === selectedLibraryId) discardSelectedLibraryChanges();
      setSelectedLibraryId((prev) => prev !== libraryId ? prev : (remaining[0]?.id ?? null));
      pushToast('Library deleted.', 'success');
      await refreshLibrariesAndProfiles();
    } catch (deleteError) {
      pushToast(deleteError.message || 'Could not delete library.', 'error');
    } finally {
      setDeletingLibraryId(null);
    }
  }

  function openDirBrowser(target, initialPath) {
    setDirBrowser({ open: true, target, initialPath: initialPath || null });
  }

  function handleDirSelect(path) {
    if (dirBrowser.target === 'new') {
      setLibraryDraft((prev) => ({ ...prev, path }));
    } else {
      setLibraryEdits((prev) => ({ ...prev, path }));
    }
  }

  async function handleLibraryToggle(libraryId, enabled) {
    const show = (value) => setLibraries((prev) => prev.map((library) => (library.id === libraryId ? { ...library, enabled: value } : library)));
    show(enabled);
    // The switch in the list wins over an unsaved one in the editor.
    if (libraryId === selectedLibraryId) setLibraryEdits(({ enabled: _replaced, ...rest }) => rest);
    try {
      await updateLibrary(libraryId, { enabled });
    } catch (updateError) {
      show(!enabled);
      pushToast(updateError.message || 'Failed to update library state.', 'error');
    }
  }

  async function handleLibraryScan(libraryId) {
    const libraryName = libraries.find((library) => library.id === libraryId)?.name || 'Library';
    startPinnedOperation({
      operation: 'library_scan',
      libraryId,
      title: `Library Scan: ${libraryName}`,
      detail: 'Starting library scan...',
      autoProgress: false,
    });
    try {
      const result = await scanLibrary(libraryId);
      updatePinnedOperation(
        'Scan complete. Refreshing dashboard data...',
        99,
        { operation: 'library_scan', libraryId },
      );
      await refreshAll();
      const createdCount = result?.created_jobs?.length ?? 0;
      completePinnedOperation(
        `Complete. Created ${createdCount} job${createdCount === 1 ? '' : 's'}.`,
        { operation: 'library_scan', libraryId },
      );
    } catch (scanError) {
      failPinnedOperation(
        scanError.message || 'Library scan failed.',
        { operation: 'library_scan', libraryId },
      );
      pushToast(scanError.message || 'Failed to start library scan.', 'error');
    }
  }

  // One Save for the whole editor. The details and the profile are separate
  // requests; whichever fails stays marked as unsaved.
  async function handleSaveLibrary() {
    if (!editedLibrary || !profileDraft || savingProfile) return;
    const nextErrors = validateLibraryEditor(editedLibrary, profileDraft);
    setProfileErrors(nextErrors);
    setLibrarySaveError(null);
    if (Object.keys(nextErrors).length > 0) return;
    setSavingProfile(true);
    // Refreshes already on their way hold the values from before this save.
    const markSaved = () => {
      librariesRequestIdRef.current += 1;
      librariesAppliedIdRef.current = librariesRequestIdRef.current;
    };
    try {
      if (libraryDetailsDirty) {
        const updated = await updateLibrary(editedLibrary.id, detailsPayload(editedLibrary, selectedLibrary));
        markSaved();
        setLibraries((prev) => prev.map((library) => (library.id === updated.id ? updated : library)));
        setLibraryEdits({});
      }
      if (libraryProfileDirty) {
        const updated = await updateLibraryProfile(editedLibrary.id, profilePayload(profileDraft));
        markSaved();
        setLibraryProfiles((prev) => ({ ...prev, [editedLibrary.id]: updated }));
      }
      pushToast('Library saved.', 'success');
    } catch (saveError) {
      setLibrarySaveError(saveError.message || 'Could not save the library.');
    } finally {
      setSavingProfile(false);
    }
  }

  function handleAttentionAction(action) {
    if (action.type === 'review') {
      showInJobsQueue(action.path);
      navigate('jobs');
    } else if (action.type === 'retry-encode') handleJobAction('retry', action.id);
    else if (action.type === 'retry-download') handleRetryDownloadJob(action.id);
    else if (action.type === 'resume-queue') handleQueueAction('resume');
    else if (action.type === 'navigate') navigate(action.page);
    else if (action.type === 'reload') window.location.reload();
  }

  useEffect(() => {
    let cancelled = false;
    if (!qrModal.open || !qrModal.otpauthUrl) {
      setQrImageDataUrl('');
      setQrImageBusy(false);
      setQrImageError(null);
      return undefined;
    }

    setQrImageBusy(true);
    setQrImageError(null);
    buildQrCodeDataUrl(qrModal.otpauthUrl)
      .then((dataUrl) => {
        if (cancelled) return;
        setQrImageDataUrl(dataUrl);
      })
      .catch(() => {
        if (cancelled) return;
        setQrImageError('Failed to render QR code.');
      })
      .finally(() => {
        if (cancelled) return;
        setQrImageBusy(false);
      });

    return () => {
      cancelled = true;
    };
  }, [qrModal.open, qrModal.otpauthUrl]);

  async function handleCancelDownloadJob(jobId) {
    if (pendingDownloadActions[jobId]) return;
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: 'remove_reset' }));
    try {
      await removeAndResetDownloadJob(jobId);
      await refreshQueueSnapshot();
      await refreshLogs();
      pushToast('Searching for a download again.', 'success');
    } catch (err) {
      pushToast(err.message || 'Could not retry the download.', 'error');
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handlePauseDownloadJob(action, jobId) {
    if (pendingDownloadActions[jobId]) return;
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: action }));
    try {
      await (action === 'pause' ? pauseDownloadJob : resumeDownloadJob)(jobId);
      await refreshQueueSnapshot();
      await refreshLogs();
    } catch (err) {
      pushToast(err.message || `Could not ${action} the download.`, 'error');
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handleRetryDownloadJob(jobId) {
    if (pendingDownloadActions[jobId]) return;
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: 'retry' }));
    try {
      await retryDownloadJob(jobId);
      await refreshQueueSnapshot();
      await refreshLogs();
      pushToast('Searching for a download again.', 'success');
    } catch (err) {
      pushToast(err.message || 'Could not retry the download.', 'error');
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handleEncodeDownloadJob(jobId) {
    if (pendingDownloadActions[jobId]) return;
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: 'encode' }));
    try {
      await encodeStoppedDownloadJob(jobId);
      await refreshQueueSnapshot();
      await refreshLogs();
      pushToast('Encode queued.', 'success');
    } catch (err) {
      pushToast(err.message || 'Could not queue the encode.', 'error');
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handleReviewDownloadJob(action, jobId, selectedFilePath) {
    if (pendingDownloadActions[jobId]) return { ok: false, message: 'Another action on this download is still running.' };
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: `review_${action}` }));
    try {
      if (action === 'import') await importReviewedDownload(jobId, selectedFilePath);
      else if (action === 'retry') await retryReviewedDownload(jobId);
      else if (action === 'fallback') await fallbackReviewedDownload(jobId);
      else throw new Error('Unknown review action');
      await refreshQueueSnapshot();
      await refreshLogs();
      pushToast(
        action === 'import' ? 'File imported.' :
          action === 'retry' ? 'Download rejected. Searching for a different release.' :
            'Download rejected. The original file is queued to encode.',
        'success',
      );
      return { ok: true };
    } catch (err) {
      const message = err.message || 'Could not complete the review action.';
      // The review dialog stays open and shows why the import failed.
      if (action === 'import') await refreshQueueSnapshot();
      else pushToast(message, 'error');
      return { ok: false, message };
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  // Takes every given record of one file off the list. With stopInClient the
  // download is first taken out of its client along with its files, and so is
  // the ended download `deleteInClient`: if that fails, everything stays listed.
  async function handleRemoveFile({ jobIds = [], downloadIds = [], stopInClient = false, deleteInClient = null }) {
    if (jobIds.some((id) => pendingJobActions[id]) || downloadIds.some((id) => pendingDownloadActions[id])) return;
    const mark = (ids) => (prev) => ({ ...prev, ...Object.fromEntries(ids.map((id) => [id, 'remove'])) });
    const unmark = (ids) => (prev) => Object.fromEntries(Object.entries(prev).filter(([id]) => !ids.includes(Number(id))));
    // Already gone counts as removed.
    const unlessGone = (err) => { if (err.status !== 404) throw err; };
    setPendingJobActions(mark(jobIds));
    setPendingDownloadActions(mark(downloadIds));
    try {
      if (stopInClient) for (const id of downloadIds) await cancelIfOpen(id);
      let clientResult = null;
      if (deleteInClient != null) {
        clientResult = (await deleteDownloadJob(deleteInClient, true).catch(unlessGone))?.client_result;
        setQueueState((previous) => reconcileQueueState(previous, { type: 'download_remove', id: deleteInClient }));
      }
      // The encode goes first: a queued one would start a new download search.
      for (const id of jobIds) {
        await deleteJob(id).catch(unlessGone);
        setQueueState((previous) => reconcileQueueState(previous, { type: 'job_remove', id }));
      }
      for (const id of downloadIds.filter((item) => item !== deleteInClient)) {
        await deleteDownloadJob(id).catch(unlessGone);
        setQueueState((previous) => reconcileQueueState(previous, { type: 'download_remove', id }));
      }
      const removed = downloadJobs.find((item) => item.id === deleteInClient);
      pushToast(stopInClient ? 'Stopped and removed from the list.' : removalMessage(clientResult, removed), 'success');
    } catch (err) {
      pushToast(err.message || 'Could not remove the file from the list.', 'error');
    } finally {
      await refreshQueueSnapshot();
      await refreshLogs();
      setPendingJobActions(unmark(jobIds));
      setPendingDownloadActions(unmark(downloadIds));
    }
  }

  async function cancelIfOpen(downloadId) {
    const download = downloadJobs.find((item) => item.id === downloadId);
    if (!download || !ACTIVE_DL_STATUSES.has(String(download.status ?? '').toLowerCase())) return;
    await removeAndResetDownloadJob(downloadId);
  }

  async function handleDeleteDownloadedFile(jobId, retry) {
    if (pendingDownloadActions[jobId]) return;
    const isQbit = downloadJobs.some((job) => job.id === jobId && job.client_type === 'qbittorrent');
    const alreadyDeleted = downloadJobs.some((job) => job.id === jobId && job.status === 'file_deleted');
    setPendingDownloadActions((prev) => ({ ...prev, [jobId]: retry ? 'delete_retry' : 'delete_file' }));
    try {
      await deleteDownloadedFile(jobId, retry);
      await refreshQueueSnapshot();
      await refreshLogs();
      pushToast(
        alreadyDeleted ? 'Searching for a download again.' :
          retry ? 'Imported file deleted. Searching for a different release.' :
            isQbit ? 'Imported file deleted. The torrent keeps seeding.' : 'Imported file deleted.',
        'success',
      );
    } catch (err) {
      pushToast(err.message || 'Could not delete the imported file.', 'error');
    } finally {
      setPendingDownloadActions((prev) => {
        const next = { ...prev };
        delete next[jobId];
        return next;
      });
    }
  }

  async function handleRecoveryRun() {
    try {
      const result = await runRecovery();
      pushToast(`Recovered ${result.recovered_jobs} jobs.`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (recoveryError) {
      pushToast(recoveryError.message || 'Recovery failed.', 'error');
    }
  }

  async function handleCleanupRun() {
    try {
      const result = await runCleanup();
      pushToast(`Cleanup removed ${result.cleaned_workspaces} workspace(s).`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (cleanupError) {
      pushToast(cleanupError.message || 'Cleanup failed.', 'error');
    }
  }

  async function handleOptimizedCleanupRun() {
    try {
      const result = await runOptimizedCleanup();
      pushToast(`Deleted ${result.deleted_files} optimized file(s) from ${result.affected_job_ids.length} job(s).`, 'success');
      await refreshAll();
      await refreshLogs();
    } catch (cleanupError) {
      pushToast(cleanupError.message || 'Optimized cleanup failed.', 'error');
    }
  }

  async function handleDuplicateOptimizedCleanupRun() {
    if (pinnedOperation?.tone === 'running' && pinnedOperation.title === 'Duplicate Output Cleanup') return;
    startPinnedOperation({
      operation: 'duplicate_cleanup',
      title: 'Duplicate Output Cleanup',
      detail: 'Scanning libraries for duplicate optimized outputs...',
      autoProgress: false,
    });
    try {
      const result = await runDuplicateOptimizedCleanup();
      updatePinnedOperation(
        'Cleanup finished. Refreshing dashboard data...',
        94,
        { operation: 'duplicate_cleanup' },
      );
      pushToast(`Deleted ${result.deleted_files} duplicate optimized file(s) from ${result.affected_library_ids.length} librar${result.affected_library_ids.length === 1 ? 'y' : 'ies'}.`, 'success');
      await refreshAll();
      updatePinnedOperation('Refreshing logs...', 98, { operation: 'duplicate_cleanup' });
      await refreshLogs();
      completePinnedOperation(
        `Complete. Removed ${result.deleted_files} duplicate file${result.deleted_files === 1 ? '' : 's'}.`,
        { operation: 'duplicate_cleanup' },
      );
    } catch (cleanupError) {
      failPinnedOperation(
        cleanupError.message || 'Duplicate cleanup failed.',
        { operation: 'duplicate_cleanup' },
      );
      pushToast(cleanupError.message || 'Duplicate cleanup failed.', 'error');
    }
  }

  async function handleInitialDataRetry() {
    setInitialDataError(null);
    const [dataOk, librariesOk] = await Promise.all([
      refreshAll({ showToast: false, markRefreshing: false }),
      refreshLibrariesAndProfiles({ showToast: false }),
    ]);
    if (dataOk && librariesOk) setInitialDataLoaded(true);
    else setInitialDataError('Could not load the Optimizarr workspace. Check that the API is reachable and try again.');
  }

  // ── Render ──────────────────────────────────────────────────────────────────

  const qrCodeModal = (
    <QrCodeModal
      open={qrModal.open}
      title={qrModal.title}
      subtitle={qrModal.subtitle}
      secret={qrModal.secret}
      imageDataUrl={qrImageDataUrl}
      busy={qrImageBusy}
      error={qrImageError}
      onClose={closeQrModal}
    />
  );

  if (authStatus.loading) return <AuthLoadingScreen />;

  if (authStatus.setup_required) {
    return (
      <>
        <SetupScreen
          form={setupForm}
          setForm={setSetupForm}
          busy={setupBusy}
          secretBusy={setupSecretBusy}
          error={setupError}
          onSubmit={handleBootstrapSubmit}
          onGenerateSecret={handleGenerateSetupSecret}
          onShowQrCode={openSetupQrCode}
        />
        {qrCodeModal}
      </>
    );
  }

  if (!authStatus.authenticated) {
    return (
      <LoginScreen
        form={loginForm}
        setForm={setLoginForm}
        twoFactorEnabled={authStatus.two_factor_enabled}
        busy={loginBusy}
        error={loginError}
        onSubmit={handleLoginSubmit}
      />
    );
  }

  if (!initialDataLoaded) {
    return (
      <WorkspaceLoadingScreen
        error={initialDataError}
        onRetry={handleInitialDataRetry}
        onLogout={handleLogout}
      />
    );
  }

  return (
    <>
      <AppShell
        activePage={activePage}
        onNavigate={navigate}
        username={authStatus.username}
        onLogout={handleLogout}
        connectionStatus={connectionStatus}
        refreshing={refreshingData}
        activeCount={metrics?.active_jobs ?? 0}
        queueCount={queueCount}
      >
        {/* ── Dashboard ──────────────────────────────────────────────────────── */}
        {activePage === 'dashboard' && (
          <DashboardPage
            status={dashboardStatus}
            metrics={metrics}
            {...dashboardWork}
            libraryRuntimeStates={libraryRuntimeStates}
            logs={logs}
            pendingJobActions={pendingJobActions}
            pendingDownloadActions={pendingDownloadActions}
            onAttentionAction={handleAttentionAction}
            onNavigate={navigate}
            onViewQueue={() => { setJobsInitialView('queue'); navigate('jobs'); }}
            onScanLibrary={handleLibraryScan}
            onEditLibrary={(libraryId) => { setSelectedLibraryId(libraryId); navigate('libraries'); scrollToLibraryEditor(); }}
          />
        )}

        {/* ── Libraries ──────────────────────────────────────────────────────── */}
        {activePage === 'libraries' && (
          <LibrariesPage
            libraryStates={libraryRuntimeStates}
            libraryProfiles={libraryProfiles}
            selectedLibraryId={selectedLibraryId}
            libraryDraft={libraryDraft}
            setLibraryDraft={setLibraryDraft}
            libraryFormErrors={libraryFormErrors}
            savingLibrary={savingLibrary}
            onCreateLibrary={handleCreateLibrary}
            onSelectLibrary={selectLibrary}
            onToggleLibrary={handleLibraryToggle}
            onScanLibrary={handleLibraryScan}
            onBrowse={openDirBrowser}
          >
            <LibraryProfileEditor
              details={editedLibrary}
              onDetailsChange={(values) => setLibraryEdits((prev) => ({ ...prev, ...values }))}
              runtimeState={libraryRuntimeStates.find((item) => item.library.id === selectedLibraryId)?.state}
              profileDraft={profileDraft}
              setProfileDraft={setProfileDraft}
              errors={profileErrors}
              saveError={librarySaveError}
              profileOverview={libraryProfileOverview}
              dirty={hasUnsavedLibraryChanges}
              saving={savingProfile}
              deletingLibraryId={deletingLibraryId}
              targetResolutionCustom={targetResolutionCustom}
              setTargetResolutionCustom={setTargetResolutionCustom}
              minimumResolutionCustom={minimumResolutionCustom}
              setMinimumResolutionCustom={setMinimumResolutionCustom}
              availableEncodersByCodec={availableEncodersByCodec}
              plexSettings={plexSettings}
              plexLibraries={plexLibraries}
              onDeleteLibrary={handleDeleteLibrary}
              onSave={handleSaveLibrary}
              onDiscardChanges={discardSelectedLibraryChanges}
              onBrowse={openDirBrowser}
            />
          </LibrariesPage>
        )}

        {/* ── Jobs ───────────────────────────────────────────────────────────── */}
        {activePage === 'jobs' && (
          <JobsPage
            initialView={jobsInitialView}
            jobs={jobs}
            downloadJobs={downloadJobs}
            libraryById={libraryById}
            libraryProfiles={libraryProfiles}
            queuePaused={queuePaused}
            workerStatus={workerStatus}
            pendingJobActions={pendingJobActions}
            pendingDownloadActions={pendingDownloadActions}
            settingsQueueSort={settings?.queue_sort}
            pageResetSignal={queuePageResetSignal}
            onJobAction={onJobAction}
            onCancelDownloadJob={onCancelDownloadJob}
            onPauseDownloadJob={onPauseDownloadJob}
            onRetryDownloadJob={onRetryDownloadJob}
            onEncodeDownloadJob={onEncodeDownloadJob}
            onReviewDownloadJob={onReviewDownloadJob}
            onRemoveFile={onRemoveFile}
            onDeleteDownloadedFile={onDeleteDownloadedFile}
            onCancelAllQueued={onCancelAllQueued}
            onClearQueue={onClearQueue}
            onAbortAllJobs={onAbortAllJobs}
            onQueueAction={onQueueAction}
            onPurgeHistory={onPurgeHistory}
            onPersistQueueSort={onPersistQueueSort}
          />
        )}

        {/* ── Logs ───────────────────────────────────────────────────────────── */}
        {activePage === 'logs' && (
          <LogsPage
            logs={logs}
            loadingLogs={loadingLogs}
            onRefresh={onRefreshLogs}
            setLogs={setLogs}
            pushToast={onPushToast}
            onAuthError={onAuthExpired}
          />
        )}

        {/* ── Settings: stays mounted so unsaved edits survive ──────────────── */}
        <div className={activePage === 'settings' ? 'max-w-5xl' : 'hidden'} aria-hidden={activePage === 'settings' ? undefined : 'true'}>
          <SettingsPage
            active={activePage === 'settings'}
            settings={settings}
            setSettings={setSettings}
            accountSettings={accountSettings}
            setAccountSettings={setAccountSettings}
            notificationSettings={notificationSettings}
            setNotificationSettings={setNotificationSettings}
            plexSettings={plexSettings}
            setPlexSettings={setPlexSettings}
            plexLibraries={plexLibraries}
            setPlexLibraries={setPlexLibraries}
            prowlarrSettings={prowlarrSettings}
            setProwlarrSettings={setProwlarrSettings}
            qbtSettings={qbtSettings}
            setQbtSettings={setQbtSettings}
            sabSettings={sabSettings}
            setSabSettings={setSabSettings}
            setAuthStatus={setAuthStatus}
            duplicateCleanupRunning={pinnedOperation?.tone === 'running' && pinnedOperation.title === 'Duplicate Output Cleanup'}
            pushToast={onPushToast}
            onShowQrCode={onShowQrCode}
            onRecoveryRun={onRecoveryRun}
            onCleanupRun={onCleanupRun}
            onOptimizedCleanupRun={onOptimizedCleanupRun}
            onDuplicateOptimizedCleanupRun={onDuplicateOptimizedCleanupRun}
            onDirtyChange={onSettingsDirtyChange}
            onSaved={onSettingsSaved}
          />
        </div>
      </AppShell>

      <DirBrowserModal
        open={dirBrowser.open}
        initialPath={dirBrowser.initialPath}
        onSelect={handleDirSelect}
        onClose={() => setDirBrowser((prev) => ({ ...prev, open: false }))}
      />
      <Notifications
        operation={pinnedOperation}
        onDismissOperation={dismissPinnedOperation}
        toasts={toasts}
        onDismissToast={dismissToast}
      />
      {qrCodeModal}
    </>
  );
}
