/**
 * the handheld used to treat anything but 'false' as allowed while the
 * server refused. Screen source is checked as text because mobile vitest has
 * no React Native runtime.
 */

import { readFileSync } from 'node:fs';
import { describe, it, expect } from 'vitest';

import { overReceivingAllowed, overReceiveBlockedMessage } from '../overReceiving';

describe('overReceivingAllowed', () => {
  it('allows only an explicit true', () => {
    expect(overReceivingAllowed({ value: 'true' })).toBe(true);
  });

  it.each([
    ['false', { value: 'false' }],
    ['a conflict', { value: 'false', conflict: true, legacy_value: 'true' }],
    ['an unrecognised value', { value: 'yes' }],
    ['a missing value', {}],
    ['a null body', null],
    ['no body', undefined],
  ])('refuses %s', (_name, setting) => {
    expect(overReceivingAllowed(setting)).toBe(false);
  });
});

describe('overReceiveBlockedMessage', () => {
  const line = { sku: 'FLY-1', quantity_ordered: 10, quantity_received: 7 };

  it('names the setting the way the Settings page does', () => {
    expect(overReceiveBlockedMessage(line, false)).toBe(
      "Over-receipt not allowed on FLY-1: only 3 remaining. An admin can turn on 'Allow over-receiving' in Settings."
    );
  });

  it('does not claim the setting is off when it could not be read', () => {
    const msg = overReceiveBlockedMessage(line, null);
    expect(msg).toContain('Could not check');
    expect(msg).not.toContain('turn on');
  });

  it('counts scans that are not saved yet', () => {
    expect(overReceiveBlockedMessage(line, false, 3)).toContain('only 0 remaining');
  });

  it('never shows a negative remaining quantity', () => {
    expect(overReceiveBlockedMessage({ ...line, quantity_received: 12 }, false)).toContain('only 0 remaining');
  });
});

describe('ReceiveScreen wiring', () => {
  const src = readFileSync(new URL('../../screens/ReceiveScreen.js', import.meta.url), 'utf8');

  it('starts blocked and reads the shared setting', () => {
    expect(src).toContain('[allowOverReceiving, setAllowOverReceiving] = useState(null)');
    expect(src).toContain("client.get('/api/receiving/over-receiving')");
    expect(src).toContain('setAllowOverReceiving(overReceivingAllowed(resp.data))');
    expect(src).not.toContain("!== 'false'");
  });
});
