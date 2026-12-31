import { useState } from 'react';

import { describeLibraryProfile, scrollToLibraryEditor } from '../lib/libraryProfile';
import { BrowseButton, Btn, FormField, SectionCard, SectionTitle, TextInput, Toggle } from './ui';

const TOUCH = 'min-h-10 sm:min-h-0';

function AddLibraryForm({ draft, setDraft, errors, saving, onSubmit, onCancel, onBrowse }) {
  return (
    <form
      className="space-y-3"
      noValidate
      onSubmit={(event) => { event.preventDefault(); onSubmit(); }}
    >
      <FormField label="Name" error={errors.name}>
        <TextInput
          type="text"
          value={draft.name}
          onChange={(e) => setDraft((prev) => ({ ...prev, name: e.target.value }))}
          placeholder="My Movies"
        />
      </FormField>
      <FormField label="Path" hint="The folder as Optimizarr sees it, inside the container." error={errors.path}>
        <div className="flex gap-2">
          <TextInput
            type="text"
            value={draft.path}
            onChange={(e) => setDraft((prev) => ({ ...prev, path: e.target.value }))}
            placeholder="/data/movies"
          />
          <BrowseButton label="Browse for new library path" onClick={() => onBrowse('new', draft.path)} />
        </div>
      </FormField>
      <Toggle
        checked={draft.enabled}
        onChange={(e) => setDraft((prev) => ({ ...prev, enabled: e.target.checked }))}
        label="Enabled"
      />
      <div className="flex gap-2 pt-1">
        <Btn type="submit" disabled={saving}>{saving ? 'Adding…' : 'Add Library'}</Btn>
        {onCancel && <Btn variant="ghost" onClick={onCancel}>Cancel</Btn>}
      </div>
    </form>
  );
}

function LibraryListItem({ item: { library, state, queue }, profile, selected, onEdit, onToggle, onScan }) {
  return (
    <li className={`rounded-control border px-3 py-2.5 ${selected ? 'border-accent-line bg-accent-soft' : 'border-line bg-sunken'}`}>
      <div className="flex items-start justify-between gap-3">
        <button type="button" aria-current={selected ? 'true' : undefined} className="min-w-0 flex-1 text-left" onClick={onEdit}>
          <span className="block truncate text-body font-medium text-fg">{library.name}</span>
          <span className="block truncate text-meta text-fg-muted" title={library.path}>{library.path}</span>
        </button>
        <span title="Takes effect right away" className="flex items-center gap-2 text-meta text-fg-secondary">
          <span aria-hidden="true">{library.enabled ? 'On' : 'Off'}</span>
          <Toggle
            ariaLabel={`${library.enabled ? 'Disable' : 'Enable'} ${library.name} (takes effect right away)`}
            checked={library.enabled}
            onChange={(e) => onToggle(e.target.checked)}
          />
        </span>
      </div>
      <p className="mt-1.5 text-meta text-fg-secondary">{describeLibraryProfile(profile)}</p>
      <div className="mt-2 flex items-center justify-between gap-3">
        <p className="min-w-0 text-meta text-fg-muted">{state} · {queue} in queue</p>
        <div className="flex shrink-0 gap-2">
          <Btn size="sm" variant="secondary" className={TOUCH} aria-label={`Scan ${library.name}`} disabled={Boolean(library.scanning)} onClick={onScan}>
            {library.scanning ? 'Scanning…' : 'Scan'}
          </Btn>
          <Btn size="sm" variant="secondary" className={TOUCH} aria-label={`Edit ${library.name}`} onClick={onEdit}>Edit</Btn>
        </div>
      </div>
    </li>
  );
}

/** Library list and add form; `children` is the editor for the selected library. */
export default function LibrariesPage({
  libraryStates,
  libraryProfiles,
  selectedLibraryId,
  libraryDraft,
  setLibraryDraft,
  libraryFormErrors,
  savingLibrary,
  onCreateLibrary,
  onSelectLibrary,
  onToggleLibrary,
  onScanLibrary,
  onBrowse,
  children,
}) {
  const [adding, setAdding] = useState(false);

  const form = (onCancel) => (
    <AddLibraryForm
      draft={libraryDraft}
      setDraft={setLibraryDraft}
      errors={libraryFormErrors}
      saving={savingLibrary}
      onSubmit={async () => { if (await onCreateLibrary()) setAdding(false); }}
      onCancel={onCancel}
      onBrowse={onBrowse}
    />
  );

  if (libraryStates.length === 0) {
    return (
      <section className="animate-fade-in">
        <SectionCard className="mx-auto max-w-xl p-5">
          <h2 className="text-title font-semibold text-fg">Add your first library</h2>
          <p className="mt-1 mb-4 text-body text-fg-secondary">
            A library is a folder of movies or shows. Optimizarr looks through it for large files and
            re-encodes them, or downloads a smaller copy if you turn that on. You choose the quality,
            language and schedule after adding it.
          </p>
          {form(null)}
        </SectionCard>
      </section>
    );
  }

  return (
    <section className="grid min-w-0 animate-fade-in items-start gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
      <div className="min-w-0 space-y-4 xl:sticky xl:top-16 xl:max-h-[calc(100dvh-5rem)] xl:overflow-y-auto">
        <SectionCard>
          <div className="mb-3 flex items-center justify-between gap-3">
            <SectionTitle className="mb-0">Your libraries</SectionTitle>
            {!adding && <Btn size="sm" variant="secondary" className={TOUCH} onClick={() => setAdding(true)}>Add Library</Btn>}
          </div>
          {adding && (
            <div className="mb-4 rounded-control border border-line-strong p-3">{form(() => setAdding(false))}</div>
          )}
          <ul className="space-y-2">
            {libraryStates.map((item) => (
              <LibraryListItem
                key={item.library.id}
                item={item}
                profile={libraryProfiles?.[item.library.id]}
                selected={selectedLibraryId === item.library.id}
                onEdit={() => { if (onSelectLibrary(item.library.id) !== false) scrollToLibraryEditor(); }}
                onToggle={(enabled) => onToggleLibrary(item.library.id, enabled)}
                onScan={() => onScanLibrary(item.library.id)}
              />
            ))}
          </ul>
        </SectionCard>
      </div>

      <SectionCard className="p-0">
        {children}
      </SectionCard>
    </section>
  );
}
