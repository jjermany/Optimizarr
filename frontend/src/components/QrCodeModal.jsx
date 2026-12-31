import { FormField, Modal, TextInput } from './ui';

export default function QrCodeModal({ open, title, subtitle, secret, imageDataUrl, busy, error, onClose }) {
  return (
    <Modal open={open} onClose={onClose} title={title}>
      <div className="space-y-4">
        {subtitle && <p className="text-body text-fg-secondary">{subtitle}</p>}
        <div className="rounded-control border border-line bg-sunken p-3">
          {busy && <p role="status" className="text-meta text-fg-muted">Rendering QR code…</p>}
          {!busy && imageDataUrl && (
            <img src={imageDataUrl} alt="Authenticator setup QR code" className="mx-auto aspect-square w-64 max-w-full rounded-control bg-white p-2" />
          )}
          {error && <p role="alert" className="text-meta text-danger">{error}</p>}
        </div>
        <FormField label="Manual Secret" hint="If you cannot scan the code, type this into your authenticator app instead.">
          <TextInput readOnly className="font-mono" value={secret} />
        </FormField>
      </div>
    </Modal>
  );
}
