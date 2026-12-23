import { beforeEach, expect, it, vi } from 'vitest';
import { render, fireEvent, screen, waitFor } from '@testing-library/react';
import { api } from '../api.js';
import Receiving from '../pages/Receiving.jsx';

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn() } }));

const ok = (data) => ({ ok: true, status: 200, json: async () => data });
const po = { po_id: 9, po_number: 'PO-9', status: 'OPEN', warehouse_id: 1 };
const line = (po_line_id) => ({
  po_line_id, item_id: 7, sku: 'TWIN', item_name: 'Twin', quantity_ordered: 10, quantity_received: 0,
});

let saved;
let detailStatus;

beforeEach(() => {
  // Node's own localStorage global shadows the jsdom one.
  detailStatus = 'OPEN';
  saved = new Map();
  vi.stubGlobal('localStorage', {
    getItem: (k) => saved.get(k) ?? null,
    setItem: (k, v) => saved.set(k, v),
    removeItem: (k) => saved.delete(k),
  });
  api.post.mockReset();
  api.get.mockImplementation(async (path) => {
    if (path.includes('status=OPEN')) return ok({ purchase_orders: [po] });
    if (path.endsWith('/receipts')) return ok({ receipts: [] });
    if (path.startsWith('/admin/bins')) return ok({ bins: [{ bin_id: 1, bin_code: 'STAGE', bin_type: 'Staging' }] });
    if (path === '/admin/purchase-orders/9') return ok({ purchase_order: { ...po, status: detailStatus }, lines: [line(1), line(2)] });
    return ok({ purchase_orders: [] });
  });
});

async function open() {
  const view = render(<Receiving />);
  fireEvent.click(await screen.findByText('PO-9'));
  await waitFor(() => expect(screen.getAllByRole('spinbutton')).toHaveLength(2));
  return view;
}

it.each(['OPEN', 'RECEIVED'])('retries a lost answer after reload with PO %s', async (status) => {
  api.post.mockRejectedValueOnce(new TypeError('Failed to fetch'));
  const view = await open();
  fireEvent.change(screen.getAllByRole('spinbutton')[1], { target: { value: '2' } });
  fireEvent.click(screen.getAllByText('Receive')[1]);
  await screen.findByText('Retry');
  expect(screen.getAllByRole('spinbutton')[1]).toBeDisabled();
  view.unmount();
  detailStatus = status;

  await open();
  if (status === 'RECEIVED') expect(screen.getByText('Receive')).toBeDisabled();
  api.post.mockResolvedValueOnce(ok({ receipt_ids: [5], replayed: true }));
  fireEvent.click(await screen.findByText('Retry'));
  await waitFor(() => expect(screen.queryByText('Retry')).toBeNull());
  const [[, first], [, second]] = api.post.mock.calls;
  expect(second).toEqual(first);
  expect(first.idempotency_key).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  expect(first.items).toEqual([{ item_id: 7, po_line_id: 2, quantity: 2, bin_id: 1 }]);
  expect(saved.size).toBe(0);
});

it('uses a new key after a refusal', async () => {
  api.post.mockResolvedValue({ ok: false, status: 400, json: async () => ({ error: 'Over-receipt' }) });
  await open();
  fireEvent.change(screen.getAllByRole('spinbutton')[0], { target: { value: '99' } });
  for (const count of [1, 2]) {
    fireEvent.click(screen.getAllByText('Receive')[0]);
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(count));
    await waitFor(() => expect(screen.getAllByRole('spinbutton')[0]).not.toBeDisabled());
  }
  expect(api.post.mock.calls[0][1].idempotency_key).not.toBe(api.post.mock.calls[1][1].idempotency_key);
});
