/**
 * Over-receiving rules for the Receive screen. The server decides; these keep
 * the handheld from offering an over-receipt the server would refuse.
 */

/** Allowed only when the server returns exactly "true". */
export function overReceivingAllowed(setting) {
  return setting?.value === 'true';
}

/**
 * Why an over-receipt is blocked. `allowed` is false when the setting is off
 * and null when it could not be read. `pending` counts scans not yet saved.
 */
export function overReceiveBlockedMessage(line, allowed, pending = 0) {
  const remaining = Math.max(line.quantity_ordered - line.quantity_received - pending, 0);
  const reason = allowed === null
    ? "Could not check the 'Allow over-receiving' setting. Reopen Receive to try again."
    : "An admin can turn on 'Allow over-receiving' in Settings.";
  return `Over-receipt not allowed on ${line.sku}: only ${remaining} remaining. ${reason}`;
}
