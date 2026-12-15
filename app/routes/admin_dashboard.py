"""Database-backed admin dashboard aggregates."""
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends
from sqlalchemy import func, case, extract
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models.user import User
from app.models.subscription import Subscription
from app.models.payment import Payment
from app.models.ai import AIMessage
from app.routes.auth import require_admin

router = APIRouter(prefix="/admin/dashboard", tags=["Admin Dashboard"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _month_key(value):
    return value.strftime("%Y-%m")


def _delta(current, previous):
    if previous == 0:
        return 100.0 if current > 0 else 0.0
    return round(((current - previous) / previous) * 100, 1)


@router.get("/overview")
def dashboard_overview(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Return current KPIs and the last 12 calendar months of activity."""
    now = datetime.utcnow()
    this_month = datetime(now.year, now.month, 1)
    if now.month == 1:
        previous_month = datetime(now.year - 1, 12, 1)
    else:
        previous_month = datetime(now.year, now.month - 1, 1)

    months = []
    year, month = now.year, now.month
    for _ in range(12):
        months.append(datetime(year, month, 1))
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    months.reverse()
    start = months[0]

    total_users = db.query(func.count(User.id)).filter(User.status != "DELETED").scalar() or 0
    active_users = db.query(func.count(User.id)).filter(User.status == "APPROVED").scalar() or 0
    active_subscriptions = db.query(func.count(Subscription.id)).filter(
        Subscription.status == "active",
        (Subscription.expiry_date.is_(None)) | (Subscription.expiry_date >= now),
    ).scalar() or 0

    collected_query = db.query(func.coalesce(func.sum(Payment.payable_amount), 0)).filter(
        func.lower(Payment.status) == "success"
    )
    collected_total = collected_query.scalar() or Decimal("0")
    collected_this_month = db.query(func.coalesce(func.sum(Payment.payable_amount), 0)).filter(
        func.lower(Payment.status) == "success",
        func.coalesce(Payment.paid_at, Payment.created_at) >= this_month,
    ).scalar() or Decimal("0")
    collected_previous_month = db.query(func.coalesce(func.sum(Payment.payable_amount), 0)).filter(
        func.lower(Payment.status) == "success",
        func.coalesce(Payment.paid_at, Payment.created_at) >= previous_month,
        func.coalesce(Payment.paid_at, Payment.created_at) < this_month,
    ).scalar() or Decimal("0")

    query_total = db.query(func.count(AIMessage.id)).filter(
        AIMessage.query.isnot(None), func.trim(AIMessage.query) != ""
    ).scalar() or 0
    queries_this_month = db.query(func.count(AIMessage.id)).filter(
        AIMessage.query.isnot(None), func.trim(AIMessage.query) != "",
        AIMessage.created_at >= this_month,
    ).scalar() or 0
    queries_previous_month = db.query(func.count(AIMessage.id)).filter(
        AIMessage.query.isnot(None), func.trim(AIMessage.query) != "",
        AIMessage.created_at >= previous_month,
        AIMessage.created_at < this_month,
    ).scalar() or 0

    def monthly_counts(model, date_column, filters=()):
        rows = db.query(
            extract("year", date_column).label("yr"),
            extract("month", date_column).label("mo"),
            func.count().label("total"),
        ).filter(date_column >= start, *filters).group_by("yr", "mo").all()
        values = {f"{int(r.yr):04d}-{int(r.mo):02d}": int(r.total) for r in rows}
        return [values.get(_month_key(m), 0) for m in months]

    user_trend = monthly_counts(User, User.created_at, (User.status != "DELETED",))
    subscription_trend = monthly_counts(Subscription, Subscription.created_at)
    query_trend = monthly_counts(AIMessage, AIMessage.created_at, (AIMessage.query.isnot(None), func.trim(AIMessage.query) != ""))

    payment_rows = db.query(
        extract("year", func.coalesce(Payment.paid_at, Payment.created_at)).label("yr"),
        extract("month", func.coalesce(Payment.paid_at, Payment.created_at)).label("mo"),
        func.coalesce(func.sum(Payment.payable_amount), 0).label("amount"),
    ).filter(
        func.lower(Payment.status) == "success",
        func.coalesce(Payment.paid_at, Payment.created_at) >= start,
    ).group_by("yr", "mo").all()
    payment_values = {f"{int(r.yr):04d}-{int(r.mo):02d}": float(r.amount or 0) for r in payment_rows if r.yr and r.mo}
    revenue_trend = [payment_values.get(_month_key(m), 0) for m in months]

    plan_rows = db.query(
        Subscription.plan_name,
        Subscription.plan_id,
        func.count(Subscription.id),
    ).filter(
        Subscription.status == "active",
        (Subscription.expiry_date.is_(None)) | (Subscription.expiry_date >= now),
    ).group_by(Subscription.plan_name, Subscription.plan_id).order_by(func.count(Subscription.id).desc()).all()
    plan_distribution = [
        {"label": name or plan_id or "Unspecified", "count": int(count)}
        for name, plan_id, count in plan_rows
    ]

    month_labels = [m.strftime("%b %Y") for m in months]
    metrics = [
        {"key": "users", "label": "Total users", "value": str(total_users), "delta": _delta(user_trend[-1], user_trend[-2]), "trend": user_trend},
        {"key": "subscriptions", "label": "Active subscriptions", "value": str(active_subscriptions), "delta": _delta(subscription_trend[-1], subscription_trend[-2]), "trend": subscription_trend},
        {"key": "revenue", "label": "Revenue collected", "value": f"₹{float(collected_total):,.2f}", "delta": _delta(float(collected_this_month), float(collected_previous_month)), "trend": revenue_trend},
        {"key": "queries", "label": "AI queries (this month)", "value": str(queries_this_month), "delta": _delta(queries_this_month, queries_previous_month), "trend": query_trend},
    ]
    return {
        "metrics": metrics,
        "plan_distribution": plan_distribution,
        "monthly": {
            "labels": month_labels,
            "users": user_trend,
            "subscriptions": subscription_trend,
            "revenue_collected": revenue_trend,
            "ai_queries": query_trend,
        },
        "totals": {
            "total_users": int(total_users),
            "active_users": int(active_users),
            "active_subscriptions": int(active_subscriptions),
            "revenue_collected": float(collected_total),
            "ai_queries": int(query_total),
        },
        "generated_at": now.isoformat() + "Z",
    }
