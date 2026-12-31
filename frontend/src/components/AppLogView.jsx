import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { APP_LOG_DOWNLOAD_URL, fetchAppLog } from '../api';
import {
  APP_LOG_LEVELS,
  appLogLevelTextClass,
  appLogText,
  filterAppLog,
  logSeverityRowClass,
} from '../lib/appUtils';
import { Btn, btnClass, FormField, SelectInput, TextInput } from './ui';

const REFRESH_MS = 5000;
const LINE_LIMITS = [500, 1000, 2500, 5000];

// The same lines the container console shows, read from the log file.
function AppLogView({ pushToast, onAuthError }) {
  const [entries, setEntries] = useState([]);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [search, setSearch] = useState('');
  const [level, setLevel] = useState('all');
  const [limit, setLimit] = useState(1000);
  const [live, setLive] = useState(true);
  const [newestFirst, setNewestFirst] = useState(true);
  const requestRef = useRef(0);

  const load = useCallback(async ({ quiet = false } = {}) => {
    const requestId = requestRef.current + 1;
    requestRef.current = requestId;
    if (!quiet) setLoading(true);
    try {
      const result = await fetchAppLog(limit);
      if (requestRef.current === requestId) {
        setEntries(Array.isArray(result) ? result : []);
        setLoaded(true);
      }
    } catch (error) {
      if (error.status === 401) {
        await onAuthError();
        return;
      }
      if (!quiet) pushToast(error.message || 'Could not load the application log.', 'error');
    } finally {
      if (!quiet && requestRef.current === requestId) setLoading(false);
    }
  }, [limit, onAuthError, pushToast]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    if (!live) return undefined;
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') load({ quiet: true });
    }, REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [live, load]);

  const filtered = useMemo(() => filterAppLog(entries, { search, level }), [entries, search, level]);
  const shown = useMemo(() => (newestFirst ? [...filtered].reverse() : filtered), [filtered, newestFirst]);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(appLogText(filtered));
      pushToast(`Copied ${filtered.length} log line${filtered.length === 1 ? '' : 's'}.`, 'success');
    } catch {
      pushToast('Could not copy. Use Download instead.', 'error');
    }
  }

  return (
    <div>
      <div className="mb-4 grid gap-3 md:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)_minmax(0,1fr)]">
        <FormField label="Search">
          <TextInput
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search the log (e.g. job 1010)"
          />
        </FormField>
        <FormField label="Level">
          <SelectInput value={level} onChange={(event) => setLevel(event.target.value)}>
            <option value="all">All levels</option>
            {APP_LOG_LEVELS.map((name) => (
              <option key={name} value={name}>{name === 'ERROR' ? 'Errors only' : `${name[0]}${name.slice(1).toLowerCase()} and above`}</option>
            ))}
          </SelectInput>
        </FormField>
        <FormField label="Lines to load">
          <SelectInput value={limit} onChange={(event) => setLimit(Number(event.target.value))}>
            {LINE_LIMITS.map((count) => (
              <option key={count} value={count}>Last {count} lines</option>
            ))}
          </SelectInput>
        </FormField>
      </div>

      <div className="mb-3 flex flex-wrap items-center gap-2">
        <Btn variant="secondary" size="sm" disabled={loading} onClick={() => load()}>
          {loading ? 'Refreshing...' : 'Refresh'}
        </Btn>
        <Btn variant="secondary" size="sm" disabled={filtered.length === 0} onClick={handleCopy}>Copy shown lines</Btn>
        <a
          href={APP_LOG_DOWNLOAD_URL}
          download
          className={btnClass({ variant: 'secondary', size: 'sm' })}
        >
          Download log file
        </a>
        <label className="ml-auto flex items-center gap-2 text-xs text-fg-secondary">
          <input type="checkbox" checked={newestFirst} onChange={(event) => setNewestFirst(event.target.checked)} />
          Newest first
        </label>
        <label className="flex items-center gap-2 text-xs text-fg-secondary">
          <input type="checkbox" checked={live} onChange={(event) => setLive(event.target.checked)} />
          Update every 5 s
        </label>
      </div>

      <div className="overflow-hidden rounded-lg border border-line bg-sunken">
        {loaded && entries.length === 0 && (
          <p className="px-4 py-5 text-sm text-fg-muted">The log file is empty or has not been created yet.</p>
        )}
        {entries.length > 0 && filtered.length === 0 && (
          <p className="px-4 py-5 text-sm text-fg-muted">No lines match the current filters.</p>
        )}
        {shown.length > 0 && (
          <div className="max-h-[66vh] overflow-auto">
            {shown.map((entry) => (
              <div
                key={`${entry.id}-${entry.time}`}
                className={`border-b border-l-2 border-line px-3 py-1 font-mono text-meta leading-5 last:border-b-0 ${logSeverityRowClass(entry.level)}`}
              >
                <span className="text-fg-muted">{entry.time}</span>{' '}
                <span className={`font-semibold ${appLogLevelTextClass(entry.level)}`}>{entry.level}</span>{' '}
                <span className="text-fg-muted" title={entry.logger}>[{String(entry.logger).split('.').pop()}]</span>{' '}
                <span className="whitespace-pre-wrap wrap-break-word text-fg">{entry.message}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      <p className="mt-3 text-xs text-fg-muted">
        Showing {filtered.length} of {entries.length} loaded lines. Times are the server&apos;s local time.
      </p>
    </div>
  );
}

export default memo(AppLogView);
