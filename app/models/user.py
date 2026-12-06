from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from app.db import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)

    # Authentication
    email = Column(String(255), unique=True, nullable=False, index=True)
    username = Column(String(100), unique=True, nullable=True)
    password = Column(String, nullable=False)

    # Profile
    name = Column(String(255), nullable=False)
    firm = Column(String(255))

    # Contact
    mobile = Column(String(20))
    telephone = Column(String(20))
    gstin = Column(String(20))

    address = Column(String(500))
    city = Column(String(100))
    state = Column(String(100))
    pin_code = Column(String(20))

    # Subscription (Future)
    plan = Column(String(50), nullable=True)

    # Status
    status = Column(String(20), default="PENDING", nullable=False)

    # Roles
    is_admin = Column(Boolean, default=False)
    is_staff = Column(Boolean, default=False)

    # Audit
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    approved_at = Column(DateTime, nullable=True)
    approved_by = Column(Integer, nullable=True)

    last_login = Column(DateTime, nullable=True)

    # Which product page the account was created from: "itl_ai" (default,
    # also NULL for older rows) or "itl_bridge_ai". Used for the admin
    # ITL AI / ITL Bridge AI filter — accounts are shared between products.
    signup_source = Column(String(30), nullable=True, index=True)

    deleted_at = Column(DateTime, nullable=True)

    # Founder member (shown in the admin list and in the user-details download)
    is_founder_member = Column(Boolean, default=False, nullable=False, server_default="false")
    founder_details = Column(Text, nullable=True)