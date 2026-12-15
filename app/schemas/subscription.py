from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field


# =============================================================================
# Subscription
# =============================================================================

class SubscriptionCreateManual(BaseModel):
    """
    Admin-created subscription — complimentary, offline/cash renewal, or a
    manual correction. Pricing is still read from the live CMS pricing page
    at creation time (so the snapshot is accurate) unless `override_price`
    is given for a complimentary/discounted grant.
    """

    user_id: int
    plan_id: str = Field(..., description="Matches a CMS pricingPlans[].id")
    # Ignored — the plan defines its term. Kept so older clients still validate.
    billing_cycle: Optional[str] = None
    # Product access override (default: what the plan includes).
    products: Optional[list[str]] = None
    # The salesman (staff member) this subscription is credited to. REQUIRED: send a salesman_id,
    # or direct_sale=true for a sale with no salesman.
    salesman_id: Optional[int] = None
    direct_sale: bool = False
    # If the customer already has an active plan with the same product(s), start this one when that ends.
    start_after_current: bool = False

    source: str = Field("manual", regex="^(manual|complimentary)$")

    # Optional overrides — if omitted, computed from CMS price + 18% GST.
    override_base_price: Optional[Decimal] = None
    override_start_date: Optional[datetime] = None
    override_expiry_date: Optional[datetime] = None

    notes: Optional[str] = None


class SubscriptionUpdate(BaseModel):
    """Admin edits to an existing subscription — every field optional/partial."""

    plan_id: Optional[str] = None
    billing_cycle: Optional[str] = None
    products: Optional[list[str]] = Field(None, description="Product access: itl_ai | itl_bridge_ai | both")
    salesman_id: Optional[int] = None
    # The subscription must end up with a salesman OR direct_sale=true; saving without either is refused.
    direct_sale: Optional[bool] = None
    status: Optional[str] = Field(None, regex="^(pending|active|suspended|cancelled|expired)$")
    start_date: Optional[datetime] = None
    expiry_date: Optional[datetime] = None
    renewal_date: Optional[datetime] = None
    auto_renew: Optional[bool] = None
    notes: Optional[str] = None
    reason: Optional[str] = Field(None, description="Required for the audit log entry on this change.")
    # FINAL amount the customer pays, GST included. Base price and GST are worked out from it
    # (CGST+SGST or IGST by the customer's state) — they are never typed in.
    override_payable_amount: Optional[Decimal] = Field(None, ge=0)
    # Issue a new bill (with its own payment record) for this renewal, for the amount above
    # (or the subscription's current amount when no new amount is given).
    issue_renewal_bill: Optional[bool] = None


class SubscriptionExtend(BaseModel):
    days: int = Field(..., gt=0, le=3650)
    reason: Optional[str] = None


class SubscriptionResponse(BaseModel):
    class Config:
        orm_mode = True

    id: int
    user_id: int
    # Populated by the route from sub.user — not a Subscription column, so
    # these stay None if that transient attribute was never set.
    user_name: Optional[str] = None
    user_email: Optional[str] = None
    plan_id: str
    plan_name: str
    billing_cycle: str
    products: Optional[list[str]] = None
    term_years: Optional[int] = None
    salesman_id: Optional[int] = None
    direct_sale: bool = False
    base_price: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    payable_amount: Decimal
    status: str
    source: str
    start_date: Optional[datetime]
    expiry_date: Optional[datetime]
    renewal_date: Optional[datetime]
    auto_renew: bool
    notes: Optional[str]
    created_at: datetime
    updated_at: datetime
    # Set only on the response of an edit that issued a renewal bill.
    bill_number: Optional[str] = None


# =============================================================================
# Payment
# =============================================================================

class PaymentInitiateRequest(BaseModel):
    """User-initiated checkout — starts a Paytm transaction."""

    plan_id: str
    billing_cycle: Optional[str] = None  # ignored — the plan defines its term


class PaymentInitiateResponse(BaseModel):
    order_id: str
    amount: Decimal
    txn_token: str
    paytm_params: dict  # everything the frontend's Paytm JS checkout needs, pre-built


class CashPaymentCreate(BaseModel):
    """Admin records an offline/cash payment — activates a subscription exactly like a successful online one."""

    user_id: int
    plan_id: str
    billing_cycle: Optional[str] = None  # ignored — the plan defines its term
    override_base_price: Optional[Decimal] = None
    salesman_id: Optional[int] = None
    payment_notes: Optional[str] = None


class PaymentResponse(BaseModel):
    class Config:
        orm_mode = True

    id: int
    user_id: int
    subscription_id: Optional[int]
    gateway: str
    status: str
    order_id: str
    gateway_txn_id: Optional[str]
    plan_id: str
    plan_name: str
    products: Optional[list[str]] = None
    term_years: Optional[int] = None
    list_price: Optional[Decimal] = None
    discount_amount: Optional[Decimal] = None
    discount_source: Optional[str] = None
    coupon_code: Optional[str] = None
    salesman_id: Optional[int] = None
    base_price: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    payable_amount: Decimal
    currency: str
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    customer_mobile: Optional[str] = None
    invoice_number: Optional[str]
    receipt_number: Optional[str]
    payment_notes: Optional[str] = None
    paid_at: Optional[datetime]
    created_at: datetime


# =============================================================================
# AI Usage Limits
# =============================================================================

class AIUsageLimitUpdate(BaseModel):
    daily_limit: Optional[int] = None
    monthly_limit: Optional[int] = None
    yearly_limit: Optional[int] = None
    token_balance: Optional[int] = None
    reset_frequency: Optional[str] = Field(None, regex="^(daily|weekly|monthly|yearly|manual|on_renewal)$")
    reason: Optional[str] = None


class AIUsageLimitResponse(BaseModel):
    class Config:
        orm_mode = True

    user_id: int
    daily_limit: Optional[int]
    daily_used: int
    monthly_limit: Optional[int]
    monthly_used: int
    yearly_limit: Optional[int]
    yearly_used: int
    token_balance: Optional[int]
    tokens_used: int
    reset_frequency: str
    last_reset_at: datetime