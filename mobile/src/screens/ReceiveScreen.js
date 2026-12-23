import React, { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { View, Text, TouchableOpacity, ScrollView, TextInput, Modal, Vibration, Pressable, BackHandler, StyleSheet } from 'react-native';
import ModeSelector from '../components/ModeSelector';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { uuid } from 'expo-modules-core';
import ScanInput from '../components/ScanInput';
import ErrorPopup from '../components/ErrorPopup';
import PagedList from '../components/PagedList';
import useBatchedReceive from '../hooks/useBatchedReceive';
import useScreenError from '../hooks/useScreenError';
import { createReceiveCommands, countUnits } from '../utils/receiveCommand';
import { receiveCandidates, lineKey, orderReceiveLines, paginate } from '../utils/receiveLines';
import { useAuth } from '../auth/AuthContext';
import client, { getStoredApiUrl } from '../api/client';
import ScreenHeader from '../components/ScreenHeader';
import { colors, fonts, radii, screenStyles, buttonStyles, listStyles, doneStyles } from '../theme/styles';

const MODE_KEY = 'sentry_receive_mode';

// Cap how many PO lines render at once. A React Native ScrollView mounts every
// child and keeps it mounted, so a 700-line PO otherwise re-renders all 700
// rows on every scan -- the large-PO receiving slowdown. Paging keeps the
// rendered row count constant regardless of PO size.
const LINE_PAGE_SIZE = 50;

export default function ReceiveScreen({ navigation, route }) {
  const { user, warehouseId } = useAuth();

  // Phase: 'scan_pos' → 'receiving' → 'done'
  const [phase, setPhase] = useState('scan_pos');

  // Phase 1: PO queue
  const [poQueue, setPoQueue] = useState([]);
  const { error, scanDisabled, showError, clearError, errorRef } = useScreenError();

  // Phase 2: Receiving
  const [currentPoIndex, setCurrentPoIndex] = useState(0);
  const [po, setPo] = useState(null);
  // Async handlers outlive the render that created them.
  const poRef = useRef(null);
  poRef.current = po;
  const [lines, setLines] = useState([]);
  const [linePage, setLinePage] = useState(0);
  const [activeItem, setActiveItem] = useState(null);
  const [quantity, setQuantity] = useState('');
  const [mode, setMode] = useState('standard');
  const [showModeMenu, setShowModeMenu] = useState(false);
  const [turboStatus, setTurboStatus] = useState('');
  const [receivingBinId, setReceivingBinId] = useState(null);
  const [receivingBinCode, setReceivingBinCode] = useState('');
  const [showBinPicker, setShowBinPicker] = useState(false);
  const [binPickerValue, setBinPickerValue] = useState('');
  const [allowOverReceiving, setAllowOverReceiving] = useState(false);
  const [lineChoices, setLineChoices] = useState([]);
  const [stagingBins, setStagingBins] = useState([]);
  // Track qty field focus to suppress scan input auto-refocus
  const [qtyFocused, setQtyFocused] = useState(false);
  // Track items that have already shown over-receive warning (show only once per item)
  const [overReceiveWarned, setOverReceiveWarned] = useState(new Set());
  // Receipt IDs created in this session, by po_id: cancel takes one PO at a
  // time. A ref, so the cancel handler reads freshly-confirmed IDs right
  // after draining the batch queue.
  const sessionReceiptIdsRef = useRef({});
  const addReceiptIds = useCallback((ids) => {
    if (!ids || ids.length === 0) return;
    const poId = poRef.current.po_id;
    sessionReceiptIdsRef.current[poId] = [...(sessionReceiptIdsRef.current[poId] || []), ...ids];
  }, []);
  // A receipt the server has not answered for. See utils/receiveCommand.js.
  const [unconfirmed, setUnconfirmed] = useState(null);
  const [commands] = useState(() => createReceiveCommands({
    storage: AsyncStorage,
    getSlot: async () => `sentry_receive_command:${await getStoredApiUrl()}:${user?.user_id}`,
    post: (command) => client.post('/api/receiving/receive', command),
    newKey: uuid.v4,
    onUnconfirmed: setUnconfirmed,
  }));
  const submittingRef = useRef(false);
  // Modal state for replacing Alert.alert
  const [confirmModal, setConfirmModal] = useState({ visible: false, title: '', message: '', onConfirm: null, confirmText: 'OK', cancelText: 'Cancel' });

  useEffect(() => {
    AsyncStorage.getItem(MODE_KEY).then((saved) => {
      if (saved === 'turbo' || saved === 'standard') setMode(saved);
    }).catch(() => {});
    // Load over-receiving setting
    client.get('/api/admin/settings/allow_over_receiving')
      .then((resp) => {
        const val = resp.data?.value;
        setAllowOverReceiving(val === 'true' || val === true);
      })
      .catch(() => {});
    // Load staging bins for the bin picker
    client.get(`/api/admin/bins?warehouse_id=${warehouseId}`)
      .then((r) => {
        const bins = r.data?.bins || [];
        setStagingBins(bins.filter((b) => b.bin_type === 'Staging' || b.bin_type === 'PickableStaging'));
      })
      .catch(() => {});
    // Load default receiving bin from settings
    client.get('/api/admin/settings/default_receiving_bin')
      .then((resp) => {
        const binId = parseInt(resp.data?.value, 10);
        if (binId) {
          setReceivingBinId(binId);
          // Look up bin code via admin bins list
          client.get(`/api/admin/bins?warehouse_id=${warehouseId}`)
            .then((r) => {
              const bins = r.data?.bins || [];
              const match = bins.find((b) => b.id === binId);
              setReceivingBinCode(match?.bin_code || `Bin #${binId}`);
            })
            .catch(() => setReceivingBinCode(`Bin #${binId}`));
        }
      })
      .catch(() => {});
  }, []);

  // Settle a receipt left unanswered when the app or screen last closed.
  // New receipts queue behind it.
  useEffect(() => {
    commands.resume().then(async (command) => {
      if (!command) return;
      if (poRef.current) await refreshPO();
      const n = countUnits(command);
      setConfirmModal({
        visible: true,
        title: 'Earlier Receipt Recorded',
        message: `${n} unit${n !== 1 ? 's' : ''} left unconfirmed last time are now recorded. Do not receive them again.`,
        confirmText: 'OK',
        cancelText: 'Close',
        onConfirm: () => setConfirmModal((p) => ({ ...p, visible: false })),
      });
    }).catch((err) => {
      showError(`An earlier receipt was not saved: ${err.response?.data?.error || err.message}`);
    });
  }, []);

  // Auto-load PO if navigated from home screen scan
  useEffect(() => {
    const poNumber = route?.params?.po_number;
    if (poNumber) {
      handleScanPO(poNumber);
    }
  }, []);

  // Prevent hardware back button from exiting screen during active receiving
  useEffect(() => {
    const handler = BackHandler.addEventListener('hardwareBackPress', () => {
      if (phase === 'receiving') {
        return true; // consumed  -  prevent back-out during scan
      }
      return false;
    });
    return () => handler.remove();
  }, [phase]);

  const changeMode = (newMode) => {
    setMode(newMode);
    setShowModeMenu(false);
    AsyncStorage.setItem(MODE_KEY, newMode).catch(() => {});
  };

  // --- Phase 1: Scan POs to build queue ---

  const handleScanPO = async (barcode) => {
    // Duplicate check
    if (poQueue.find((p) => p.po_barcode === barcode || p.po_number === barcode)) {
      showError('Already scanned');
      return;
    }

    try {
      const resp = await client.get(`/api/receiving/po/${encodeURIComponent(barcode)}`);
      const poData = resp.data.purchase_order || resp.data.po || resp.data;
      const poLines = resp.data.lines || [];
      const newEntry = {
        po_id: poData.po_id,
        po_number: poData.po_number,
        po_barcode: poData.po_barcode || barcode,
        vendor_name: poData.vendor_name,
        line_count: poLines.length,
        total_units: poLines.reduce((sum, l) => sum + (l.quantity_ordered || 0), 0),
      };
      setPoQueue((prev) => [...prev, newEntry]);

      // If navigated with a PO param, auto-load it
      if (route?.params?.po_number === barcode) {
        // Load this PO directly
        try {
          setPo(poData);
          setLines(poLines);
          setLinePage(0);
          setActiveItem(null);
          setTurboStatus('');
          setCurrentPoIndex(0);
          setPhase('receiving');
          setPoQueue([newEntry]);
        } catch {
          // Fall through to normal queue flow
        }
      }
    } catch (err) {
      if (err.response?.status === 404) {
        showError('PO not found');
      } else {
        showError(err.response?.data?.error || 'Validation failed');
      }
    }
  };

  const removePO = (po_id) => {
    setPoQueue((prev) => prev.filter((p) => p.po_id !== po_id));
  };

  const handleLoadAll = async () => {
    if (poQueue.length === 0) return;
    await loadPO(0);
  };

  // --- Phase 2: Receiving ---

  const loadPO = async (index) => {
    const entry = poQueue[index];
    if (!entry) {
      setPhase('done');
      return;
    }

    try {
      const resp = await client.get(`/api/receiving/po/${encodeURIComponent(entry.po_barcode || entry.po_number)}`);
      const poData = resp.data.purchase_order || resp.data.po || resp.data;
      setPo(poData);
      setLines(resp.data.lines || []);
      setLinePage(0);
      setActiveItem(null);
      setTurboStatus('');
      resetReceives();
      setCurrentPoIndex(index);
      setPhase('receiving');
    } catch (err) {
      showError(err.response?.data?.error || 'Failed to load PO');
    }
  };

  const refreshPO = async () => {
    try {
      const current = poRef.current;
      const resp = await client.get(`/api/receiving/po/${encodeURIComponent(current.po_barcode || current.po_number)}`);
      const updatedLines = resp.data.lines || [];
      setLines(updatedLines);
      setPo(resp.data.purchase_order || resp.data.po || resp.data);
      return updatedLines;
    } catch {
      return lines;
    }
  };

  const poComplete = lines.length > 0 && lines.every((l) => l.quantity_received >= l.quantity_ordered);

  // Standard mode
  const handleScanItemStandard = (match) => {
    const remaining = match.quantity_ordered - match.quantity_received;
    if (remaining <= 0 && !allowOverReceiving) {
      showError(`${match.sku} already fully received (${match.quantity_received}/${match.quantity_ordered})`);
      return;
    }
    if (remaining <= 0 && allowOverReceiving) {
      if (!overReceiveWarned.has(match.item_id)) {
        setOverReceiveWarned((prev) => new Set(prev).add(match.item_id));
        setConfirmModal({
          visible: true,
          title: 'Item Fully Received',
          message: `${match.sku} is already fully received (${match.quantity_received}/${match.quantity_ordered}). Over-receive?`,
          confirmText: 'Continue',
          cancelText: 'Cancel',
          onConfirm: () => { setConfirmModal((p) => ({ ...p, visible: false })); setActiveItem(match); setQuantity('1'); },
        });
        return;
      }
      // Already warned  -  allow silently
      setActiveItem(match);
      setQuantity('1');
      return;
    }
    setActiveItem(match);
    setQuantity(String(remaining));
  };

  const doReceiveStandard = async (qty) => {
    if (submittingRef.current) return; // a second tap is not a second delivery
    submittingRef.current = true;
    try {
      const resp = await commands.submit({
        po_id: po.po_id,
        items: [{
          item_id: activeItem.item_id,
          po_line_id: activeItem.po_line_id,
          quantity: qty,
          bin_id: receivingBinId || activeItem.staging_bin_id || 1,
        }],
        warehouse_id: warehouseId,
      });

      // Track receipt IDs for cancel/undo
      if (resp.data?.receipt_ids) {
        addReceiptIds(resp.data.receipt_ids);
      }

      await refreshPO();
      setActiveItem(null);
      setQuantity('');
    } catch (err) {
      showError(err.response?.data?.error || err.message || 'Failed to receive');
    } finally {
      submittingRef.current = false;
    }
  };

  const handleConfirmStandard = async () => {
    if (!activeItem) return;
    const qty = parseInt(quantity, 10);
    if (!qty || qty <= 0) return;

    const totalAfterReceive = activeItem.quantity_received + qty;

    if (totalAfterReceive > activeItem.quantity_ordered) {
      if (!allowOverReceiving) {
        const remaining = activeItem.quantity_ordered - activeItem.quantity_received;
        showError(`Cannot receive more than ordered (${remaining > 0 ? remaining : 0} remaining)`);
        return;
      }
      // Show warning but allow  -  EVERY time
      const overAmount = totalAfterReceive - activeItem.quantity_ordered;
      setConfirmModal({
        visible: true,
        title: 'Over-Receiving',
        message: `You are receiving ${overAmount} more than expected. Continue?`,
        confirmText: 'Continue',
        cancelText: 'Cancel',
        onConfirm: () => { setConfirmModal((p) => ({ ...p, visible: false })); doReceiveStandard(qty); },
      });
      return;
    }

    await doReceiveStandard(qty);
  };

  // --- Turbo mode: optimistic scan + batched background submit ---
  // Each scan counts instantly and is buffered; batches flush in the
  // background, so the operator scans continuously (multiple/sec) instead
  // of waiting a full round-trip per scan.
  const submitBatch = useCallback(
    (items) => commands.submit({
      po_id: po.po_id,
      items,
      warehouse_id: warehouseId,
    }),
    [po, warehouseId]
  );

  const handleBatchConfirm = useCallback((items, resp) => {
    if (resp?.data?.receipt_ids) {
      addReceiptIds(resp.data.receipt_ids);
    }
    // Lines may already include a replayed receipt.
    if (resp?.data?.replayed) { refreshPO(); return; }
    // Fold the confirmed quantities into server-truth lines (no refetch).
    setLines((prev) => prev.map((l) => {
      const qty = items.reduce((s, it) => (lineKey(it) === lineKey(l) ? s + it.quantity : s), 0);
      return qty ? { ...l, quantity_received: l.quantity_received + qty } : l;
    }));
  }, []);

  const handleBatchError = useCallback(async (items, err) => {
    const n = items.reduce((s, it) => s + it.quantity, 0);
    showError(err.response?.data?.error || `Failed to save ${n} scan${n !== 1 ? 's' : ''}  -  re-scan them`);
    // The hook rolled back this batch's optimistic counts; refetch server
    // truth to reconcile.
    await refreshPO();
  }, [showError]);

  const {
    enqueue: enqueueReceive,
    getPending,
    pending: pendingByLine,
    pendingTotal,
    busy: syncing,
    drain: drainReceives,
    reset: resetReceives,
  } = useBatchedReceive({ submit: submitBatch, onConfirm: handleBatchConfirm, onError: handleBatchError });

  // Annotate + sort the lines once per data change (not per keystroke), then
  // page so only LINE_PAGE_SIZE rows mount regardless of PO size. Completed
  // lines sink, so remaining work stays on the first page.
  const orderedLines = useMemo(
    () => orderReceiveLines(lines, pendingByLine),
    [lines, pendingByLine]
  );
  const {
    pageItems: visibleLines,
    totalPages: lineTotalPages,
    safePage: lineSafePage,
  } = paginate(orderedLines, linePage, LINE_PAGE_SIZE);

  const processTurboScan = useCallback((match) => {
    const projected = match.quantity_received + getPending(lineKey(match)) + 1;
    if (projected > match.quantity_ordered && !allowOverReceiving) {
      showError('Cannot receive more than ordered');
      return;
    }
    const binId = receivingBinId || match.staging_bin_id || 1;
    enqueueReceive(lineKey(match), {
      item_id: match.item_id, po_line_id: match.po_line_id, bin_id: binId,
    });
    setTurboStatus(`${match.item_name}: ${projected} / ${match.quantity_ordered}`);
    if (projected >= match.quantity_ordered) {
      try { Vibration.vibrate(200); } catch {}
    }
  }, [allowOverReceiving, receivingBinId, enqueueReceive, getPending, showError]);

  const receiveLine = mode === 'turbo' ? processTurboScan : handleScanItemStandard;

  const handleScanItem = (barcode) => {
    const choices = receiveCandidates(lines, barcode, getPending);
    if (!choices.length) return showError('Item not on this PO');
    if (choices.length > 1) return setLineChoices(choices.map(lineKey));
    receiveLine(choices[0]);
  };

  // Moving on would hide a receipt that may or may not be in stock.
  const mustRetryFirst = () => {
    if (unconfirmed) showError('Retry the unconfirmed receipt first');
    return !!unconfirmed;
  };

  const handleNextPO = async () => {
    if (mustRetryFirst()) return;
    await drainReceives();
    loadPO(currentPoIndex + 1);
  };

  const handleSubmit = async () => {
    if (mustRetryFirst()) return;
    await drainReceives();
    setPhase('done');
  };

  const handleCancel = () => {
    if (mustRetryFirst()) return;
    setConfirmModal({
      visible: true,
      title: 'Cancel Receiving',
      message: 'Are you sure? Items received on this PO in this session will be reversed.',
      confirmText: 'Cancel',
      cancelText: 'Stay',
      onConfirm: async () => {
        setConfirmModal((p) => ({ ...p, visible: false }));
        // Flush buffered/in-flight scans first so every receipt has an id,
        // then reverse them all.
        await drainReceives();
        const poId = poRef.current?.po_id;
        const ids = sessionReceiptIdsRef.current[poId] || [];
        if (ids.length > 0) {
          try {
            await client.post('/api/receiving/cancel', {
              receipt_ids: ids,
              po_id: poId,
              warehouse_id: warehouseId,
            });
            delete sessionReceiptIdsRef.current[poId];
          } catch (err) {
            // Safe to repeat: a receipt is only ever reversed once.
            showError(err.response?.data?.error || 'Cancel was not confirmed. Try again.');
            await refreshPO();
            return;
          }
        }
        navigation.goBack();
      },
    });
  };

  const resetAll = () => {
    setPhase('scan_pos');
    setPoQueue([]);
    setPo(null);
    setLines([]);
    setLinePage(0);
    setActiveItem(null);
    setCurrentPoIndex(0);
    setTurboStatus('');
    resetReceives();
    sessionReceiptIdsRef.current = {};
  };

  const handleExit = async () => {
    if (unconfirmed) {
      setConfirmModal({
        visible: true,
        title: 'Receipt Not Confirmed',
        message: 'It is saved on this device and will be checked when you next open Receive. Scans made after it are not saved.',
        confirmText: 'Leave',
        cancelText: 'Stay',
        onConfirm: () => navigation.goBack(),
      });
      return;
    }
    if (phase === 'receiving') await drainReceives();
    navigation.goBack();
  };

  // --- Render ---

  return (
    <View style={screenStyles.screen}>
      <ScreenHeader
        title="RECEIVE"
        onBack={handleExit}
        right={
          phase === 'scan_pos' && poQueue.length > 0 ? (
            <View style={styles.badge}>
              <Text style={styles.badgeText}>{poQueue.length}</Text>
            </View>
          ) : phase === 'receiving' ? (
            <TouchableOpacity style={screenStyles.menuBtn} onPress={() => setShowModeMenu(true)}>
              <Text style={screenStyles.menuIcon}>{'\u22ee'}</Text>
            </TouchableOpacity>
          ) : undefined
        }
      />

      {unconfirmed && (
        <View style={styles.unconfirmedCard}>
          <Text style={styles.unconfirmedText}>
            {countUnits(unconfirmed.command)} received, not confirmed
          </Text>
          <Text style={styles.poDetail}>
            The server did not answer. Do not scan them again. Retry cannot count them twice.
          </Text>
          <TouchableOpacity
            style={[buttonStyles.buttonPrimary, { width: '100%', marginTop: 8 }, unconfirmed.sending && buttonStyles.buttonDisabled]}
            onPress={commands.retry}
            disabled={unconfirmed.sending}
          >
            <Text style={buttonStyles.buttonPrimaryText}>{unconfirmed.sending ? 'CHECKING...' : 'RETRY'}</Text>
          </TouchableOpacity>
        </View>
      )}

      {/* Phase 1: Scan POs */}
      {phase === 'scan_pos' && (
        <>
          <View style={screenStyles.content}>
            <View style={{ padding: 16, paddingBottom: 0 }}>
              <ScanInput placeholder="SCAN PO" onScan={handleScanPO} disabled={scanDisabled || !!unconfirmed} />
            </View>

            <View style={{ flex: 1, paddingHorizontal: 16 }}>
              <PagedList
                items={poQueue}
                pageSize={20}
                renderItem={(entry) => (
                  <View style={[listStyles.row, { padding: 14 }]}>
                    <View style={{ flex: 1 }}>
                      <Text style={styles.poNumber}>{entry.po_number}</Text>
                      <Text style={styles.poDetail}>
                        {entry.vendor_name} {'\u00b7'} {entry.line_count} item{entry.line_count !== 1 ? 's' : ''} {'\u00b7'} {entry.total_units} unit{entry.total_units !== 1 ? 's' : ''}
                      </Text>
                    </View>
                    <TouchableOpacity
                      style={listStyles.removeBtn}
                      onPress={() => removePO(entry.po_id)}
                    >
                      <Text style={listStyles.removeText}>X</Text>
                    </TouchableOpacity>
                  </View>
                )}
              />
            </View>

            <View style={screenStyles.bottomBar}>
              <TouchableOpacity
                style={[buttonStyles.buttonPrimary, { flex: 1 }, poQueue.length === 0 && buttonStyles.buttonDisabled]}
                onPress={handleLoadAll}
                disabled={poQueue.length === 0}
              >
                <Text style={buttonStyles.buttonPrimaryText}>LOAD ALL POs</Text>
              </TouchableOpacity>
            </View>
          </View>
        </>
      )}

      {/* Phase 2: Receiving */}
      {phase === 'receiving' && (
        <>
          <ScrollView style={screenStyles.content} contentContainerStyle={screenStyles.contentInner} keyboardShouldPersistTaps="handled">
            <View style={styles.poHeader}>
              <View style={styles.poHeaderRow}>
                <Text style={styles.poHeaderNumber}>{po.po_number}</Text>
                <Text style={styles.poProgress}>{currentPoIndex + 1} / {poQueue.length}</Text>
              </View>
              <View style={styles.poMeta}>
                <Text style={styles.poVendor}>{po.vendor_name}</Text>
                <View style={[styles.modeBadge, mode === 'turbo' && styles.modeBadgeTurbo]}>
                  <Text style={styles.modeBadgeText}>{mode === 'turbo' ? 'TURBO' : 'STANDARD'}</Text>
                </View>
              </View>
              {receivingBinCode ? (
                <Text style={{ fontFamily: fonts.mono, fontSize: 11, color: colors.textMuted, marginTop: 4 }}>
                  {'\u2192'} {receivingBinCode}
                </Text>
              ) : null}
            </View>

            {poComplete ? (
              <View style={styles.poCompleteCard}>
                <Text style={styles.poCompleteText}>PO Complete</Text>
                <Text style={styles.poCompleteDetail}>{po.po_number} - all items received</Text>
                {currentPoIndex < poQueue.length - 1 && (
                  <TouchableOpacity style={[buttonStyles.buttonPrimary, { width: '100%' }]} onPress={handleNextPO}>
                    <Text style={buttonStyles.buttonPrimaryText}>NEXT PO</Text>
                  </TouchableOpacity>
                )}
              </View>
            ) : (
              <>
                <ScanInput
                  placeholder="SCAN ITEM"
                  onScan={handleScanItem}
                  disabled={scanDisabled || lineChoices.length > 0 || !!unconfirmed || (mode === 'standard' && !!activeItem)}
                  suppressRefocus={qtyFocused}
                />

                {mode === 'turbo' && (turboStatus !== '' || pendingTotal > 0) && (
                  <View style={styles.turboCard}>
                    {turboStatus !== '' && <Text style={styles.turboText}>{turboStatus}</Text>}
                    {pendingTotal > 0 && (
                      <Text style={styles.turboPending}>{'↻'} syncing {pendingTotal}...</Text>
                    )}
                  </View>
                )}

                {mode === 'standard' && activeItem && (
                  <View style={styles.receiveCard}>
                    <Text style={listStyles.sku}>{activeItem.sku}</Text>
                    <Text style={[listStyles.itemName, { fontSize: 13 }]}>{activeItem.item_name}</Text>
                    <Text style={styles.expectedText}>
                      Expected: {activeItem.quantity_ordered} | Received: {activeItem.quantity_received}
                    </Text>
                    <View style={styles.qtyRow}>
                      <Text style={listStyles.label}>QUANTITY</Text>
                      <TextInput
                        style={listStyles.qtyInput}
                        value={quantity}
                        onChangeText={setQuantity}
                        keyboardType="number-pad"
                        placeholderTextColor={colors.textPlaceholder}
                        onFocus={() => setQtyFocused(true)}
                        onBlur={() => setQtyFocused(false)}
                      />
                    </View>
                    <TouchableOpacity style={[buttonStyles.buttonPrimary, { width: '100%' }]} onPress={handleConfirmStandard}>
                      <Text style={buttonStyles.buttonPrimaryText}>RECEIVE</Text>
                    </TouchableOpacity>
                  </View>
                )}

                {visibleLines.map(({ line, received, done, hasPending }) => (
                  <View key={line.po_line_id || line.item_id} style={[listStyles.row, done && styles.lineRowDone]}>
                    <View style={{ flex: 1 }}>
                      <Text style={[listStyles.sku, done ? styles.textDone : styles.textPending]}>{line.sku}</Text>
                      <Text style={[listStyles.itemName, { fontSize: 13 }]}>{line.item_name}</Text>
                    </View>
                    <Text style={[styles.lineQty, done ? styles.textDone : styles.textPending, hasPending && styles.lineQtyPending]}>
                      {received}/{line.quantity_ordered}
                    </Text>
                  </View>
                ))}

                {lineTotalPages > 1 && (
                  <View style={styles.linePager}>
                    <TouchableOpacity
                      style={styles.linePageBtn}
                      onPress={() => setLinePage((p) => Math.max(0, p - 1))}
                      disabled={lineSafePage === 0}
                    >
                      <Text style={[styles.linePageArrow, lineSafePage === 0 && styles.linePageArrowDisabled]}>{'<'}</Text>
                    </TouchableOpacity>
                    <Text style={styles.linePageText}>Page {lineSafePage + 1} of {lineTotalPages}</Text>
                    <TouchableOpacity
                      style={styles.linePageBtn}
                      onPress={() => setLinePage((p) => Math.min(lineTotalPages - 1, p + 1))}
                      disabled={lineSafePage >= lineTotalPages - 1}
                    >
                      <Text style={[styles.linePageArrow, lineSafePage >= lineTotalPages - 1 && styles.linePageArrowDisabled]}>{'>'}</Text>
                    </TouchableOpacity>
                  </View>
                )}
              </>
            )}
          </ScrollView>

          <View style={screenStyles.bottomBar}>
            <TouchableOpacity style={[buttonStyles.buttonPrimary, { flex: 1 }]} onPress={handleSubmit}>
              <Text style={buttonStyles.buttonPrimaryText}>SUBMIT</Text>
            </TouchableOpacity>
            <TouchableOpacity style={[buttonStyles.buttonSecondary, { flex: 1 }]} onPress={handleCancel}>
              <Text style={buttonStyles.buttonSecondaryText}>CANCEL</Text>
            </TouchableOpacity>
          </View>
        </>
      )}

      {/* Phase 3: Done */}
      {phase === 'done' && (
        <View style={doneStyles.section}>
          <Text style={doneStyles.check}>{'\u2713'}</Text>
          <Text style={doneStyles.title}>Receiving Complete</Text>
          <Text style={doneStyles.detail}>
            {poQueue.length} PO{poQueue.length !== 1 ? 's' : ''} processed
          </Text>
          <TouchableOpacity style={[buttonStyles.buttonPrimary, { width: '100%' }]} onPress={resetAll}>
            <Text style={buttonStyles.buttonPrimaryText}>RECEIVE MORE</Text>
          </TouchableOpacity>
          <TouchableOpacity style={[buttonStyles.buttonSecondary, { marginTop: 8, width: '100%' }]} onPress={() => navigation.goBack()}>
            <Text style={buttonStyles.buttonSecondaryText}>DONE</Text>
          </TouchableOpacity>
        </View>
      )}

      <Modal visible={lineChoices.length > 0 && !unconfirmed} transparent
        onRequestClose={() => setLineChoices([])}>
        <View style={styles.confirmOverlay}>
          <View style={[styles.confirmCard, { maxHeight: '80%' }]}>
            <Text style={styles.confirmTitle}>Choose PO line</Text>
            <ScrollView>
              {lines.filter((line) => lineChoices.includes(lineKey(line))).map((line) => (
                <TouchableOpacity key={lineKey(line)} style={listStyles.row}
                  onPress={() => {
                    setLineChoices([]);
                    receiveLine(line);
                  }}>
                  <Text style={styles.confirmMessage}>
                    {line.sku} · Line {line.line_number ?? line.po_line_id} · ID {line.po_line_id} · {line.quantity_received + getPending(lineKey(line))}/{line.quantity_ordered}
                  </Text>
                </TouchableOpacity>
              ))}
            </ScrollView>
            <TouchableOpacity style={styles.confirmButton} onPress={() => setLineChoices([])}>
              <Text style={styles.confirmButtonText}>DISMISS</Text>
            </TouchableOpacity>
          </View>
        </View>
      </Modal>

      {/* Mode selector modal */}
      <ModeSelector
        visible={showModeMenu}
        onClose={() => setShowModeMenu(false)}
        title="RECEIVE MODE"
        mode={mode}
        onChangeMode={changeMode}
        standardDesc="Scan item, enter qty, confirm"
        turboDesc="Each scan = 1 unit received"
      >
        <View style={{ height: 1, backgroundColor: colors.cardBorder, marginVertical: 8 }} />
        <Text style={styles.modeTitle}>RECEIVING BIN</Text>
        <TouchableOpacity
          style={styles.modeOption}
          onPress={() => { setShowModeMenu(false); setBinPickerValue(''); setShowBinPicker(true); }}
        >
          <Text style={styles.modeOptionLabel}>{receivingBinCode || 'Not Set'}</Text>
          <Text style={styles.modeOptionDesc}>Tap to change destination bin</Text>
        </TouchableOpacity>
      </ModeSelector>

      {/* Bin picker modal */}
      <Modal visible={showBinPicker} transparent animationType="fade">
        <View style={styles.modeOverlay}>
          <View style={[styles.modeCard, { maxHeight: '70%' }]}>
            <Text style={styles.modeTitle}>CHANGE RECEIVING BIN</Text>
            <Text style={{ fontSize: 12, color: colors.textMuted, marginBottom: 12 }}>
              Scan or select a staging bin
            </Text>
            <ScanInput
              placeholder="SCAN BIN"
              onScan={async (barcode) => {
                try {
                  const resp = await client.get(`/api/lookup/bin/${encodeURIComponent(barcode)}`);
                  const bin = resp.data?.bin;
                  if (bin && (bin.bin_type === 'Staging' || bin.bin_type === 'PickableStaging')) {
                    setReceivingBinId(bin.bin_id);
                    setReceivingBinCode(bin.bin_code);
                    setShowBinPicker(false);
                  } else if (bin) {
                    showError(`${bin.bin_code} is ${bin.bin_type}  -  must be Staging or PickableStaging`);
                  } else {
                    showError('Bin not found');
                  }
                } catch {
                  showError('Bin not found');
                }
              }}
              disabled={false}
            />
            {stagingBins.length > 0 && (
              <ScrollView style={{ maxHeight: 180, marginTop: 8 }}>
                {stagingBins.map((bin) => (
                  <TouchableOpacity
                    key={bin.bin_id}
                    style={[listStyles.row, { padding: 10, marginBottom: 4 }, bin.bin_id === receivingBinId && { borderColor: colors.accentRed }]}
                    onPress={() => {
                      setReceivingBinId(bin.bin_id);
                      setReceivingBinCode(bin.bin_code);
                      setShowBinPicker(false);
                    }}
                  >
                    <Text style={{ fontFamily: fonts.mono, fontSize: 13, fontWeight: '700', color: colors.textPrimary }}>{bin.bin_code}</Text>
                    <Text style={{ fontFamily: fonts.mono, fontSize: 11, color: colors.textMuted, marginLeft: 8 }}>{bin.bin_type}</Text>
                  </TouchableOpacity>
                ))}
              </ScrollView>
            )}
            <TouchableOpacity
              style={[buttonStyles.buttonSecondary, { marginTop: 8 }]}
              onPress={() => setShowBinPicker(false)}
            >
              <Text style={buttonStyles.buttonSecondaryText}>CANCEL</Text>
            </TouchableOpacity>
          </View>
        </View>
      </Modal>

      {/* Confirm modal (replaces Alert.alert) */}
      <Modal visible={confirmModal.visible} transparent animationType="fade">
        <Pressable style={styles.confirmOverlay} onPress={() => setConfirmModal((p) => ({ ...p, visible: false }))}>
          <Pressable style={styles.confirmCard} onPress={() => {}}>
            <Text style={styles.confirmTitle}>{confirmModal.title}</Text>
            <Text style={styles.confirmMessage}>{confirmModal.message}</Text>
            <View style={{ flexDirection: 'row', gap: 8, marginTop: 16 }}>
              <TouchableOpacity
                style={[styles.confirmButton, { flex: 1 }]}
                onPress={confirmModal.onConfirm}
              >
                <Text style={styles.confirmButtonText}>{confirmModal.confirmText}</Text>
              </TouchableOpacity>
              <TouchableOpacity
                style={[styles.confirmButton, { flex: 1, backgroundColor: colors.cardBorder }]}
                onPress={() => setConfirmModal((p) => ({ ...p, visible: false }))}
              >
                <Text style={[styles.confirmButtonText, { color: colors.textPrimary }]}>{confirmModal.cancelText}</Text>
              </TouchableOpacity>
            </View>
          </Pressable>
        </Pressable>
      </Modal>

      <ErrorPopup
        visible={!!error}
        message={error}
        onDismiss={clearError}
      />
    </View>
  );
}

const styles = StyleSheet.create({
  badge: {
    backgroundColor: colors.accentRed, borderRadius: 10,
    paddingHorizontal: 8, paddingVertical: 2, minWidth: 24, alignItems: 'center',
  },
  badgeText: { color: '#FFFFFF', fontFamily: fonts.mono, fontSize: 12, fontWeight: '700' },

  // Phase 1: PO queue
  poNumber: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '700', color: colors.textPrimary },
  poDetail: { fontSize: 12, color: colors.textMuted, marginTop: 2 },

  // Phase 2: Receiving
  poHeader: { marginBottom: 10 },
  poHeaderRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  poHeaderNumber: { fontFamily: fonts.mono, fontSize: 18, fontWeight: '700', color: colors.textPrimary },
  poProgress: { fontFamily: fonts.mono, fontSize: 12, color: colors.textMuted },
  poMeta: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginTop: 2 },
  poVendor: { fontSize: 13, color: colors.textMuted },
  modeBadge: {
    backgroundColor: colors.cardBorder, borderRadius: radii.badge,
    paddingHorizontal: 8, paddingVertical: 2,
  },
  modeBadgeTurbo: { backgroundColor: colors.accentRed },
  modeBadgeText: { fontFamily: fonts.mono, fontSize: 10, fontWeight: '700', color: colors.cream, letterSpacing: 0.5 },
  turboCard: {
    backgroundColor: '#f0f9f0', borderWidth: 1, borderColor: colors.success, borderRadius: radii.card,
    padding: 12, marginBottom: 16, alignItems: 'center',
  },
  turboText: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '600', color: colors.success },
  turboPending: { fontFamily: fonts.mono, fontSize: 11, color: colors.textMuted, marginTop: 4 },
  unconfirmedCard: {
    borderWidth: 1.5, borderColor: colors.copper, borderRadius: radii.card,
    padding: 12, margin: 16, marginBottom: 0,
  },
  unconfirmedText: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '700', color: colors.copper },
  receiveCard: {
    borderWidth: 1.5, borderColor: colors.accentRed, borderRadius: radii.card,
    padding: 12, marginBottom: 10,
  },
  expectedText: { fontFamily: fonts.mono, fontSize: 12, color: colors.textMuted, marginTop: 6 },
  qtyRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginVertical: 12 },
  lineQty: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '700', color: colors.textPrimary },
  lineQtyPending: { color: colors.copper },
  lineRowDone: { borderColor: colors.success },
  textDone: { color: colors.success },
  textPending: { color: colors.accentRed },
  linePager: {
    flexDirection: 'row', alignItems: 'center', justifyContent: 'center',
    paddingVertical: 12, gap: 16,
  },
  linePageBtn: {
    padding: 8, minWidth: 48, minHeight: 48, alignItems: 'center', justifyContent: 'center',
  },
  linePageArrow: { fontFamily: fonts.mono, fontSize: 18, fontWeight: '700', color: colors.textPrimary },
  linePageArrowDisabled: { color: colors.border },
  linePageText: { fontFamily: fonts.mono, fontSize: 13, color: colors.textMuted },

  // PO complete within receiving phase
  poCompleteCard: { alignItems: 'center', paddingVertical: 24 },
  poCompleteText: { fontFamily: fonts.mono, fontSize: 20, fontWeight: '700', color: colors.success, marginBottom: 4 },
  poCompleteDetail: { fontFamily: fonts.mono, fontSize: 13, color: colors.textMuted, marginBottom: 24 },

  // Mode selector
  modeOverlay: {
    flex: 1, backgroundColor: colors.overlay,
    justifyContent: 'flex-start', alignItems: 'flex-end',
    paddingTop: 100, paddingRight: 16,
  },
  modeCard: {
    backgroundColor: colors.background, borderRadius: radii.card, padding: 16, minWidth: 220,
    borderWidth: 1, borderColor: colors.cardBorder,
  },
  modeTitle: { fontFamily: fonts.mono, fontSize: 12, fontWeight: '700', color: colors.textMuted, letterSpacing: 0.5, marginBottom: 12 },
  modeOption: {
    padding: 12, borderRadius: radii.badge, borderWidth: 1, borderColor: colors.cardBorder, marginBottom: 8,
  },
  modeOptionLabel: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '700', color: colors.textPrimary },
  modeOptionDesc: { fontSize: 12, color: colors.textMuted, marginTop: 2 },
  // Confirm modal
  confirmOverlay: {
    flex: 1, backgroundColor: colors.overlay,
    justifyContent: 'center', alignItems: 'center', padding: 24,
  },
  confirmCard: {
    backgroundColor: colors.background, borderRadius: radii.card, padding: 20,
    width: '90%', maxWidth: 340, borderWidth: 1, borderColor: colors.cardBorder,
  },
  confirmTitle: { fontFamily: fonts.mono, fontSize: 16, fontWeight: '700', color: colors.textPrimary, marginBottom: 8 },
  confirmMessage: { fontFamily: fonts.mono, fontSize: 13, color: colors.textMuted, lineHeight: 20 },
  confirmButton: {
    backgroundColor: colors.accentRed, borderRadius: radii.button,
    paddingVertical: 12, alignItems: 'center',
  },
  confirmButtonText: { fontFamily: fonts.mono, fontSize: 13, fontWeight: '700', color: colors.cream, letterSpacing: 0.5 },
});
