"""v1.10.0 POS request body schemas.

Strict-typed Pydantic models with extra='forbid'. The POS surface
contract is DRAFT-v1; additive changes only without a header bump.

Field widths match the corresponding DB column widths so a Pydantic-
validated body cannot fail at INSERT on column length:

  sku           VARCHAR(50)   matching items.sku
  warehouse_id  VARCHAR(20)   matching warehouses.warehouse_code
  bin_id        VARCHAR(50)   matching bins.bin_code

The wire-level warehouse_id and bin_id are warehouse_code and bin_code
respectively (string), not the integer surrogate keys; the conversion
to integer IDs happens inside the route's bulk classification query.
"""

from datetime import datetime
from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, UUID4, model_validator
from typing_extensions import Annotated


# Column-width caps. Matching the DB columns means a Pydantic-validated
# body cannot fail at the SQL parameter binding on length.
_SKU_MAX = 50
_WAREHOUSE_CODE_MAX = 20
_BIN_CODE_MAX = 50

# Per-line quantity bound. ge=1 because a zero-qty line carries no
# meaning at this surface; le=10000 catches a runaway client integer
# overflow attempt without constraining legitimate single-cart
# bulk orders (a 200-line cart at 10000 qty/line is 2 million units,
# well above any realistic counter sale).
_QTY_MIN = 1
_QTY_MAX = 10000

# Per-cart line bound. min=1 because a zero-line cart is not a cart;
# max=200 is the same ceiling the v1.7.0 inbound batch surface uses,
# so a POS Service that can build inbound batches can also build
# validate-cart bodies with the same memory ceiling.
_LINES_MIN = 1
_LINES_MAX = 200


# Batch availability. The pattern and 64-char width are the lookup-key rule
# GET /pos/availability applies to its sku parameter (routes/pos.py), so a
# value that endpoint would answer with 404 is omitted here, not rejected.
_AVAILABILITY_SKU_PATTERN = r"^[A-Za-z0-9_\-#.]+$"
_AVAILABILITY_SKU_MAX = 64
_AVAILABILITY_BATCH_MAX = 32


class AvailabilityBatchBody(BaseModel):
    """POST /api/v1/pos/availability-batch body. The cap counts entries as
    sent, before duplicates are collapsed."""

    model_config = ConfigDict(extra="forbid")

    skus: List[
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=_AVAILABILITY_SKU_MAX,
                pattern=_AVAILABILITY_SKU_PATTERN,
            ),
        ]
    ] = Field(..., min_length=1, max_length=_AVAILABILITY_BATCH_MAX)


class ValidateCartLine(BaseModel):
    """One line in the POS cart pre-flight check.

    sku, warehouse_id, and bin_id are wire-level identifiers (strings).
    The route resolves them to integer surrogate keys via the bulk
    classification query.
    """

    model_config = ConfigDict(extra="forbid")

    sku:          str = Field(..., min_length=1, max_length=_SKU_MAX)
    warehouse_id: str = Field(..., min_length=1, max_length=_WAREHOUSE_CODE_MAX)
    bin_id:       str = Field(..., min_length=1, max_length=_BIN_CODE_MAX)
    quantity:     int = Field(..., ge=_QTY_MIN, le=_QTY_MAX)


class ValidateCartBody(BaseModel):
    """POST /api/v1/pos/validate-cart body."""

    model_config = ConfigDict(extra="forbid")

    lines: List[ValidateCartLine] = Field(
        ...,
        min_length=_LINES_MIN,
        max_length=_LINES_MAX,
    )


# ----------------------------------------------------------------------
# Checkout body
# ----------------------------------------------------------------------

# Width caps for the checkout-specific fields. Each matches the DB
# column or the upstream wire shape it is captured against.
_EXTERNAL_TXN_REF_MAX = 128       # matches sales_orders.external_txn_ref VARCHAR(128)
_SO_NUMBER_MAX        = 128       # matches sales_orders.so_number VARCHAR(128) (widened mig 073)
_CASHIER_ID_MAX       = 100       # matches audit_log.user_id VARCHAR(100)
_TERMINAL_ID_MAX      = 100
_FULFILLMENT_NOTE_MAX = 500       # operator-facing note; 500 matches the v1.9 void-reason cap
_MEMO_MAX             = 4096      # matches CreateSalesOrderRequest/UpdateSalesOrderRequest memo cap
_CARD_BRAND_MAX       = 50        # 'Visa', 'Mastercard', etc.
_CARD_LAST4_LEN       = 4
_AUTH_CODE_MAX        = 50

# Per-cart cents bounds. ge=0 because zero-cents is meaningful for a
# fully-discounted line; the upper bound matches NUMERIC(12,2) cents
# (10**12 - 1) so an integer overflow in the POS Service cannot produce
# a value Sentry silently truncates.
_CENTS_MIN = 0
_CENTS_MAX = 10**12 - 1


class CheckoutLine(BaseModel):
    """One line in a counter sale.

    unit_price_cents / tax_cents / line_total_cents are trust-the-caller
    archival fields. Sentry stores them in audit_log.details (no per-
    line price columns; mig 056 did not add them) and never recomputes
    or validates the total. Pricing is the POS Service's domain.
    """

    model_config = ConfigDict(extra="forbid")

    sku:               str           = Field(..., min_length=1, max_length=_SKU_MAX)
    # warehouse_id / bin_id are the stock LOCATION of the line. A backorder line
    # has no stock, so the POS sends them empty and Sentry assigns the
    # order level; min_length=1 is therefore dropped here and the "non-backorder
    # lines must carry a location" invariant is enforced on CheckoutBody instead
    # (see _require_location_unless_backorder), so a normal sale is unchanged.
    warehouse_id:      str           = Field(..., max_length=_WAREHOUSE_CODE_MAX)
    bin_id:            str           = Field(..., max_length=_BIN_CODE_MAX)
    quantity:          int           = Field(..., ge=_QTY_MIN, le=_QTY_MAX)
    unit_price_cents:  int           = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    tax_cents:         int           = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    line_total_cents:  int           = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    fulfillment_note:  Optional[str] = Field(None, max_length=_FULFILLMENT_NOTE_MAX)


class CardTender(BaseModel):
    """Card payment tender. The accepted card-side fields are an
    explicit allowlist: brand, last4, auth_code, external_ref. Any
    other field (card_pan, full_track, expiry, cvv) fails the
    extra='forbid' gate at the Pydantic boundary so Sentry never
    accepts PAN-shaped data on the wire (PCI scope guard).
    """

    model_config = ConfigDict(extra="forbid")

    type:         Literal["card"] = "card"
    amount_cents: int             = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    card_brand:   str             = Field(..., min_length=1, max_length=_CARD_BRAND_MAX)
    card_last4:   str             = Field(..., min_length=_CARD_LAST4_LEN, max_length=_CARD_LAST4_LEN)
    auth_code:    str             = Field(..., min_length=1, max_length=_AUTH_CODE_MAX)
    external_ref: str             = Field(..., min_length=1, max_length=_EXTERNAL_TXN_REF_MAX)


class CashTender(BaseModel):
    """Cash payment tender. amount_tendered_cents and change_cents are
    the cashier-facing breakdown: tendered = amount + change."""

    model_config = ConfigDict(extra="forbid")

    type:                  Literal["cash"] = "cash"
    amount_cents:          int             = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    amount_tendered_cents: int             = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    change_cents:          int             = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)


# Pydantic 2 discriminated union: the `type` field selects the model.
# A tender carrying `type: "card"` parses against CardTender (PAN
# rejected by extra='forbid'); `type: "cash"` parses against
# CashTender. An unknown `type` fails 422 invalid_body.
Tender = Annotated[
    Union[CardTender, CashTender],
    Field(discriminator="type"),
]


class PaymentSummary(BaseModel):
    """Header-level totals + tender breakdown. Trust-the-caller; Sentry
    archives the structure in audit_log.details and never recomputes."""

    model_config = ConfigDict(extra="forbid")

    # "split" = part cash + part card on one sale (the tenders list carries the
    # breakdown). Archival like the other two; the refund path matches it
    # symmetrically (split sale -> split refund). Additive under DRAFT-v1.
    method:         Literal["card", "cash", "split"]
    subtotal_cents: int          = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    # Pre-tax shipping charge (phone orders; 0 on counter sales). Persisted
    # cents->dollars on sales_orders.customer_shipping_paid. total_cents already
    # includes it and its tax. Default 0 keeps the counter-sale contract: an
    # older POS that omits the field still validates and writes 0.
    shipping_cents: int          = Field(0, ge=_CENTS_MIN, le=_CENTS_MAX)
    tax_cents:      int          = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    total_cents:    int          = Field(..., ge=_CENTS_MIN, le=_CENTS_MAX)
    tenders:        List[Tender] = Field(..., min_length=1, max_length=8)


class ShippingAddress(BaseModel):
    """Structured ship-to forwarded by the POS (phone-order Phase 3). Each
    field maps to the matching sales_orders.shipping_address_* column (mig
    053) so the picking ticket renders a real label without a cross-system
    lookup. The flat ship_address string stays as the legacy mirror the
    packing/shipping floor screens still read. All fields optional -- a
    partial, live-typed address still persists."""

    model_config = ConfigDict(extra="forbid")

    name:        Optional[str] = Field(None, max_length=200)
    line1:       Optional[str] = Field(None, max_length=200)
    line2:       Optional[str] = Field(None, max_length=200)
    city:        Optional[str] = Field(None, max_length=100)
    state:       Optional[str] = Field(None, max_length=100)
    postal_code: Optional[str] = Field(None, max_length=32)
    country:     Optional[str] = Field(None, max_length=64)
    phone:       Optional[str] = Field(None, max_length=64)


class ReturnedItem(BaseModel):
    """One item being returned in an exchange. Sentry auto-creates the
    <orig>-RMA from these so the returned goods can be received back."""

    model_config = ConfigDict(extra="forbid")

    sku:      str = Field(..., min_length=1, max_length=_SKU_MAX)
    quantity: int = Field(..., ge=_QTY_MIN, le=_QTY_MAX)


class CheckoutBody(BaseModel):
    """POST /api/v1/pos/checkout body.

    idempotency_key is validated as UUID4 (not raw str) so a non-UUID
    value surfaces as 422 invalid_body instead of slipping into the
    cache as opaque bytes. completed_at is a wire timestamp (the
    cashier's stated completion time); Sentry uses it as
    sales_orders.shipped_at. created_at on the row is NOW().
    """

    model_config = ConfigDict(extra="forbid")

    idempotency_key:   UUID4
    # Was required with min_length=1. Cash payments
    # legitimately have no external processor reference (no card-processor
    # session, no marketplace_txn_id), so accept None. The dedup
    # contract is carried by idempotency_key (UUID4), not external_
    # txn_ref. sales_orders.external_txn_ref is already nullable in
    # schema (line 265, partial index at line 739 filters on IS NOT
    # NULL), and the INSERT/SELECT paths all bind-param straight
    # through, so NULL flows end-to-end without NPE.
    external_txn_ref:  Optional[str]   = Field(None, max_length=_EXTERNAL_TXN_REF_MAX)
    cashier_id:        str             = Field(..., min_length=1, max_length=_CASHIER_ID_MAX)
    terminal_id:       str             = Field(..., min_length=1, max_length=_TERMINAL_ID_MAX)
    completed_at:      datetime
    payment_summary:   PaymentSummary
    lines:             List[CheckoutLine] = Field(..., min_length=_LINES_MIN, max_length=_LINES_MAX)
    # When true, the POS cashier was in "phone order" mode: the customer
    # called in, payment ran at the register (card-on-file or manual entry),
    # and the warehouse picker will fulfill from open stock. Sentry creates
    # the SO at status=OPEN, sets order_origin='phone-order', shipped_at
    # NULL, and reserves stock via inventory.quantity_allocated instead of
    # the immediate quantity_on_hand decrement that counter sales use.
    # Default false preserves the pre-feature contract.
    is_phone_order:    bool            = False
    # Customer + ship-to capture forwarded from the POS AttachCustomerModal.
    # Optional always (a walk-in counter sale has no customer). When the
    # cashier attached a customer, these populate customer_name /
    # customer_phone / ship_address on the SO row so the picker has the
    # ship-to without a cross-system lookup. customer_email has no SO
    # column today so it rides in audit_log.details only (per-order
    # capture, not promotion to an external customer master).
    customer_name:     Optional[str]   = Field(None, max_length=200)
    customer_phone:    Optional[str]   = Field(None, max_length=50)
    customer_email:    Optional[str]   = Field(None, max_length=200)
    ship_address:      Optional[str]   = Field(None, max_length=500)
    # Free-text label written verbatim into sales_orders.order_origin. POS
    # sends "POS" for a counter sale and "Phone Order" for a phone-order
    # checkout; Sentry stores whatever it receives without re-deriving from
    # is_phone_order so the wire is authoritative. 64-char cap matches the
    # column width in mig 063.
    order_origin:      Optional[str]   = Field(None, max_length=64)
    # Structured ship-to (phone-order Phase 3). When present, each field is
    # written to the matching sales_orders.shipping_address_* column (the
    # picking ticket reads these). ship_address above stays the flattened
    # mirror for the floor screens still on the legacy column. Gated on
    # is_phone_order at the route, same as ship_address.
    shipping_address:  Optional[ShippingAddress] = None
    # Operator-selected ship method, written to sales_orders.ship_method (the
    # pick ticket reads it). Gated on is_phone_order at the route like
    # ship_address. 50-char cap matches the column. extra='forbid' above means
    # this must be declared for the POS to send it.
    ship_method:       Optional[str]   = Field(None, max_length=50)
    # Customer-service memo typed at the register before payment, written to
    # sales_orders.memo (TEXT, mig 055) -- the same column the admin SO page,
    # the picker/packer/shipper floor screens, and the RMA operator note read.
    # NOT gated on is_phone_order: the column is order-type-agnostic and a
    # future counter-sale memo should not need an API change. Whitespace-only
    # trims to NULL at the route, matching the admin memo PATCH.
    memo:              Optional[str]   = Field(None, max_length=_MEMO_MAX)
    # Post-fulfillment order type. Default None -> the route treats it as
    # 'sale' (the counter / phone contract). When 'replacement' or 'exchange'
    # the route requires parent_so_number, mints the SO number as
    # <parent>-REPLACEMENT / -EXCHANGE, and links parent_so_id. Both fields
    # optional, so an older POS that never sends them still validates.
    order_type:        Optional[Literal["sale", "replacement", "exchange"]] = None
    parent_so_number:  Optional[str]   = Field(None, max_length=64)
    # Exchange: the items being returned. Sentry auto-creates the <orig>-RMA
    # from these (operational; the goods are received back against it later).
    returned_items:    Optional[List[ReturnedItem]] = Field(None, max_length=_LINES_MAX)
    # Backorder (create-without-stock). When true the cashier checked "backorder"
    # on a ship-mode order: the item is not in allocatable stock, so the POS
    # sends the lines with empty warehouse_id / bin_id and Sentry creates a
    # WAITING_STOCK sales order at the backorder warehouse with no inventory
    # movement. It clears
    # through the receiving auto-fulfill hook when stock arrives. Orthogonal to
    # order_type, so a backorder composes with sale / replacement / exchange.
    # Default false keeps the pre-feature contract; an older POS never sends it.
    backorder:         bool            = False

    @model_validator(mode="after")
    def _require_location_unless_backorder(self) -> "CheckoutBody":
        """A normal (non-backorder) line must carry a real stock location. The
        line schema allows empty warehouse_id / bin_id only so a backorder line
        can omit them; enforce the location here so a counter or phone sale that
        drops a bin still fails at the boundary exactly as it did before."""
        if not self.backorder:
            for idx, line in enumerate(self.lines):
                if not line.warehouse_id or not line.bin_id:
                    raise ValueError(
                        f"line {idx}: warehouse_id and bin_id are required "
                        f"unless backorder is true"
                    )
        return self


# ----------------------------------------------------------------------
# Refund body
# ----------------------------------------------------------------------

# Original SO numbers issued by the POS surface follow "POS-{integer}"
# (see routes/pos.py checkout). Refusing other shapes at the schema
# boundary prevents a non-POS so_number from ever reaching the DB
# query and getting conflated with 404 original_so_not_found.
_ORIGINAL_SO_RE = r"^POS-\d+$"


class RefundLine(BaseModel):
    """One line being refunded in a partial refund. Identifies an original
    sale line by its (sku, warehouse_id, bin_id) -- the same shape carried in
    the POS_CHECKOUT audit details.lines -- plus the quantity to refund (which
    may be less than the quantity originally sold on that line). The refund
    re-increments inventory to this location and books a negative credit-memo
    line for it."""

    model_config = ConfigDict(extra="forbid")

    sku:          str = Field(..., min_length=1, max_length=_SKU_MAX)
    warehouse_id: str = Field(..., min_length=1, max_length=_WAREHOUSE_CODE_MAX)
    bin_id:       str = Field(..., min_length=1, max_length=_BIN_CODE_MAX)
    quantity:     int = Field(..., ge=_QTY_MIN, le=_QTY_MAX)


class RefundBody(BaseModel):
    """POST /api/v1/pos/refund body.

    Supports full-order and partial (line-item) refunds. When `lines` is
    omitted the refund covers the whole original sale: Sentry derives the line
    set from the original SO via the POS_CHECKOUT audit_log entry. When `lines`
    is present the refund covers only those (sku, warehouse, bin) lines, at the
    quantities given -- a subset of, and never exceeding, what the original sold.
    Repeated partial refunds against one sale accumulate: each is guarded so the
    cumulative refunded quantity per item never exceeds what shipped, and the
    original SO flips to CANCELLED only once every item is fully refunded.

    external_refund_ref is the Windcave (or cash) reference for the refund leg
    itself; original_external_txn_ref is the original sale's DpsTxnRef, included
    for cross-check (Sentry does not require it to match but it is captured in
    the refund's audit_log details).
    """

    model_config = ConfigDict(extra="forbid")

    idempotency_key:           UUID4
    original_so_id:            str             = Field(..., pattern=_ORIGINAL_SO_RE, max_length=_SKU_MAX + 16)
    original_external_txn_ref: str             = Field(..., min_length=1, max_length=_EXTERNAL_TXN_REF_MAX)
    external_refund_ref:       str             = Field(..., min_length=1, max_length=_EXTERNAL_TXN_REF_MAX)
    cashier_id:                str             = Field(..., min_length=1, max_length=_CASHIER_ID_MAX)
    terminal_id:               str             = Field(..., min_length=1, max_length=_TERMINAL_ID_MAX)
    completed_at:              datetime
    refund_summary:            PaymentSummary
    # Partial refund: the specific lines + quantities to refund. None => the
    # legacy full-order refund (every original line, full quantity). Capped at
    # the same per-cart line bound as checkout.
    lines:                     Optional[List[RefundLine]] = Field(None, min_length=1, max_length=_LINES_MAX)


# ----------------------------------------------------------------------
# Reference-order ingest body
# ----------------------------------------------------------------------


class ReferenceOrderLine(BaseModel):
    """One line of a historical reference order. Only sku + quantity: the
    reference SO records what was sold so a post-fulfillment child can link to
    it, but carries no pricing (Sentry stores none) and touches no inventory."""

    model_config = ConfigDict(extra="forbid")

    sku:      str = Field(..., min_length=1, max_length=_SKU_MAX)
    quantity: int = Field(..., ge=_QTY_MIN, le=_QTY_MAX)


class ReferenceOrderBody(BaseModel):
    """POST /api/v1/pos/reference-orders body.

    Ingests a minimal historical "reference" SO so a post-fulfillment child
    (replacement / exchange / standalone RMA) can link parent_so_id when the
    original lives only in an external source system, not Sentry. The reference
    SO records the original's lines as fully shipped, but is historical
    scaffolding only: it does NOT touch inventory (the goods are not on hand)
    and emits no events (the real sale is already booked in the external source
    system). Idempotent on so_number.

    so_number is NOT constrained to the POS "POS-{n}" shape -- a marketplace /
    historical original can carry any order number, capped at the so_number
    column width.
    """

    model_config = ConfigDict(extra="forbid")

    so_number:     str                       = Field(..., min_length=1, max_length=_SO_NUMBER_MAX)
    customer_name: Optional[str]             = Field(None, max_length=200)
    lines:         List[ReferenceOrderLine]  = Field(..., min_length=1, max_length=_LINES_MAX)
