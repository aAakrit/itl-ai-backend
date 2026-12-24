"""
Subscription service.

Follows the same module-level-function style as app/services/cms_page.py
and app/services/book_content_service.py rather than a class — matching
the existing convention rather than introducing a new one.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.subscription import Subscription
from app.models.user import User
from app.services import bridge_service, pricing_service
from app.services import products as product_service
from app.services.audit_service import log_action

TWO_PLACES = Decimal("0.01")

# An admin-only trial plan with hand-picked dates. Not on the pricing page. It is cancelled
# automatically the moment the customer buys a real plan.
DEMO_PLAN_ID = "demo"


def _end_of(sub: Subscription) -> datetime:
    return sub.expiry_date or datetime.max


def current_subscription(db: Session, user_id: int, exclude_id: Optional[int] = None) -> Optional[Subscription]:
    """The customer's one subscription: the newest row that is not cancelled.

    ONE SUBSCRIPTION PER CUSTOMER: renewals, upgrades, demo -> paid and admin edits all change this
    row in place (dates, amount, products). Cancelled rows are kept only as history, so a customer
    can have many cancelled rows but at most one non-cancelled row. A partial unique index on
    subscriptions(user_id) WHERE status <> 'cancelled' enforces the same rule in the database.
    """
    query = db.query(Subscription).filter(Subscription.user_id == user_id, Subscription.status != "cancelled")
    if exclude_id is not None:
        query = query.filter(Subscription.id != exclude_id)
    return query.order_by(Subscription.id.desc()).first()


def ensure_no_other_subscription(db: Session, user_id: int, exclude_id: Optional[int] = None) -> None:
    other = current_subscription(db, user_id, exclude_id)
    if other:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This customer already has a subscription (#{other.id}, {other.plan_name}). "
                "A customer can only have one subscription — edit that one instead of adding another."
            ),
        )


def require_salesman(salesman_id: Optional[int], direct_sale: bool) -> None:
    """A salesman is mandatory: someone is credited, or the admin explicitly says it was a direct sale."""
    if not salesman_id and not direct_sale:
        raise HTTPException(
            status_code=400,
            detail="Salesman is required — pick a salesman, or choose “Direct sale (no salesman)”.",
        )


def _day(value: Optional[datetime]) -> Optional[str]:
    return value.date().isoformat() if value else None


def audit_snapshot(db: Session, sub: Subscription) -> dict:
    """The fields shown as line items in the customer's subscription change history."""
    if sub.salesman_id:
        person = db.query(User).filter(User.id == sub.salesman_id).first()
        salesman = person.name if person else f"Salesman #{sub.salesman_id}"
    else:
        salesman = "Direct sale (no salesman)" if sub.direct_sale else None
    return {
        "plan": sub.plan_name,
        "products": product_service.products_of(sub),
        "status": sub.status,
        "start_date": _day(sub.start_date),
        "expiry_date": _day(sub.expiry_date),
        "renewal_date": _day(sub.renewal_date),
        "base_price": str(sub.base_price),
        "gst_amount": str(sub.gst_amount),
        "payable_amount": str(sub.payable_amount),
        "auto_renew": bool(sub.auto_renew),
        "source": sub.source,
        "salesman": salesman,
    }


def validate_salesman(db: Session, salesman_id: Optional[int]) -> Optional[int]:
    if salesman_id is None:
        return None
    user = db.query(User).filter(User.id == salesman_id, User.is_staff.is_(True)).first()
    if not user:
        raise HTTPException(status_code=400, detail="The selected salesman is not available.")
    return salesman_id


def product_plan_summary(db: Session, user_id: int, product: str) -> dict:
    """One product's plan for the account page: final date across ALL active subscriptions that
    include it, the list of those subscriptions, or — if none is active — the latest one and why it ended."""
    now = datetime.utcnow()
    subs = db.query(Subscription).filter(Subscription.user_id == user_id).order_by(Subscription.id.desc()).all()
    mine = [s for s in subs if product in product_service.products_of(s)]
    if not mine:
        return {"status": None, "plan_name": None, "start_date": None, "valid_until": None, "plans": []}

    active = [s for s in mine if s.status == "active" and (s.expiry_date is None or s.expiry_date > now)]
    if active:
        best = max(active, key=_end_of)
        return {
            "status": "active",
            "plan_name": best.plan_name,
            "start_date": min((s.start_date for s in active if s.start_date), default=None),
            "valid_until": best.expiry_date,
            "plans": [
                {"plan_name": s.plan_name, "start_date": s.start_date, "expiry_date": s.expiry_date}
                for s in sorted(active, key=_end_of)
            ],
        }
    latest = max(mine, key=lambda s: (s.expiry_date or datetime.min, s.id))
    status = "expired" if latest.status == "active" else latest.status
    return {
        "status": status,
        "plan_name": latest.plan_name,
        "start_date": latest.start_date,
        "valid_until": latest.expiry_date,
        "plans": [],
    }


def get(db: Session, subscription_id: int) -> Subscription:
    sub = db.query(Subscription).filter(Subscription.id == subscription_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    return sub


def get_active_for_user(db: Session, user_id: int) -> Optional[Subscription]:
    return (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id, Subscription.status == "active")
        .order_by(Subscription.expiry_date.desc())
        .first()
    )


def get_latest_for_user(db: Session, user_id: int) -> Optional[Subscription]:
    """Most recent subscription regardless of status — used for user-list summaries."""
    return (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id)
        .order_by(Subscription.created_at.desc())
        .first()
    )


def _account_blocked(db: Session, user_id: int) -> bool:
    """True when the account itself is suspended or deleted. Its subscriptions may still say
    "active", but nothing under it may be used."""
    from app.models.user import User

    status = db.query(User.status).filter(User.id == user_id).scalar()
    return status in ("SUSPENDED", "DELETED")


def has_itl_ai_access(db: Session, user_id: int) -> bool:
    """True while the customer has an active, unexpired subscription that includes ITL AI (the workspace)."""
    if _account_blocked(db, user_id):
        return False
    now = datetime.utcnow()
    subs = (
        db.query(Subscription)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "active",
            or_(Subscription.expiry_date.is_(None), Subscription.expiry_date > now),
        )
        .all()
    )
    return any(product_service.ITL_AI in product_service.products_of(s) for s in subs)


def has_bridge_access(db: Session, user_id: int) -> bool:
    """True while the customer has an active, unexpired subscription that includes ITL Bridge AI."""
    if _account_blocked(db, user_id):
        return False
    now = datetime.utcnow()
    subs = (
        db.query(Subscription)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "active",
            or_(Subscription.expiry_date.is_(None), Subscription.expiry_date > now),
        )
        .all()
    )
    return any(product_service.BRIDGE in product_service.products_of(s) for s in subs)


def latest_bridge_subscription(db: Session, user_id: int) -> Optional[Subscription]:
    """The customer's most relevant subscription that includes ITL Bridge AI: a live one if there
    is one, otherwise the most recent (suspended / expired / cancelled) — so the account page can
    still show it and offer a renewal."""
    now = datetime.utcnow()
    subs = db.query(Subscription).filter(Subscription.user_id == user_id).order_by(Subscription.id.desc()).all()
    with_bridge = [s for s in subs if product_service.BRIDGE in product_service.products_of(s)]
    live = [s for s in with_bridge if s.status == "active" and (s.expiry_date is None or s.expiry_date > now)]
    if live:
        return max(live, key=_end_of)  # the one that lasts longest decides "valid till"
    return with_bridge[0] if with_bridge else None


def check_purchase_allowed(db: Session, user_id: int, new_products: list[str]) -> None:
    """
    Blocks buying something the customer already has more of: e.g. an ITL AI-only
    plan while an ITL AI + ITL Bridge AI subscription is active. Renewing the same
    products, or upgrading ITL AI -> bundle, is fine.
    """
    now = datetime.utcnow()
    actives = (
        db.query(Subscription)
        .filter(
            Subscription.user_id == user_id,
            Subscription.status == "active",
            or_(Subscription.expiry_date.is_(None), Subscription.expiry_date > now),
        )
        .all()
    )
    wanted = set(new_products)
    for sub in actives:
        if sub.plan_id == DEMO_PLAN_ID:
            continue  # a demo is replaced by the purchase, so it can't block it
        have = set(product_service.products_of(sub))
        if wanted < have:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"You already have an active {product_service.label(have)} subscription, "
                    f"which includes {product_service.label(wanted)}."
                ),
            )


def activate_purchase(
    db: Session,
    *,
    user_id: int,
    plan: dict,
    amounts: dict,
    source: str,
    admin_id: Optional[int] = None,
    notes: Optional[str] = None,
    start: Optional[datetime] = None,
) -> Subscription:
    """
    Grants what a paid purchase bought. Does NOT commit (the caller's transaction does).

    A customer has ONE subscription, so this changes it in place (or creates it if they have none):

    * Same products, still live            -> renewal: expiry moves forward by the purchased
      term (counting from its current expiry).
    * Fewer products (ITL AI -> ITL AI + Bridge), a demo, or a lapsed/suspended plan
                                           -> a fresh term from now (no proration).
    * No subscription yet                  -> a new one starting now.

    `plan`: plan_id, plan_name, products, term_years, billing_cycle.
    `amounts`: base_price, gst_rate, gst_amount, payable_amount (what was paid).
    """
    now = start or datetime.utcnow()
    products = product_service.validate_sellable(plan["products"])
    term = int(plan["term_years"])
    wanted = set(products)

    snapshot = {
        "plan_id": plan["plan_id"],
        "plan_name": plan["plan_name"],
        "billing_cycle": plan.get("billing_cycle") or product_service.cycle_label(term),
        "products": products,
        "term_years": term,
        "base_price": amounts["base_price"],
        "gst_rate": amounts["gst_rate"],
        "gst_amount": amounts["gst_amount"],
        "payable_amount": amounts["payable_amount"],
    }

    existing = current_subscription(db, user_id)
    before = audit_snapshot(db, existing) if existing is not None else None
    if existing is None:
        sub = Subscription(
            user_id=user_id,
            status="active",
            source=source,
            start_date=now,
            expiry_date=product_service.add_years(now, term),
            created_by_admin_id=admin_id,
            notes=notes,
            **snapshot,
        )
        db.add(sub)
    else:
        # The customer already has their one subscription: change it in place (same row, so the
        # MCP / Bridge record just gets a new end date instead of a different plan).
        have = set(product_service.products_of(existing))
        is_demo = existing.plan_id == DEMO_PLAN_ID
        live = existing.status == "active" and (existing.expiry_date is None or existing.expiry_date > now)

        if is_demo or not live or have < wanted:
            # Demo -> paid, a lapsed/suspended plan being bought again, or an upgrade
            # (ITL AI -> ITL AI + Bridge): a fresh term from now, no proration.
            existing.start_date = now
            existing.expiry_date = product_service.add_years(now, term)
            if admin_id is not None:
                existing.created_by_admin_id = admin_id
        else:
            # Renewal: the purchased term is added on top of the current end date.
            base = existing.expiry_date if existing.expiry_date and existing.expiry_date > now else now
            existing.expiry_date = product_service.add_years(base, term)
            if not wanted >= have:
                # Neither the same nor a superset (e.g. a legacy Bridge-only plan buying ITL AI):
                # nobody loses access they already had.
                snapshot["products"] = product_service.normalize(have | wanted)

        for key, value in snapshot.items():
            setattr(existing, key, value)
        existing.status = "active"
        existing.source = source
        existing.updated_at = datetime.utcnow()
        extra = []
        if is_demo:
            extra.append(f"Demo ended — customer purchased {plan['plan_name']}.")
        if notes:
            extra.append(notes)
        if extra:
            existing.notes = "\n".join(([existing.notes] if existing.notes else []) + extra)
        sub = existing

    db.flush()

    log_action(
        db,
        actor_id=admin_id,
        action="subscription.purchased" if before is None else "subscription.renewed",
        target_type="subscription",
        target_id=sub.id,
        user_id=user_id,
        previous_value=before,
        new_value=audit_snapshot(db, sub),
        reason=notes,
    )

    user = db.query(User).filter(User.id == user_id).first()
    if user:
        user.plan = plan["plan_name"]
    return sub


def create_manual(db: Session, admin_id: int, payload) -> Subscription:
    """Admin-created subscription — complimentary, offline renewal, or a manual correction."""

    user = db.query(User).filter(User.id == payload.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")

    # One subscription per customer: edit the existing one (plan, products, dates, amount) instead.
    ensure_no_other_subscription(db, payload.user_id)

    is_demo = payload.plan_id == DEMO_PLAN_ID
    if is_demo:
        # Admin-only trial: no price, and the admin must pick both dates.
        if payload.override_start_date is None or payload.override_expiry_date is None:
            raise HTTPException(status_code=400, detail="A demo needs a start date and an end date.")
        pricing = {
            "plan_id": DEMO_PLAN_ID,
            "plan_name": "Demo",
            "products": [product_service.ITL_AI, product_service.BRIDGE],
            "term_years": 1,
            "billing_cycle": "demo",
            "base_price": Decimal("0.00"),
            "gst_rate": Decimal("18.00"),
            "gst_amount": Decimal("0.00"),
            "payable_amount": Decimal("0.00"),
        }
    else:
        pricing = pricing_service.resolve_plan(db, payload.plan_id)
    products = product_service.validate_sellable(payload.products) if getattr(payload, "products", None) else pricing["products"]

    if payload.override_base_price is not None and not is_demo:
        base = payload.override_base_price
        gst_amount = (base * pricing["gst_rate"] / Decimal("100")).quantize(TWO_PLACES)
        pricing = {
            **pricing,
            "base_price": base,
            "gst_amount": gst_amount,
            "payable_amount": (base + gst_amount).quantize(TWO_PLACES),
        }

    start = payload.override_start_date
    start = start or datetime.utcnow()
    expiry = payload.override_expiry_date or product_service.add_years(start, pricing["term_years"])
    if expiry <= start:
        raise HTTPException(status_code=400, detail="The end date must be after the start date.")
    salesman_id = validate_salesman(db, getattr(payload, "salesman_id", None))
    direct_sale = bool(getattr(payload, "direct_sale", False)) and not salesman_id
    require_salesman(salesman_id, direct_sale)

    sub = Subscription(
        user_id=payload.user_id,
        plan_id=pricing["plan_id"],
        plan_name=pricing["plan_name"],
        billing_cycle=pricing["billing_cycle"],
        products=products,
        term_years=pricing["term_years"],
        base_price=pricing["base_price"],
        gst_rate=pricing["gst_rate"],
        gst_amount=pricing["gst_amount"],
        payable_amount=pricing["payable_amount"],
        status="active",
        source=payload.source,
        start_date=start,
        expiry_date=expiry,
        created_by_admin_id=admin_id,
        salesman_id=salesman_id,
        direct_sale=direct_sale,
        notes=payload.notes,
    )
    db.add(sub)
    db.flush()

    user.plan = pricing["plan_name"]

    log_action(
        db,
        actor_id=admin_id,
        action=f"subscription.created_{payload.source}",
        target_type="subscription",
        target_id=sub.id,
        user_id=sub.user_id,
        new_value=audit_snapshot(db, sub),
        reason=payload.notes,
    )

    try:
        db.commit()
    except IntegrityError:
        # Two admins added a subscription for the same customer at the same moment.
        db.rollback()
        raise HTTPException(status_code=409, detail="This customer already has a subscription — edit that one instead.")
    db.refresh(sub)
    bridge_service.sync_subscription(db, sub)
    return sub


def update(db: Session, admin_id: int, subscription_id: int, payload) -> Subscription:
    sub = get(db, subscription_id)
    had_bridge = product_service.BRIDGE in product_service.products_of(sub)
    previous_expiry = sub.expiry_date
    previous = audit_snapshot(db, sub)

    data = payload.dict(exclude_unset=True, exclude={"reason"})
    # Final amount (GST included) typed by the admin, and whether to bill this renewal.
    override_total = data.pop("override_payable_amount", None)
    issue_bill = bool(data.pop("issue_renewal_bill", None))
    if sub.status == "cancelled" and data.get("status") not in (None, "cancelled"):
        ensure_no_other_subscription(db, sub.user_id, exclude_id=sub.id)
    if "salesman_id" in data:
        data["salesman_id"] = validate_salesman(db, data["salesman_id"])
    if data.get("salesman_id"):
        data["direct_sale"] = False  # a named salesman replaces "direct sale"
    elif "salesman_id" in data and "direct_sale" not in data:
        data["direct_sale"] = False  # cleared the salesman without saying "direct sale": caught just below

    if "plan_id" in data:
        pricing = pricing_service.resolve_plan(db, data["plan_id"])
        sub.plan_id = pricing["plan_id"]
        sub.plan_name = pricing["plan_name"]
        sub.billing_cycle = pricing["billing_cycle"]
        sub.term_years = pricing["term_years"]
        sub.products = pricing["products"]
        sub.base_price = pricing["base_price"]
        sub.gst_amount = pricing["gst_amount"]
        sub.payable_amount = pricing["payable_amount"]
        data.pop("plan_id")
        data.pop("billing_cycle", None)

    # Explicit product access wins over what the plan implies (Admin > Users > Subscription).
    if data.get("products") is not None:
        data["products"] = product_service.validate_sellable(data["products"])
    else:
        data.pop("products", None)

    for field, value in data.items():
        setattr(sub, field, value)

    # Every edit must leave the subscription with a salesman, or an explicit "direct sale".
    if not (sub.salesman_id or sub.direct_sale):
        db.rollback()
        require_salesman(None, False)

    owner = db.query(User).filter(User.id == sub.user_id).first()
    if override_total is not None:
        # The admin types the final amount; base price and GST (CGST+SGST / IGST) are derived from it.
        split = pricing_service.split_from_total(override_total, owner.state if owner else None)
        sub.base_price = split["base_price"]
        sub.gst_rate = split["gst_rate"]
        sub.gst_amount = split["gst_amount"]
        sub.payable_amount = split["payable_amount"]

    bill_payment = None
    if issue_bill:
        amount = Decimal(sub.payable_amount or 0)
        if amount <= 0:
            db.rollback()
            raise HTTPException(status_code=400, detail="Enter a final amount greater than zero to issue a bill.")
        if owner is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="User not found.")

    sub.updated_at = datetime.utcnow()
    db.flush()

    if issue_bill:
        from app.services import payment_service  # local import: payment_service imports this module

        bill_payment = payment_service.create_renewal_payment(
            db,
            admin_id,
            sub,
            owner,
            pricing_service.split_from_total(sub.payable_amount, owner.state),
            period=_renewal_period(sub, previous_expiry, "start_date" in data),
            notes=payload.reason or data.get("notes"),
        )

    now_products = product_service.products_of(sub)
    log_action(
        db,
        actor_id=admin_id,
        action="subscription.updated",
        target_type="subscription",
        target_id=sub.id,
        user_id=sub.user_id,
        previous_value=previous,
        new_value={
            **audit_snapshot(db, sub),
            **({"bill_number": bill_payment.invoice_number} if bill_payment else {}),
        },
        reason=payload.reason,
    )

    db.commit()
    db.refresh(sub)
    if had_bridge and product_service.BRIDGE not in now_products:
        bridge_service.safe_revoke(sub.user_id, db)  # Bridge access was taken away
    bridge_service.sync_subscription(db, sub)
    sub.bill_number = bill_payment.invoice_number if bill_payment else None  # transient, read by the response
    return sub


def _renewal_period(sub: Subscription, previous_expiry: Optional[datetime], start_edited: bool) -> str:
    """Text for the bill's 'period' column: the stretch of access this renewal pays for."""
    if not sub.expiry_date:
        return ""
    now = datetime.utcnow()
    if not start_edited and previous_expiry and sub.expiry_date > previous_expiry:
        start = max(previous_expiry, now)  # extended: the new stretch begins where the old one ended (or today if it had lapsed)
    else:
        start = sub.start_date or now
    return f"{start:%d-%b-%Y} to {sub.expiry_date:%d-%b-%Y}"


def extend(db: Session, admin_id: int, subscription_id: int, days: int, reason: Optional[str]) -> Subscription:
    sub = get(db, subscription_id)
    if sub.status == "cancelled":
        ensure_no_other_subscription(db, sub.user_id, exclude_id=sub.id)
    before = audit_snapshot(db, sub)

    base = sub.expiry_date if sub.expiry_date and sub.expiry_date > datetime.utcnow() else datetime.utcnow()
    sub.expiry_date = base + timedelta(days=days)
    if sub.status in ("expired", "cancelled"):
        sub.status = "active"
    sub.updated_at = datetime.utcnow()
    db.flush()

    log_action(
        db,
        actor_id=admin_id,
        action="subscription.extended",
        target_type="subscription",
        target_id=sub.id,
        user_id=sub.user_id,
        previous_value=before,
        new_value={**audit_snapshot(db, sub), "days": days},
        reason=reason,
    )

    db.commit()
    db.refresh(sub)
    bridge_service.sync_subscription(db, sub)
    return sub


def set_status(db: Session, admin_id: int, subscription_id: int, status: str, reason: Optional[str]) -> Subscription:
    """Shared implementation for suspend / cancel / activate."""
    sub = get(db, subscription_id)
    if sub.status == "cancelled" and status != "cancelled":
        ensure_no_other_subscription(db, sub.user_id, exclude_id=sub.id)
    before = audit_snapshot(db, sub)
    sub.status = status
    sub.updated_at = datetime.utcnow()
    db.flush()

    log_action(
        db,
        actor_id=admin_id,
        action=f"subscription.{status}",
        target_type="subscription",
        target_id=sub.id,
        user_id=sub.user_id,
        previous_value=before,
        new_value=audit_snapshot(db, sub),
        reason=reason,
    )

    db.commit()
    db.refresh(sub)
    bridge_service.sync_subscription(db, sub)
    return sub


def list_subscriptions(
    db: Session,
    *,
    page: int = 1,
    limit: int = 20,
    status: Optional[str] = None,
    plan_id: Optional[str] = None,
    source: Optional[str] = None,
    search: Optional[str] = None,
    expiry_window: Optional[str] = None,  # expired | today | 7d | 30d | 60d | 90d
    expiry_from: Optional[datetime] = None,
    expiry_to: Optional[datetime] = None,
    product: Optional[str] = None,  # itl_ai | itl_bridge_ai
) -> dict:
    query = db.query(Subscription).join(User, Subscription.user_id == User.id)

    if status:
        query = query.filter(Subscription.status == status)
    if plan_id:
        query = query.filter(Subscription.plan_id == plan_id)
    if source:
        query = query.filter(Subscription.source == source)
    if product:
        # `products` is back-filled for old rows at startup, so it is always populated.
        if product == product_service.BRIDGE:
            query = query.filter(Subscription.products.contains([product_service.BRIDGE]))
        elif product == product_service.ITL_AI:
            query = query.filter(Subscription.products.contains([product_service.ITL_AI]))
    if search:
        query = query.filter(or_(User.name.ilike(f"%{search}%"), User.email.ilike(f"%{search}%")))

    now = datetime.utcnow()
    if expiry_window == "expired":
        query = query.filter(Subscription.expiry_date < now)
    elif expiry_window == "today":
        query = query.filter(Subscription.expiry_date >= now, Subscription.expiry_date < now + timedelta(days=1))
    elif expiry_window in ("7d", "30d", "60d", "90d"):
        days = int(expiry_window.rstrip("d"))
        query = query.filter(Subscription.expiry_date >= now, Subscription.expiry_date <= now + timedelta(days=days))
    elif expiry_from or expiry_to:
        if expiry_from:
            query = query.filter(Subscription.expiry_date >= expiry_from)
        if expiry_to:
            query = query.filter(Subscription.expiry_date <= expiry_to)

    total = query.count()
    items = (
        query.order_by(Subscription.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    return {"items": items, "total": total, "page": page, "limit": limit}