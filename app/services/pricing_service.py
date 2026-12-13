"""
Pricing resolution — reads the CMS pricing page (route="pricing") so it stays
the single source of truth for what a plan costs right now.

Each entry of content.pricingPlans[] is expected to look like:

    {
      "id": "bundle_3year",            # plan id (bundle_* ids are also the Bridge plan codes)
      "name": "ITL AI + ITL Bridge AI",
      "products": ["itl_ai", "itl_bridge_ai"],
      "termYears": 3,
      "basePrice": 63000,              # price before GST, for the whole term
      ...display fields (description, features, cta, badge, featured)...
    }

Older entries without `basePrice` (the original "pro" plan) still resolve:
their `yearlyPrice` is used, as a 1-year ITL AI plan. Monthly billing no longer
exists.

GST: 18%. Customers in the seller's state (config.SELLER_STATE) are charged
9% CGST + 9% SGST, everyone else 18% IGST. The split changes only how the tax is
shown — the total is the same.
"""

import logging
import re
from decimal import ROUND_DOWN, Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import SELLER_STATE
from app.services import cms_page as cms_page_service
from app.services import products as product_service

logger = logging.getLogger(__name__)

GST_RATE = Decimal("18.00")
HALF_RATE = Decimal("9.00")
TWO_PLACES = Decimal("0.01")

CANDIDATE_ID_KEYS = ["id", "planId", "slug"]
CANDIDATE_NAME_KEYS = ["name", "title", "planName"]
PRICE_KEYS = ["basePrice", "yearlyPrice", "annualPrice", "priceYearly"]


def _first_present(d: dict, keys: list[str]):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _norm_state(state: Optional[str]) -> str:
    return " ".join((state or "").lower().split())


def is_intra_state(state: Optional[str]) -> bool:
    return _norm_state(state) == _norm_state(SELLER_STATE)


def money(v) -> Decimal:
    return Decimal(str(v)).quantize(TWO_PLACES)


def split_from_total(total, state: Optional[str]) -> dict:
    """
    Works backwards from the FINAL amount (GST included) an admin typed: returns the same shape as
    tax_split(), with base + GST adding up to exactly `total`.

    Normally a base price exists whose standard GST lands on the total to the paisa (then the result
    is identical to tax_split(base)). About 1 total in 6 can't be reached that way because of
    rounding; for those the base is total / 1.18 and the leftover paisa sit in the tax, so the
    customer is still charged exactly what was typed.
    """
    total = money(total)
    if total <= 0:
        return tax_split(Decimal("0.00"), state)

    guess = (total * Decimal("100") / (Decimal("100") + GST_RATE)).quantize(TWO_PLACES)
    for step in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6):
        base = guess + Decimal(step) * TWO_PLACES
        if base > 0:
            exact = tax_split(base, state)
            if exact["payable_amount"] == total:
                return exact

    split = tax_split(guess, state)
    tax = total - guess
    if is_intra_state(state):
        cgst = (tax / 2).quantize(TWO_PLACES, rounding=ROUND_DOWN)
        sgst, igst = tax - cgst, Decimal("0.00")
    else:
        cgst = sgst = Decimal("0.00")
        igst = tax
    return {**split, "cgst_amount": cgst, "sgst_amount": sgst, "igst_amount": igst,
            "gst_amount": tax, "base_price": guess, "payable_amount": total}


def tax_split(taxable: Decimal, state: Optional[str]) -> dict:
    """GST on `taxable` for a customer in `state`."""
    taxable = money(taxable)
    if is_intra_state(state):
        half = (taxable * HALF_RATE / Decimal("100")).quantize(TWO_PLACES)
        cgst, sgst, igst = half, half, Decimal("0.00")
        rates = (HALF_RATE, HALF_RATE, Decimal("0.00"))
    else:
        cgst = sgst = Decimal("0.00")
        igst = (taxable * GST_RATE / Decimal("100")).quantize(TWO_PLACES)
        rates = (Decimal("0.00"), Decimal("0.00"), GST_RATE)
    total_tax = cgst + sgst + igst
    return {
        "cgst_rate": rates[0],
        "sgst_rate": rates[1],
        "igst_rate": rates[2],
        "cgst_amount": cgst,
        "sgst_amount": sgst,
        "igst_amount": igst,
        "gst_rate": GST_RATE,
        "gst_amount": total_tax,
        "base_price": taxable,
        "payable_amount": (taxable + total_tax).quantize(TWO_PLACES),
    }


def get_cms_plans(db: Session) -> list[dict]:
    try:
        page = cms_page_service.get_page(db, "pricing")
    except HTTPException as e:
        if e.status_code == 404:
            raise HTTPException(status_code=503, detail="Pricing page is not configured yet.")
        raise
    content = page.get("content") if isinstance(page, dict) else getattr(page, "content", None)
    if not isinstance(content, dict):
        raise HTTPException(status_code=503, detail="Pricing page is not configured yet.")
    return content.get("pricingPlans") or []


def _infer_term_years(plan: dict, plan_id: str) -> int:
    """The plan's term in years. Uses `termYears`; if the pricing-page entry doesn't have it (an older
    or hand-edited entry), falls back to what the plan's own id / name / period says
    ("bundle_5year", "5 Year Plan"...). Without this a 5-year plan silently became a 1-year one."""
    raw = plan.get("termYears")
    try:
        if raw not in (None, "", 0, "0"):
            return max(1, int(raw))
    except (TypeError, ValueError):
        pass
    for text in (plan_id, _first_present(plan, CANDIDATE_NAME_KEYS), plan.get("period"), plan.get("badge")):
        m = re.search(r"(\d+)\s*[-_ ]?\s*years?", str(text or ""), re.I)
        if m:
            years = max(1, int(m.group(1)))
            logger.warning("Pricing plan '%s' has no termYears — read %s year(s) from its id/name. Add termYears to the plan.", plan_id, years)
            return years
    return 1


def _infer_products(plan: dict, plan_id: str) -> list:
    raw = plan.get("products")
    if raw:
        return raw
    # No products listed: the bundle_* / bridge_* plans are ITL Bridge AI; anything else is ITL AI.
    if str(plan_id).startswith(("bundle_", "bridge_")):
        logger.warning("Pricing plan '%s' has no products — treating it as ITL Bridge AI. Add products to the plan.", plan_id)
        return [product_service.BRIDGE]
    return [product_service.ITL_AI]


def resolve_plan(db: Session, plan_id: str, billing_cycle: Optional[str] = None) -> dict:
    """
    Live plan lookup. `billing_cycle` is accepted for old callers and ignored —
    the plan itself defines its term.

    Returns plan_id, plan_name, products, term_years, billing_cycle, base_price
    (the list price) and the GST fields computed as IGST (use tax_split for the
    customer-specific split).
    """
    plans = get_cms_plans(db)
    plan = next((p for p in plans if str(_first_present(p, CANDIDATE_ID_KEYS)) == str(plan_id)), None)
    if not plan:
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found on the pricing page.")

    name = _first_present(plan, CANDIDATE_NAME_KEYS)
    price_raw = _first_present(plan, PRICE_KEYS)
    if name is None or price_raw is None:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Pricing plan '{plan_id}' needs a name and a price. Expected one of {CANDIDATE_NAME_KEYS} "
                f"and one of {PRICE_KEYS} — got keys {list(plan.keys())}."
            ),
        )

    try:
        base_price = money(price_raw)
    except Exception:
        raise HTTPException(status_code=500, detail=f"Pricing plan '{plan_id}' has an invalid price: {price_raw!r}.")
    if base_price <= 0:
        raise HTTPException(status_code=400, detail=f"Plan '{plan_id}' is not purchasable.")

    products = product_service.validate_sellable(_infer_products(plan, str(plan_id)))
    term_years = _infer_term_years(plan, str(plan_id))

    amounts = tax_split(base_price, None)
    return {
        "plan_id": str(plan_id),
        "plan_name": str(name),
        "products": products,
        "term_years": term_years,
        "billing_cycle": product_service.cycle_label(term_years),
        "base_price": base_price,
        "gst_rate": amounts["gst_rate"],
        "gst_amount": amounts["gst_amount"],
        "payable_amount": amounts["payable_amount"],
    }
