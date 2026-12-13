"""
Usage history for Users > View > AI Usage.

* ITL Bridge AI (the GST AI / Income Tax AI connectors): the Bridge servers only report TODAY's
  counters, so this module copies them into bridge_usage_daily — hourly for every customer
  (usage_loop), and whenever someone looks (customer's own status page, admin's AI Usage tab).
  Counters only go up within a day, so the highest value seen is that day's total.
  History starts from when collecting began; the Bridge servers hold nothing older to import.
* Website AI (chat, case law, notice reply, summarizer): already stored message by message in
  ai_messages, so history is simply counted from there — nothing extra to save.
"""

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import Date, case, cast, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import BRIDGE_USAGE_POLL_MINUTES, BRIDGE_USAGE_TZ
from app.models.ai import AIConversation, AIMessage
from app.models.bridge_usage import BridgeUsageDaily
from app.services import bridge_service as bridge

logger = logging.getLogger(__name__)

PAGE = 200


# ── Time ────────────────────────────────────────────────────────────────

def _tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(BRIDGE_USAGE_TZ)
    except Exception:  # noqa: BLE001 — no tz database installed: fall back to IST
        return timezone(timedelta(hours=5, minutes=30))


def usage_day(now_utc: Optional[datetime] = None) -> date:
    """Today's date in the timezone the Bridge servers reset their counters in."""
    now_utc = now_utc or datetime.utcnow()
    return now_utc.replace(tzinfo=timezone.utc).astimezone(_tz()).date()


def _int(v) -> Optional[int]:
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


# ── Collecting ──────────────────────────────────────────────────────────

def record(
    db: Session,
    user_id: int,
    connector: str,
    searches,
    documents,
    search_limit=None,
    document_limit=None,
    day: Optional[date] = None,
) -> bool:
    """Keeps the highest counters seen today. Flushes only — the caller commits. Zero-usage days are not stored."""
    s, d = _int(searches) or 0, _int(documents) or 0
    if s <= 0 and d <= 0:
        return False
    now = datetime.utcnow()
    stmt = pg_insert(BridgeUsageDaily).values(
        user_id=user_id, connector=connector, usage_date=day or usage_day(now),
        searches=s, documents=d, search_limit=_int(search_limit), document_limit=_int(document_limit),
        first_seen_at=now, updated_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_bridge_usage_user_connector_day",
        set_={
            "searches": func.greatest(BridgeUsageDaily.searches, stmt.excluded.searches),
            "documents": func.greatest(BridgeUsageDaily.documents, stmt.excluded.documents),
            "search_limit": stmt.excluded.search_limit,
            "document_limit": stmt.excluded.document_limit,
            "updated_at": now,
        },
    )
    db.execute(stmt)
    return True


def record_status(db: Session, user_id: int, connector: str, status: Optional[dict]) -> bool:
    """Saves the `usage_today` block of a Bridge subscription status (see types/bridge.ts)."""
    usage = (status or {}).get("usage_today") or {}
    return record(
        db, user_id, connector, usage.get("searches"), usage.get("documents"),
        usage.get("search_limit"), usage.get("document_limit"),
    )


def snapshot_user(db: Session, user_id: int) -> dict:
    """Live status of one customer on every configured connector, saving today's counters on the way."""
    out = {}
    for key in bridge.configured_connectors():
        entry = {"label": bridge.CONNECTORS[key]["label"], "status": None, "error": None}
        try:
            entry["status"] = bridge.get_status(bridge.user_key(user_id), connector=key)
            record_status(db, user_id, key, entry["status"])
        except bridge.BridgeError as e:
            if e.status != 404:  # 404 = this connector has never heard of the customer
                entry["error"] = e.message
        out[key] = entry
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    return out


def snapshot_all(db: Session) -> dict:
    """Reads every customer's counters from every configured connector (a few calls per 200 customers)."""
    recorded, errors = 0, []
    for key in bridge.configured_connectors():
        offset = 0
        while True:
            try:
                data = bridge.list_subscriptions(limit=PAGE, offset=offset, connector=key)
            except bridge.BridgeError as e:
                errors.append(f"{key}: {e.message}")
                break
            rows = data.get("subscriptions", []) or []
            for row in rows:
                uid = bridge.website_user_id(row.get("user_id"))
                if uid is None:
                    continue
                if record(db, uid, key, row.get("searches_today"), row.get("documents_today"),
                          row.get("search_limit"), row.get("document_limit")):
                    recorded += 1
            db.commit()
            offset += PAGE
            if len(rows) < PAGE or offset >= int(data.get("total") or 0):
                break
    return {"recorded": recorded, "errors": errors}


async def usage_loop() -> None:
    """Runs snapshot_all every BRIDGE_USAGE_POLL_MINUTES, plus once just before the Bridge day rolls over
    so the evening's usage is never lost. Both gunicorn workers run this; the upsert makes that harmless."""
    from app.db import SessionLocal

    def _run() -> dict:
        db = SessionLocal()
        try:
            return snapshot_all(db)
        finally:
            db.close()

    poll = timedelta(minutes=max(5, BRIDGE_USAGE_POLL_MINUTES))
    while True:
        now = datetime.utcnow()
        nxt = now + poll
        local_now = now.replace(tzinfo=timezone.utc).astimezone(_tz())
        midnight = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        boundary = (midnight - timedelta(minutes=3)).astimezone(timezone.utc).replace(tzinfo=None)
        if now < boundary < nxt:
            nxt = boundary
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            result = await asyncio.to_thread(_run)
            logger.info("ITL Bridge AI usage snapshot: %s", result)
        except Exception as e:  # noqa: BLE001
            logger.error("ITL Bridge AI usage snapshot failed: %s", e)


# ── Reading ─────────────────────────────────────────────────────────────

def _totals(days: dict, today: date) -> dict:
    """`days` = {date: (a, b)}. Sums for today, 7/30 days, this month, this year and all time."""
    def total(start: Optional[date]):
        a = b = n = 0
        for d, (x, y) in days.items():
            if start is None or d >= start:
                a, b, n = a + x, b + y, n + 1
        return {"searches": a, "documents": b, "active_days": n}

    return {
        "today": total(today),
        "last_7_days": total(today - timedelta(days=6)),
        "last_30_days": total(today - timedelta(days=29)),
        "this_month": total(today.replace(day=1)),
        "this_year": total(today.replace(month=1, day=1)),
        "all_time": total(None),
    }


def bridge_usage(db: Session, user_id: int, days: int, live: bool = True) -> dict:
    """Stored history per connector (+ live status when `live`). Newest day first, last `days` days."""
    today = usage_day()
    live_status = snapshot_user(db, user_id) if live else {}  # also saves today's counters first

    rows = (
        db.query(BridgeUsageDaily)
        .filter(BridgeUsageDaily.user_id == user_id)
        .order_by(BridgeUsageDaily.usage_date.desc())
        .all()
    )
    connectors = []
    for key, c in bridge.CONNECTORS.items():
        mine = [r for r in rows if r.connector == key]
        by_day = {r.usage_date: (r.searches or 0, r.documents or 0) for r in mine}
        window_start = today - timedelta(days=days - 1)
        status = (live_status.get(key) or {}).get("status") or {}
        usage = status.get("usage_today") or {}
        connectors.append({
            "key": key,
            "label": c["label"],
            "configured": bridge.is_configured(key),
            "live_error": (live_status.get(key) or {}).get("error"),
            "plan": (status.get("subscription") or {}).get("plan"),
            "plan_status": (status.get("subscription") or {}).get("status"),
            "expires_at": (status.get("subscription") or {}).get("expires_at"),
            "today": {
                "searches": _int(usage.get("searches")) if usage else by_day.get(today, (0, 0))[0],
                "documents": _int(usage.get("documents")) if usage else by_day.get(today, (0, 0))[1],
                "search_limit": _int(usage.get("search_limit")) if usage else None,
                "document_limit": _int(usage.get("document_limit")) if usage else None,
            },
            "totals": _totals(by_day, today),
            "tracking_since": min((r.first_seen_at for r in mine), default=None),
            "daily": [
                {"date": r.usage_date, "searches": r.searches or 0, "documents": r.documents or 0,
                 "search_limit": r.search_limit, "document_limit": r.document_limit}
                for r in mine if r.usage_date >= window_start
            ],
        })
    return {"timezone": BRIDGE_USAGE_TZ, "connectors": connectors}


def website_ai_usage(db: Session, user_id: int, days: int) -> dict:
    """Questions asked on the website's AI tools, counted from ai_messages (one row = one question + answer)."""
    today = usage_day()
    local_day = cast(func.timezone(BRIDGE_USAGE_TZ, func.timezone("UTC", AIMessage.created_at)), Date)
    rows = (
        db.query(
            local_day.label("d"),
            func.count(AIMessage.id),
            func.sum(case((AIMessage.deep_research_used.is_(True), 1), else_=0)),
            func.sum(case((AIMessage.web_search_used.is_(True), 1), else_=0)),
        )
        .join(AIConversation, AIConversation.id == AIMessage.conversation_id)
        .filter(AIConversation.user_id == user_id)
        .group_by("d")
        .order_by(local_day.desc())
        .all()
    )
    by_day = {d: (int(n or 0), int(deep or 0)) for d, n, deep, _web in rows}
    totals = {
        k: {"questions": v["searches"], "deep_research": v["documents"], "active_days": v["active_days"]}
        for k, v in _totals(by_day, today).items()
    }
    by_type = (
        db.query(AIMessage.message_type, func.count(AIMessage.id))
        .join(AIConversation, AIConversation.id == AIMessage.conversation_id)
        .filter(AIConversation.user_id == user_id)
        .group_by(AIMessage.message_type)
        .order_by(func.count(AIMessage.id).desc())
        .all()
    )
    window_start = today - timedelta(days=days - 1)
    return {
        "totals": totals,
        "by_type": [{"type": t or "chat", "questions": int(n)} for t, n in by_type],
        "daily": [
            {"date": d, "questions": int(n or 0), "deep_research": int(deep or 0), "web_search": int(web or 0)}
            for d, n, deep, web in rows if d >= window_start
        ],
    }


def user_usage(db: Session, user_id: int, days: int = 90) -> dict:
    return {
        "days": days,
        "bridge": bridge_usage(db, user_id, days),
        "website_ai": website_ai_usage(db, user_id, days),
    }
