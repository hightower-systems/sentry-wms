// A receive the server has not answered for, saved per PO line before it is
// sent. A repeat must carry the same key and values, or it books twice.

const slot = (lineId) => `sentry_receive_line_${lineId}`;

// crypto.randomUUID needs HTTPS or localhost. Warehouses also run on plain LAN HTTP.
export function newKey() {
  return '10000000-1000-4000-8000-100000000000'.replace(/[018]/g, (c) =>
    (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16));
}

export function saveUnanswered(lineId, draft) {
  localStorage.setItem(slot(lineId), JSON.stringify(draft));
}

export function forgetUnanswered(lineId) {
  try { localStorage.removeItem(slot(lineId)); } catch { /* replays harmlessly */ }
}

export function loadUnanswered(lines) {
  const drafts = {};
  for (const { po_line_id: id } of lines) {
    try {
      const draft = JSON.parse(localStorage.getItem(slot(id)));
      if (draft?.key) drafts[id] = { ...draft, error: UNANSWERED };
    } catch { /* unreadable */ }
  }
  return drafts;
}

export const UNANSWERED =
  'Not confirmed. Press Retry to check this receipt. It cannot be counted twice.';

// True once the server has ruled the receive out. On a retry, validation_error
// can come from a server too old to look the key up, so it settles nothing.
export function wasRefused(res, data, isRetry) {
  return [400, 404, 409, 422].includes(res?.status) && !!data?.error
    && !(isRetry && data.error === 'validation_error');
}
