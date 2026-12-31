import { API_BASE } from '../api';
import { Btn, FormField, SectionCard, SectionTitle, TextInput } from './ui';

// Full-page screens shown before the app shell: loading, setup and login.

function CenteredScreen({ title, children, width = 'max-w-sm' }) {
  return (
    <main className="flex min-h-dvh items-center justify-center p-4">
      <div className={`w-full min-w-0 ${width}`}>
        <div className="mb-4 flex items-center justify-center gap-2.5">
          <img src={`${API_BASE}/branding/logo`} alt="" className="h-8 w-8 object-contain" />
          <span className="text-title font-semibold text-fg">Optimizarr</span>
        </div>
        <SectionCard className="p-5">
          <SectionTitle>{title}</SectionTitle>
          {children}
        </SectionCard>
      </div>
    </main>
  );
}

export function AuthLoadingScreen() {
  return (
    <CenteredScreen title="Loading">
      <p role="status" className="text-body text-fg-secondary">Checking authentication status…</p>
    </CenteredScreen>
  );
}

export function WorkspaceLoadingScreen({ error, onRetry, onLogout }) {
  return (
    <CenteredScreen title="Loading Workspace">
      {!error ? (
        <p role="status" className="text-body text-fg-secondary">Loading dashboard, queue, libraries, and settings...</p>
      ) : (
        <>
          <p role="alert" className="text-body text-danger">{error}</p>
          <div className="mt-4 flex flex-wrap gap-2">
            <Btn variant="primary" onClick={onRetry}>Retry</Btn>
            <Btn variant="secondary" onClick={onLogout}>Logout</Btn>
          </div>
        </>
      )}
    </CenteredScreen>
  );
}

export function SetupScreen({ form, setForm, busy, secretBusy, error, onSubmit, onGenerateSecret, onShowQrCode }) {
  return (
    <CenteredScreen title="Initial Admin Setup" width="max-w-lg">
      <p className="mb-4 text-body text-fg-secondary">Create the first admin account to secure Optimizarr. Dual-factor authentication is optional and can be skipped.</p>
      <form className="space-y-3" onSubmit={onSubmit}>
        <FormField label="Setup Token" hint="Use OPTIMIZARR_BOOTSTRAP_TOKEN or the one-time token printed in the server logs.">
          <TextInput
            type="password"
            value={form.bootstrapToken}
            onChange={(event) => setForm((prev) => ({ ...prev, bootstrapToken: event.target.value }))}
            autoComplete="off"
          />
        </FormField>
        <FormField label="Admin Username">
          <TextInput
            value={form.username}
            onChange={(event) => setForm((prev) => ({ ...prev, username: event.target.value }))}
            autoComplete="username"
          />
        </FormField>
        <FormField label="Password" hint="Minimum 12 characters.">
          <TextInput
            type="password"
            value={form.password}
            onChange={(event) => setForm((prev) => ({ ...prev, password: event.target.value }))}
            autoComplete="new-password"
          />
        </FormField>
        <FormField label="Confirm Password">
          <TextInput
            type="password"
            value={form.confirmPassword}
            onChange={(event) => setForm((prev) => ({ ...prev, confirmPassword: event.target.value }))}
            autoComplete="new-password"
          />
        </FormField>
        <label className="flex items-center gap-2 text-sm text-fg">
          <input
            type="checkbox"
            checked={form.enableTwoFactor}
            onChange={(event) => setForm((prev) => ({ ...prev, enableTwoFactor: event.target.checked }))}
          />
          Enable dual-factor authentication (TOTP)
        </label>
        {form.enableTwoFactor && (
          <div className="space-y-3 rounded-xl border border-line bg-sunken p-3">
            <div className="flex flex-wrap gap-2">
              <Btn variant="secondary" onClick={onGenerateSecret} disabled={secretBusy} type="button">
                {secretBusy ? 'Generating…' : 'Generate 2FA Secret'}
              </Btn>
              <Btn variant="primary" onClick={onShowQrCode} disabled={secretBusy} type="button">
                {secretBusy ? 'Generating…' : 'Use QR Code'}
              </Btn>
            </div>
            <FormField label="TOTP Secret" hint="Add this secret in your authenticator app.">
              <TextInput
                value={form.totpSecret}
                onChange={(event) => setForm((prev) => ({ ...prev, totpSecret: event.target.value, totpUri: '' }))}
              />
            </FormField>
            <FormField label="Current 2FA Code" hint="Enter the 6-digit code from your authenticator app.">
              <TextInput
                value={form.totpCode}
                onChange={(event) => setForm((prev) => ({ ...prev, totpCode: event.target.value }))}
                inputMode="numeric"
                autoComplete="one-time-code"
              />
            </FormField>
          </div>
        )}
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <Btn variant="primary" size="lg" className="w-full" disabled={busy} type="submit">
          {busy ? 'Creating Admin…' : 'Create Admin Account'}
        </Btn>
      </form>
    </CenteredScreen>
  );
}

export function LoginScreen({ form, setForm, twoFactorEnabled, busy, error, onSubmit }) {
  return (
    <CenteredScreen title="Login">
      <form className="space-y-3" onSubmit={onSubmit}>
        <FormField label="Username">
          <TextInput
            value={form.username}
            onChange={(event) => setForm((prev) => ({ ...prev, username: event.target.value }))}
            autoComplete="username"
          />
        </FormField>
        <FormField label="Password">
          <TextInput
            type="password"
            value={form.password}
            onChange={(event) => setForm((prev) => ({ ...prev, password: event.target.value }))}
            autoComplete="current-password"
          />
        </FormField>
        {twoFactorEnabled && (
          <>
            <FormField label="2FA Code">
              <TextInput
                value={form.otpCode}
                onChange={(event) => setForm((prev) => ({ ...prev, otpCode: event.target.value }))}
                inputMode="numeric"
              />
            </FormField>
            <p className="text-xs text-fg-muted">
              2FA is enabled for this account, so a valid 6-digit authenticator code is required.
            </p>
          </>
        )}
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <Btn variant="primary" size="lg" className="w-full" disabled={busy} type="submit">
          {busy ? 'Signing In…' : 'Sign In'}
        </Btn>
      </form>
    </CenteredScreen>
  );
}
