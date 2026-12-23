import React from 'react';
import { useScrollToTop } from '@react-navigation/native';
import { View, Text, TouchableOpacity, TextInput, ScrollView, Modal, StyleSheet } from 'react-native';
import ScanInput from '../components/ScanInput';
import ScreenHeader from '../components/ScreenHeader';
import ErrorPopup from '../components/ErrorPopup';
import useScreenError from '../hooks/useScreenError';
import useItemTransfer from '../hooks/useItemTransfer';
import { useAuth } from '../auth/AuthContext';
import client from '../api/client';
import { colors, fonts, radii, screenStyles, buttonStyles, modalStyles, listStyles } from '../theme/styles';

const STEPS = ['SCAN ITEM', 'SCAN FROM BIN', 'SCAN TO BIN'];

export default function TransferScreen({ navigation }) {
  const { warehouseId } = useAuth();
  const scrollRef = React.useRef(null);
  useScrollToTop(scrollRef);
  const { error, scanDisabled, showError, clearError } = useScreenError();
  const {
    step, item, locations, fromBin, toBin, quantity, success, preferred, prompt, submitting,
    setQuantity, handleScan, confirmTransfer, updatePreferred, skipPreferred,
    clearFromBin, clearToBin, reset,
  } = useItemTransfer({ client, warehouseId, showError });

  return (
    <View style={screenStyles.screen}>
      <ScreenHeader title="TRANSFER" onBack={() => navigation.goBack()} />

      <ScrollView ref={scrollRef} style={screenStyles.content} contentContainerStyle={screenStyles.contentInner} keyboardShouldPersistTaps="handled">
        {success ? (
          <View style={styles.successSection}>
            <Text style={styles.successText}>Transfer complete</Text>
            <Text style={styles.successDetail}>
              {quantity}x {item?.sku} moved from {fromBin?.bin_code} to {toBin?.bin_code}
            </Text>
            <TouchableOpacity style={[buttonStyles.buttonPrimary, { width: '100%' }]} onPress={reset}>
              <Text style={buttonStyles.buttonPrimaryText}>NEW TRANSFER</Text>
            </TouchableOpacity>
            <TouchableOpacity style={[buttonStyles.buttonSecondary, { width: '100%', marginTop: 8 }]} onPress={() => navigation.goBack()}>
              <Text style={buttonStyles.buttonSecondaryText}>DONE</Text>
            </TouchableOpacity>
          </View>
        ) : (
          <>
            {/* Step indicator */}
            <View style={styles.steps}>
              {STEPS.map((label, i) => (
                <View key={i} style={styles.stepItem}>
                  <View style={[styles.stepDot, i <= step && styles.stepDotActive]} />
                  <Text style={[styles.stepLabel, i === step && styles.stepLabelActive]}>{label}</Text>
                </View>
              ))}
            </View>

            {/* Confirmed info */}
            {item && (
              <View style={styles.infoCard}>
                <Text style={listStyles.label}>ITEM</Text>
                <Text style={listStyles.sku}>{item.sku}</Text>
                <Text style={styles.itemName}>{item.item_name}</Text>
                {locations.length > 0 && (
                  <View style={styles.locationList}>
                    {locations.map((loc, i) => (
                      <Text key={i} style={styles.locationText}>
                        {loc.bin_code}: {loc.quantity_on_hand} on hand
                      </Text>
                    ))}
                  </View>
                )}
              </View>
            )}

            {item && (
              <View style={styles.preferredCard}>
                <Text style={listStyles.label}>PREFERRED BIN</Text>
                {preferred.status === 'set' ? (
                  <>
                    <Text style={styles.preferredBinCode}>{preferred.bin.bin_code}</Text>
                    {preferred.bin.zone_name && (
                      <Text style={styles.preferredZone}>{preferred.bin.zone_name}</Text>
                    )}
                  </>
                ) : preferred.status === 'unset' ? (
                  <Text style={styles.preferredText}>No preferred bin set.</Text>
                ) : preferred.status === 'unavailable' ? (
                  <>
                    <Text style={styles.preferredText}>Unavailable. You can still transfer.</Text>
                    <Text style={styles.preferredSub}>{preferred.reason}</Text>
                  </>
                ) : (
                  <Text style={styles.preferredText}>Loading...</Text>
                )}
              </View>
            )}

            {fromBin && (
              <View style={styles.infoCard}>
                <View style={styles.infoCardHeader}>
                  <Text style={listStyles.label}>FROM BIN</Text>
                  <TouchableOpacity
                    style={styles.clearBtn}
                    onPress={clearFromBin}
                  >
                    <Text style={styles.clearBtnText}>X</Text>
                  </TouchableOpacity>
                </View>
                <Text style={styles.binValue}>{fromBin.bin_code}</Text>
                <Text style={styles.available}>Available: {fromBin.available}</Text>
              </View>
            )}

            {toBin && (
              <View style={styles.infoCard}>
                <View style={styles.infoCardHeader}>
                  <Text style={listStyles.label}>TO BIN</Text>
                  <TouchableOpacity
                    style={styles.clearBtn}
                    onPress={clearToBin}
                  >
                    <Text style={styles.clearBtnText}>X</Text>
                  </TouchableOpacity>
                </View>
                <Text style={styles.binValue}>{toBin.bin_code}</Text>
              </View>
            )}

            {/* Scan input for current step */}
            {step < 3 && (
              <ScanInput
                placeholder={STEPS[step]}
                onScan={handleScan}
                disabled={scanDisabled}
              />
            )}

            {/* Quantity + Confirm for step 3 */}
            {step === 3 && (
              <>
                <View style={styles.qtyRow}>
                  <Text style={listStyles.label}>QUANTITY</Text>
                  <TextInput
                    style={listStyles.qtyInput}
                    value={quantity}
                    onChangeText={setQuantity}
                    keyboardType="number-pad"
                    editable={!submitting}
                  />
                </View>
                <TouchableOpacity
                  style={[buttonStyles.buttonPrimary, submitting && buttonStyles.buttonDisabled]}
                  onPress={confirmTransfer}
                  disabled={submitting}
                >
                  <Text style={buttonStyles.buttonPrimaryText}>{submitting ? 'MOVING...' : 'CONFIRM TRANSFER'}</Text>
                </TouchableOpacity>
              </>
            )}
          </>
        )}
      </ScrollView>

      {/* Preferred bin prompt, same wording as Put-Away */}
      <Modal visible={!!prompt} transparent animationType="fade">
        <View style={modalStyles.overlay}>
          <View style={modalStyles.card}>
            <Text style={styles.modalTitle}>Set preferred bin for</Text>
            <Text style={styles.modalItemName}>{prompt?.item.item_name}</Text>
            <Text style={styles.modalSku}>{prompt?.item.sku}</Text>
            <View style={modalStyles.divider} />
            {prompt?.type === 'set_new' ? (
              <Text style={modalStyles.body}>
                Set {prompt.newBin.bin_code} as preferred bin?
              </Text>
            ) : (
              <Text style={modalStyles.body}>
                Change preferred bin from {prompt?.oldBin?.bin_code} to {prompt?.newBin?.bin_code}?
              </Text>
            )}
            <View style={modalStyles.actions}>
              <TouchableOpacity
                style={[buttonStyles.buttonPrimary, { flex: 1 }, submitting && buttonStyles.buttonDisabled]}
                onPress={updatePreferred}
                disabled={submitting}
              >
                <Text style={buttonStyles.buttonPrimaryText}>
                  {prompt?.type === 'set_new' ? 'YES' : 'UPDATE'}
                </Text>
              </TouchableOpacity>
              <TouchableOpacity
                style={[buttonStyles.buttonSecondary, { flex: 1 }]}
                onPress={skipPreferred}
                disabled={submitting}
              >
                <Text style={buttonStyles.buttonSecondaryText}>
                  {prompt?.type === 'set_new' ? 'SKIP' : 'KEEP'}
                </Text>
              </TouchableOpacity>
            </View>
          </View>
        </View>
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
  steps: { flexDirection: 'row', justifyContent: 'space-between', marginBottom: 10 },
  stepItem: { alignItems: 'center', flex: 1 },
  stepDot: { width: 8, height: 8, borderRadius: 4, backgroundColor: colors.cardBorder, marginBottom: 2 },
  stepDotActive: { backgroundColor: colors.accentRed },
  stepLabel: { fontFamily: fonts.mono, fontSize: 8, color: colors.textMuted, letterSpacing: 0.3, textAlign: 'center' },
  stepLabelActive: { color: colors.accentRed, fontWeight: '700' },
  infoCard: {
    backgroundColor: colors.cardBg, borderWidth: 1, borderColor: colors.cardBorder, borderRadius: radii.card,
    padding: 8, marginBottom: 8,
  },
  infoCardHeader: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' },
  clearBtn: {
    padding: 4, minWidth: 32, minHeight: 32, alignItems: 'center', justifyContent: 'center',
  },
  clearBtnText: { fontFamily: fonts.mono, fontSize: 14, fontWeight: '700', color: colors.textMuted },
  itemName: { fontSize: 13, color: colors.textMuted, marginTop: 2 },
  locationList: { marginTop: 8 },
  locationText: { fontFamily: fonts.mono, fontSize: 12, color: colors.textMuted, marginTop: 2 },
  preferredCard: {
    borderWidth: 2, borderStyle: 'dashed', borderColor: colors.copper, borderRadius: 0,
    padding: 6, marginBottom: 8, alignItems: 'center',
  },
  preferredBinCode: { fontFamily: fonts.mono, fontSize: 20, fontWeight: '700', color: colors.copper },
  preferredZone: {
    fontFamily: fonts.mono, fontSize: 10, color: colors.copper, letterSpacing: 0.3, marginTop: 1, textTransform: 'uppercase',
  },
  preferredText: { fontFamily: fonts.mono, fontSize: 13, fontWeight: '600', color: colors.textMuted },
  preferredSub: { fontSize: 12, color: colors.textMuted, marginTop: 2, textAlign: 'center' },
  binValue: { fontFamily: fonts.mono, fontSize: 16, fontWeight: '700', color: colors.textPrimary },
  available: { fontFamily: fonts.mono, fontSize: 12, color: colors.textMuted, marginTop: 2 },
  qtyRow: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 },
  successSection: { alignItems: 'center', paddingVertical: 24 },
  successText: { fontFamily: fonts.mono, fontSize: 18, fontWeight: '700', color: colors.success, marginBottom: 8 },
  successDetail: { fontFamily: fonts.mono, fontSize: 13, color: colors.textMuted, marginBottom: 24, textAlign: 'center' },
  modalTitle: { fontFamily: fonts.mono, fontSize: 12, fontWeight: '600', color: colors.textMuted, letterSpacing: 0.3 },
  modalItemName: { fontSize: 16, fontWeight: '600', color: colors.textPrimary, marginTop: 4 },
  modalSku: { fontFamily: fonts.mono, fontSize: 14, color: colors.textMuted, marginTop: 2 },
});
