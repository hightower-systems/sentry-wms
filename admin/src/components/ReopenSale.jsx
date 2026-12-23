import { useState } from 'react';
import { api } from '../api.js';

export default function ReopenSale({ order, lines, onSaved }) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  if (!order.cancel_log_id || !lines.length || lines.some(l =>
    l.quantity_unconfirmed || l.quantity_allocated || l.quantity_picked ||
    l.quantity_packed || l.quantity_shipped || l.quantity_ordered <= 0)) return null;

  async function submit() {
    setBusy(true);
    try {
      const response = await api.post(`/admin/sales-orders/${order.so_id}/reopen`,
        { cancel_log_id: order.cancel_log_id });
      const data = await response.json();
      if (!response.ok) {
        setError(data.error || 'Refresh the order and check its cancellation.');
        return;
      }
      const ordered = lines.reduce((n, l) => n + l.quantity_ordered, 0);
      onSaved(`Reopened ${order.so_number}. Reserved ${data.reserved} of ${ordered} units. Use the pick queue to fulfill it.`);
    } catch {
      setError('Refresh the order to check whether it reopened before retrying.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="section">
      {error && <p role="alert">{error}</p>}
      {confirm ? <>
        <p>Reopen {order.so_number} and reserve available pickable stock? The order can reopen with a shortage.</p>
        <button type="button" className="btn" disabled={busy} onClick={() => setConfirm(false)}>Keep cancelled</button>
        <button type="button" className="btn btn-primary" disabled={busy} onClick={submit}>Confirm reopen</button>
      </> : <button type="button" className="btn" onClick={() => setConfirm(true)}>Reopen order</button>}
    </section>
  );
}
