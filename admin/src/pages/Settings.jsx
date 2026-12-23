import { useState, useEffect } from 'react';
import { api } from '../api.js';
import { useWarehouse } from '../warehouse.jsx';
import PageHeader from '../components/PageHeader.jsx';
import Modal from '../components/Modal.jsx';
import { useDirtyFormGuard } from '../hooks/useDirtyFormGuard.js';

export default function Settings() {
  const { warehouseId } = useWarehouse();
  const [warehouse, setWarehouse] = useState(null);
  const [whForm, setWhForm] = useState({});
  const [editingWh, setEditingWh] = useState(false);
  const [showPO, setShowPO] = useState(false);
  const [showSO, setShowSO] = useState(false);
  const [poForm, setPoForm] = useState({ po_number: '', vendor_name: '', vendor_address: '', warehouse_id: null, lines: [{ sku: '', quantity_ordered: '' }] });
  const [soForm, setSoForm] = useState({ order_number: '', customer_name: '', address_line_1: '', address_line_2: '', city: '', state: '', zip: '', phone: '', warehouse_id: null, lines: [{ sku: '', quantity_ordered: '' }] });
  const [itemsBySku, setItemsBySku] = useState(new Map());
  const [itemsLoaded, setItemsLoaded] = useState(false);
  const [formError, setFormError] = useState('');
  const [formSuccess, setFormSuccess] = useState('');

  // Settings with save button
  const [savedSettings, setSavedSettings] = useState({});
  const [draftSettings, setDraftSettings] = useState({});
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [settingsError, setSettingsError] = useState('');
  const [settingsSuccess, setSettingsSuccess] = useState('');
  const [receivingBins, setReceivingBins] = useState([]);
  const [overReceiving, setOverReceiving] = useState({ conflict: false, hasLegacy: false });

  const hasUnsavedChanges = JSON.stringify(savedSettings) !== JSON.stringify(draftSettings);

  // v1.4.2 #100: browser-level warning only. Hook owns the
  // beforeunload listener. Intra-SPA sidebar clicks are NOT guarded;
  // deferred to v1.5 along with the rest of the design question.
  useDirtyFormGuard(hasUnsavedChanges);

  useEffect(() => {
    if (!warehouseId) return;
    api.get(`/admin/warehouses/${warehouseId}`).then(async (res) => {
      if (res?.ok) {
        const data = await res.json();
        setWarehouse(data);
        setWhForm(data);
      }
    });

    // Load all settings
    Promise.all([
      api.get('/admin/settings/count_show_expected'),
      api.get('/admin/settings/require_packing_before_shipping'),
      api.get('/admin/settings/allow_over_receiving'),
      api.get('/admin/settings/default_receiving_bin'),
      api.get('/admin/settings/require_count_approval_separation'),
      api.get('/admin/settings/picking_ticket_company_name'),
      api.get('/admin/settings/picking_ticket_company_address'),
      api.get('/admin/settings/picking_ticket_logo_url'),
      api.get('/admin/settings/picking_ticket_returns_text'),
      api.get('/admin/settings/pos_activity_enabled'),
      api.get('/admin/settings/fraud_review_billing_shipping'),
      api.get('/admin/settings/dashboard_bubble_origins'),
    ]).then(async (responses) => {
      const initial = {};
      const overPolicy = { conflict: false, hasLegacy: false };
      for (const res of responses) {
        if (res?.ok) {
          const data = await res.json();
          initial[data.key] = data.value;
          if (data.key === 'allow_over_receiving') {
            overPolicy.conflict = data.conflict === true;
            overPolicy.hasLegacy = data.legacy_value != null;
          }
        }
      }
      // Set defaults for missing settings
      if (!('count_show_expected' in initial)) initial.count_show_expected = 'true';
      if (!('require_packing_before_shipping' in initial)) initial.require_packing_before_shipping = 'true';
      // Over-receiving stays off unless the server says otherwise. A conflict
      // has no saved choice, so picking either value counts as a change.
      if (!('allow_over_receiving' in initial)) initial.allow_over_receiving = 'false';
      if (overPolicy.conflict) initial.allow_over_receiving = '';
      setOverReceiving(overPolicy);
      if (!('default_receiving_bin' in initial)) initial.default_receiving_bin = '';
      if (!('require_count_approval_separation' in initial)) initial.require_count_approval_separation = 'false';
      // Picking-ticket / packing-slip branding. All default to empty so a
      // fresh install prints a clean, unbranded slip until an operator
      // fills these in.
      if (!('picking_ticket_company_name' in initial)) initial.picking_ticket_company_name = '';
      if (!('picking_ticket_company_address' in initial)) initial.picking_ticket_company_address = '';
      if (!('picking_ticket_logo_url' in initial)) initial.picking_ticket_logo_url = '';
      if (!('picking_ticket_returns_text' in initial)) initial.picking_ticket_returns_text = '';
      // POS Activity tab is hidden by default; deployments using the POS
      // checkout surface opt in. Sidebar reads the same key to gate the nav.
      if (!('pos_activity_enabled' in initial)) initial.pos_activity_enabled = 'false';
      // Billing != shipping fraud heuristic is opt-in: off by default so
      // a fresh install never parks orders in FRAUD_REVIEW automatically.
      if (!('fraud_review_billing_shipping' in initial)) initial.fraud_review_billing_shipping = 'false';
      // Marketplace Health bubble set: a JSON array of {origin, label}. Empty
      // by default so the dashboard surfaces no channels until an operator
      // adds them; the dashboard endpoint reads the same key.
      if (!('dashboard_bubble_origins' in initial)) initial.dashboard_bubble_origins = '[]';
      setSavedSettings({ ...initial });
      setDraftSettings({ ...initial });
    });

    api.get(`/admin/bins?warehouse_id=${warehouseId}&bin_type=Staging`).then(async (res) => {
      if (res?.ok) {
        const data = await res.json();
        setReceivingBins(data.bins || []);
      }
    }).catch(() => {
      api.get(`/admin/bins?warehouse_id=${warehouseId}`).then(async (res) => {
        if (res?.ok) {
          const data = await res.json();
          setReceivingBins((data.bins || []).filter((b) => b.bin_type === 'Staging'));
        }
      }).catch(() => {});
    });
  }, [warehouseId]);

  function updateDraft(key, value) {
    setDraftSettings((prev) => ({ ...prev, [key]: value }));
    setSettingsSuccess('');
  }

  // Marketplace Health bubble set is stored as a JSON string in
  // draftSettings.dashboard_bubble_origins; parse / mutate / re-serialize
  // around the flat string the settings store keeps.
  function bubbleRows() {
    try {
      const parsed = JSON.parse(draftSettings.dashboard_bubble_origins || '[]');
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }

  function setBubbleRows(rows) {
    updateDraft('dashboard_bubble_origins', JSON.stringify(rows));
  }

  function updateBubble(i, field, value) {
    const rows = bubbleRows();
    rows[i] = { ...rows[i], [field]: value };
    setBubbleRows(rows);
  }

  function addBubble() {
    setBubbleRows([...bubbleRows(), { origin: '', label: '' }]);
  }

  function removeBubble(i) {
    const rows = bubbleRows();
    rows.splice(i, 1);
    setBubbleRows(rows);
  }

  async function saveSettings() {
    setSettingsSaving(true);
    setSettingsError('');
    setSettingsSuccess('');
    const { allow_over_receiving: overValue, ...settings } = draftSettings;
    // Save over-receiving only when it was changed here, so saving another
    // setting cannot turn a default or a conflict into a stored choice.
    const overChanged = overValue !== savedSettings.allow_over_receiving;
    if (overChanged) {
      settings.allow_over_receiving = overValue;
      // Keep the older key in step, or the two would conflict.
      if (overReceiving.hasLegacy) settings.allow_over_receipt = overValue;
    }
    const res = await api.put('/admin/settings', { settings });
    if (res?.ok) {
      setSavedSettings({ ...draftSettings });
      if (overChanged) setOverReceiving((prev) => ({ ...prev, conflict: false }));
      setSettingsSuccess('Settings saved');
    } else {
      const data = await res?.json();
      setSettingsError(data?.error || 'Failed to save settings');
    }
    setSettingsSaving(false);
  }

  async function saveWarehouse() {
    const res = await api.put(`/admin/warehouses/${warehouseId}`, { warehouse_name: whForm.warehouse_name, address: whForm.address });
    if (res?.ok) {
      setWarehouse(await res.json());
      setEditingWh(false);
    }
  }

  // v1.4.2 #93: cache SKU -> item_id lookup so the PO/SO manual-entry
  // lines can accept an SKU (what operators memorize) instead of a
  // raw item_id (a database autoincrement). Loaded lazily when either
  // modal opens so Settings' first paint does not fetch /admin/items.
  //
  // The cache holds the first 1000 active items for instant typeahead
  // and autocomplete; catalogues larger than 1000 fall back to a
  // per-SKU server lookup in resolveSku so a less-common SKU at line
  // submit time still resolves correctly instead of silently failing.
  async function ensureItemsLoaded() {
    if (itemsLoaded) return;
    const res = await api.get('/admin/items?per_page=1000&active=true', { silentPermissionDenied: true });
    if (res?.ok) {
      const data = await res.json();
      const map = new Map();
      for (const it of data.items || []) {
        if (it.sku) map.set(String(it.sku).trim().toLowerCase(), it.item_id);
      }
      setItemsBySku(map);
      setItemsLoaded(true);
    }
  }

  async function resolveSku(sku) {
    const key = String(sku || '').trim().toLowerCase();
    if (!key) return null;
    if (itemsBySku.has(key)) return itemsBySku.get(key);
    // Cache miss: catalogue > 1000 items or the SKU is brand new. A
    // narrow server-side query backs the cache so submit does not
    // depend on the pre-loaded slice.
    const res = await api.get(`/admin/items?q=${encodeURIComponent(sku)}&per_page=10&active=true`);
    if (!res?.ok) return null;
    const data = await res.json();
    const match = (data.items || []).find(
      (i) => String(i.sku || '').trim().toLowerCase() === key,
    );
    return match ? match.item_id : null;
  }

  function openPoModal() {
    setShowPO(true);
    setFormError('');
    ensureItemsLoaded();
  }

  function openSoModal() {
    setShowSO(true);
    setFormError('');
    ensureItemsLoaded();
  }

  // v1.4.2 #92: reset modal state on every Cancel/close. Without this,
  // a second "Create PO" click reopens the modal with stale fields
  // from the previous attempt -- either data that was already
  // submitted or a half-filled form the user abandoned.
  function closePoModal() {
    setShowPO(false);
    setPoForm({ po_number: '', vendor_name: '', vendor_address: '', warehouse_id: warehouseId, lines: [{ sku: '', quantity_ordered: '' }] });
    setFormError('');
  }

  function closeSoModal() {
    setShowSO(false);
    setSoForm({ order_number: '', customer_name: '', address_line_1: '', address_line_2: '', city: '', state: '', zip: '', phone: '', warehouse_id: warehouseId, lines: [{ sku: '', quantity_ordered: '' }] });
    setFormError('');
  }

  // PO lines
  function addPOLine() { setPoForm({ ...poForm, lines: [...poForm.lines, { sku: '', quantity_ordered: '' }] }); }
  function updatePOLine(i, key, val) {
    const lines = [...poForm.lines];
    lines[i] = { ...lines[i], [key]: val };
    setPoForm({ ...poForm, lines });
  }

  async function createPO() {
    setFormError(''); setFormSuccess('');
    const entries = poForm.lines.filter((x) => x.sku);
    // Resolve all SKUs in parallel so a multi-line PO does not pay
    // a round-trip per line when the cache misses.
    const ids = await Promise.all(entries.map((l) => resolveSku(l.sku)));
    const resolved = [];
    for (let i = 0; i < entries.length; i++) {
      const itemId = ids[i];
      if (!itemId) {
        setFormError(`Unknown SKU: ${entries[i].sku}`);
        return;
      }
      resolved.push({ item_id: itemId, quantity_ordered: Number(entries[i].quantity_ordered) });
    }
    const body = {
      po_number: poForm.po_number,
      warehouse_id: poForm.warehouse_id || warehouseId,
      vendor_name: poForm.vendor_name || null,
      notes: poForm.vendor_address ? `Vendor address: ${poForm.vendor_address}` : null,
      lines: resolved,
    };
    const res = await api.post('/admin/purchase-orders', body);
    if (res?.ok) {
      setFormSuccess('PO created');
      setShowPO(false);
      setPoForm({ po_number: '', vendor_name: '', vendor_address: '', warehouse_id: warehouseId, lines: [{ sku: '', quantity_ordered: '' }] });
    } else {
      const data = await res?.json();
      setFormError(data?.error || 'Failed to create PO');
    }
  }

  // SO lines
  function addSOLine() { setSoForm({ ...soForm, lines: [...soForm.lines, { sku: '', quantity_ordered: '' }] }); }
  function updateSOLine(i, key, val) {
    const lines = [...soForm.lines];
    lines[i] = { ...lines[i], [key]: val };
    setSoForm({ ...soForm, lines });
  }

  async function createSO() {
    setFormError(''); setFormSuccess('');
    const shipAddress = [soForm.address_line_1, soForm.address_line_2, soForm.city, soForm.state, soForm.zip].filter(Boolean).join(', ');
    const entries = soForm.lines.filter((x) => x.sku);
    const ids = await Promise.all(entries.map((l) => resolveSku(l.sku)));
    const resolved = [];
    for (let i = 0; i < entries.length; i++) {
      const itemId = ids[i];
      if (!itemId) {
        setFormError(`Unknown SKU: ${entries[i].sku}`);
        return;
      }
      resolved.push({ item_id: itemId, quantity_ordered: Number(entries[i].quantity_ordered) });
    }
    const body = {
      so_number: soForm.order_number,
      customer_name: soForm.customer_name || null,
      customer_phone: soForm.phone || null,
      customer_address: shipAddress || null,
      ship_address: shipAddress || null,
      warehouse_id: soForm.warehouse_id || warehouseId,
      lines: resolved,
    };
    const res = await api.post('/admin/sales-orders', body);
    if (res?.ok) {
      setFormSuccess('SO created');
      setShowSO(false);
      setSoForm({ order_number: '', customer_name: '', address_line_1: '', address_line_2: '', city: '', state: '', zip: '', phone: '', warehouse_id: warehouseId, lines: [{ sku: '', quantity_ordered: '' }] });
    } else {
      const data = await res?.json();
      setFormError(data?.error || 'Failed to create SO');
    }
  }

  const toBool = (v) => v !== 'false' && v !== false;

  return (
    <div>
      {/* v1.4.2 #93: shared SKU datalist for the PO + SO manual-entry
          line inputs. Lives outside the modals so the <input list>
          reference resolves whether either modal is open. */}
      <datalist id="settings-sku-datalist">
        {Array.from(itemsBySku.keys()).map((k) => (
          <option key={k} value={k.toUpperCase()} />
        ))}
      </datalist>
      <PageHeader title="Settings" />

      {formSuccess && <div style={{ marginBottom: 12, padding: '8px 12px', background: 'var(--success-bg)', color: 'var(--success)', borderRadius: 'var(--radius)', fontSize: 13 }}>{formSuccess}</div>}

      {/* Warehouse config */}
      <div className="settings-section">
        <h3>Warehouse</h3>
        {warehouse && !editingWh && (
          <div>
            <div className="detail-grid" style={{ marginBottom: 12 }}>
              <span className="detail-label">Name</span><span>{warehouse.warehouse_name}</span>
              <span className="detail-label">Code</span><span className="mono">{warehouse.warehouse_code}</span>
              <span className="detail-label">Address</span><span>{warehouse.address || '-'}</span>
            </div>
            <button className="btn btn-sm" onClick={() => setEditingWh(true)}>Edit</button>
          </div>
        )}
        {editingWh && (
          <div>
            <div className="form-group">
              <label>Name</label>
              <input className="form-input" value={whForm.warehouse_name || ''} onChange={(e) => setWhForm({ ...whForm, warehouse_name: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Address</label>
              <input className="form-input" value={whForm.address || ''} onChange={(e) => setWhForm({ ...whForm, address: e.target.value })} />
            </div>
            <div style={{ display: 'flex', gap: 8 }}>
              <button className="btn" onClick={() => setEditingWh(false)}>Cancel</button>
              <button className="btn btn-primary" onClick={saveWarehouse}>Save</button>
            </div>
          </div>
        )}
      </div>

      {/* Manual PO/SO */}
      <div className="settings-section">
        <h3>Manual Entry</h3>
        <p className="settings-note">For standalone deployments or testing only. In production, POs and SOs come from your ERP.</p>
        <div style={{ display: 'flex', gap: 8 }}>
          <button className="btn" onClick={openPoModal}>Create Purchase Order</button>
          <button className="btn" onClick={openSoModal}>Create Sales Order</button>
        </div>
      </div>

      {/* Fulfillment Workflow */}
      <div className="settings-section">
        <h3>Fulfillment Workflow</h3>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={toBool(draftSettings.require_packing_before_shipping)}
              onChange={(e) => updateDraft('require_packing_before_shipping', String(e.target.checked))}
            />
            Require packing before shipping
          </label>
        </div>
        <p className="settings-note">When enabled, orders must be packed before they can be shipped. When disabled, picked orders can be shipped directly.</p>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0', marginTop: 8 }}>
          <label style={{ fontSize: 13, whiteSpace: 'nowrap' }}>Default Receiving Bin</label>
          <select
            className="form-select"
            style={{ width: 200 }}
            value={draftSettings.default_receiving_bin || ''}
            onChange={(e) => updateDraft('default_receiving_bin', e.target.value)}
          >
            <option value="">Select bin...</option>
            {receivingBins.map((b) => (
              <option key={b.bin_id} value={String(b.bin_id)}>{b.bin_code}</option>
            ))}
          </select>
        </div>
        <p className="settings-note">The default bin where received items are staged. Mobile users can override this per session.</p>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0', marginTop: 8 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={draftSettings.allow_over_receiving === 'true'}
              onChange={(e) => updateDraft('allow_over_receiving', String(e.target.checked))}
            />
            Allow over-receiving
          </label>
        </div>
        <p className="settings-note">When enabled, users can receive more than the PO quantity (with a warning). When disabled, over-receiving is blocked.</p>
        {overReceiving.conflict && (
          <p className="settings-note" role="alert" style={{ color: 'var(--danger)' }}>
            Two saved over-receiving settings disagree, so over-receiving is blocked. To allow it, check the box and save. To keep it blocked, check and uncheck the box, then save.
          </p>
        )}
      </div>

      {/* Mobile App Settings */}
      <div className="settings-section">
        <h3>Mobile App</h3>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={toBool(draftSettings.count_show_expected)}
              onChange={(e) => updateDraft('count_show_expected', String(e.target.checked))}
            />
            Show expected quantities during cycle counts
          </label>
        </div>
        <p className="settings-note">When disabled, counters won't see expected quantities - useful for blind counts.</p>
      </div>

      {/* Inventory */}
      <div className="settings-section">
        <h3>Inventory</h3>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={toBool(draftSettings.require_count_approval_separation)}
              onChange={(e) => updateDraft('require_count_approval_separation', String(e.target.checked))}
            />
            Require separate approver for cycle count adjustments
          </label>
        </div>
        <p className="settings-note">When enabled, the admin who performed a cycle count cannot approve the resulting adjustments. A different admin must review and approve.</p>
      </div>

      <div className="settings-section">
        <h3>POS</h3>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={toBool(draftSettings.pos_activity_enabled)}
              onChange={(e) => updateDraft('pos_activity_enabled', String(e.target.checked))}
            />
            Show the POS Activity dashboard
          </label>
        </div>
        <p className="settings-note">Adds a POS Activity tab to the Outbound nav with point-of-sale order activity and daily KPIs. Off by default; enable it for deployments that use the POS checkout surface.</p>
      </div>

      <div className="settings-section">
        <h3>Fraud Review</h3>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '8px 0' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer', fontSize: 13 }}>
            <input
              type="checkbox"
              checked={toBool(draftSettings.fraud_review_billing_shipping)}
              onChange={(e) => updateDraft('fraud_review_billing_shipping', String(e.target.checked))}
            />
            Auto-flag orders where billing and shipping addresses differ
          </label>
        </div>
        <p className="settings-note">One built-in heuristic for the Outbound &gt; Fraud queue: when on, an inbound order whose billing and shipping addresses diverge (street / city / state / postal, both sides populated) lands in FRAUD_REVIEW and is held out of picking until a CSR clears it. Off by default. A CSR can always flag or clear an order manually regardless of this setting.</p>
      </div>

      <div className="settings-section">
        <h3>Marketplace Health</h3>
        <p className="settings-note">
          Channels shown on the Dashboard &gt; Marketplace Health view. Origin is
          matched verbatim against each sales order's <code>order_origin</code>
          value (the label the inbound channel mapping writes, or
          &quot;Phone Order&quot; for POS phone orders); Label is the display name
          on the bubble. With no channels configured the view shows nothing -- add
          one row per channel you want a health bubble for.
        </p>
        {bubbleRows().map((b, i) => (
          <div key={i} style={{ display: 'flex', gap: 8, padding: '4px 0', maxWidth: 560, alignItems: 'center' }}>
            <input
              className="form-input"
              style={{ flex: 1 }}
              value={b.origin || ''}
              onChange={(e) => updateBubble(i, 'origin', e.target.value)}
              placeholder="order_origin value (e.g. AMAZON)"
            />
            <input
              className="form-input"
              style={{ flex: 1 }}
              value={b.label || ''}
              onChange={(e) => updateBubble(i, 'label', e.target.value)}
              placeholder="Display label (e.g. Amazon)"
            />
            <button type="button" className="btn btn-secondary" onClick={() => removeBubble(i)}>
              Remove
            </button>
          </div>
        ))}
        <div style={{ padding: '8px 0' }}>
          <button type="button" className="btn btn-secondary" onClick={addBubble}>
            Add channel
          </button>
        </div>
      </div>

      {/* Picking Ticket branding */}
      <div className="settings-section">
        <h3>Picking Ticket</h3>
        <p className="settings-note">
          Branding for the printable packing slip (Outbound &gt; Picking Tickets).
          All fields are optional; leave them blank for a clean, unbranded slip.
        </p>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 0', maxWidth: 480 }}>
          <label style={{ fontSize: 13 }}>Company name</label>
          <input
            className="form-input"
            value={draftSettings.picking_ticket_company_name || ''}
            onChange={(e) => updateDraft('picking_ticket_company_name', e.target.value)}
            placeholder="e.g. Acme Distribution"
          />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 0', maxWidth: 480 }}>
          <label style={{ fontSize: 13 }}>Company address</label>
          <textarea
            className="form-input"
            rows={4}
            value={draftSettings.picking_ticket_company_address || ''}
            onChange={(e) => updateDraft('picking_ticket_company_address', e.target.value)}
            placeholder={'One line per row, e.g.\n123 Warehouse Way\nSuite 100\nCity ST 00000'}
          />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 0', maxWidth: 480 }}>
          <label style={{ fontSize: 13 }}>Logo URL</label>
          <input
            className="form-input"
            value={draftSettings.picking_ticket_logo_url || ''}
            onChange={(e) => updateDraft('picking_ticket_logo_url', e.target.value)}
            placeholder="/picking-tickets/logo.png or https://..."
          />
          <p className="settings-note">Path or URL to a logo image shown in the slip header. Blank hides it.</p>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 0', maxWidth: 480 }}>
          <label style={{ fontSize: 13 }}>Returns text</label>
          <textarea
            className="form-input"
            rows={3}
            value={draftSettings.picking_ticket_returns_text || ''}
            onChange={(e) => updateDraft('picking_ticket_returns_text', e.target.value)}
            placeholder="e.g. Returns accepted within 30 days. See example.com/returns."
          />
        </div>
      </div>

      {/* Save button */}
      <div className="settings-section" style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
        <button className="btn btn-primary" onClick={saveSettings} disabled={!hasUnsavedChanges || settingsSaving}>
          {settingsSaving ? 'Saving...' : 'Save Settings'}
        </button>
        {hasUnsavedChanges && <span style={{ fontSize: 12, color: 'var(--copper)' }}>Unsaved changes</span>}
        {settingsSuccess && <span style={{ fontSize: 12, color: 'var(--success)' }}>{settingsSuccess}</span>}
        {settingsError && <span style={{ fontSize: 12, color: 'var(--danger)' }}>{settingsError}</span>}
      </div>

      {/* About */}
      <div className="settings-section">
        <h3>About</h3>
        <div className="detail-grid">
          <span className="detail-label">Version</span><span className="mono">1.38.0</span>
          <span className="detail-label">Repository</span><span><a href="https://github.com/hightower-systems/sentry-wms" target="_blank" rel="noopener noreferrer">github.com/hightower-systems/sentry-wms</a></span>
        </div>
      </div>

      {/* PO Modal */}
      {showPO && (
        <Modal title="Create Purchase Order" onClose={closePoModal}
          footer={<><button className="btn" onClick={closePoModal}>Cancel</button><button className="btn btn-primary" onClick={createPO}>Create PO</button></>}
        >
          {formError && <div className="form-error" style={{ marginBottom: 12 }}>{formError}</div>}
          <div className="form-row">
            <div className="form-group">
              <label>PO Number</label>
              <input className="form-input" value={poForm.po_number} onChange={(e) => setPoForm({ ...poForm, po_number: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Vendor</label>
              <input className="form-input" value={poForm.vendor_name} onChange={(e) => setPoForm({ ...poForm, vendor_name: e.target.value })} />
            </div>
          </div>
          <div className="form-group">
            <label>Vendor Address</label>
            <input className="form-input" value={poForm.vendor_address} onChange={(e) => setPoForm({ ...poForm, vendor_address: e.target.value })} placeholder="Optional" />
          </div>
          <div style={{ marginTop: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
              <label style={{ fontSize: 12, fontWeight: 500, color: 'var(--text-secondary)' }}>Lines</label>
              <button className="btn btn-sm" onClick={addPOLine}>+ Line</button>
            </div>
            {poForm.lines.map((line, i) => (
              <div className="form-row" key={i} style={{ marginBottom: 8 }}>
                <div className="form-group" style={{ marginBottom: 0 }}>
                  <input className="form-input" list="settings-sku-datalist" placeholder="SKU" value={line.sku} onChange={(e) => updatePOLine(i, 'sku', e.target.value)} />
                </div>
                <div className="form-group" style={{ marginBottom: 0 }}>
                  <input className="form-input" type="number" placeholder="Qty ordered" value={line.quantity_ordered} onChange={(e) => updatePOLine(i, 'quantity_ordered', e.target.value)} />
                </div>
              </div>
            ))}
          </div>
        </Modal>
      )}

      {/* SO Modal */}
      {showSO && (
        <Modal title="Create Sales Order" onClose={closeSoModal}
          footer={<><button className="btn" onClick={closeSoModal}>Cancel</button><button className="btn btn-primary" onClick={createSO}>Create SO</button></>}
        >
          {formError && <div className="form-error" style={{ marginBottom: 12 }}>{formError}</div>}
          <div className="form-row">
            <div className="form-group">
              <label>SO Number</label>
              <input className="form-input" value={soForm.order_number} onChange={(e) => setSoForm({ ...soForm, order_number: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Customer</label>
              <input className="form-input" value={soForm.customer_name} onChange={(e) => setSoForm({ ...soForm, customer_name: e.target.value })} />
            </div>
          </div>
          <div className="form-group">
            <label>Address Line 1</label>
            <input className="form-input" value={soForm.address_line_1} onChange={(e) => setSoForm({ ...soForm, address_line_1: e.target.value })} />
          </div>
          <div className="form-group">
            <label>Address Line 2</label>
            <input className="form-input" value={soForm.address_line_2} onChange={(e) => setSoForm({ ...soForm, address_line_2: e.target.value })} />
          </div>
          <div className="form-row">
            <div className="form-group">
              <label>City</label>
              <input className="form-input" value={soForm.city} onChange={(e) => setSoForm({ ...soForm, city: e.target.value })} />
            </div>
            <div className="form-group">
              <label>State</label>
              <input className="form-input" value={soForm.state} onChange={(e) => setSoForm({ ...soForm, state: e.target.value })} />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label>Zip</label>
              <input className="form-input" value={soForm.zip} onChange={(e) => setSoForm({ ...soForm, zip: e.target.value })} />
            </div>
            <div className="form-group">
              <label>Phone</label>
              <input className="form-input" value={soForm.phone} onChange={(e) => setSoForm({ ...soForm, phone: e.target.value })} />
            </div>
          </div>
          <div style={{ marginTop: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
              <label style={{ fontSize: 12, fontWeight: 500, color: 'var(--text-secondary)' }}>Lines</label>
              <button className="btn btn-sm" onClick={addSOLine}>+ Line</button>
            </div>
            {soForm.lines.map((line, i) => (
              <div className="form-row" key={i} style={{ marginBottom: 8 }}>
                <div className="form-group" style={{ marginBottom: 0 }}>
                  <input className="form-input" list="settings-sku-datalist" placeholder="SKU" value={line.sku} onChange={(e) => updateSOLine(i, 'sku', e.target.value)} />
                </div>
                <div className="form-group" style={{ marginBottom: 0 }}>
                  <input className="form-input" type="number" placeholder="Quantity" value={line.quantity_ordered} onChange={(e) => updateSOLine(i, 'quantity_ordered', e.target.value)} />
                </div>
              </div>
            ))}
          </div>
        </Modal>
      )}

    </div>
  );
}
