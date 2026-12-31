import { useState } from 'react';

import { createTotpSecret, disableAccountTwoFactor, enableAccountTwoFactor } from '../../api';
import { Badge, Btn } from '../ui';
import { FieldGrid, Outcome, SectionShell, SettingsSection, TextField } from './fields';

export default function AccountTab({ form, accountSettings, setAccountSettings, setAuthStatus, pushToast, onShowQrCode, onSaved }) {
  const [busy, setBusy] = useState(false);
  const signin = form.fields('signin');
  const twoFactor = form.fields('twofactor');
  const draft = twoFactor.values;
  const { dirty, result, onDiscard, setResult } = form.section('twofactor');
  const enabled = Boolean(accountSettings.two_factor_enabled);

  function report(message, tone, options) {
    pushToast(message, tone, options);
    setResult({ message, tone });
  }

  async function fetchSecret() {
    const payload = await createTotpSecret(accountSettings.username);
    const secret = { totpSecret: payload.secret, totpUri: payload.otpauth_url || '' };
    twoFactor.edit(secret);
    return secret;
  }

  async function generateSecret() {
    if (!accountSettings.username) return;
    setBusy('secret');
    try {
      await fetchSecret();
      report('Generated 2FA secret.', 'success');
    } catch (err) {
      report(err.message || 'Failed to generate 2FA secret.', 'error');
    } finally {
      setBusy(false);
    }
  }

  async function openQrCode() {
    if (!accountSettings.username) return;
    setBusy('secret');
    try {
      const current = { totpSecret: draft.totpSecret.trim(), totpUri: draft.totpUri.trim() };
      const { totpSecret, totpUri } = current.totpSecret && current.totpUri ? current : await fetchSecret();
      onShowQrCode({
        title: 'Use QR Code for 2FA',
        subtitle: 'Scan this code in your authenticator app, then enter the current code and your password to enable 2FA.',
        secret: totpSecret,
        otpauthUrl: totpUri,
      });
    } catch (err) {
      report(err.message || 'Failed to generate 2FA QR code.', 'error');
    } finally {
      setBusy(false);
    }
  }

  async function submit(event) {
    event.preventDefault();
    if (!draft.currentPassword) {
      report(`Current password is required to ${enabled ? 'disable' : 'enable'} 2FA.`, 'error');
      return;
    }
    if (!enabled && !draft.totpSecret) {
      report('Generate a TOTP secret first.', 'error');
      return;
    }
    if (!draft.totpCode) {
      report(enabled ? 'Enter your authenticator code to disable 2FA.' : 'Enter a valid authenticator code.', 'error');
      return;
    }

    setBusy('submit');
    try {
      const credentials = { current_password: draft.currentPassword, totp_code: draft.totpCode.trim() };
      const updated = enabled
        ? await disableAccountTwoFactor(credentials)
        : await enableAccountTwoFactor({ ...credentials, totp_secret: draft.totpSecret.trim() });
      onSaved?.();
      setAccountSettings(updated);
      setAuthStatus((prev) => ({ ...prev, two_factor_enabled: !enabled }));
      onDiscard();
      if (enabled) report('Dual-factor authentication disabled.', 'success');
      else report('Dual-factor authentication enabled.', 'success', { durationMs: 9000 });
    } catch (err) {
      report(err.message || `Failed to ${enabled ? 'disable' : 'enable'} 2FA.`, 'error');
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <SettingsSection
        title="Sign-in"
        description="The name and password you use to sign in to Optimizarr."
        saveLabel="Save Account"
        section={form.section('signin')}
      >
        <FieldGrid>
          <TextField label="Username" autoComplete="username" {...signin.input('username')} />
          <TextField
            label="Current Password"
            hint="Required to change your username or password."
            type="password"
            autoComplete="current-password"
            {...signin.input('currentPassword')}
          />
          <TextField
            label="New Password"
            hint="Optional. Minimum 12 characters."
            type="password"
            autoComplete="new-password"
            {...signin.input('newPassword')}
          />
          <TextField
            label="Confirm New Password"
            type="password"
            autoComplete="new-password"
            {...signin.input('confirmNewPassword')}
          />
        </FieldGrid>
      </SettingsSection>

      <SectionShell
        title="Dual-Factor Authentication (2FA)"
        description={enabled
          ? 'Signing in also asks for a code from your authenticator app. To turn this off, confirm with your current password and a valid authenticator code.'
          : 'Generate a TOTP secret, add it to your authenticator app, then verify with a live code.'}
        badge={<Badge tone={enabled ? 'success' : 'neutral'}>{enabled ? '2FA is on' : '2FA is off'}</Badge>}
        dirty={dirty}
      >
        <form noValidate className="space-y-4" onSubmit={submit}>
          {!enabled && (
            <>
              <div className="flex flex-wrap gap-2">
                <Btn variant="secondary" className="min-h-10" disabled={Boolean(busy)} onClick={openQrCode}>
                  {busy === 'secret' ? 'Generating…' : 'Use QR Code'}
                </Btn>
                <Btn variant="secondary" className="min-h-10" disabled={Boolean(busy)} onClick={generateSecret}>
                  {busy === 'secret' ? 'Generating…' : 'Generate Secret'}
                </Btn>
              </div>
              <TextField
                label="TOTP Secret"
                hint="Filled in by either button. Type it into your authenticator app if you cannot scan the QR code."
                autoComplete="off"
                value={draft.totpSecret}
                onChange={(totpSecret) => twoFactor.edit({ totpSecret, totpUri: '' })}
              />
            </>
          )}
          <FieldGrid>
            <TextField
              label="Authenticator Code"
              hint="The code your authenticator app shows right now."
              inputMode="numeric"
              autoComplete="one-time-code"
              {...twoFactor.input('totpCode')}
            />
            <TextField label="Current Password" type="password" autoComplete="current-password" {...twoFactor.input('currentPassword')} />
          </FieldGrid>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line pt-4">
            <Btn type="submit" variant={enabled ? 'danger' : 'primary'} className="min-h-10" disabled={Boolean(busy)}>
              {enabled
                ? (busy === 'submit' ? 'Disabling…' : 'Disable 2FA')
                : (busy === 'submit' ? 'Enabling…' : 'Enable 2FA')}
            </Btn>
            {dirty && <Btn variant="ghost" className="min-h-10" disabled={Boolean(busy)} onClick={onDiscard}>Discard</Btn>}
            {dirty && <Badge tone="warning">Not applied yet</Badge>}
            <Outcome result={result} />
          </div>
        </form>
      </SectionShell>
    </>
  );
}
