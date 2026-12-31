import { useId } from 'react';

import { parseNumberInput } from '../../lib/appUtils';
import { Badge, Btn, SectionCard, SectionTitle, SelectInput, TextInput, Toggle } from '../ui';

const TONES = { success: 'text-success', warning: 'text-warning', error: 'text-danger' };

function Field({ label, hint, span2, children }) {
  const id = useId();
  const hintId = hint ? `${id}-hint` : undefined;
  return (
    <div className={`flex min-w-0 flex-col gap-1.5 ${span2 ? 'md:col-span-2' : ''}`}>
      <label htmlFor={id} className="text-body font-medium text-fg">{label}</label>
      {children({ id, 'aria-describedby': hintId })}
      {hint && <p id={hintId} className="wrap-break-word text-meta text-fg-muted">{hint}</p>}
    </div>
  );
}

export function TextField({ label, hint, span2, type = 'text', onChange, ...props }) {
  return (
    <Field label={label} hint={hint} span2={span2}>
      {(ids) => <TextInput type={type} className="min-h-10" onChange={(event) => onChange(event.target.value)} {...ids} {...props} />}
    </Field>
  );
}

export function NumberField({ onChange, ...props }) {
  return <TextField type="number" inputMode="numeric" onChange={(value) => onChange(parseNumberInput(value))} {...props} />;
}

export function SelectField({ label, hint, span2, onChange, children, ...props }) {
  return (
    <Field label={label} hint={hint} span2={span2}>
      {(ids) => <SelectInput className="min-h-10" onChange={(event) => onChange(event.target.value)} {...ids} {...props}>{children}</SelectInput>}
    </Field>
  );
}

export function TextAreaField({ label, hint, span2, onChange, ...props }) {
  return (
    <Field label={label} hint={hint} span2={span2}>
      {(ids) => (
        <textarea
          className="w-full rounded-control border border-line-control bg-sunken px-3 py-2 text-body text-fg placeholder:text-fg-muted focus:border-accent"
          onChange={(event) => onChange(event.target.value)}
          {...ids}
          {...props}
        />
      )}
    </Field>
  );
}

/** A switch whose whole row, name and explanation included, can be tapped. */
export function ToggleField({ label, hint, ariaLabel, checked, onChange }) {
  return (
    <div className="flex py-1 [&>label]:min-h-10">
      <Toggle
        ariaLabel={ariaLabel ?? label}
        checked={Boolean(checked)}
        onChange={(event) => onChange(event.target.checked)}
        label={(
          <>
            <span className="block font-medium">{label}</span>
            {hint && <span className="mt-0.5 block text-meta text-fg-muted">{hint}</span>}
          </>
        )}
      />
    </div>
  );
}

export function FieldGrid({ children }) {
  return <div className="grid items-start gap-4 md:grid-cols-2">{children}</div>;
}

/** The outcome of a save or a test, said next to the button that caused it. */
export function Outcome({ result }) {
  return (
    <div role="status" className="min-w-0 text-meta">
      {result && (
        <>
          <p className={`wrap-break-word ${TONES[result.tone]}`}>{result.message}</p>
          {result.warning && <p className={`mt-1 wrap-break-word ${TONES.warning}`}>Warning: {result.warning}</p>}
        </>
      )}
    </div>
  );
}

/** Runs against the saved settings, so it waits until the section is saved. */
export function TestRow({ dirty, busy, label, busyLabel, result, onTest, children }) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Btn
          variant="secondary"
          className="min-h-10"
          disabled={dirty || busy}
          title={dirty ? 'The test uses the saved settings. Save your changes first.' : undefined}
          onClick={onTest}
        >
          {dirty ? 'Save Before Testing' : busy ? busyLabel : label}
        </Btn>
        {children}
      </div>
      <Outcome result={result} />
    </div>
  );
}

export function SectionShell({ title, description, badge, dirty, children }) {
  return (
    <SectionCard className={`p-4 ${dirty ? 'border-warning-line!' : ''}`}>
      <div className="mb-4">
        <div className="flex flex-wrap items-center gap-2">
          <SectionTitle className="mb-0">{title}</SectionTitle>
          {badge}
        </div>
        {description && <p className="mt-1 max-w-3xl text-meta text-fg-muted">{description}</p>}
      </div>
      {children}
    </SectionCard>
  );
}

/** One group of fields with the one button that saves them, and nothing else. */
export function SettingsSection({ title, description, badge, saveLabel, section, children }) {
  const { dirty, saving, result, onSave, onDiscard } = section;
  return (
    <SectionShell title={title} description={description} badge={badge} dirty={dirty}>
      <form
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          onSave();
        }}
      >
        <div className="space-y-4">{children}</div>
        <div className="mt-4 flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line pt-4">
          <Btn type="submit" variant={dirty ? 'primary' : 'secondary'} className="min-h-10" disabled={!dirty || saving}>{saving ? 'Saving…' : saveLabel}</Btn>
          {dirty && <Btn variant="ghost" className="min-h-10" disabled={saving} onClick={onDiscard}>Discard</Btn>}
          {dirty && <Badge tone="warning">Unsaved changes</Badge>}
          <Outcome result={result} />
        </div>
      </form>
    </SectionShell>
  );
}

export function UnavailableSection({ title }) {
  return (
    <SectionShell title={title}>
      <p className="text-body text-fg-secondary">These settings could not be loaded. Reload the page to try again.</p>
    </SectionShell>
  );
}
