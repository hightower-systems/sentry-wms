/**
 * Receive commands that survive a lost response.
 *
 * Each command gets one idempotency key and is saved on the device before it
 * is sent. It stays saved until the server either returns its result or
 * refuses it, and every retry sends the saved bytes again. The server answers
 * a repeat with the original receipts, so a retry cannot count twice.
 *
 * Commands run one at a time. While one is unanswered its submit() promise
 * stays pending, so callers queue behind it instead of reporting a failure
 * and asking for a re-scan.
 *
 * Storage and transport are injected so this can be unit tested without the
 * React Native runtime (same pattern as auth/authStorageClear.js).
 */

const REFUSED = [400, 404, 409, 422];

function wasRefused(err, isRetry) {
  const { status, data } = err.response || {};
  // A proxy error page carries no error field and proves nothing.
  if (!REFUSED.includes(status) || !data?.error) return false;
  // A server too old to know the key fails validation before looking it up,
  // so on a retry this says nothing about the first attempt.
  return !(isRetry && data.error === 'validation_error');
}

export const countUnits = (command) => command.items.reduce((sum, it) => sum + it.quantity, 0);

/**
 * - getSlot(): resolves to the storage key, one per server and user.
 * - onUnconfirmed({ command, sending } | null): drives the retry card.
 */
export function createReceiveCommands({ storage, getSlot, post, newKey, onUnconfirmed }) {
  let tail = Promise.resolve();
  let wake = null;

  const enqueue = (job) => {
    const result = tail.then(job);
    tail = result.catch(() => {});
    return result;
  };

  const forget = async (slot, command) => {
    try {
      // A late answer must not drop a newer command saved by another screen.
      const saved = JSON.parse(await storage.getItem(slot));
      if (saved?.idempotency_key === command.idempotency_key) await storage.removeItem(slot);
    } catch {
      // Left behind, it is replayed next time and changes nothing.
    }
  };

  const settle = async (slot, command, sentBefore) => {
    for (let isRetry = sentBefore; ; isRetry = true) {
      try {
        const resp = await post(command);
        await forget(slot, command);
        onUnconfirmed(null);
        return resp;
      } catch (err) {
        if (wasRefused(err, isRetry)) {
          await forget(slot, command);
          onUnconfirmed(null);
          throw err;
        }
      }
      onUnconfirmed({ command, sending: false });
      await new Promise((resolve) => { wake = resolve; });
      onUnconfirmed({ command, sending: true });
    }
  };

  return {
    submit: (body) => enqueue(async () => {
      const command = { ...body, idempotency_key: newKey() };
      const slot = await getSlot();
      try {
        await storage.setItem(slot, JSON.stringify(command));
      } catch {
        throw new Error('Could not save this receipt on the device. Nothing was sent.');
      }
      return settle(slot, command, false);
    }),

    /** Settle a command left by an earlier session. Resolves to null if none. */
    resume: () => enqueue(async () => {
      const slot = await getSlot();
      const saved = await storage.getItem(slot);
      if (!saved) return null;
      const command = JSON.parse(saved);
      await settle(slot, command, true);
      return command;
    }),

    retry: () => {
      const resolve = wake;
      wake = null;
      resolve?.();
    },
  };
}
