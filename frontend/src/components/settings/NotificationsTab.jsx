import { API_BASE } from '../../api';
import { btnClass } from '../ui';
import { FieldGrid, NumberField, SettingsSection, TestRow, TextAreaField, TextField, ToggleField } from './fields';

export const NOTIFICATION_TRIGGERS = [
  { key: 'job_complete', label: 'Job Complete', hint: 'An encode finishes or a download is imported into your library.' },
  { key: 'job_failed', label: 'Job Failed', hint: 'An encode or a download fails.' },
  { key: 'job_interrupted', label: 'Job Interrupted', hint: 'An encode was cut off because Optimizarr restarted.' },
  { key: 'low_disk_pause', label: 'Low Disk Pause', hint: 'The queue pauses because free disk space fell below the minimum set under General.' },
  { key: 'recovery_ran', label: 'Recovery Ran', hint: 'Optimizarr starts and checks for interrupted jobs, or you run recovery yourself.' },
  { key: 'batch_complete', label: 'Batch Complete', hint: 'All encodes queued together by a manual scan are done. While this is on, they are summed up here instead of being reported one by one.' },
  { key: 'manual_interaction', label: 'Download Needs Review', hint: 'A finished download could not be matched with confidence and waits for your decision on the Jobs page.' },
];

export default function NotificationsTab({ form, notificationSettings }) {
  const triggers = form.fields('triggers');
  const email = form.fields('email');
  const pushover = form.fields('pushover');
  const notifyOn = triggers.values.notify_on ?? {};
  const silent = !notificationSettings.email_enabled && !notificationSettings.pushover_enabled;

  return (
    <>
      <SettingsSection
        title="When to Notify"
        description="Applies to every channel below that is turned on."
        saveLabel="Save Triggers"
        section={form.section('triggers')}
      >
        {silent && (
          <p className="rounded-control border border-warning-line bg-warning-soft px-3 py-2 text-meta text-warning">
            Nothing is sent yet: email and Pushover are both off.
          </p>
        )}
        <ul className="space-y-1">
          {NOTIFICATION_TRIGGERS.map(({ key, label, hint }) => (
            <li key={key}>
              <ToggleField
                label={label}
                ariaLabel={`Notify on ${label}`}
                hint={hint}
                checked={notifyOn[key]}
                onChange={(checked) => triggers.edit({ notify_on: { ...notifyOn, [key]: checked } })}
              />
            </li>
          ))}
        </ul>
      </SettingsSection>

      <SettingsSection title="Email (SMTP)" saveLabel="Save Email" section={form.section('email')}>
        <ToggleField
          label="Enable Email"
          ariaLabel="Enable Email (SMTP)"
          hint="Send notification emails through your SMTP server."
          {...email.bind('email_enabled')}
        />
        <FieldGrid>
          <TextField label="SMTP Host" placeholder="smtp.example.com" {...email.input('smtp_host')} />
          <NumberField label="SMTP Port" min={1} max={65535} {...email.input('smtp_port')} />
          <TextField label="SMTP Username" autoComplete="off" {...email.input('smtp_user')} />
          <TextField label="SMTP Password" type="password" autoComplete="off" {...email.input('smtp_password')} />
        </FieldGrid>
        <ToggleField label="Use TLS" hint="Encrypt the connection to the mail server." {...email.bind('smtp_tls')} />
        <FieldGrid>
          <TextField
            label="From Email"
            hint="The sender address shown on the emails."
            type="email"
            placeholder="noreply@example.com"
            {...email.input('from_email')}
          />
          <TextAreaField
            label="Recipient Emails"
            hint="Comma or newline separated."
            rows={3}
            placeholder="user@example.com, other@example.com"
            {...email.input('to_emails')}
          />
        </FieldGrid>
        <TestRow {...form.test('email')} label="Send Test Email" busyLabel="Sending…" />
      </SettingsSection>

      <SettingsSection title="Pushover" saveLabel="Save Pushover" section={form.section('pushover')}>
        <ToggleField
          label="Enable Pushover"
          hint="Send push notifications to your devices via Pushover."
          {...pushover.bind('pushover_enabled')}
        />
        <FieldGrid>
          <TextField
            label="API Token"
            hint="Your Pushover application token."
            type="password"
            autoComplete="off"
            {...pushover.input('pushover_api_token')}
          />
          <TextField
            label="User Key"
            hint="Your Pushover user key."
            type="password"
            autoComplete="off"
            {...pushover.input('pushover_user_key')}
          />
        </FieldGrid>
        <TestRow {...form.test('pushover')} label="Send Test Push" busyLabel="Sending…" />
        <div className="flex flex-wrap items-center gap-3 rounded-control border border-line bg-sunken px-3 py-2.5">
          <img src={`${API_BASE}/branding/pushover-icon`} alt="Optimizarr Pushover icon" className="h-9 w-9 rounded-control" />
          <div className="min-w-48 flex-1">
            <p className="text-body text-fg">Application icon</p>
            <p className="text-meta text-fg-muted">Upload this 128×128 JPG as the icon for your Optimizarr application on pushover.net.</p>
          </div>
          <a
            href={`${API_BASE}/branding/pushover-icon`}
            download="optimizarr-pushover-icon.jpg"
            className={btnClass({ variant: 'secondary', className: 'min-h-10' })}
          >
            Download Icon
          </a>
        </div>
      </SettingsSection>
    </>
  );
}
