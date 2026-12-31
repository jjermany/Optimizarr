import { Btn } from '../ui';
import { FieldGrid, NumberField, SectionShell, SelectField, SettingsSection, TextField, ToggleField } from './fields';

function MaintenanceRow({ title, detail, children }) {
  return (
    <li className="flex flex-col gap-3 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <p className="text-body font-medium text-fg">{title}</p>
        <p className="mt-0.5 max-w-2xl text-meta text-fg-muted">{detail}</p>
      </div>
      <div className="shrink-0">{children}</div>
    </li>
  );
}

export default function GeneralTab({
  form,
  duplicateCleanupRunning,
  onRecoveryRun,
  onCleanupRun,
  onOptimizedCleanupRun,
  onDuplicateOptimizedCleanupRun,
}) {
  const discovery = form.fields('discovery');
  const workspace = form.fields('workspace');
  const housekeeping = form.fields('housekeeping');
  const watching = discovery.values.discovery_method === 'watcher';

  function confirmThen(message, action) {
    if (window.confirm(message)) action();
  }

  return (
    <>
      <SettingsSection
        title="Discovery"
        description="How Optimizarr finds new files in your libraries."
        saveLabel="Save Discovery"
        section={form.section('discovery')}
      >
        <ToggleField
          label="Auto Discovery"
          ariaLabel="Enable automatic discovery"
          hint="Automatically scan libraries for new media files."
          {...discovery.bind('auto_discovery_enabled')}
        />
        <FieldGrid>
          <SelectField
            label="Discovery Method"
            hint="Watcher reacts to new files as they appear and avoids repeated full-library rescans. On Interval rescans the libraries on a timer."
            {...discovery.input('discovery_method')}
          >
            <option value="interval">On Interval</option>
            <option value="watcher">Watcher</option>
          </SelectField>
          <NumberField
            label="Discovery Interval (minutes)"
            hint="How often to scan libraries. Only used by the On Interval method."
            min={1}
            {...discovery.input('discovery_interval_minutes')}
          />
          <NumberField
            label="Scan Probe Workers"
            hint={watching
              ? 'Watcher mode probes new files one at a time, so probe workers are not used.'
              : 'How many files a scan reads at the same time. Values above available CPU cores are clamped automatically.'}
            min={1}
            disabled={watching}
            {...discovery.input('scan_probe_workers')}
          />
        </FieldGrid>
      </SettingsSection>

      <SettingsSection
        title="Workspace and Restarts"
        description="Where encodes keep their temporary files, and what happens to them when Optimizarr restarts."
        saveLabel="Save Workspace"
        section={form.section('workspace')}
      >
        <FieldGrid>
          <TextField label="Workspace Root" hint="Temporary directory used during encoding." {...workspace.input('workspace_root')} />
          <NumberField
            label="Minimum Free Disk (GB)"
            hint="Pause the queue when free disk drops below this threshold."
            min={1}
            {...workspace.input('min_free_gb')}
          />
        </FieldGrid>
        <ToggleField
          label="Requeue Interrupted Jobs on Startup"
          ariaLabel="Requeue interrupted jobs"
          hint="Automatically re-add jobs that were interrupted by an unexpected shutdown."
          {...workspace.bind('requeue_interrupted_jobs')}
        />
        <ToggleField
          label="Clean Up Workspaces on Startup"
          ariaLabel="Clean workspaces on startup"
          hint="Remove leftover temporary encoding directories on startup."
          {...workspace.bind('cleanup_workspaces_on_startup')}
        />
      </SettingsSection>

      <SettingsSection
        title="Housekeeping"
        description="Scheduled tidying of old history and duplicate files."
        saveLabel="Save Housekeeping"
        section={form.section('housekeeping')}
      >
        <FieldGrid>
          <NumberField
            label="History Retention (days)"
            hint="How long to keep completed job history."
            min={1}
            {...housekeeping.input('history_retention_days')}
          />
        </FieldGrid>
        <ToggleField
          label="Scheduled Duplicate Cleanup"
          ariaLabel="Enable duplicate cleanup"
          hint="Automatically remove duplicate optimized/source artifacts on the configured interval."
          {...housekeeping.bind('duplicate_cleanup_enabled')}
        />
        <FieldGrid>
          <NumberField
            label="Duplicate Cleanup Interval (hours)"
            hint="How often scheduled duplicate optimized cleanup runs when enabled."
            min={1}
            disabled={!housekeeping.values.duplicate_cleanup_enabled}
            {...housekeeping.input('duplicate_cleanup_interval_hours')}
          />
        </FieldGrid>
      </SettingsSection>

      <SectionShell title="Maintenance" description="These run immediately. There is nothing to save here.">
        <ul className="divide-y divide-line">
          <MaintenanceRow title="Recover interrupted jobs" detail="Finds encodes that were cut off and handles them as set under Workspace and Restarts.">
            <Btn variant="secondary" className="min-h-10" onClick={onRecoveryRun}>Run Recovery</Btn>
          </MaintenanceRow>
          <MaintenanceRow title="Clean up workspaces" detail="Deletes leftover temporary encoding directories. Files of running, paused and resumable encodes are kept.">
            <Btn variant="secondary" className="min-h-10" onClick={onCleanupRun}>Clean Up</Btn>
          </MaintenanceRow>
          <MaintenanceRow
            title="Remove duplicate optimized files"
            detail="When a title has more than one optimized file, encoded or downloaded, keeps the largest and deletes the others from your library."
          >
            <Btn
              variant="danger"
              className="min-h-10"
              disabled={duplicateCleanupRunning}
              onClick={() => confirmThen(
                'Delete duplicate optimized files from your libraries? For each title with more than one optimized file, encoded or downloaded, the largest is kept and the others are deleted. Source files are kept.',
                onDuplicateOptimizedCleanupRun,
              )}
            >
              {duplicateCleanupRunning ? 'Cleanup Running…' : 'Remove Duplicates'}
            </Btn>
          </MaintenanceRow>
          <MaintenanceRow
            title="Remove extra encoded files"
            detail="The same, but looks only at files Optimizarr encoded and leaves downloads alone. The largest encode of each title is kept."
          >
            <Btn
              variant="danger"
              className="min-h-10"
              onClick={() => confirmThen(
                'Delete extra encoded files from your libraries? For each title Optimizarr encoded more than once, the largest encode is kept and the others are deleted. Source files are kept.',
                onOptimizedCleanupRun,
              )}
            >
              Remove Extra Encodes
            </Btn>
          </MaintenanceRow>
        </ul>
      </SectionShell>
    </>
  );
}
