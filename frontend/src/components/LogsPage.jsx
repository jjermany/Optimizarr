import { memo, useEffect, useMemo, useState } from 'react';

import { clearLogs } from '../api';
import {
  LOGS_PAGE_SIZE,
  formatLogCreatedAt,
  formatLogDetailValue,
  formatLogEventType,
  logMatchesSearch,
  logSeverityRowClass,
  logSeverityTextClass,
} from '../lib/appUtils';
import AppLogView from './AppLogView';
import { Btn, FormField, SectionCard, SectionTitle, SelectInput, TextInput } from './ui';

const LOGS_VIEW_KEY = 'optimizarr.logsView';
const LOG_VIEWS = [
  { id: 'events', label: 'Events', hint: 'What Optimizarr did: jobs, scans and settings changes.' },
  { id: 'app', label: 'Application log', hint: 'The detailed log the container console shows.' },
];

function loadLogsView() {
  if (typeof window === 'undefined') return 'events';
  return window.localStorage.getItem(LOGS_VIEW_KEY) === 'app' ? 'app' : 'events';
}

function LogsPage({ logs, loadingLogs, onRefresh, setLogs, pushToast, onAuthError }) {
  const [logsPage, setLogsPage] = useState(1);
  const [logSearch, setLogSearch] = useState('');
  const [logEventFilter, setLogEventFilter] = useState('all');
  const [logSeverityFilter, setLogSeverityFilter] = useState('all');
  const [clearingLogs, setClearingLogs] = useState(false);
  const [logsView, setLogsView] = useState(loadLogsView);

  function chooseLogsView(view) {
    setLogsView(view);
    if (typeof window !== 'undefined') window.localStorage.setItem(LOGS_VIEW_KEY, view);
  }

  const logEventOptions = useMemo(() => (
    [...new Set(logs.map((log) => String(log.event_type ?? '')).filter(Boolean))]
      .sort((a, b) => formatLogEventType(a).localeCompare(formatLogEventType(b)))
  ), [logs]);

  const logSeverityOptions = useMemo(() => (
    [...new Set(logs.map((log) => String(log.severity ?? 'info').toLowerCase()).filter(Boolean))]
      .sort()
  ), [logs]);

  const filteredLogs = useMemo(() => logs.filter((log) => {
    const severity = String(log.severity ?? 'info').toLowerCase();
    if (logEventFilter !== 'all' && log.event_type !== logEventFilter) return false;
    if (logSeverityFilter !== 'all' && severity !== logSeverityFilter) return false;
    return logMatchesSearch(log, logSearch);
  }), [logs, logEventFilter, logSeverityFilter, logSearch]);

  const totalLogPages = useMemo(
    () => Math.max(1, Math.ceil(filteredLogs.length / LOGS_PAGE_SIZE)),
    [filteredLogs.length],
  );

  const pagedLogs = useMemo(() => {
    const start = (logsPage - 1) * LOGS_PAGE_SIZE;
    return filteredLogs.slice(start, start + LOGS_PAGE_SIZE);
  }, [filteredLogs, logsPage]);

  useEffect(() => {
    if (logsPage > totalLogPages) setLogsPage(totalLogPages);
  }, [logsPage, totalLogPages]);

  async function handleClearLogs() {
    if (clearingLogs) return;
    if (!window.confirm('Clear all logged events? This cannot be undone.')) return;
    setClearingLogs(true);
    try {
      const result = await clearLogs();
      setLogs([]);
      setLogsPage(1);
      pushToast(`Cleared ${result?.deleted_logs ?? 0} log events.`, 'success');
    } catch (clearError) {
      if (clearError.status === 401) {
        await onAuthError();
        return;
      }
      pushToast(clearError.message || 'Could not clear logs.', 'error');
    } finally {
      setClearingLogs(false);
    }
  }

  return (
    <section className="animate-fade-in">
      <SectionCard>
        <SectionTitle className="sr-only">{LOG_VIEWS.find((view) => view.id === logsView)?.label}</SectionTitle>
        <div className="mb-2 flex flex-wrap items-center justify-between gap-3">
          <div role="tablist" aria-label="Which log to show" className="inline-flex gap-1 rounded-control border border-line bg-sunken p-1">
            {LOG_VIEWS.map((view) => (
              <button
                key={view.id}
                type="button"
                role="tab"
                aria-selected={logsView === view.id}
                onClick={() => chooseLogsView(view.id)}
                className={`min-h-10 rounded-md px-3 py-1 text-meta font-semibold sm:min-h-8 ${logsView === view.id ? 'bg-accent-soft text-accent' : 'text-fg-secondary hover:bg-raised hover:text-fg'}`}
              >
                {view.label}
              </button>
            ))}
          </div>
          <div className={`flex flex-wrap items-center gap-2 ${logsView === 'events' ? '' : 'hidden'}`}>
            <Btn variant="secondary" size="sm" disabled={loadingLogs || clearingLogs} onClick={onRefresh}>
              {loadingLogs ? 'Refreshing...' : 'Refresh'}
            </Btn>
            <Btn variant="danger" size="sm" disabled={clearingLogs || logs.length === 0} onClick={handleClearLogs}>
              {clearingLogs ? 'Clearing...' : 'Clear logs'}
            </Btn>
          </div>
        </div>

        <p className="mb-4 text-xs text-fg-muted">{LOG_VIEWS.find((view) => view.id === logsView)?.hint}</p>

        {logsView === 'app' && <AppLogView pushToast={pushToast} onAuthError={onAuthError} />}

        {logsView === 'events' && (
        <>
        <div className="mb-4 grid gap-3 md:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)_minmax(0,1fr)]">
          <FormField label="Search">
            <TextInput
              type="search"
              value={logSearch}
              onChange={(event) => { setLogSearch(event.target.value); setLogsPage(1); }}
              placeholder="Text in the message or details"
            />
          </FormField>
          <FormField label="Event">
            <SelectInput value={logEventFilter} onChange={(event) => { setLogEventFilter(event.target.value); setLogsPage(1); }}>
              <option value="all">All events</option>
              {logEventOptions.map((eventType) => (
                <option key={eventType} value={eventType}>{formatLogEventType(eventType)}</option>
              ))}
            </SelectInput>
          </FormField>
          <FormField label="Level">
            <SelectInput value={logSeverityFilter} onChange={(event) => { setLogSeverityFilter(event.target.value); setLogsPage(1); }}>
              <option value="all">All levels</option>
              {logSeverityOptions.map((severity) => (
                <option key={severity} value={severity}>{severity}</option>
              ))}
            </SelectInput>
          </FormField>
        </div>

        <div className="overflow-hidden rounded-lg border border-line bg-sunken">
          <div className="grid grid-cols-[9rem_5.5rem_minmax(8rem,12rem)_minmax(0,1fr)] items-center gap-2 border-b border-l-2 border-line border-l-transparent bg-sunken px-3 py-2 font-mono text-label uppercase text-fg-muted max-lg:hidden">
            <span>Time</span>
            <span>Level</span>
            <span>Event</span>
            <span>Message</span>
          </div>

          {logs.length === 0 && (
            <p className="px-4 py-5 text-sm text-fg-muted">No logged events yet.</p>
          )}
          {logs.length > 0 && filteredLogs.length === 0 && (
            <p className="px-4 py-5 text-sm text-fg-muted">No events match the current filters.</p>
          )}

          {pagedLogs.length > 0 && (
            <div className="max-h-[62vh] overflow-auto">
              {pagedLogs.map((log) => {
                const detailEntries = Object.entries(log.details ?? {})
                  .filter(([, value]) => value !== undefined && value !== null && value !== '');
                const severity = String(log.severity || 'info').toLowerCase();
                return (
                  <div
                    key={log.id}
                    className={`border-l-2 border-b border-line px-3 py-1.5 last:border-b-0 ${logSeverityRowClass(log.severity)}`}
                  >
                    <div className="flex flex-wrap gap-x-3 lg:grid lg:gap-2 lg:grid-cols-[9rem_5.5rem_minmax(8rem,12rem)_minmax(0,1fr)] lg:items-start">
                      <time className="font-mono text-meta leading-5 text-fg-muted">
                        {formatLogCreatedAt(log.created_at)}
                      </time>
                      <span className={`font-mono text-meta font-semibold uppercase leading-5 ${logSeverityTextClass(log.severity)}`}>
                        {severity}
                      </span>
                      <span className="truncate font-mono text-meta leading-5 text-fg-muted" title={formatLogEventType(log.event_type)}>
                        {formatLogEventType(log.event_type)}
                      </span>
                      <div className="min-w-0 max-lg:w-full">
                        <p className="wrap-break-word font-mono text-meta leading-5 text-fg">{log.message}</p>
                        {detailEntries.length > 0 && (
                          <dl className="mt-0.5 flex flex-wrap gap-x-3 font-mono text-label text-fg-muted">
                            {detailEntries.map(([key, value]) => (
                              <div key={key} className="min-w-0 max-w-full">
                                <dt className="inline text-fg-muted">{key}=</dt>
                                <dd className="inline break-all text-fg-muted" title={formatLogDetailValue(value)}>
                                  {formatLogDetailValue(value)}
                                </dd>
                              </div>
                            ))}
                          </dl>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        <p className="mt-3 text-xs text-fg-muted">
          Showing {pagedLogs.length} of {filteredLogs.length} matching events ({logs.length} total)
        </p>

        {filteredLogs.length > LOGS_PAGE_SIZE && (
          <div className="flex items-center justify-between border-t border-line pt-3 text-sm text-fg-muted">
            <p>Page {logsPage} of {totalLogPages}</p>
            <div className="flex flex-wrap items-center gap-1">
              {Array.from({ length: totalLogPages }, (_, i) => i + 1).map((pageNum) => (
                <button
                  key={pageNum}
                  type="button"
                  onClick={() => setLogsPage(pageNum)}
                  aria-current={logsPage === pageNum ? 'page' : undefined}
                  className={`min-h-10 min-w-10 rounded-control px-2 py-1 text-meta font-medium tabular-nums sm:min-h-7 sm:min-w-7 ${logsPage === pageNum ? 'bg-accent-soft text-accent' : 'bg-raised text-fg-secondary hover:bg-raised-hover'}`}
                >
                  {pageNum}
                </button>
              ))}
            </div>
          </div>
        )}
        </>
        )}
      </SectionCard>
    </section>
  );
}

export default memo(LogsPage);
