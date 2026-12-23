import { useRef, useState } from 'react';

// Nothing known yet. Distinct from 'unset' (the server said there is none)
// and 'unavailable' (the lookup failed), because only a known answer may
// lead to the set/change prompt.
const NO_PREFERRED = { status: 'idle', bin: null, reason: null };

const NO_RESPONSE = 'No response from the server.';

/**
 * Transfer screen, ITEM mode: scan item -> from bin -> to bin -> confirm,
 * then offer to set or change the item's preferred bin when the stock went
 * somewhere else. Same rules and endpoints as PutAwayScreen.
 *
 * Kept free of React Native so vitest can drive it directly. `client` is
 * the API client, `showError` comes from useScreenError.
 */
export default function useItemTransfer({ client, warehouseId, showError }) {
  const [step, setStep] = useState(0);
  const [item, setItem] = useState(null);
  const [locations, setLocations] = useState([]);
  const [fromBin, setFromBin] = useState(null);
  const [toBin, setToBin] = useState(null);
  const [quantity, setQuantity] = useState('1');
  const [success, setSuccess] = useState(false);
  const [preferred, setPreferred] = useState(NO_PREFERRED);
  // { type: 'set_new' | 'change', item, newBin, oldBin }
  const [prompt, setPrompt] = useState(null);
  const [submitting, setSubmitting] = useState(false);

  // One scan at a time. Clearing a bin or resetting drops the scan in
  // flight, so a late lookup cannot write into the state that replaced it.
  const scanRef = useRef(null);
  const preferredRef = useRef(null);
  // Synchronous twin of `submitting`: a second tap can land before the
  // disabled button renders, and /move is not idempotent.
  const submittingRef = useRef(false);
  // Set once the move is accepted, so a tap queued behind it cannot repeat it.
  const movedRef = useRef(false);

  const handleScan = async (barcode) => {
    if (scanRef.current || submittingRef.current) return;
    const scan = {};
    scanRef.current = scan;
    try {
      await runScan(barcode, () => scanRef.current === scan);
    } finally {
      if (scanRef.current === scan) scanRef.current = null;
    }
  };

  const runScan = async (barcode, isCurrent) => {
    if (step === 0) {
      // Scan item
      let data;
      try {
        const resp = await client.get(`/api/lookup/item/${encodeURIComponent(barcode)}`);
        data = resp.data;
      } catch {
        data = null;
      }
      if (!isCurrent()) return;
      if (!data?.item) {
        showError('Item not found');
        return;
      }
      setItem(data.item);
      setLocations(data.locations || []);
      setStep(1);
      // The next bin scan can proceed while the suggestion is in flight.
      const lookup = {};
      preferredRef.current = lookup;
      void loadPreferred(data.item.item_id, () => preferredRef.current === lookup);
      return;
    }

    if (step !== 1 && step !== 2) return;

    let bin;
    try {
      const resp = await client.get(`/api/lookup/bin/${encodeURIComponent(barcode)}`);
      bin = resp.data?.bin;
    } catch {
      bin = null;
    }
    if (!isCurrent()) return;
    if (!bin) {
      showError('Bin not found');
      return;
    }

    if (step === 1) {
      // Scan from bin: the item has to be in it
      const inBin = locations.find(
        (l) => l.bin_id === bin.bin_id || l.bin_code === bin.bin_code
      );
      if (!inBin) {
        showError('Item not found in this bin');
        return;
      }
      setFromBin({ ...bin, available: inBin.quantity_on_hand });
      setQuantity('1');
      setStep(2);
    } else {
      // Scan to bin
      setToBin(bin);
      setStep(3);
    }
  };

  // Never blocks the transfer: a failed lookup is shown on the item card,
  // not as a popup, and leaves the preferred bin alone.
  const loadPreferred = async (itemId, isCurrent) => {
    setPreferred({ ...NO_PREFERRED, status: 'loading' });
    let next;
    try {
      const resp = await client.get(`/api/putaway/suggest/${itemId}`);
      const bin = resp.data?.preferred_bin || resp.data?.suggested_bin || null;
      next = { status: bin ? 'set' : 'unset', bin, reason: null };
    } catch (err) {
      next = {
        status: 'unavailable',
        bin: null,
        reason: err.response?.data?.error || 'Could not load the preferred bin',
      };
    }
    if (isCurrent()) setPreferred(next);
  };

  const beginSubmit = () => {
    if (submittingRef.current) return false;
    submittingRef.current = true;
    setSubmitting(true);
    return true;
  };

  const endSubmit = () => {
    submittingRef.current = false;
    setSubmitting(false);
  };

  const confirmTransfer = async () => {
    const qty = parseInt(quantity, 10);
    if (!qty || qty <= 0) return;
    if (movedRef.current || !beginSubmit()) return;

    try {
      await client.post('/api/transfers/move', {
        item_id: item.item_id,
        from_bin_id: fromBin.bin_id,
        to_bin_id: toBin.bin_id,
        quantity: qty,
        warehouse_id: warehouseId,
      });
      movedRef.current = true;
    } catch (err) {
      showError(err.response
        ? err.response.data?.error || 'Transfer failed'
        : `${NO_RESPONSE} The transfer may have gone through. Check the bins before trying again.`);
      return;
    } finally {
      endSubmit();
    }

    setSuccess(true);
    if (preferred.status === 'unset') {
      setPrompt({ type: 'set_new', item, newBin: toBin, oldBin: null });
    } else if (preferred.status === 'set' && preferred.bin.bin_id !== toBin.bin_id) {
      setPrompt({ type: 'change', item, newBin: toBin, oldBin: preferred.bin });
    }
  };

  // The stock has already moved by now; only the preferred bin is at stake.
  const updatePreferred = async () => {
    if (!prompt || !beginSubmit()) return;
    let problem = null;
    try {
      await client.post('/api/putaway/update-preferred', {
        item_id: prompt.item.item_id,
        bin_id: prompt.newBin.bin_id,
        set_as_primary: true,
      });
    } catch (err) {
      // a staging / non-Pickable bin is rejected as a preferred bin.
      // Say so, or the operator assumes it stuck.
      problem = err.response
        ? `Stock moved. Preferred bin not changed.\n\n${err.response.data?.error || 'Could not set that bin as preferred'}`
        : `Stock moved. ${NO_RESPONSE} The preferred bin may not have changed.`;
    }
    endSubmit();
    setPrompt(null);
    if (problem) showError(problem);
  };

  const skipPreferred = () => {
    if (!submittingRef.current) setPrompt(null);
  };

  const clearFromBin = () => {
    if (submittingRef.current) return;
    scanRef.current = null;
    setFromBin(null);
    setToBin(null);
    setStep(1);
  };

  const clearToBin = () => {
    if (submittingRef.current) return;
    scanRef.current = null;
    setToBin(null);
    setStep(2);
  };

  // Returns false, changing nothing, while a write is in flight.
  const reset = () => {
    if (submittingRef.current) return false;
    scanRef.current = null;
    preferredRef.current = null;
    movedRef.current = false;
    setStep(0);
    setItem(null);
    setLocations([]);
    setFromBin(null);
    setToBin(null);
    setQuantity('1');
    setSuccess(false);
    setPreferred(NO_PREFERRED);
    setPrompt(null);
    return true;
  };

  return {
    step, item, locations, fromBin, toBin, quantity, success, preferred, prompt, submitting,
    setQuantity, handleScan, confirmTransfer, updatePreferred, skipPreferred,
    clearFromBin, clearToBin, reset,
  };
}
