import { FormField, Modal, TextInput } from './ui';

export default function QrCodeModal({ open, title, subtitle, secret, imageDataUrl, busy, error, onClose }) {
  return (
    <Modal open={open} onClose={onClose} title={title}>
      <div className="space-y-3">
        {subtitle && <p className="text-meta text-fg-secondary">{subtitle}</p>}
        <div className="rounded-control border border-line bg-sunken p-3">
          {busy && <p className="text-meta text-fg-muted">Rendering QR code…</p>}
          {!busy && imageDataUrl && (
            <img src={imageDataUrl} alt="Authenticator setup QR code" className="mx-auto h-64 w-64 rounded-md bg-white p-2" />
          )}
          {error && <p className="text-meta text-danger">{error}</p>}
        </div>
        <FormField label="Manual Secret (fallback)">
          <TextInput readOnly value={secret} />
        </FormField>
      </div>
    </Modal>
  );
}
