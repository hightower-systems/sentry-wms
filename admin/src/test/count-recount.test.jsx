import React from 'react';
import { it, expect, vi } from 'vitest';
import { render, fireEvent, screen } from '@testing-library/react';
import CycleCountApproval from '../pages/CycleCountApproval.jsx';

vi.mock('../api.js', () => ({
  api: {
    get: async () => ({
      ok: true,
      json: async () => ({
        adjustments: [{
          adjustment_id: 6, cycle_count_id: 3, sku: 'COUNT-6', quantity_change: -2,
          expected_quantity: 4, counted_quantity: 2, bin_code: 'C-01',
        }],
      }),
    }),
    post: async () => ({
      ok: true,
      json: async () => ({
        approved: 0, rejected: 0,
        held_for_recount: [{ adjustment_id: 6, reason: 'Recount the bin.' }],
      }),
    }),
  },
}));

it('identifies the held item and tells the reviewer to recount', async () => {
  render(<CycleCountApproval />);
  fireEvent.click(await screen.findByRole('button', { name: 'Submit' }));
  expect((await screen.findByRole('status')).textContent).toContain('COUNT-6: Recount the bin.');
  expect(screen.queryByText(/submitted successfully/i)).toBeNull();
});
