import { libraryQueueCount } from '../lib/appUtils';
import { BrowseButton, Btn, FormField, SectionCard, SectionTitle, TextInput, Toggle } from './ui';

/** Add form and library list; `children` is the editor for the selected library. */
export default function LibrariesPage({
  libraries,
  jobs,
  downloadJobs,
  selectedLibraryId,
  libraryDraft,
  setLibraryDraft,
  libraryFormErrors,
  savingLibrary,
  deletingLibraryId,
  onCreateLibrary,
  onSelectLibrary,
  onToggleLibrary,
  onScanLibrary,
  onDeleteLibrary,
  onBrowse,
  children,
}) {
  return (
    <section className="min-w-0 grid animate-fade-in items-start gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)]">

      {/* Left: list + add form */}
      <div className="min-w-0 space-y-4">
        <SectionCard>
          <SectionTitle>Add Library</SectionTitle>
          <div className="grid gap-3 md:grid-cols-2">
            <FormField label="Name" error={libraryFormErrors.name} span2>
              <TextInput
                type="text"
                value={libraryDraft.name}
                onChange={(e) => setLibraryDraft((prev) => ({ ...prev, name: e.target.value }))}
                placeholder="My Movies"
              />
            </FormField>
            <FormField label="Path" error={libraryFormErrors.path} span2>
              <div className="flex gap-2">
                <TextInput
                  type="text"
                  value={libraryDraft.path}
                  onChange={(e) => setLibraryDraft((prev) => ({ ...prev, path: e.target.value }))}
                  placeholder="/data/movies"
                />
                <BrowseButton label="Browse for new library path" onClick={() => onBrowse('new', libraryDraft.path)} />
              </div>
            </FormField>
            <div className="md:col-span-2">
              <Toggle
                checked={libraryDraft.enabled}
                onChange={(e) => setLibraryDraft((prev) => ({ ...prev, enabled: e.target.checked }))}
                label="Enabled"
              />
            </div>
          </div>
          <Btn variant="primary" className="mt-4" disabled={savingLibrary} onClick={onCreateLibrary}>
            {savingLibrary ? 'Adding…' : 'Add Library'}
          </Btn>
        </SectionCard>

        <SectionCard>
          <SectionTitle>Libraries</SectionTitle>
          <div className="space-y-2">
            {libraries.map((library) => (
              <div
                key={library.id}
                className={`flex flex-wrap items-center justify-between gap-x-3 gap-y-2 rounded-control border px-3 py-2 ${
                  selectedLibraryId === library.id
                    ? 'border-accent-line bg-accent-soft'
                    : 'border-line bg-sunken hover:border-line-strong'
                }`}
              >
                <button type="button" className="min-w-40 flex-1 text-left" onClick={() => onSelectLibrary(library.id)}>
                  <p className="truncate text-body font-medium text-fg">{library.name}</p>
                  <p className="truncate text-meta text-fg-muted">{library.path}</p>
                  <p className="text-meta text-fg-muted">Queue: {libraryQueueCount(library, jobs, downloadJobs)}</p>
                </button>
                <div className="flex shrink-0 items-center gap-2">
                  <Toggle
                    ariaLabel={`${library.enabled ? 'Disable' : 'Enable'} ${library.name}`}
                    checked={library.enabled}
                    onChange={(e) => onToggleLibrary(library.id, e.target.checked)}
                  />
                  <Btn size="sm" variant="secondary" disabled={Boolean(library.scanning)} onClick={() => onScanLibrary(library.id)}>
                    {library.scanning ? 'Scanning…' : 'Scan'}
                  </Btn>
                  <Btn size="sm" variant="danger" disabled={deletingLibraryId === library.id} onClick={() => onDeleteLibrary(library.id)}>
                    {deletingLibraryId === library.id ? 'Deleting…' : 'Delete'}
                  </Btn>
                </div>
              </div>
            ))}
          </div>
        </SectionCard>
      </div>

      {/* Right: profile editor */}
      <SectionCard>
        {children}
      </SectionCard>
    </section>
  );
}
