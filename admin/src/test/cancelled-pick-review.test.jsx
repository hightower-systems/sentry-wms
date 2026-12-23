import { expect, it, vi } from 'vitest';
import { render, fireEvent, screen, waitFor } from '@testing-library/react';
import { api } from '../api.js';
import CancelledPickReview from '../components/CancelledPickReview.jsx';

vi.mock('../api.js', () => ({ api: { post: vi.fn() } }));

it('requires an explicit count and submits cumulative totals including settled lines', async () => {
  const lines = [
    { so_line_id: 1, sku: 'A', quantity_unconfirmed: 2, quantity_cancel_returned: 1 },
    { so_line_id: 2, sku: 'B', quantity_unconfirmed: 0, quantity_cancel_returned: 3 },
  ];
  const saved = vi.fn().mockResolvedValue(true);
  api.post.mockResolvedValue({ ok: true });
  render(<CancelledPickReview orderId={8} lines={lines} onSaved={saved} />);
  const button = screen.getByRole('button');
  fireEvent.click(button);
  expect(api.post).not.toHaveBeenCalled();
  fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '1' } });
  fireEvent.click(button);
  await waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(api.post).toHaveBeenCalledWith('/admin/sales-orders/8/confirm-cancel-picks', {
    lines: [{ so_line_id: 1, quantity_in_hand: 2 }, { so_line_id: 2, quantity_in_hand: 3 }],
  });
});
