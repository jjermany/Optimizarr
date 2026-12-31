import { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

import { fetchDirs } from '../api';
import { ChevronIcon, LibrariesIcon } from './icons';

// Tailwind's CSS order, not the order in the class attribute, decides which of
// two conflicting utilities wins, so a default is only added when the caller
// did not pass its own.
function unlessGiven(className, pattern, fallback) {
  return pattern.test(className) ? '' : fallback;
}

export function SectionCard({ children, className = '' }) {
  return (
    <div className={`min-w-0 rounded-panel border border-line bg-panel ${unlessGiven(className, /(^|\s)p-/, 'p-4')} ${className}`}>
      {children}
    </div>
  );
}

export function SectionTitle({ children, className = '' }) {
  return (
    <h2 className={`text-body font-semibold text-fg ${unlessGiven(className, /(^|\s)mb-/, 'mb-3')} ${className}`}>
      {children}
    </h2>
  );
}

const BADGE_TONES = {
  neutral: 'border-line-strong bg-raised text-fg-secondary',
  accent: 'border-accent-line bg-accent-soft text-accent',
  success: 'border-success-line bg-success-soft text-success',
  warning: 'border-warning-line bg-warning-soft text-warning',
  danger: 'border-danger-line bg-danger-soft text-danger',
  info: 'border-info-line bg-info-soft text-info',
};

export function Badge({ tone = 'neutral', className = '', children, ...props }) {
  return (
    <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-label font-medium ${BADGE_TONES[tone] ?? BADGE_TONES.neutral} ${className}`} {...props}>
      {children}
    </span>
  );
}

export function SettingsSectionCard({ title, open, onToggle, children, dirty = false }) {
  const contentId = useId();

  return (
    <SectionCard className="p-0">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={contentId}
        onClick={onToggle}
        className="flex w-full items-center justify-between gap-4 rounded-panel px-4 py-3 text-left hover:bg-raised/50"
      >
        <span className="flex min-w-0 items-center gap-2">
          <SectionTitle className="mb-0">{title}</SectionTitle>
          {dirty && <Badge tone="warning">Unsaved</Badge>}
        </span>
        <span className="flex shrink-0 items-center gap-1.5 text-meta text-fg-muted">
          {open ? 'Collapse' : 'Expand'}
          <ChevronIcon className={`h-4 w-4 transition-transform duration-200 ${open ? 'rotate-180' : ''}`} />
        </span>
      </button>
      {open && (
        <div id={contentId} className="border-t border-line p-4">
          {children}
        </div>
      )}
    </SectionCard>
  );
}

export function CollapsibleSection({ title, open, onToggle, children, divider = false }) {
  const contentId = useId();
  return (
    <div className={divider ? 'border-t border-line pt-3' : ''}>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={contentId}
        onClick={onToggle}
        className="flex w-full items-center justify-between gap-4 rounded-control px-2 py-2 text-left hover:bg-raised/50"
      >
        <SectionTitle className="mb-0">{title}</SectionTitle>
        <span className="flex shrink-0 items-center gap-1.5 text-meta text-fg-muted">
          {open ? 'Hide' : 'Show'}
          <ChevronIcon className={`h-4 w-4 transition-transform duration-200 ${open ? 'rotate-180' : ''}`} />
        </span>
      </button>
      {open && <div id={contentId} className="px-2 pt-3 pb-2">{children}</div>}
    </div>
  );
}

export function FormField({ label, hint, error, children, span2 = false }) {
  return (
    <label className={`flex flex-col gap-1.5 ${span2 ? 'md:col-span-2' : ''}`}>
      <span className="text-body font-medium text-fg">{label}</span>
      {hint && <p className="wrap-break-word text-meta text-fg-muted">{hint}</p>}
      {children}
      {error && <p className="text-meta text-danger">{error}</p>}
    </label>
  );
}

const CONTROL_CLASS = 'rounded-control border border-line-control bg-sunken px-3 py-2 text-body text-fg focus:border-accent disabled:cursor-not-allowed disabled:opacity-50';
const WIDTH_CLASS = /(^|\s)([a-z0-9]+:)?!?w-/;

export function TextInput({ className = '', ...props }) {
  return (
    <input
      className={`${unlessGiven(className, WIDTH_CLASS, 'w-full')} ${CONTROL_CLASS} placeholder:text-fg-muted ${className}`}
      {...props}
    />
  );
}

export function SelectInput({ children, className = '', ...props }) {
  return (
    <select
      className={`${unlessGiven(className, WIDTH_CLASS, 'w-full')} ${CONTROL_CLASS} ${className}`}
      {...props}
    >
      {children}
    </select>
  );
}

const BTN_SIZES = {
  sm: 'py-1.5 text-meta',
  md: 'py-2 text-body',
  lg: 'py-2.5 text-body',
};

const BTN_PADDING = { sm: 'px-3', md: 'px-4', lg: 'px-5' };

// One filled button per group: primary. Everything else is quieter.
const BTN_PRIMARY = 'border-transparent bg-accent text-accent-fg hover:bg-accent-hover';
const BTN_SECONDARY = 'border-line-strong bg-raised text-fg hover:bg-raised-hover';
const BTN_VARIANTS = {
  primary: BTN_PRIMARY,
  secondary: BTN_SECONDARY,
  ghost: 'border-transparent text-fg-secondary hover:bg-raised hover:text-fg',
  danger: 'border-danger-line bg-danger-soft text-danger hover:border-danger-solid hover:bg-danger-solid hover:text-white',
  warning: 'border-warning-line bg-warning-soft text-warning hover:border-warning',
  success: 'border-success-line bg-success-soft text-success hover:border-success',
  // Older names still used by Settings: violet is its Save button.
  violet: BTN_PRIMARY,
  indigo: BTN_SECONDARY,
};

export function btnClass({ variant = 'primary', size = 'md', className = '' } = {}) {
  return `inline-flex items-center justify-center rounded-control border font-semibold disabled:cursor-not-allowed disabled:opacity-50 ${unlessGiven(className, /(^|\s)px-/, BTN_PADDING[size])} ${BTN_SIZES[size]} ${BTN_VARIANTS[variant]} ${className}`;
}

export function Btn({ variant = 'primary', size = 'md', className = '', children, ...props }) {
  return (
    <button type="button" className={btnClass({ variant, size, className })} {...props}>
      {children}
    </button>
  );
}

/** Folder button that sits next to a path field. */
export function BrowseButton({ label, onClick }) {
  return (
    <Btn variant="secondary" className="shrink-0 px-3" title="Browse directories" aria-label={label} onClick={onClick}>
      <LibrariesIcon className="h-4 w-4" />
    </Btn>
  );
}

export function Modal({ open, title, onClose, children, wide = false }) {
  const titleId = useId();
  const dialogRef = useRef(null);
  const closeRef = useRef(onClose);

  useEffect(() => {
    closeRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (!open) return undefined;
    const previouslyFocused = document.activeElement;
    function onKeyDown(event) {
      if (event.key === 'Escape') {
        closeRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusable = dialogRef.current?.querySelectorAll(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      if (!focusable?.length) {
        event.preventDefault();
        dialogRef.current?.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialogRef.current)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    window.addEventListener('keydown', onKeyDown);
    const focusTimer = window.setTimeout(() => dialogRef.current?.focus(), 0);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener('keydown', onKeyDown);
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus();
    };
  }, [open]);

  if (!open) return null;

  const modal = (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <button type="button" tabIndex={-1} aria-hidden="true" className="absolute inset-0 bg-black/70 backdrop-blur-xs" onClick={onClose} />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        className={`relative z-10 max-h-[calc(100dvh-2rem)] w-full ${wide ? 'max-w-2xl' : 'max-w-md'} overflow-y-auto rounded-panel border border-line-strong bg-panel p-4 shadow-overlay`}
      >
        <div className="mb-4 flex items-center justify-between gap-3">
          <h3 id={titleId} className="text-title font-semibold text-fg">{title}</h3>
          <Btn variant="secondary" size="sm" onClick={onClose}>Close</Btn>
        </div>
        {children}
      </div>
    </div>
  );
  // On the body, so no ancestor can clip it. There is no body on the server.
  return typeof document === 'undefined' ? modal : createPortal(modal, document.body);
}

export function MobileActionMenu({ children, label = 'Actions' }) {
  const [open, setOpen] = useState(false);
  const menuId = useId();
  const containerRef = useRef(null);
  const menuPanelRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;

    function handlePointerDown(event) {
      if (!containerRef.current?.contains(event.target)) {
        setOpen(false);
      }
    }

    function handleEscape(event) {
      if (event.key === 'Escape') {
        setOpen(false);
      }
    }

    const focusTimer = window.setTimeout(() => {
      const firstAction = menuPanelRef.current?.querySelector('button');
      if (firstAction instanceof HTMLElement) firstAction.focus();
    }, 0);

    document.addEventListener('pointerdown', handlePointerDown);
    document.addEventListener('keydown', handleEscape);
    return () => {
      window.clearTimeout(focusTimer);
      document.removeEventListener('pointerdown', handlePointerDown);
      document.removeEventListener('keydown', handleEscape);
    };
  }, [open]);

  return (
    <details
      ref={containerRef}
      open={open}
      className="group mt-3"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary
        aria-controls={menuId}
        aria-expanded={open}
        aria-label={`${label} menu`}
        className="flex cursor-pointer list-none items-center justify-between rounded-lg border border-line bg-raised px-3 py-1.5 text-xs font-medium text-fg transition-colors hover:bg-raised-hover [&::-webkit-details-marker]:hidden"
      >
        {label}
        <span className="text-fg-muted transition-transform duration-150 group-open:rotate-180">▾</span>
      </summary>
      <div
        id={menuId}
        ref={menuPanelRef}
        role="group"
        aria-label={`${label} options`}
        className="mt-2 flex flex-wrap gap-1.5 rounded-lg border border-line bg-panel p-2"
        onClickCapture={(event) => {
          if (event.target.closest('button')) setOpen(false);
        }}
      >
        {children}
      </div>
    </details>
  );
}

export function FallbackIndicator() {
  return (
    <span
      title="Fallback route used. Download was attempted first; encode completed the job."
      aria-label="Fallback route used"
      className="inline-flex h-4 w-4 items-center justify-center rounded-full border border-warning-line bg-warning-soft text-warning"
    >
      <svg viewBox="0 0 16 16" className="h-2.5 w-2.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M3.5 4.5h4a2 2 0 0 1 2 2v5" />
        <path d="M7.5 8.5 9.5 10.5 11.5 8.5" />
        <path d="M3.5 11.5h3" />
      </svg>
    </span>
  );
}

function historyBadgeDetail({ type, clientType, encoderUsed, hwaccelUsed }) {
  if (type === 'download') {
    if (clientType === 'qbittorrent') {
      return {
        label: 'qBIT',
        title: 'Downloaded via qBittorrent',
      };
    }
    if (clientType === 'sabnzbd') {
      return {
        label: 'SAB',
        title: 'Downloaded via SABnzbd',
      };
    }
    return null;
  }

  const encoder = String(encoderUsed ?? '').trim().toLowerCase();
  if (!encoder) return null;
  if (encoder.includes('vaapi')) {
    return { label: 'VAAPI', title: `Encoded with ${encoderUsed} via VAAPI` };
  }
  if (encoder.includes('qsv')) {
    return { label: 'QSV', title: `Encoded with ${encoderUsed} via Intel Quick Sync` };
  }
  if (encoder.includes('nvenc') || encoder.includes('cuda')) {
    return { label: 'NVENC', title: `Encoded with ${encoderUsed} via NVIDIA NVENC` };
  }
  if (encoder.includes('videotoolbox')) {
    return { label: 'VT', title: `Encoded with ${encoderUsed} via VideoToolbox` };
  }
  if (encoder.includes('amf')) {
    return { label: 'AMF', title: `Encoded with ${encoderUsed} via AMD AMF` };
  }
  return {
    label: hwaccelUsed ? 'HW' : 'CPU',
    title: `Encoded with ${encoderUsed}${hwaccelUsed ? ' using hardware acceleration' : ' in software'}`,
  };
}

export function HistoryTypeBadge({ type, clientType = null, encoderUsed = null, hwaccelUsed = false }) {
  const isEncode = type === 'encode';
  const detail = historyBadgeDetail({ type, clientType, encoderUsed, hwaccelUsed });
  const title = detail?.title ?? (isEncode ? 'Encoded job' : 'Downloaded job');
  return (
    <span
      title={title}
      aria-label={title}
      className={`inline-flex overflow-hidden rounded-full border text-label font-medium ${isEncode ? BADGE_TONES.accent : BADGE_TONES.info}`}
    >
      <span className="px-2 py-0.5">{isEncode ? 'Encode' : 'Download'}</span>
      {detail && (
        <span className="border-l border-line-strong bg-raised px-1.5 py-0.5 text-fg-secondary">
          {detail.label}
        </span>
      )}
    </span>
  );
}

export function Toggle({ checked, onChange, label, ariaLabel }) {
  return (
    <label className="flex cursor-pointer items-center gap-3">
      <span className="relative block shrink-0">
        <input type="checkbox" aria-label={ariaLabel || label} className="peer sr-only" checked={checked} onChange={onChange} />
        <span className={`block h-6 w-11 rounded-full border outline-offset-2 outline-accent transition-colors peer-focus-visible:outline-2 ${checked ? 'border-accent bg-accent/45' : 'border-line-control bg-track'}`} />
        <span className={`absolute top-1 left-1 h-4 w-4 rounded-full bg-white transition-transform duration-200 ${checked ? 'translate-x-5' : 'translate-x-0'}`} />
      </span>
      {label && <span className="text-body text-fg">{label}</span>}
    </label>
  );
}

const STATUS_DOTS = {
  online: { label: 'Live', dot: 'bg-success' },
  reconnecting: { label: 'Reconnecting', dot: 'bg-warning' },
  offline: { label: 'Offline (polling)', shortLabel: 'Offline', dot: 'bg-danger' },
  connecting: { label: 'Connecting', dot: 'bg-fg-muted' },
};

export function StatusDot({ status }) {
  const { label, shortLabel, dot } = STATUS_DOTS[status] ?? { label: status, dot: STATUS_DOTS.connecting.dot };
  return (
    <div role="status" aria-live="polite" aria-label={`Connection status: ${label}`} title={label} className="flex items-center gap-1.5 text-meta text-fg-secondary">
      <span className={`inline-block h-2 w-2 shrink-0 rounded-full ${dot}`} />
      <span>{shortLabel ?? label}</span>
    </div>
  );
}

export function DirBrowserModal({ open, initialPath, onSelect, onClose }) {
  const titleId = useId();
  const requestIdRef = useRef(0);
  const dialogRef = useRef(null);
  const closeRef = useRef(onClose);
  const [current, setCurrent] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    closeRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (!open) return undefined;
    const previouslyFocused = document.activeElement;
    function onKeyDown(event) {
      if (event.key === 'Escape') {
        closeRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusable = dialogRef.current?.querySelectorAll(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      if (!focusable?.length) {
        event.preventDefault();
        dialogRef.current?.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialogRef.current)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
    window.addEventListener('keydown', onKeyDown);
    const focusTimer = window.setTimeout(() => dialogRef.current?.focus(), 0);
    return () => {
      window.clearTimeout(focusTimer);
      window.removeEventListener('keydown', onKeyDown);
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus();
    };
  }, [open]);

  async function navigate(path) {
    const requestId = ++requestIdRef.current;
    setLoading(true);
    setError(null);
    try {
      const data = await fetchDirs(path ?? undefined);
      if (requestId !== requestIdRef.current) return;
      setCurrent(data);
    } catch (err) {
      if (requestId !== requestIdRef.current) return;
      setError(err.message);
    } finally {
      if (requestId === requestIdRef.current) setLoading(false);
    }
  }

  useEffect(() => {
    if (!open) return;
    // Try the saved path first; if it's outside MEDIA_ROOT or doesn't exist, fall back to root
    if (initialPath) {
      const requestId = ++requestIdRef.current;
      fetchDirs(initialPath)
        .then((data) => {
          if (requestId !== requestIdRef.current) return;
          setCurrent(data);
          setError(null);
        })
        .catch(() => {
          if (requestId === requestIdRef.current) navigate(null);
        });
    } else {
      navigate(null);
    }
  }, [open]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-xs" onClick={onClose}>
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        className="w-full max-w-md rounded-panel border border-line-strong bg-panel shadow-overlay"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-line px-4 py-3">
          <h3 id={titleId} className="text-sm font-semibold text-fg">Browse Directories</h3>
          <button type="button" aria-label="Close directory browser" className="rounded-sm px-1 text-title leading-none text-fg-muted hover:text-fg" onClick={onClose}>✕</button>
        </div>

        {/* Current path */}
        <div className="flex items-center gap-2 border-b border-line px-4 py-2">
          {current?.parent && (
            <button type="button" onClick={() => navigate(current.parent)} className="shrink-0 rounded-sm px-2 py-1 text-xs text-fg-muted hover:bg-raised hover:text-fg">
              ← Up
            </button>
          )}
          <span className="min-w-0 truncate font-mono text-xs text-fg-muted" title={current?.path}>{current?.path ?? '…'}</span>
        </div>

        {/* Directory listing */}
        <div className="max-h-72 overflow-y-auto px-2 py-2">
          {loading && <p role="status" className="px-2 py-3 text-sm text-fg-muted">Loading…</p>}
          {error && <p role="alert" className="px-2 py-3 text-sm text-danger">{error}</p>}
          {!loading && !error && current && current.dirs.length === 0 && (
            <p className="px-2 py-3 text-xs text-fg-muted">No subdirectories here.</p>
          )}
          {!loading && !error && current && current.dirs.map((dir) => (
            <button
              key={dir}
              type="button"
              className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm text-fg hover:bg-raised active:bg-raised-hover"
              onClick={() => navigate(`${current.path}/${dir}`)}
            >
              <svg className="h-4 w-4 shrink-0 text-accent" fill="currentColor" viewBox="0 0 20 20"><path d="M2 6a2 2 0 012-2h5l2 2h5a2 2 0 012 2v6a2 2 0 01-2 2H4a2 2 0 01-2-2V6z"/></svg>
              {dir}
            </button>
          ))}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          <Btn variant="secondary" size="sm" onClick={onClose}>Cancel</Btn>
          <Btn variant="primary" size="sm" disabled={!current || Boolean(error) || loading} onClick={() => { onSelect(current.path); onClose(); }}>
            Select This Folder
          </Btn>
        </div>
      </div>
    </div>
  );
}
