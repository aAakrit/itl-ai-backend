"""
ITL Bridge AI usage history.

The Bridge (MCP) server only reports TODAY's counters for a customer, and resets them every day.
This table keeps what we saw, one row per customer, connector and day, so the full history is
available in Users > View > AI Usage. Rows are filled by app/services/usage_service.py (an hourly
collector, plus whenever the customer's or an admin's view fetches live status). Within a day the
counters only go up, so the highest value seen is the day's total.
"""

from datetime import datetime

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint

from app.db import Base


class BridgeUsageDaily(Base):
    __tablename__ = "bridge_usage_daily"
    __table_args__ = (
        UniqueConstraint("user_id", "connector", "usage_date", name="uq_bridge_usage_user_connector_day"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    connector = Column(String(10), nullable=False)  # gst | it
    usage_date = Column(Date, nullable=False, index=True)  # the day, in config.BRIDGE_USAGE_TZ

    searches = Column(Integer, nullable=False, default=0)
    documents = Column(Integer, nullable=False, default=0)
    # The daily limits in force when last seen (they can change over time).
    search_limit = Column(Integer, nullable=True)
    document_limit = Column(Integer, nullable=True)

    first_seen_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
