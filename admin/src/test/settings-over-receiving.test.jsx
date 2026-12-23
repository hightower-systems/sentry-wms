/**
 * Settings shows the over-receiving value the server enforces, defaults
 * to off, and only saves the setting when someone changes it.
 */

import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, fireEvent, screen, waitFor } from '@testing-library/react';

const apiGetMock = vi.fn();
const apiPutMock = vi.fn();
vi.mock('../api.js', () => ({
  api: { get: (...a) => apiGetMock(...a), put: (...a) => apiPutMock(...a) },
}));
vi.mock('../warehouse.jsx', () => ({ useWarehouse: () => ({ warehouseId: 1 }) }));

import Settings from '../pages/Settings.jsx';

const KEY = 'allow_over_receiving';
const json = (body, status = 200) =>
  Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body) });

async function openSettings(over, status = 200) {
  apiGetMock.mockImplementation((path) => {
    if (path === `/admin/settings/${KEY}`) return json(over, status);
    if (path === '/admin/settings/count_show_expected') return json({ key: 'count_show_expected', value: 'true' });
    if (path.startsWith('/admin/settings/')) return json({ error: 'Setting not found' }, 404);
    return json({});
  });
  render(<Settings />);
  // Checked only once the settings have loaded.
  await waitFor(() => expect(expected().checked).toBe(true));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save Settings' }).disabled).toBe(true));
}

const box = () => screen.getByLabelText('Allow over-receiving');
const expected = () => screen.getByLabelText('Show expected quantities during cycle counts');
async function save() {
  fireEvent.click(screen.getByRole('button', { name: 'Save Settings' }));
  await screen.findByText('Settings saved');
  return apiPutMock.mock.calls.at(-1)[1].settings;
}
const policy = (value, extra = {}) => ({ key: KEY, value, conflict: false, legacy_value: null, ...extra });

describe('Settings over-receiving', () => {
  beforeEach(() => {
    apiGetMock.mockReset();
    apiPutMock.mockReset().mockReturnValue(json({ message: 'Settings updated' }));
  });

  it.each([
    ['true', policy('true'), 200, true],
    ['false', policy('false'), 200, false],
    ['a legacy-only true', policy('true', { legacy_value: 'true' }), 200, true],
    ['an unrecognised value from an older server', { key: KEY, value: 'yes' }, 200, false],
    ['nothing saved on an older server', { error: 'Setting not found' }, 404, false],
    ['a failed read', { error: 'Server error' }, 500, false],
  ])('shows %s', async (_name, over, status, checked) => {
    await openSettings(over, status);
    expect(box().checked).toBe(checked);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('leaves over-receiving out when another setting is saved', async () => {
    await openSettings(policy('false'));
    fireEvent.click(expected());
    const sent = await save();
    expect(sent.count_show_expected).toBe('false');
    expect(sent).not.toHaveProperty(KEY);
    expect(sent).not.toHaveProperty('allow_over_receipt');
  });

  it('saves only the current key when no legacy value exists', async () => {
    await openSettings(policy('false'));
    fireEvent.click(box());
    const sent = await save();
    expect(sent[KEY]).toBe('true');
    expect(sent).not.toHaveProperty('allow_over_receipt');
  });

  it('keeps an existing legacy value in step', async () => {
    await openSettings(policy('true', { legacy_value: 'true' }));
    fireEvent.click(box());
    expect(await save()).toMatchObject({ [KEY]: 'false', allow_over_receipt: 'false' });
  });

  it('warns about a conflict and does not settle it by saving something else', async () => {
    await openSettings(policy('false', { conflict: true, legacy_value: 'false' }));
    expect(box().checked).toBe(false);
    expect(screen.getByRole('alert').textContent).toContain('disagree');
    fireEvent.click(expected());
    const sent = await save();
    expect(sent).not.toHaveProperty(KEY);
    expect(sent).not.toHaveProperty('allow_over_receipt');
    expect(screen.getByRole('alert')).toBeTruthy();
  });

  it.each([['true', 1], ['false', 2]])('settles a conflict as %s', async (value, clicks) => {
    await openSettings(policy('false', { conflict: true, legacy_value: 'true' }));
    for (let i = 0; i < clicks; i += 1) fireEvent.click(box());
    expect(await save()).toMatchObject({ [KEY]: value, allow_over_receipt: value });
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
