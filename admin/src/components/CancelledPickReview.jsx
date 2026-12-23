import { useState } from 'react';
import { api } from '../api.js';

export default function CancelledPickReview({ orderId, lines, onSaved, reopenId }) {
  const [counts, setCounts] = useState({});
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const picked = lines.filter(l => l.quantity_unconfirmed || l.quantity_cancel_returned != null);
  const held = picked.filter(l => l.quantity_unconfirmed > 0);
  if (!held.length) return null;

  async function confirm(event) {
    event.preventDefault();
    if (saving) return;
    setSaving(true);
    setError('');
    try {
      const res = await api.post(`/admin/sales-orders/${orderId}/confirm-cancel-picks`, {
        reopen_log_id: reopenId,
        lines: picked.map(l => ({
          so_line_id: l.so_line_id,
          quantity_in_hand: (l.quantity_cancel_returned || 0) + Number(counts[l.so_line_id] || 0),
        })),
      });
      if (!res?.ok) {
        const data = await res?.json();
        setError(data?.error || 'Check the order and receiving bin before retrying.');
        return;
      }
      if (!await onSaved()) throw new Error();
      setCounts({});
    } catch {
      setError('Refresh the order to verify the recorded return before trying again.');
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="section" onSubmit={confirm}>
      <div className="section-title">Picked units awaiting return</div>
      <p>Enter only units physically returning to receiving now. Enter zero to keep a line on hold.</p>
      {held.map(l => (
        <label className="form-group" key={l.so_line_id}>
          {l.sku} · Line {l.line_number} · {l.quantity_unconfirmed} held · {l.quantity_cancel_returned || 0} already returned
          <input type="number" required min="0" max={l.quantity_unconfirmed} step="1"
            value={counts[l.so_line_id] ?? ''} disabled={saving}
            onChange={e => setCounts({ ...counts, [l.so_line_id]: e.target.value })} />
        </label>
      ))}
      {error && <p role="alert">{error}</p>}
      <button className="btn btn-primary" disabled={saving} type="submit">Confirm physical return</button>
    </form>
  );
}
