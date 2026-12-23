/**
 * Transfer screen, ITEM mode, with preferred bin support.
 *
 * The hook runs for real against a scripted API client. What the screen
 * draws from it is a source-level gate, because mobile vitest cannot render
 * React Native (see components/__tests__/ScanInput.test.js).
 */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { describe, it, expect, beforeEach, vi } from 'vitest';

import { renderHook } from './hookHarness';
import useItemTransfer from '../useItemTransfer';

vi.mock('react', () => import('./hookHarness'));

const SCREENS = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..', 'screens');

const ITEM = { item_id: 7, sku: 'SKU-7', item_name: 'Test Fly' };
const HOME = { bin_id: 10, bin_code: 'A-01', zone_name: 'Main', bin_type: 'Pickable' };
const FROM = { bin_id: 11, bin_code: 'A-02', bin_type: 'Pickable' };
const OTHER = { bin_id: 12, bin_code: 'A-03', bin_type: 'Pickable' };
const STAGING = { bin_id: 13, bin_code: 'RECV-01', bin_type: 'Staging' };

const MOVE = '/api/transfers/move';
const UPDATE = '/api/putaway/update-preferred';
const SUGGEST = '/api/putaway/suggest/7';

const httpError = (status, error) => Object.assign(new Error(error), { response: { status, data: { error } } });
const timeoutError = () => Object.assign(new Error('Request timeout'), { response: null, isTimeout: true });

function deferred() {
  const d = {};
  d.promise = new Promise((res, rej) => { d.resolve = res; d.reject = rej; });
  return d;
}

let routes;
let posts;
let errors;
let view;

// A route is a value, an Error to throw, or a function returning either.
const answer = async (path) => {
  if (!(path in routes)) throw httpError(404, 'Not found');
  const r = typeof routes[path] === 'function' ? await routes[path]() : routes[path];
  if (r instanceof Error) throw r;
  return { data: r };
};
const client = {
  get: answer,
  post: (path, body) => { posts.push({ path, body }); return answer(path); },
};
const postsTo = (path) => posts.filter((p) => p.path === path);

beforeEach(() => {
  posts = [];
  errors = [];
  routes = {
    '/api/lookup/item/SKU-7': {
      item: ITEM,
      locations: [{ bin_id: 11, bin_code: 'A-02', quantity_on_hand: 5 }],
    },
    [SUGGEST]: { preferred_bin: HOME, suggested_bin: HOME },
    [MOVE]: { message: 'Transfer completed' },
    [UPDATE]: { message: 'ok' },
  };
  for (const bin of [HOME, FROM, OTHER, STAGING]) routes[`/api/lookup/bin/${bin.bin_code}`] = { bin };
  view = renderHook(() => useItemTransfer({
    client, warehouseId: 1, showError: (m) => errors.push(m),
  }));
});

const scan = (code) => view.current.handleScan(code);
const transferTo = async (code) => {
  await scan('SKU-7');
  await scan('A-02');
  await scan(code);
  await view.current.confirmTransfer();
};

describe('preferred bin on item scan', () => {
  it('loads the preferred bin with the item', async () => {
    await scan('SKU-7');
    expect(view.current.step).toBe(1);
    expect(view.current.preferred).toEqual({ status: 'set', bin: HOME, reason: null });
  });

  it('reports none when the server has none', async () => {
    routes[SUGGEST] = { preferred_bin: null, suggested_bin: null };
    await scan('SKU-7');
    expect(view.current.preferred.status).toBe('unset');
  });

  it('a failed lookup is "unavailable" with the reason, not "none", and raises no popup', async () => {
    routes[SUGGEST] = httpError(403, 'Your account does not have the putaway function');
    await scan('SKU-7');
    expect(view.current.preferred).toEqual({
      status: 'unavailable', bin: null, reason: 'Your account does not have the putaway function',
    });
    expect(view.current.step).toBe(1);
    expect(errors).toEqual([]);
  });

  it('an unknown item loads nothing', async () => {
    await scan('NOPE');
    expect(errors).toEqual(['Item not found']);
    expect(view.current.step).toBe(0);
    expect(view.current.preferred.status).toBe('idle');
  });
});

describe('transfer', () => {
  it('posts the scanned item, bins and quantity once', async () => {
    await scan('SKU-7');
    await scan('A-02');
    await scan('A-03');
    view.current.setQuantity('3');
    await view.current.confirmTransfer();
    expect(posts).toEqual([{
      path: MOVE,
      body: { item_id: 7, from_bin_id: 11, to_bin_id: 12, quantity: 3, warehouse_id: 1 },
    }]);
    expect(view.current.success).toBe(true);
  });

  it('a from bin that does not hold the item is refused', async () => {
    await scan('SKU-7');
    await scan('A-03');
    expect(errors).toEqual(['Item not found in this bin']);
    expect(view.current.step).toBe(1);
  });

  it('a double tap moves the stock once', async () => {
    await scan('SKU-7');
    await scan('A-02');
    await scan('A-03');
    const { confirmTransfer } = view.current;
    await Promise.all([confirmTransfer(), confirmTransfer()]);
    // A tap queued behind the first still holds the old closure.
    await confirmTransfer();
    expect(postsTo(MOVE)).toHaveLength(1);
  });

  it('a rejected move offers no preferred bin change and can be retried', async () => {
    routes[MOVE] = httpError(400, 'Insufficient inventory');
    await transferTo('A-03');
    expect(errors).toEqual(['Insufficient inventory']);
    expect(view.current.success).toBe(false);
    expect(view.current.prompt).toBeNull();

    routes[MOVE] = {};
    await view.current.confirmTransfer();
    expect(view.current.success).toBe(true);
    expect(view.current.prompt.type).toBe('change');
  });

  it('no response warns that the move may have gone through', async () => {
    routes[MOVE] = timeoutError();
    await transferTo('A-03');
    expect(errors[0]).toMatch(/may have gone through/);
    expect(view.current.success).toBe(false);
    expect(view.current.submitting).toBe(false);
  });

  it('bins and reset are locked while the move is in flight', async () => {
    const move = deferred();
    routes[MOVE] = () => move.promise;
    await scan('SKU-7');
    await scan('A-02');
    await scan('A-03');
    const pending = view.current.confirmTransfer();
    view.current.clearFromBin();
    view.current.clearToBin();
    expect(view.current.reset()).toBe(false);
    expect(view.current.toBin.bin_id).toBe(12);
    move.resolve({});
    await pending;
    expect(view.current.prompt.newBin.bin_id).toBe(12);
  });
});

describe('set / change prompt', () => {
  it('stays quiet when the stock went to the preferred bin', async () => {
    await transferTo('A-01');
    expect(view.current.success).toBe(true);
    expect(view.current.prompt).toBeNull();
  });

  it('offers to change it for a different destination', async () => {
    await transferTo('A-03');
    expect(view.current.prompt).toMatchObject({ type: 'change', item: ITEM, oldBin: HOME, newBin: OTHER });
    expect(postsTo(UPDATE)).toEqual([]);
  });

  it('offers to set it when there is none', async () => {
    routes[SUGGEST] = { preferred_bin: null };
    await transferTo('A-03');
    expect(view.current.prompt).toMatchObject({ type: 'set_new', oldBin: null, newBin: OTHER });
  });

  it('never offers when the preferred bin is unknown', async () => {
    routes[SUGGEST] = timeoutError();
    await transferTo('A-03');
    expect(view.current.success).toBe(true);
    expect(view.current.prompt).toBeNull();
  });

  it('accepting writes the destination as primary, once', async () => {
    await transferTo('A-03');
    const { updatePreferred } = view.current;
    await Promise.all([updatePreferred(), updatePreferred()]);
    expect(postsTo(UPDATE)).toEqual([
      { path: UPDATE, body: { item_id: 7, bin_id: 12, set_as_primary: true } },
    ]);
    expect(view.current.prompt).toBeNull();
    expect(errors).toEqual([]);
  });

  it('declining writes nothing', async () => {
    await transferTo('A-03');
    view.current.skipPreferred();
    expect(view.current.prompt).toBeNull();
    expect(postsTo(UPDATE)).toEqual([]);
  });

  it('a staging rejection says the stock moved, the bin was not set, and why', async () => {
    routes[UPDATE] = httpError(400, 'Bin RECV-01 is a Staging bin; preferred bins must be Pickable.');
    await transferTo('RECV-01');
    await view.current.updatePreferred();
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatch(/Stock moved\. Preferred bin not changed\./);
    expect(errors[0]).toMatch(/RECV-01 is a Staging bin/);
    expect(view.current.prompt).toBeNull();
    expect(view.current.success).toBe(true);
    expect(postsTo(MOVE)).toHaveLength(1);
  });

  it('no response to the update does not claim either outcome', async () => {
    routes[UPDATE] = timeoutError();
    await transferTo('A-03');
    await view.current.updatePreferred();
    expect(errors[0]).toMatch(/may not have changed/);
  });
});

describe('stale scan state', () => {
  it('accepts the source bin while the preferred bin lookup is pending', async () => {
    const slow = deferred();
    routes[SUGGEST] = () => slow.promise;
    await scan('SKU-7');
    expect(view.current.preferred.status).toBe('loading');
    await scan('A-02');
    expect(view.current.step).toBe(2);
    slow.resolve({ preferred_bin: HOME });
    await new Promise((r) => { setTimeout(r, 0); });
    expect(view.current.preferred.bin.bin_id).toBe(HOME.bin_id);
    expect(view.current.step).toBe(2);
  });

  it('reset clears the preferred bin and prompt before the next item', async () => {
    await transferTo('A-03');
    view.current.skipPreferred();
    expect(view.current.reset()).toBe(true);
    expect(view.current).toMatchObject({
      step: 0, item: null, fromBin: null, toBin: null, success: false, prompt: null,
    });
    expect(view.current.preferred.status).toBe('idle');
    await transferTo('A-01');
    expect(postsTo(MOVE)).toHaveLength(2);
  });

  it('an item lookup that lands after reset is dropped', async () => {
    const lookup = deferred();
    const found = routes['/api/lookup/item/SKU-7'];
    routes['/api/lookup/item/SKU-7'] = () => lookup.promise;
    const pending = scan('SKU-7');
    view.current.reset();
    lookup.resolve(found);
    await pending;
    expect(view.current.step).toBe(0);
    expect(view.current.item).toBeNull();
  });

  it('a late preferred bin for the previous item cannot replace the current one', async () => {
    const slow = deferred();
    routes[SUGGEST] = () => slow.promise;
    await scan('SKU-7');
    expect(view.current.preferred.status).toBe('loading');
    view.current.reset();

    routes['/api/lookup/item/SKU-8'] = { item: { item_id: 8, sku: 'SKU-8' }, locations: [] };
    routes['/api/putaway/suggest/8'] = { preferred_bin: OTHER };
    await scan('SKU-8');
    slow.resolve({ preferred_bin: HOME });
    await new Promise((r) => { setTimeout(r, 0); });
    expect(view.current.item.item_id).toBe(8);
    expect(view.current.preferred.bin.bin_id).toBe(12);
  });

  it('a destination lookup that lands after FROM BIN is cleared is dropped, errors included', async () => {
    await scan('SKU-7');
    await scan('A-02');
    for (const result of [{ bin: OTHER }, httpError(404, 'Bin not found')]) {
      const lookup = deferred();
      routes['/api/lookup/bin/A-03'] = () => lookup.promise;
      const pending = scan('A-03');
      view.current.clearFromBin();
      lookup.resolve(result);
      await pending;
      expect(view.current.step).toBe(1);
      expect(view.current.toBin).toBeNull();
      expect(errors).toEqual([]);
      await scan('A-02');
    }
  });

  it('a second scan while one is in flight is ignored', async () => {
    await Promise.all([scan('SKU-7'), scan('NOPE')]);
    expect(view.current.item.item_id).toBe(7);
    expect(errors).toEqual([]);
  });
});

describe('TransferScreen wiring (source gate)', () => {
  const transfer = readFileSync(resolve(SCREENS, 'TransferScreen.js'), 'utf8');
  const putAway = readFileSync(resolve(SCREENS, 'PutAwayScreen.js'), 'utf8');

  it('shows the preferred bin, none, and unavailable with its reason', () => {
    expect(transfer).toMatch(/\{preferred\.bin\.bin_code\}/);
    expect(transfer).toMatch(/preferred\.status === 'unset' \? \(\s*<Text[^>]*>No preferred bin set\./);
    expect(transfer).toMatch(/\{preferred\.reason\}/);
  });

  it('prompts in the same words as Put-Away', () => {
    for (const words of ['Set preferred bin for', 'as preferred bin?', 'Change preferred bin from',
      "'YES' : 'UPDATE'", "'SKIP' : 'KEEP'", 'No preferred bin set.']) {
      expect(putAway).toContain(words);
      expect(transfer).toContain(words);
    }
  });

  it('wires the prompt and confirm buttons, disabled while a write is in flight', () => {
    expect(transfer).toMatch(/visible=\{!!prompt\}/);
    for (const handler of ['confirmTransfer', 'updatePreferred', 'skipPreferred']) {
      expect(transfer).toMatch(new RegExp(`onPress=\\{${handler}\\}\\s*disabled=\\{submitting\\}`));
    }
  });

  it('prevents starting another transfer during a move', () => {
    expect(transfer).toContain('onPress={reset}');
  });
});
