import { useId, useState } from 'react';

import { formatElapsed } from '../../lib/appUtils';
import { Btn, Modal } from '../ui';
import { plainReason, reviewReasons, statusOf } from './lifecycle';
import { rowTitle } from './rowActions';

/** Asks before a destructive action: { title, subject, lines, choices }. */
export function ConfirmDialog({ confirm, onChoose, onClose }) {
  if (!confirm) return null;
  return (
    <Modal open wide={confirm.choices.length > 1} title={confirm.title} onClose={onClose}>
      <div className="space-y-2 text-body text-fg-secondary">
        {confirm.subject && <p className="font-medium wrap-anywhere text-fg">{confirm.subject}</p>}
        {confirm.lines.map((line) => <p key={line} className="wrap-anywhere">{line}</p>)}
      </div>
      <div className="mt-5 flex flex-col-reverse gap-2 sm:flex-row sm:flex-wrap sm:justify-end">
        <Btn variant="ghost" className="max-sm:min-h-11" onClick={onClose}>Cancel</Btn>
        {[...confirm.choices].reverse().map((choice) => (
          <Btn key={choice.label} variant={choice.variant} className="max-sm:min-h-11" onClick={() => onChoose(choice.command)}>
            {choice.label}
          </Btn>
        ))}
      </div>
    </Modal>
  );
}

const CHECKS = [
  ['title_matches', 'Title'],
  ['edition_matches', 'Edition'],
  ['resolution_matches', 'Resolution'],
];

function formatSize(bytes) {
  return bytes ? `${(bytes / 1073741824).toFixed(2)} GB` : 'size unknown';
}

function CandidateChecks({ candidate }) {
  const known = CHECKS.filter(([key]) => typeof candidate[key] === 'boolean');
  if (known.length === 0) return <span className="block text-meta text-fg-muted">Not checked</span>;
  return (
    <span className="flex flex-wrap gap-x-3 gap-y-0.5 text-meta">
      {known.map(([key, label]) => (
        <span key={key} className={candidate[key] ? 'text-success' : 'text-warning'}>
          <span aria-hidden="true">{candidate[key] ? '✓' : '✗'}</span> {label} {candidate[key] ? 'matches' : 'does not match'}
        </span>
      ))}
    </span>
  );
}

/**
 * Lets the user finish a download that is held for review. `onImport(path)`
 * resolves to { ok, message }; when the import fails again the dialog stays
 * open and shows the message.
 */
export function ReviewDialog({ row, pending, onImport, onAction, onClose }) {
  const listId = useId();
  const download = row.downloadJob;
  // While an import runs the download is no longer "needs review"; keep showing what it was.
  const [review, setReview] = useState(download);
  if (statusOf(download) === 'needs_review' && download !== review) setReview(download);

  const candidates = Array.isArray(review.review_data?.candidates) ? review.review_data.candidates : [];
  const [selected, setSelected] = useState(null);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState('');
  const selectedPath = candidates.some(({ path }) => path === selected) ? selected : candidates[0]?.path ?? '';
  const busy = importing || Boolean(pending) || statusOf(download) !== 'needs_review';
  const reasons = reviewReasons(review);

  async function handleImport() {
    setImporting(true);
    setError('');
    const result = await onImport(selectedPath);
    if (result?.ok) {
      onClose();
      return;
    }
    setImporting(false);
    setError(plainReason(result?.message || 'The import failed.'));
  }

  return (
    <Modal open wide title={`Review ${rowTitle(row)}`} onClose={onClose}>
      <div className="space-y-4">
        <div className="rounded-control border border-warning-line bg-warning-soft px-3 py-2 text-body text-fg">
          {reasons.map((reason) => <p key={reason} className="wrap-anywhere">{reason}</p>)}
        </div>
        {review.release_name && (
          <p className="text-meta wrap-anywhere text-fg-muted">Release: {review.release_name}</p>
        )}

        {candidates.length > 0 ? (
          <fieldset disabled={busy} className="space-y-2">
            <legend className="mb-2 text-body font-medium text-fg">{candidates.length > 1 ? 'Choose the file to import' : 'File to import'}</legend>
            {candidates.map((candidate, index) => (
              <label
                key={candidate.path}
                htmlFor={`${listId}-${index}`}
                className={`flex cursor-pointer items-start gap-3 rounded-control border p-3 ${candidate.path === selectedPath ? 'border-accent bg-accent-soft' : 'border-line-control hover:bg-raised'}`}
              >
                <input
                  id={`${listId}-${index}`}
                  type="radio"
                  name={`${listId}-candidate`}
                  className="mt-1"
                  checked={candidate.path === selectedPath}
                  onChange={() => setSelected(candidate.path)}
                />
                <span className="min-w-0 space-y-1">
                  <span className="block text-body wrap-anywhere text-fg" title={candidate.path}>{candidate.name}</span>
                  <span className="block text-meta text-fg-secondary">
                    {[
                      formatSize(candidate.size_bytes),
                      candidate.height ? `${candidate.width ? `${candidate.width}×` : ''}${candidate.height}${candidate.width ? '' : 'p'}` : 'resolution unknown',
                      candidate.duration_seconds ? formatElapsed(Math.round(candidate.duration_seconds)) : 'duration unknown',
                      candidate.codec ?? 'codec unknown',
                    ].join(' · ')}
                  </span>
                  <CandidateChecks candidate={candidate} />
                </span>
              </label>
            ))}
          </fieldset>
        ) : (
          <p className="text-body text-fg-secondary">There is no video file to import.</p>
        )}

        <div role="alert">
          {error && (
            <p className="rounded-control border border-danger-line bg-danger-soft px-3 py-2 text-body wrap-anywhere text-danger">
              {reasons.includes(error) ? `It failed again. ${error}` : error}
            </p>
          )}
        </div>

        <div className="flex flex-col gap-2 sm:flex-row sm:flex-wrap">
          <Btn className="max-sm:min-h-11" disabled={busy || !selectedPath} onClick={handleImport}>
            {importing ? 'Importing…' : 'Import selected'}
          </Btn>
          <Btn variant="secondary" className="max-sm:min-h-11" disabled={busy} title="Delete this download and search for a different release" onClick={() => onAction('retry')}>Retry</Btn>
          <Btn variant="secondary" className="max-sm:min-h-11" disabled={busy} title="Delete this download and encode the original file" onClick={() => onAction('encode')}>Encode instead</Btn>
          <Btn variant="ghost" className="max-sm:min-h-11 sm:ml-auto" disabled={busy} onClick={() => onAction('remove')}>Remove</Btn>
        </div>
      </div>
    </Modal>
  );
}
