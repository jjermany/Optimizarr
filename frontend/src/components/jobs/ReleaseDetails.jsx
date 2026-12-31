import { useEffect, useId, useRef, useState } from 'react';

/**
 * A row's detail line with a small "i" at its end that opens what was
 * downloaded: the release's full name, and where it came from. A click rather
 * than a hover, so it works by touch and the name can be selected.
 *
 * The box hangs from the whole line, not from the icon, so it cannot run off
 * the side of a narrow screen wherever the line happens to end.
 */
export default function ReleaseDetails({ release, indexer = null, client = null, defaultOpen = false, children }) {
  const [open, setOpen] = useState(defaultOpen);
  const ref = useRef(null);
  const id = useId();

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event) => { if (!ref.current?.contains(event.target)) setOpen(false); };
    const onKeyDown = (event) => {
      if (event.key !== 'Escape') return;
      setOpen(false);
      ref.current?.querySelector('button')?.focus();
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  const facts = [['Release', release], ['Indexer', indexer], ['Client', client]].filter(([, value]) => value);

  return (
    <div ref={ref} className="relative">
      <p className="text-meta text-fg-muted">
        {children}
        {/* The icon stays small; the area that takes the tap is larger than it looks. */}
        <button
          type="button"
          aria-label="Release details"
          aria-expanded={open}
          aria-controls={id}
          onClick={() => setOpen(!open)}
          className={`relative ml-1.5 inline-flex h-4 w-4 items-center justify-center rounded-full align-[-0.2em] transition-colors before:absolute before:-inset-3 before:content-[''] hover:text-fg ${open ? 'text-info' : 'text-fg-muted'}`}
        >
          <svg viewBox="0 0 16 16" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <circle cx="8" cy="8" r="6.5" strokeWidth="1.25" />
            <path d="M8 7.5v3.5M8 5v.01" />
          </svg>
        </button>
      </p>
      {open && (
        <dl
          id={id}
          aria-label="Release details"
          className="absolute left-0 top-full z-20 mt-1.5 w-full max-w-sm space-y-2 rounded-panel border border-line-strong bg-raised p-3 shadow-overlay"
        >
          {facts.map(([label, value]) => (
            <div key={label}>
              <dt className="text-label text-fg-muted">{label}</dt>
              <dd className="select-text text-meta text-fg wrap-anywhere">{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  );
}
