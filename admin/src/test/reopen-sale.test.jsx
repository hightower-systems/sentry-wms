import { expect, it, vi } from 'vitest';
import { render, fireEvent, screen, waitFor } from '@testing-library/react';
import { api } from '../api.js';
import ReopenSale from '../components/ReopenSale.jsx';

vi.mock('../api.js', () => ({ api: { post: vi.fn() } }));

it('waits for physical settlement, confirms the cancellation and reports shortage', async () => {
  const order = { so_id: 7, so_number: 'A7', cancel_log_id: 82 };
  const saved = vi.fn();
  const view = held => <ReopenSale order={order} onSaved={saved}
    lines={[{ quantity_unconfirmed: held, quantity_ordered: 3 }]} />;
  const { rerender } = render(view(1));
  expect(screen.queryByRole('button')).toBeNull();
  rerender(view(0));
  fireEvent.click(screen.getByText('Reopen order'));
  expect(api.post).not.toHaveBeenCalled();
  api.post.mockResolvedValue({ ok: true, json: async () => ({ reserved: 1 }) });
  fireEvent.click(screen.getByText('Confirm reopen'));
  await waitFor(() => expect(saved).toHaveBeenCalledWith(expect.stringContaining('Reserved 1 of 3')));
  expect(api.post).toHaveBeenCalledWith('/admin/sales-orders/7/reopen', { cancel_log_id: 82 });
});
