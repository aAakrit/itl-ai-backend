from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session, aliased

from app.models.ai_usage import AIUsageLimit
from app.models.audit_log import AuditLog
from app.models.bill import Bill
from app.models.payment import Payment
from app.models.subscription import Subscription
from app.models.user import User
from app.schemas.admin_user import UserUpdate
from app.services import bridge_service
from app.services import products as product_service
from app.services import subscription_service
from app.services.audit_service import log_action
from app.services.auth_utils import hash_password


SUBSCRIPTION_STATUSES = {"pending", "active", "suspended", "cancelled", "expired"}
PAYMENT_STATUSES = {"pending", "success", "failed", "refunded"}
PAYMENT_TYPES = {"paytm", "cash", "complimentary"}
EXPIRY_WINDOWS = {"expired", "today", "7d", "30d", "60d", "90d"}


def _current_subscription_subquery(db: Session):
    """Return one best/current subscription row per user.

    Active, non-expired subscriptions are preferred. If none exists, the
    most recently-created subscription is returned. This makes the admin
    user list resilient to old data while the one-active-subscription rule
    is enforced by the subscription service.
    """
    now = datetime.utcnow()
    is_live = and_(Subscription.status == "active", Subscription.expiry_date > now)
    rank = func.row_number().over(
        partition_by=Subscription.user_id,
        order_by=(
            case((is_live, 0), else_=1),
            # Several live plans: show the one that ends last. Otherwise the most recently created.
            case((is_live, Subscription.expiry_date), else_=None).desc().nullslast(),
            # Not live: the customer's one non-cancelled subscription (e.g. an expired one) beats cancelled history.
            case((Subscription.status == "cancelled", 1), else_=0),
            Subscription.created_at.desc(),
            Subscription.id.desc(),
        ),
    ).label("subscription_rank")

    return (
        db.query(
            Subscription.id.label("subscription_id"),
            Subscription.user_id.label("subscription_user_id"),
            rank,
        )
        .subquery()
    )


def _latest_payment_subquery(db: Session):
    rank = func.row_number().over(
        partition_by=Payment.user_id,
        order_by=(Payment.created_at.desc(), Payment.id.desc()),
    ).label("payment_rank")

    return (
        db.query(
            Payment.id.label("payment_id"),
            Payment.user_id.label("payment_user_id"),
            rank,
        )
        .subquery()
    )


def _role_name(user: User) -> str:
    if user.is_admin:
        return "Admin"
    if user.is_staff:
        return "Salesman"
    return "User"


def _subscription_summary(sub: Optional[Subscription]) -> dict:
    if not sub:
        return {
            "id": None,
            "user_id": None,
            "plan_id": None,
            "plan_name": None,
            "billing_cycle": None,
            "status": None,
            "source": None,
            "base_price": None,
            "gst_rate": None,
            "gst_amount": None,
            "payable_amount": None,
            "start_date": None,
            "expiry_date": None,
            "renewal_date": None,
            "auto_renew": False,
            "remaining_days": None,
            "notes": None,
        }

    now = datetime.utcnow()
    remaining_days = None
    if sub.expiry_date:
        remaining_days = max((sub.expiry_date - now).days, 0)

    effective_status = sub.status
    if sub.expiry_date and sub.expiry_date <= now and sub.status == "active":
        effective_status = "expired"

    return {
        "id": sub.id,
        "user_id": sub.user_id,
        "salesman_id": getattr(sub, "salesman_id", None),
        "direct_sale": bool(getattr(sub, "direct_sale", False)),
        "plan_id": sub.plan_id,
        "plan_name": sub.plan_name,
        "billing_cycle": sub.billing_cycle,
        "products": product_service.products_of(sub),
        "term_years": product_service.term_years_of(sub),
        "status": effective_status,
        "source": sub.source,
        "base_price": sub.base_price,
        "gst_rate": sub.gst_rate,
        "gst_amount": sub.gst_amount,
        "payable_amount": sub.payable_amount,
        "start_date": sub.start_date,
        "expiry_date": sub.expiry_date,
        "renewal_date": sub.renewal_date,
        "auto_renew": bool(sub.auto_renew),
        "remaining_days": remaining_days,
        "notes": sub.notes,
    }


def _payment_summary(payment: Optional[Payment]) -> dict:
    if not payment:
        return {
            "id": None,
            "status": None,
            "type": None,
            "gateway": None,
            "amount": None,
            "currency": None,
            "invoice_number": None,
            "receipt_number": None,
            "paid_at": None,
            "order_id": None,
        }

    return {
        "id": payment.id,
        "status": payment.status,
        "type": payment.gateway,
        "gateway": payment.gateway,
        "amount": payment.payable_amount,
        "currency": payment.currency,
        "invoice_number": payment.invoice_number,
        "receipt_number": payment.receipt_number,
        "paid_at": payment.paid_at,
        "order_id": payment.order_id,
    }


def _ai_summary(usage: Optional[AIUsageLimit]) -> dict:
    if not usage:
        return {
            "daily_limit": None,
            "daily_used": 0,
            "daily_remaining": None,
            "monthly_limit": None,
            "monthly_used": 0,
            "monthly_remaining": None,
            "yearly_limit": None,
            "yearly_used": 0,
            "yearly_remaining": None,
            "token_balance": None,
            "tokens_used": 0,
            "reset_frequency": None,
            "last_reset_at": None,
        }

    def remaining(limit, used):
        return None if limit is None else max(limit - (used or 0), 0)

    return {
        "daily_limit": usage.daily_limit,
        "daily_used": usage.daily_used or 0,
        "daily_remaining": remaining(usage.daily_limit, usage.daily_used),
        "monthly_limit": usage.monthly_limit,
        "monthly_used": usage.monthly_used or 0,
        "monthly_remaining": remaining(usage.monthly_limit, usage.monthly_used),
        "yearly_limit": usage.yearly_limit,
        "yearly_used": usage.yearly_used or 0,
        "yearly_remaining": remaining(usage.yearly_limit, usage.yearly_used),
        "token_balance": usage.token_balance,
        "tokens_used": usage.tokens_used or 0,
        "reset_frequency": usage.reset_frequency,
        "last_reset_at": usage.last_reset_at,
    }


def _product(user: User, subscription) -> str:
    """'itl_bridge_ai' if the account signed up on the Bridge pages or holds a Bridge plan."""
    if getattr(user, "signup_source", None) == "itl_bridge_ai":
        return "itl_bridge_ai"
    if subscription is not None and product_service.BRIDGE in product_service.products_of(subscription):
        return "itl_bridge_ai"
    return "itl_ai"


def _build_user_row(user: User, subscription, payment, ai_usage) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "mobile": user.mobile,
        "telephone": user.telephone,
        "gstin": user.gstin,
        "firm": user.firm,
        "address": user.address,
        "city": user.city,
        "state": user.state,
        "pin_code": user.pin_code,
        "is_founder_member": bool(getattr(user, "is_founder_member", False)),
        "founder_details": getattr(user, "founder_details", None),
        "plan": subscription.plan_name if subscription else getattr(user, "plan", None),
        "role": _role_name(user),
        "status": user.status,
        "last_login": getattr(user, "last_login", None),
        "created_at": user.created_at,
        "product": _product(user, subscription),
        "subscription": _subscription_summary(subscription),
        "payment": _payment_summary(payment),
        "ai_usage": _ai_summary(ai_usage),
    }


def _users_export_base_query(db: Session):
    """Same joins get_users uses (current subscription, latest payment, AI
    usage) — factored out so export can reuse them without pagination."""
    current_sub_rank = _current_subscription_subquery(db)
    latest_payment_rank = _latest_payment_subquery(db)
    CurrentSubscription = aliased(Subscription)
    LatestPayment = aliased(Payment)

    query = (
        db.query(User, CurrentSubscription, LatestPayment, AIUsageLimit)
        .outerjoin(
            current_sub_rank,
            and_(
                current_sub_rank.c.subscription_user_id == User.id,
                current_sub_rank.c.subscription_rank == 1,
            ),
        )
        .outerjoin(
            CurrentSubscription,
            CurrentSubscription.id == current_sub_rank.c.subscription_id,
        )
        .outerjoin(
            latest_payment_rank,
            and_(
                latest_payment_rank.c.payment_user_id == User.id,
                latest_payment_rank.c.payment_rank == 1,
            ),
        )
        .outerjoin(
            LatestPayment,
            LatestPayment.id == latest_payment_rank.c.payment_id,
        )
        .outerjoin(AIUsageLimit, AIUsageLimit.user_id == User.id)
    )
    return query, CurrentSubscription, LatestPayment


def get_users_by_ids(db: Session, user_ids: list[int]) -> list[dict]:
    """Unpaginated fetch for a specific set of users — used by the export
    endpoint so exported rows carry the same shape as the admin table."""
    if not user_ids:
        return []

    query, _, _ = _users_export_base_query(db)
    rows = query.filter(User.id.in_(user_ids)).all()
    by_id = {
        user.id: _build_user_row(user, subscription, payment, ai_usage)
        for user, subscription, payment, ai_usage in rows
    }

    # The base query intentionally joins only the latest payment for the
    # admin table. Exports need the complete payment history, so fetch all
    # successful payments for this batch in one query (avoids N+1 queries).
    successful_payments = (
        db.query(Payment)
        .filter(
            Payment.user_id.in_(user_ids),
            Payment.status == "success",
        )
        .order_by(
            Payment.user_id.asc(),
            Payment.paid_at.asc().nullslast(),
            Payment.created_at.asc(),
            Payment.id.asc(),
        )
        .all()
    )

    payments_by_user: dict[int, list[dict]] = {uid: [] for uid in user_ids}
    for payment in successful_payments:
        payments_by_user.setdefault(payment.user_id, []).append({
            "id": payment.id,
            "amount": payment.payable_amount,
            "currency": payment.currency,
            "status": payment.status,
            "paid_at": payment.paid_at,
            "salesman_id": payment.salesman_id,
        })

    # Resolve salesman IDs in one query. A salesman can be assigned at the
    # subscription level or directly to an individual payment.
    salesman_ids = set()
    for user_row in by_id.values():
        subscription_salesman_id = (user_row.get("subscription") or {}).get("salesman_id")
        if subscription_salesman_id:
            salesman_ids.add(subscription_salesman_id)
        for payment in payments_by_user.get(user_row["id"], []):
            if payment.get("salesman_id"):
                salesman_ids.add(payment["salesman_id"])

    salesman_names_by_id = {}
    if salesman_ids:
        salesman_users = (
            db.query(User.id, User.name)
            .filter(User.id.in_(salesman_ids))
            .all()
        )
        salesman_names_by_id = {user_id: name for user_id, name in salesman_users}

    for uid, user_row in by_id.items():
        user_row["payments"] = payments_by_user.get(uid, [])

        # Preserve order and remove duplicates if the same salesperson is
        # recorded on both the subscription and its payment(s).
        salesman_ids_for_user = []
        subscription_salesman_id = (user_row.get("subscription") or {}).get("salesman_id")
        if subscription_salesman_id:
            salesman_ids_for_user.append(subscription_salesman_id)
        salesman_ids_for_user.extend(
            payment["salesman_id"]
            for payment in user_row["payments"]
            if payment.get("salesman_id")
        )
        unique_salesman_ids = list(dict.fromkeys(salesman_ids_for_user))
        user_row["salesman_names"] = [
            salesman_names_by_id[salesman_id]
            for salesman_id in unique_salesman_ids
            if salesman_names_by_id.get(salesman_id)
        ]

    # Preserve the order the caller asked for (e.g. the order rows were
    # selected on-screen) rather than whatever order the DB returns.
    return [by_id[uid] for uid in user_ids if uid in by_id]


def get_users(
    db: Session,
    page: int,
    limit: int,
    search: Optional[str] = None,
    role: Optional[str] = None,
    status: Optional[str] = None,
    plan: Optional[str] = None,
    sort: str = "created_at",
    order: str = "desc",
    ids_only: bool = False,
    subscription_status: Optional[str] = None,
    payment_type: Optional[str] = None,
    payment_status: Optional[str] = None,
    expiry_window: Optional[str] = None,
    expiry_from: Optional[datetime] = None,
    expiry_to: Optional[datetime] = None,
    registration_from: Optional[datetime] = None,
    registration_to: Optional[datetime] = None,
    approval_status: Optional[str] = None,
    state: Optional[str] = None,
    city: Optional[str] = None,
    product: Optional[str] = None,
):
    """Return the existing admin user list enriched with current entitlement data.

    Subscription/payment/AI information is loaded in the same database query
    instead of issuing one API/query per user row.
    """
    current_sub_rank = _current_subscription_subquery(db)
    latest_payment_rank = _latest_payment_subquery(db)
    CurrentSubscription = aliased(Subscription)
    LatestPayment = aliased(Payment)

    query = (
        db.query(User, CurrentSubscription, LatestPayment, AIUsageLimit)
        .outerjoin(
            current_sub_rank,
            and_(
                current_sub_rank.c.subscription_user_id == User.id,
                current_sub_rank.c.subscription_rank == 1,
            ),
        )
        .outerjoin(
            CurrentSubscription,
            CurrentSubscription.id == current_sub_rank.c.subscription_id,
        )
        .outerjoin(
            latest_payment_rank,
            and_(
                latest_payment_rank.c.payment_user_id == User.id,
                latest_payment_rank.c.payment_rank == 1,
            ),
        )
        .outerjoin(
            LatestPayment,
            LatestPayment.id == latest_payment_rank.c.payment_id,
        )
        .outerjoin(AIUsageLimit, AIUsageLimit.user_id == User.id)
    )

    if search:
        term = f"%{search}%"
        query = query.filter(
            or_(
                User.name.ilike(term),
                User.email.ilike(term),
                User.mobile.ilike(term),
                User.telephone.ilike(term),
                User.firm.ilike(term),
                User.address.ilike(term),
                User.city.ilike(term),
                User.state.ilike(term),
                User.pin_code.ilike(term),
                User.gstin.ilike(term),
            )
        )

    if status:
        query = query.filter(User.status == status.upper())

    if approval_status:
        query = query.filter(User.status == approval_status.upper())

    if role:
        role = role.lower()
        if role == "admin":
            query = query.filter(User.is_admin.is_(True))
        elif role == "staff":
            query = query.filter(User.is_staff.is_(True), User.is_admin.is_(False))
        elif role == "user":
            query = query.filter(User.is_admin.is_(False), User.is_staff.is_(False))

    if plan:
        query = query.filter(CurrentSubscription.plan_id == plan)

    if subscription_status:
        subscription_status = subscription_status.lower()
        if subscription_status not in SUBSCRIPTION_STATUSES:
            raise HTTPException(400, f"Invalid subscription_status. Expected one of: {', '.join(sorted(SUBSCRIPTION_STATUSES))}")
        now = datetime.utcnow()
        if subscription_status == "active":
            query = query.filter(
                CurrentSubscription.status == "active",
                CurrentSubscription.expiry_date > now,
            )
        elif subscription_status == "expired":
            query = query.filter(
                or_(
                    CurrentSubscription.status == "expired",
                    and_(CurrentSubscription.status == "active", CurrentSubscription.expiry_date <= now),
                )
            )
        else:
            query = query.filter(CurrentSubscription.status == subscription_status)

    if payment_type:
        payment_type = payment_type.lower()
        if payment_type not in PAYMENT_TYPES:
            raise HTTPException(400, f"Invalid payment_type. Expected one of: {', '.join(sorted(PAYMENT_TYPES))}")
        query = query.filter(LatestPayment.gateway == payment_type)

    if payment_status:
        payment_status = payment_status.lower()
        if payment_status not in PAYMENT_STATUSES:
            raise HTTPException(400, f"Invalid payment_status. Expected one of: {', '.join(sorted(PAYMENT_STATUSES))}")
        query = query.filter(LatestPayment.status == payment_status)

    now = datetime.utcnow()
    if expiry_window:
        expiry_window = expiry_window.lower()
        if expiry_window not in EXPIRY_WINDOWS:
            raise HTTPException(400, f"Invalid expiry_window. Expected one of: {', '.join(sorted(EXPIRY_WINDOWS))}")
        if expiry_window == "expired":
            query = query.filter(CurrentSubscription.expiry_date < now)
        elif expiry_window == "today":
            query = query.filter(
                CurrentSubscription.expiry_date >= now,
                CurrentSubscription.expiry_date < now + timedelta(days=1),
            )
        else:
            days = int(expiry_window.rstrip("d"))
            query = query.filter(
                CurrentSubscription.expiry_date >= now,
                CurrentSubscription.expiry_date <= now + timedelta(days=days),
            )

    if expiry_from:
        query = query.filter(CurrentSubscription.expiry_date >= expiry_from)
    if expiry_to:
        query = query.filter(CurrentSubscription.expiry_date <= expiry_to)

    if registration_from:
        query = query.filter(User.created_at >= registration_from)
    if registration_to:
        query = query.filter(User.created_at <= registration_to)

    if state:
        query = query.filter(User.state.ilike(f"%{state}%"))
    if city:
        query = query.filter(User.city.ilike(f"%{city}%"))

    if product:
        product = product.lower()
        if product not in ("itl_ai", "itl_bridge_ai"):
            raise HTTPException(400, "Invalid product. Expected one of: itl_ai, itl_bridge_ai")
        in_bridge = or_(
            func.coalesce(User.signup_source, "") == "itl_bridge_ai",
            CurrentSubscription.products.contains([product_service.BRIDGE]),
        )
        query = query.filter(in_bridge if product == "itl_bridge_ai" else ~in_bridge)

    sortable = {
        "name": User.name,
        "email": User.email,
        "city": func.lower(User.city),
        "state": func.lower(User.state),
        "status": User.status,
        "created_at": User.created_at,
        "last_login": getattr(User, "last_login", User.created_at),
        "plan": CurrentSubscription.plan_name,
        "subscription_status": CurrentSubscription.status,
        "expiry_date": CurrentSubscription.expiry_date,
        "payment_status": LatestPayment.status,
        "payment_type": LatestPayment.gateway,
    }

    sort_column = sortable.get(sort, User.created_at)
    if sort in ("city", "state"):
        # People with no city / state go last in either direction; ties keep a stable A-Z name order.
        primary = sort_column.asc() if order.lower() == "asc" else sort_column.desc()
        query = query.order_by(primary.nullslast(), func.lower(User.name).asc())
    else:
        query = query.order_by(sort_column.asc() if order.lower() == "asc" else sort_column.desc())

    total = query.count()
    if ids_only:
        # "Select all N matching": every id for the current filters, in list order — no paging cap.
        return {"ids": [r[0] for r in query.with_entities(User.id).all()], "total": total}
    rows = query.offset((page - 1) * limit).limit(limit).all()

    # How many live plans each customer has, so the table can say "+1 more plan".
    live_counts: dict[int, int] = {}
    ids = [r[0].id for r in rows]
    if ids:
        live_counts = dict(
            db.query(Subscription.user_id, func.count(Subscription.id))
            .filter(
                Subscription.user_id.in_(ids),
                Subscription.status == "active",
                Subscription.expiry_date > datetime.utcnow(),
            )
            .group_by(Subscription.user_id)
            .all()
        )

    items = []
    for user, subscription, payment, ai_usage in rows:
        row = _build_user_row(user, subscription, payment, ai_usage)
        row["active_subscription_count"] = live_counts.get(user.id, 0)
        items.append(row)

    return {"items": items, "page": page, "limit": limit, "total": total}


def get_users_full_by_ids(db: Session, user_ids: list[int]) -> list[dict]:
    """Full-detail rows for export — one get_user_detail call per id.
    Fine for the batch sizes an admin selects by hand from the table;
    not intended for exporting the entire user base in one request."""
    rows = []
    for uid in user_ids:
        try:
            rows.append(get_user_detail(db, uid, with_changes=False))
        except HTTPException:
            continue  # user deleted between selection and export — skip, don't fail the whole export
    return rows


def get_user(db: Session, user_id: int):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


def _workspace_access(db: Session, user: User, live: list) -> dict:
    """Whether (and why) the customer can open the ITL AI workspace — shown to admins so
    "he can still open the workspace" has an answer."""
    if user.is_admin:
        return {"allowed": True, "reason": "Admin accounts always have workspace access."}
    if user.is_staff:
        return {"allowed": True, "reason": "Salesman accounts always have workspace access."}
    for s in live:
        if product_service.ITL_AI in product_service.products_of(s):
            until = s.expiry_date.strftime("%d %b %Y") if s.expiry_date else "no end date"
            return {"allowed": True, "reason": f"Active plan with ITL AI: {s.plan_name} (until {until})."}
    return {"allowed": False, "reason": "No active plan that includes ITL AI."}


def get_user_detail(db: Session, user_id: int, with_changes: bool = True) -> dict:
    user = get_user(db, user_id)
    now = datetime.utcnow()
    all_subs = (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id)
        .order_by(Subscription.created_at.desc(), Subscription.id.desc())
        .all()
    )
    live = [s for s in all_subs if s.status == "active" and s.expiry_date and s.expiry_date > now]
    live.sort(key=lambda s: s.expiry_date, reverse=True)
    # Current = the live plan that ends last; with none live, the newest one that isn't cancelled
    # (the customer's one subscription, e.g. an expired one), else the newest cancelled one.
    subscription = live[0] if live else next(
        (s for s in all_subs if s.status != "cancelled"), all_subs[0] if all_subs else None
    )

    access_until = {}
    for product in (product_service.ITL_AI, product_service.BRIDGE):
        ends = [s.expiry_date for s in live if product in product_service.products_of(s)]
        access_until[product] = max(ends) if ends else None

    payment = (
        db.query(Payment)
        .filter(Payment.user_id == user_id)
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .first()
    )
    ai_usage = db.query(AIUsageLimit).filter(AIUsageLimit.user_id == user_id).first()

    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "mobile": user.mobile,
        "telephone": user.telephone,
        "gstin": user.gstin,
        "firm": user.firm,
        "address": user.address,
        "city": user.city,
        "state": user.state,
        "pin_code": user.pin_code,
        "is_founder_member": bool(getattr(user, "is_founder_member", False)),
        "founder_details": getattr(user, "founder_details", None),
        "plan": subscription.plan_name if subscription else getattr(user, "plan", None),
        "status": user.status,
        "is_admin": user.is_admin,
        "is_staff": user.is_staff,
        "approved_at": getattr(user, "approved_at", None),
        "approved_by": getattr(user, "approved_by", None),
        "last_login": getattr(user, "last_login", None),
        "created_at": user.created_at,
        "updated_at": getattr(user, "updated_at", None),
        "subscription": _subscription_summary(subscription),
        # Every live plan (a customer can hold several), each with its own end date, and the
        # final date each product stays available until.
        "active_subscriptions": [_subscription_summary(s) for s in live],
        "access_until": access_until,
        "workspace_access": _workspace_access(db, user, live),
        "subscription_history": [_subscription_summary(item) for item in all_subs[:50]],
        # One line item per edit of the customer's subscription (what changed, when, by whom, salesman).
        "subscription_changes": subscription_changes(db, user.id, all_subs) if with_changes else [],
        "payment": _payment_summary(payment),
        "ai_usage": _ai_summary(ai_usage),
    }


def update_user(db: Session, user_id: int, payload: UserUpdate, admin_id: int):
    user = get_user(db, user_id)
    data = payload.dict(exclude_unset=True)

    # `plan` is intentionally not accepted as a subscription-management
    # operation. Subscription changes must go through subscription_service
    # so pricing snapshots, dates and audit records remain consistent.
    data.pop("plan", None)

    # Password is handled separately: it's hashed before storage and is
    # deliberately excluded from the audit log's previous/new value dump
    # below so a plaintext password never ends up in the audit trail.
    new_password = data.pop("password", None)
    if new_password is not None and not new_password.strip():
        new_password = None

    editable_fields = {
        "name",
        "firm",
        "mobile",
        "telephone",
        "gstin",
        "address",
        "city",
        "state",
        "pin_code",
        "status",
        "is_admin",
        "is_staff",
        "is_founder_member",
        "founder_details",
    }

    invalid_fields = set(data) - editable_fields
    if invalid_fields:
        raise HTTPException(400, f"Fields cannot be updated here: {', '.join(sorted(invalid_fields))}")

    previous = {field: getattr(user, field) for field in data}
    status_changed = "status" in data and data["status"] != user.status

    for field, value in data.items():
        setattr(user, field, value)

    if new_password is not None:
        user.password = hash_password(new_password)

    user.updated_at = datetime.utcnow()
    db.flush()

    if data:
        new_values = {field: getattr(user, field) for field in data}
        log_action(
            db,
            actor_id=admin_id,
            action="user.updated",
            target_type="user",
            target_id=user.id,
            previous_value=previous,
            new_value=new_values,
        )
    if new_password is not None:
        log_action(
            db,
            actor_id=admin_id,
            action="user.password_reset",
            target_type="user",
            target_id=user.id,
        )

    if status_changed and user.status in ("SUSPENDED", "DELETED"):
        _end_sessions(db, user.id, user.status.lower())

    db.commit()
    db.refresh(user)

    if status_changed:
        if user.status == "DELETED":
            bridge_service.safe_revoke(user.id)
        else:
            _sync_bridge_for(db, user.id)  # suspend / restore access on the AI servers

    return {"success": True, "message": "User updated successfully"}


def approve_user(db: Session, user_id: int, admin_id: int, reason: Optional[str] = None):
    user = get_user(db, user_id)
    previous = {"status": user.status, "approved_at": str(user.approved_at) if user.approved_at else None, "approved_by": user.approved_by}

    was_suspended = user.status == "SUSPENDED"
    user.status = "APPROVED"
    user.approved_at = datetime.utcnow()
    user.approved_by = admin_id
    user.updated_at = datetime.utcnow()

    log_action(
        db,
        actor_id=admin_id,
        action="user.approved",
        target_type="user",
        target_id=user.id,
        previous_value=previous,
        new_value={"status": user.status, "approved_at": str(user.approved_at), "approved_by": admin_id},
        reason=reason,
    )
    db.commit()

    if was_suspended:
        _sync_bridge_for(db, user.id)  # give back the access that suspension took away

    return {"success": True, "message": "User approved successfully"}


def _end_sessions(db: Session, user_id: int, reason: str) -> None:
    """Sign the user out everywhere, right now."""
    from app.models.session import AuthSession

    db.query(AuthSession).filter(AuthSession.user_id == user_id, AuthSession.is_active.is_(True)).update(
        {"is_active": False, "invalidated_at": datetime.utcnow(), "invalidation_reason": reason},
        synchronize_session=False,
    )


def _sync_bridge_for(db: Session, user_id: int) -> None:
    """Tell the AI servers about the user's current account state (never raises)."""
    sub = subscription_service.get_active_for_user(db, user_id)
    if sub is not None:
        bridge_service.sync_subscription(db, sub)


def suspend_user(db: Session, user_id: int, admin_id: int, reason: Optional[str] = None):
    user = get_user(db, user_id)
    previous = {"status": user.status}
    user.status = "SUSPENDED"
    user.updated_at = datetime.utcnow()
    _end_sessions(db, user.id, "suspended")

    log_action(
        db,
        actor_id=admin_id,
        action="user.suspended",
        target_type="user",
        target_id=user.id,
        previous_value=previous,
        new_value={"status": user.status},
        reason=reason,
    )
    db.commit()

    _sync_bridge_for(db, user.id)  # suspends their access on the AI servers (Claude connectors)

    return {"success": True, "message": "User suspended successfully"}


def _hard_delete_user(db: Session, user: User) -> None:
    """Remove the user and everything that only belongs to them. Only used when they have no
    payments or bills (those are accounting records and must stay)."""
    from app.models.bridge_connection import BridgeConnection, BridgeConnectorBlock
    from app.models.bill import Bill
    from app.models.checkout_otp import CheckoutOtp
    from app.models.coupon import Coupon, CouponRedemption
    from app.models.password_reset_otp import PasswordResetOtp
    from app.models.session import AuthSession
    from app.models.user_preferences import UserPreferences
    from app.models.ai import AIConversation

    uid = user.id
    # Their conversations (messages, attachments and feedback go with them via ON DELETE CASCADE).
    db.query(AIConversation).filter(AIConversation.user_id == uid).delete(synchronize_session=False)
    from app.models.bridge_usage import BridgeUsageDaily

    for model in (Subscription, AIUsageLimit, UserPreferences, PasswordResetOtp, BridgeConnection,
                  BridgeConnectorBlock, BridgeUsageDaily, AuthSession, CouponRedemption):
        col = getattr(model, "user_id", None)
        if col is not None:
            db.query(model).filter(col == uid).delete(synchronize_session=False)
    db.query(CheckoutOtp).filter(func.lower(CheckoutOtp.email) == (user.email or "").lower()).delete(synchronize_session=False)

    # Places where THIS user was recorded as the person who did something: keep those rows, drop the link.
    from app.models.audit_log import AuditLog as _Audit
    for model, col in (
        (_Audit, "actor_id"), (Subscription, "created_by_admin_id"), (Subscription, "salesman_id"),
        (Payment, "salesman_id"), (Payment, "recorded_by_admin_id"), (Bill, "created_by_admin_id"),
        (Bill, "salesman_id"), (Coupon, "created_by_admin_id"),
    ):
        db.query(model).filter(getattr(model, col) == uid).update({col: None}, synchronize_session=False)

    db.delete(user)


def delete_user(db: Session, user_id: int, admin_id: int, reason: Optional[str] = None):
    """
    Deleting a user frees their email address straight away, so the same person can register again.

    * No payments or bills -> the user and their data are removed from the database.
    * Has payments / GST bills -> those are accounting records and must be kept, so the account is
      anonymised instead: marked DELETED, login disabled, email changed to a placeholder.
    """
    import secrets

    from app.models.bill import Bill

    user = get_user(db, user_id)
    if user.id == admin_id:
        raise HTTPException(400, "You can't delete your own account.")

    original_email = user.email
    previous = {"status": user.status, "email": original_email, "name": user.name}
    has_records = (
        db.query(Payment.id).filter(Payment.user_id == user_id).first() is not None
        or db.query(Bill.id).filter(Bill.user_id == user_id).first() is not None
    )

    removed = False
    if not has_records:
        try:
            with db.begin_nested():
                _hard_delete_user(db, user)
            removed = True
        except Exception:  # an unexpected link we didn't clear — fall back to anonymising
            db.expire_all()
            user = get_user(db, user_id)

    if not removed:
        now = datetime.utcnow()
        user.status = "DELETED"
        user.deleted_at = now
        user.updated_at = now
        user.email = f"deleted-{user.id}-{original_email}"[:255]
        user.password = hash_password(secrets.token_hex(24))  # nobody can sign in to it
        user.is_admin = False
        user.is_staff = False
        _end_sessions(db, user_id, "deleted")
        for s in db.query(Subscription).filter(Subscription.user_id == user_id, Subscription.status == "active"):
            s.status = "cancelled"
            s.notes = (f"{s.notes}\n" if s.notes else "") + "Account deleted."

    log_action(
        db,
        actor_id=admin_id,
        action="user.deleted",
        target_type="user",
        target_id=user_id,
        previous_value=previous,
        new_value={"removed_from_database": removed, "kept_for_billing_records": not removed},
        reason=reason,
    )
    db.commit()

    bridge_service.safe_revoke(user_id, None if removed else db)  # drop their access on the AI servers
    if removed:
        return {"success": True, "message": "User deleted and removed from the database."}
    return {
        "success": True,
        "message": "User deleted. Their payments and bills are kept for your records, so the account was anonymised — the email address is free to use again.",
    }


def _short(v) -> str:
    text = "—" if v is None or v == "" else str(v)
    return text if len(text) <= 60 else text[:57] + "…"


def _summarise(previous: Optional[dict], new: Optional[dict], limit: int = 6) -> Optional[str]:
    """One readable line for an audit entry: what changed (old -> new), or what was set."""
    previous, new = previous or {}, new or {}
    parts = []
    for key in new:
        label = key.replace("_", " ")
        if key in previous:
            if previous[key] != new[key]:
                parts.append(f"{label}: {_short(previous[key])} → {_short(new[key])}")
        else:
            parts.append(f"{label}: {_short(new[key])}")
    if not new:
        parts = [f"{key.replace('_', ' ')}: {_short(value)}" for key, value in previous.items()]
    if len(parts) > limit:
        parts = parts[:limit] + [f"+{len(parts) - limit} more"]
    return "; ".join(parts) or None


def get_user_history(db: Session, user_id: int, page: int = 1, limit: int = 50):
    """Everything recorded about this customer: actions on their account AND on their subscription,
    payments, bills and ITL Bridge AI access (entries carry audit_logs.user_id; older entries are
    matched through the ids of the customer's own subscriptions / payments / bills)."""
    get_user(db, user_id)

    sub_ids = [r[0] for r in db.query(Subscription.id).filter(Subscription.user_id == user_id).all()]
    pay_ids = [r[0] for r in db.query(Payment.id).filter(Payment.user_id == user_id).all()]
    bill_ids = [r[0] for r in db.query(Bill.id).filter(Bill.user_id == user_id).all()]

    linked = [
        AuditLog.user_id == user_id,
        and_(AuditLog.target_type == "user", AuditLog.target_id == user_id),
    ]
    for target_type, ids in (("subscription", sub_ids), ("payment", pay_ids), ("bill", bill_ids)):
        if ids:
            linked.append(and_(AuditLog.target_type == target_type, AuditLog.target_id.in_(ids)))

    query = db.query(AuditLog).filter(or_(*linked)).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())

    total = query.count()
    rows = query.offset((page - 1) * limit).limit(limit).all()

    actor_ids = {row.actor_id for row in rows if row.actor_id is not None}
    actors = {}
    if actor_ids:
        actors = {
            user.id: user.name
            for user in db.query(User).filter(User.id.in_(actor_ids)).all()
        }

    labels = {"user": "Account", "subscription": "Subscription", "payment": "Payment", "bill": "Bill"}
    return {
        "items": [
            {
                "id": row.id,
                "timestamp": row.created_at,
                "action": row.action,
                "performed_by": actors.get(row.actor_id),
                "description": row.reason,
                "summary": _summarise(row.previous_value, row.new_value),
                "previous_value": row.previous_value,
                "new_value": row.new_value,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "target_label": f"{labels.get(row.target_type, row.target_type.title())} #{row.target_id}" if row.target_id else None,
            }
            for row in rows
        ],
        "page": page,
        "limit": limit,
        "total": total,
    }


# ── Subscription change history (Users > View > Subscription) ───────────────

_CHANGE_LABELS = {
    "plan": "Plan", "plan_id": "Plan", "products": "Products", "status": "Status",
    "start_date": "Start date", "expiry_date": "Expiry date", "renewal_date": "Renewal date",
    "base_price": "Price (before GST)", "gst_amount": "GST", "payable_amount": "Total (incl. GST)",
    "auto_renew": "Auto-renew", "source": "Source", "salesman": "Salesman",
    "days": "Days added", "bill_number": "Bill issued",
}
_HIDDEN_CHANGES = {"payment_id", "billing_cycle"}


def _change_value(v):
    if isinstance(v, list):
        return ", ".join(str(x) for x in v) or None
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return None if v in (None, "", "None") else str(v)


def _changes(previous: Optional[dict], new: Optional[dict]) -> list[dict]:
    previous, new = previous or {}, new or {}
    out = []
    for key, value in new.items():
        if key in _HIDDEN_CHANGES:
            continue
        before = _change_value(previous.get(key)) if key in previous else None
        after = _change_value(value)
        if key in previous and before == after:
            continue  # unchanged
        if key not in previous and after is None:
            continue
        out.append({"field": key, "label": _CHANGE_LABELS.get(key, key.replace("_", " ").title()),
                    "before": before, "after": after})
    return out


def subscription_changes(db: Session, user_id: int, all_subs: list, limit: int = 200) -> list[dict]:
    """Audit entries for the customer's subscription(s), newest first, as readable line items.
    A subscription with no entries at all (created before auditing) gets one 'current record' line."""
    sub_ids = [s.id for s in all_subs]
    if not sub_ids:
        return []
    rows = (
        db.query(AuditLog)
        .filter(AuditLog.target_type == "subscription", AuditLog.target_id.in_(sub_ids))
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(limit)
        .all()
    )
    actor_ids = {r.actor_id for r in rows if r.actor_id} | {s.created_by_admin_id for s in all_subs if s.created_by_admin_id}
    names = {u.id: u.name for u in db.query(User).filter(User.id.in_(actor_ids)).all()} if actor_ids else {}

    items = [
        {
            "id": r.id,
            "subscription_id": r.target_id,
            "action": r.action,
            "action_date": r.created_at,
            "performed_by": names.get(r.actor_id),
            "salesman": (r.new_value or {}).get("salesman"),
            "reason": r.reason,
            "changes": _changes(r.previous_value, r.new_value),
        }
        for r in rows
    ]

    audited = {r.target_id for r in rows}
    for sub in all_subs:
        if sub.id in audited:
            continue
        snapshot = subscription_service.audit_snapshot(db, sub)
        items.append({
            "id": None,
            "subscription_id": sub.id,
            "action": "subscription.record",
            "action_date": sub.created_at,
            "performed_by": names.get(sub.created_by_admin_id),
            "salesman": snapshot.get("salesman"),
            "reason": None,
            "changes": _changes(None, snapshot),
        })
    items.sort(key=lambda i: i["action_date"] or datetime.min, reverse=True)
    return items
