import { expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import CycleCountApproval from '../pages/CycleCountApproval.jsx';
import { api } from '../api.js';

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn() } }));

it('identifies the held SKU and bin after partial approval', async () => {
  const item = { adjustment_id: 7, sku: 'WIDGET', bin_code: 'A1', cycle_count_id: 8, quantity_change: -2 };
  api.get.mockResolvedValue({ ok: true, json: async () => ({ adjustments: [item] }) });
  api.post.mockResolvedValue({ ok: true, json: async () => ({
    approved: 1, rejected: 0, held_for_recount: [{ adjustment_id: 7, reason: 'Recount the bin.' }],
  }) });
  render(<CycleCountApproval />);
  fireEvent.click(await screen.findByText('Submit'));
  expect(await screen.findByRole('alert')).toHaveTextContent('1 approved, 0 rejected, 1 held for recount. WIDGET (A1): Recount the bin.');
  expect(api.get).toHaveBeenCalledTimes(2);
});
