"""What each Etsy payment-ledger entry type means for an order's profit.

Built from the shop's real ledger (first full sync, 2026-11-30). Types not listed here are shown as
"unknown" on the Etsy page; a negative unknown entry tied to an order is still counted as a fee, and
the order is flagged so the type can be added here.
"""
ORDER_FEE = "order fee"
LABEL = "shipping label"
NOT_A_FEE = "not a fee"
OVERHEAD = "overhead"
UNKNOWN = "unknown"

# Fees charged because of a specific order. Their "_refund" twins (fees Etsy gives back) count too.
ORDER_FEES = {
    "transaction": "Etsy transaction fee",
    "shipping_transaction": "Etsy transaction fee on shipping",
    "transaction_quantity": "Etsy fee for extra quantity",
    "offsite_ads_fee": "Offsite Ads fee",
    "buyer_fee": "Etsy buyer fee",
    "renew_sold": "Listing renewal",
    "renew_sold_auto": "Listing renewal",
    # Share & Save: Etsy pays back a share of sales from the shop's own links; taken back on a refund.
    "seller_driven_traffic_credit": "Share & Save credit",
    "sdt_credit_reversal": "Share & Save credit taken back",
}
# Shipping labels bought on Etsy (before Pirate Ship). The ledger ties them to the label, not the
# order; sync.link_etsy_labels() finds the order by the time it was marked shipped.
LABELS = {
    "shipping_labels": "Etsy shipping label",
    "shipping_label": "Etsy shipping label",
    "shipping_label_insurance": "Etsy shipping label insurance",
}
# Money that moves but isn't a cost of the sale.
NOT_FEES = {
    "sales_tax": "sales tax, passed to the state",
    "payment_gross": "the buyer's payment",
    "refund_gross": "money refunded to the buyer",
    "payment_processing_fee": "processing fee (read from the order's payment record instead)",
    "refund_processing_fee": "processing fee refund (read from the payment record instead)",
    "recoup": "Etsy charging your card to cover a negative balance",
    "billing_payment": "payment of your Etsy bill",
}
# Shop costs that aren't tied to one order: they belong in a monthly view.
OVERHEADS = {
    "prolist": "Etsy Ads (charged daily)",
    "listing": "new listing fee",
    "auto_renew_expired": "renewal of an expired listing",
    "renew_expired": "renewal of an expired listing",
    "renew": "manual listing renewal",
}
RENEWALS = {"renew_sold", "renew_sold_auto"}


def classify(ledger_type: str) -> tuple[str, str, bool]:
    """-> (kind, label, is_refund)."""
    t = (ledger_type or "").strip().lower()
    refund = t.endswith("_refund")
    base = t[: -len("_refund")] if refund else t
    if base in ORDER_FEES:
        return ORDER_FEE, ORDER_FEES[base], refund
    if base in LABELS:
        return LABEL, LABELS[base], refund
    if base in NOT_FEES:
        return NOT_A_FEE, NOT_FEES[base], refund
    if base.startswith("disburse"):
        return NOT_A_FEE, "payout to your bank", refund
    if base in OVERHEADS:
        return OVERHEAD, OVERHEADS[base], refund
    return UNKNOWN, ledger_type or "(blank)", refund


def describe(ledger_type: str) -> str:
    kind, label, refund = classify(ledger_type)
    text = {ORDER_FEE: "counted in the order's fees", LABEL: "the order's shipping label (tied by ship time)",
            NOT_A_FEE: "not counted", OVERHEAD: "overhead, not per order",
            UNKNOWN: "unknown type: counted as a fee if it's a charge tied to an order"}[kind]
    return f"{label}{' (refund)' if refund else ''}: {text}" if kind != UNKNOWN else text
