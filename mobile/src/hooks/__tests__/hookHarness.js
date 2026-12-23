/**
 * Minimal stand-in for the two React hooks useItemTransfer uses. Mobile
 * vitest has no React Native runtime or DOM renderer, so the test mocks
 * 'react' with this module to run the hook for real. Each state change
 * re-runs the hook; closures from earlier renders stay stale, as in React.
 */
let slots = [];
let cursor = 0;
let rerender = () => {};

export function useState(initial) {
  const i = cursor++;
  const owner = slots;
  if (!(i in slots)) slots[i] = initial;
  return [slots[i], (next) => {
    owner[i] = typeof next === 'function' ? next(owner[i]) : next;
    rerender();
  }];
}

export function useRef(initial) {
  const i = cursor++;
  if (!(i in slots)) slots[i] = { current: initial };
  return slots[i];
}

export function renderHook(hook) {
  slots = [];
  const view = {};
  rerender = () => {
    cursor = 0;
    view.current = hook();
  };
  rerender();
  return view;
}
