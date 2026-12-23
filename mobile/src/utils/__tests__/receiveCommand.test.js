import { beforeEach, describe, expect, it } from 'vitest';

import { countUnits, createReceiveCommands } from '../receiveCommand';

const SLOT = 'slot';
const lost = () => Object.assign(new Error('Request timeout'), { response: null });
const refused = (status, error) => Object.assign(new Error(error), { response: { status, data: { error } } });
const body = (quantity) => ({ po_id: 1, items: [{ item_id: 7, po_line_id: 70, quantity, bin_id: 1 }] });
const flush = () => new Promise((resolve) => { setTimeout(resolve, 0); });

/** A server that commits by key, over a link that can lose either direction. */
function makeServer() {
  const booked = new Map();
  const seen = [];
  const faults = [];
  return {
    booked,
    seen,
    faults,
    units: () => [...booked.values()].reduce((s, c) => s + countUnits(c), 0),
    post: async (command) => {
      seen.push(JSON.stringify(command));
      const fault = faults.shift();
      if (fault instanceof Error && !fault.afterCommit) throw fault;
      const replayed = booked.has(command.idempotency_key);
      if (!replayed) booked.set(command.idempotency_key, command);
      if (fault) throw fault;
      return { data: { receipt_ids: [[...booked.keys()].indexOf(command.idempotency_key) + 1], replayed } };
    },
  };
}
const lostAfterCommit = () => Object.assign(lost(), { afterCommit: true });

describe('receive commands', () => {
  let disk; let server; let cards; let keys;
  const open = (overrides = {}) => createReceiveCommands({
    storage: {
      getItem: async (k) => disk.get(k) ?? null,
      setItem: async (k, v) => { disk.set(k, v); },
      removeItem: async (k) => { disk.delete(k); },
      ...overrides,
    },
    getSlot: async () => SLOT,
    post: server.post,
    newKey: () => `key-${++keys}`,
    onUnconfirmed: (card) => cards.push(card),
  });
  beforeEach(() => { disk = new Map(); server = makeServer(); cards = []; keys = 0; });

  it('saves before sending and clears once answered', async () => {
    const post = server.post;
    server.post = async (command) => {
      expect(JSON.parse(disk.get(SLOT))).toEqual(command);
      return post(command);
    };
    await open().submit(body(2));
    expect(disk.size).toBe(0);
  });

  it('sends nothing when the device cannot save', async () => {
    const commands = open({ setItem: async () => { throw new Error('full'); } });
    await expect(commands.submit(body(2))).rejects.toThrow('Nothing was sent');
    expect(server.seen).toEqual([]);
  });

  it('retries a lost response with the same bytes and counts once', async () => {
    server.faults.push(lostAfterCommit(), lost());
    const commands = open();
    const result = commands.submit(body(2));
    await flush();
    expect(cards.at(-1)).toMatchObject({ sending: false });
    commands.retry();
    await flush();
    expect(disk.size).toBe(1);
    commands.retry();
    expect((await result).data).toEqual({ receipt_ids: [1], replayed: true });
    expect(new Set(server.seen).size).toBe(1);
    expect(server.units()).toBe(2);
    expect(cards.at(-1)).toBeNull();
    expect(disk.size).toBe(0);
  });

  it('holds later receipts behind an unanswered one', async () => {
    server.faults.push(lost());
    const commands = open();
    const first = commands.submit(body(2));
    const second = commands.submit(body(3));
    await flush();
    expect(server.seen).toHaveLength(1);
    commands.retry();
    await Promise.all([first, second]);
    expect(server.units()).toBe(5);
    expect(server.booked.size).toBe(2);
  });

  it('settles after an app restart, before anything new', async () => {
    server.faults.push(lostAfterCommit());
    open().submit(body(2));
    await flush();
    const restarted = open();
    const resumed = restarted.resume();
    const next = restarted.submit(body(1));
    expect(countUnits(await resumed)).toBe(2);
    await next;
    expect(server.units()).toBe(3);
    expect(await open().resume()).toBeNull();
  });

  it('reports a refusal and moves on', async () => {
    server.faults.push(refused(400, 'Over-receipt not allowed'));
    const commands = open();
    await expect(commands.submit(body(2))).rejects.toThrow('Over-receipt');
    expect(disk.size).toBe(0);
    await commands.submit(body(1));
    expect(server.units()).toBe(1);
  });

  it.each([
    ['a proxy error', { response: { status: 404, data: '<html>' } }],
    ['a server error', refused(500, 'boom')],
    ['an expired login', refused(401, 'expired')],
  ])('keeps the command through %s', async (_, fault) => {
    server.faults.push(Object.assign(new Error('x'), fault, { afterCommit: true }));
    const commands = open();
    const result = commands.submit(body(2));
    await flush();
    expect(disk.size).toBe(1);
    commands.retry();
    await result;
    expect(server.units()).toBe(2);
  });

  it('does not take an older server rejecting the key as an answer to a retry', async () => {
    server.faults.push(lostAfterCommit(), refused(400, 'validation_error'));
    const commands = open();
    const result = commands.submit(body(2));
    await flush();
    commands.retry();
    await flush();
    expect(disk.size).toBe(1);
    commands.retry();
    expect((await result).data.replayed).toBe(true);
  });

  it('does not let a late answer drop a newer saved command', async () => {
    let answer;
    const stale = createReceiveCommands({
      storage: { getItem: async () => disk.get(SLOT), setItem: async (k, v) => { disk.set(k, v); }, removeItem: async (k) => { disk.delete(k); } },
      getSlot: async () => SLOT,
      post: () => new Promise((resolve) => { answer = resolve; }),
      newKey: () => 'old',
      onUnconfirmed: () => {},
    }).submit(body(2));
    await flush();
    disk.set(SLOT, JSON.stringify({ ...body(1), idempotency_key: 'new' }));
    answer({ data: {} });
    await stale;
    expect(JSON.parse(disk.get(SLOT)).idempotency_key).toBe('new');
  });
});
