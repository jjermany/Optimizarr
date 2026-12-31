import { Btn } from '../ui';
import { FieldGrid, NumberField, SettingsSection, TestRow, TextField, ToggleField } from './fields';

export default function IntegrationsTab({ form, plexLibraries, loadingPlexLibraries, onLoadPlexLibraries }) {
  const plex = form.fields('plex');
  const test = form.test('plex');

  return (
    <SettingsSection title="Plex" saveLabel="Save Plex" section={form.section('plex')}>
      <ToggleField
        label="Enable Plex Scan"
        ariaLabel="Enable Plex scans"
        hint="Trigger a Plex library scan after each file finishes encoding."
        {...plex.bind('enabled')}
      />
      <FieldGrid>
        <TextField
          label="Plex Host"
          hint="Protocol and hostname, e.g. http://192.168.1.100"
          placeholder="http://localhost"
          {...plex.input('host')}
        />
        <NumberField label="Port" min={1} max={65535} {...plex.input('port')} />
        <TextField
          label="Plex Token"
          hint="Found in Plex account settings under Authorized Devices."
          type="password"
          autoComplete="off"
          placeholder="xxxxxxxxxxxxxxxxxxxx"
          {...plex.input('token')}
        />
      </FieldGrid>
      <TestRow {...test} label="Test Connection" busyLabel="Testing…">
        <Btn
          variant="secondary"
          className="min-h-10"
          title={test.dirty ? 'Save Plex settings before loading library sections.' : 'Fetch the list of library sections from Plex.'}
          disabled={test.dirty || loadingPlexLibraries}
          onClick={onLoadPlexLibraries}
        >
          {test.dirty ? 'Save Before Loading' : loadingPlexLibraries ? 'Loading…' : 'Load Sections'}
        </Btn>
      </TestRow>
      {plexLibraries.length > 0 && (
        <div>
          <h3 className="mb-2 text-body font-medium text-fg">Discovered Sections</h3>
          <ul className="divide-y divide-line rounded-control border border-line bg-sunken">
            {plexLibraries.map((section) => (
              <li key={section.id} className="flex items-center gap-3 px-3 py-2 text-body">
                <span className="font-mono text-meta text-fg-muted">{section.id}</span>
                <span className="min-w-0 truncate text-fg">{section.name}</span>
                <span className="ml-auto shrink-0 text-meta text-fg-muted">{section.type}</span>
              </li>
            ))}
          </ul>
          <p className="mt-2 text-meta text-fg-muted">Assign sections to each library in the Libraries tab.</p>
        </div>
      )}
    </SettingsSection>
  );
}
