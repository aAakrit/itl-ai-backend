import logging
import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import ORJSONResponse

from app.db import Base, engine

# Import models so SQLAlchemy registers them
from app.models.user import User
from app.models.session import AuthSession
from app.models.subscription import Subscription
from app.models.payment import Payment
from app.models.ai_usage import AIUsageLimit
from app.models.audit_log import AuditLog
from app.models.password_reset_otp import PasswordResetOtp
from app.models.notification import Notification
from app.models.coupon import Coupon, CouponRedemption
from app.models.bill import Bill, BillSequence
from app.models.checkout_otp import CheckoutOtp
from app.models.bridge_connection import BridgeConnection, BridgeConnectorBlock
from app.models.bridge_usage import BridgeUsageDaily  # noqa: F401 — registers the table

# Routes
from app.routes.auth import router as auth_router
from app.routes.cms_page import router as cms_page_router
from app.routes.admin_user import router as admin_user
from app.routes.books import router as admin_books
from app.routes.ai import router as ai_router
from app.routes.subscription import router as admin_subscription_router
from app.routes.payment import router as admin_payment_router
from app.routes.payment import checkout_router as payment_checkout_router
from app.routes.notification import router as admin_notification_router
from app.routes.checkout import router as checkout_router
from app.routes.access import router as access_router
from app.routes.admin_coupons import router as admin_coupons_router
from app.routes.admin_bills import router as admin_bills_router
from app.routes.admin_logs import router as admin_logs_router
from app.routes.admin_dashboard import router as admin_dashboard_router
from app.routes.bridge import router as bridge_router, admin_router as admin_bridge_router
from app.services import bridge_service, payment_reconcile
from app.models.ai import (
    AIConversation,
    AIProviderSession,
    AIMessage,
    AIAttachment,
    AIFeedback,
)

# Exception Handlers
from app.core.exception_handlers import register_exception_handlers

# Create database tables
Base.metadata.create_all(bind=engine)

# create_all only creates missing tables — add the newer users column to an
# existing database too (idempotent; PostgreSQL).
with engine.begin() as _conn:
    _conn.exec_driver_sql("ALTER TABLE users ADD COLUMN IF NOT EXISTS signup_source VARCHAR(30)")
    _conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_users_signup_source ON users (signup_source)")

    # Products / terms (checkout + bundles). Idempotent; PostgreSQL.
    for _sql in (
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS products JSONB",
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS term_years INTEGER",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS products JSONB",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS term_years INTEGER",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS list_price NUMERIC(12,2)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS discount_amount NUMERIC(12,2)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS discount_source VARCHAR(20)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS coupon_id INTEGER REFERENCES coupons(id)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS coupon_code VARCHAR(40)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS salesman_id INTEGER REFERENCES users(id)",
        "CREATE INDEX IF NOT EXISTS ix_payments_salesman_id ON payments (salesman_id)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS price_override_reason TEXT",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS cgst_amount NUMERIC(12,2)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS sgst_amount NUMERIC(12,2)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS igst_amount NUMERIC(12,2)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS customer_firm VARCHAR(255)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS customer_city VARCHAR(100)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS customer_state VARCHAR(100)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS customer_pin VARCHAR(20)",
        # Back-fill rows that pre-date the products column (only touches NULLs, so it is safe to re-run).
        """UPDATE subscriptions SET products = CASE
               WHEN plan_id IN ('bundle_yearly', 'bundle_3year', 'bundle_5year') THEN '["itl_ai", "itl_bridge_ai"]'::jsonb
               WHEN plan_id IN ('bridge_yearly', 'bridge_3year') THEN '["itl_bridge_ai"]'::jsonb
               ELSE '["itl_ai"]'::jsonb END
           WHERE products IS NULL""",
        """UPDATE subscriptions SET term_years = CASE
               WHEN plan_id IN ('bundle_3year', 'bridge_3year') THEN 3
               WHEN plan_id = 'bundle_5year' THEN 5
               ELSE 1 END
           WHERE term_years IS NULL""",
        "UPDATE payments SET term_years = 1 WHERE term_years IS NULL",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_founder_member BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS founder_details TEXT",
        "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS salesman_id INTEGER REFERENCES users(id)",
        # A deleted user must not keep blocking their email address: free it (idempotent).
        "UPDATE users SET email = 'deleted-' || id || '-' || email WHERE status = 'DELETED' AND email NOT LIKE 'deleted-%%'",
    ):
        _conn.exec_driver_sql(_sql)

try:
    with engine.begin() as _conn:
        _conn.exec_driver_sql("ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS direct_sale BOOLEAN NOT NULL DEFAULT FALSE")
except Exception as _e:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).error("Couldn't add subscriptions.direct_sale: %s", _e)

# audit_logs.user_id: which customer an entry is about (powers Users > View > Activity). Run
# app/scripts/backfill_audit_log_user_id.sql once to fill it for entries written before this column existed.
try:
    with engine.begin() as _conn:
        _conn.exec_driver_sql("ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS user_id INTEGER")
        _conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_audit_logs_user_id ON audit_logs (user_id)")
except Exception as _e:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).error("Couldn't add audit_logs.user_id: %s", _e)

# One subscription per customer (cancelled rows are history). Existing databases get the index here;
# if duplicate live subscriptions are still present the index can't be built — it is logged and the
# service-level check still applies. Run app/scripts/one_subscription_per_user.sql first to clean them up.
try:
    with engine.begin() as _conn:
        _conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_one_subscription_per_user "
            "ON subscriptions (user_id) WHERE status <> 'cancelled'"
        )
except Exception as _e:  # noqa: BLE001
    import logging as _logging

    _logging.getLogger(__name__).error(
        "Couldn't create uq_one_subscription_per_user (duplicate live subscriptions still exist?): %s", _e
    )

# Emails are case-insensitive. Lower-case existing addresses where that can't collide with another
# account, then enforce uniqueness on lower(email). If two accounts already differ only by case the
# index can't be created — it's logged, and those duplicates need merging by hand (see CHANGES notes).
try:
    with engine.begin() as _conn:
        _conn.exec_driver_sql(
            "UPDATE users SET email = lower(email) WHERE email <> lower(email) AND NOT EXISTS "
            "(SELECT 1 FROM users u2 WHERE lower(u2.email) = lower(users.email) AND u2.id <> users.id)"
        )
except Exception as _e:  # noqa: BLE001
    logging.getLogger(__name__).warning("Couldn't lower-case existing emails: %s", _e)
try:
    with engine.begin() as _conn:
        _conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (lower(email))")
except Exception as _e:  # noqa: BLE001
    logging.getLogger(__name__).warning(
        "Unique index on lower(email) NOT created — duplicate accounts differing only by case exist: %s", _e
    )

app = FastAPI(
    title="ITL AI Backend",
    version="1.0.0",
    default_response_class=ORJSONResponse,
)

register_exception_handlers(app)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://162.219.30.161:8080",
        "https://www.incometaxlibrary.in",
        "https://incometaxlibrary.in",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# GZip
app.add_middleware(
    GZipMiddleware,
    minimum_size=1000,
)


@app.get("/")
def root():
    return {
        "message": "ITL AI Backend Running"
    }


@app.get("/health")
def health():
    return {
        "status": "healthy"
    }


app.include_router(auth_router)
app.include_router(cms_page_router)
app.include_router(admin_user)
app.include_router(admin_books)
app.include_router(ai_router)
app.include_router(admin_subscription_router)
app.include_router(admin_payment_router)
app.include_router(payment_checkout_router)
app.include_router(checkout_router)
app.include_router(access_router)
app.include_router(admin_coupons_router)
app.include_router(admin_bills_router)
app.include_router(admin_notification_router)
app.include_router(admin_logs_router)
app.include_router(admin_dashboard_router)
app.include_router(bridge_router)
app.include_router(admin_bridge_router)


@app.on_event("startup")
async def start_payment_reconcile():
    # Safety net: confirms paid Paytm orders whose browser never reported back.
    asyncio.create_task(payment_reconcile.payment_reconcile_loop())


@app.on_event("startup")
async def start_bridge_resync():
    # Nightly safety net for ITL Bridge AI: re-sends every active
    # subscription (idempotent), repairing anything a payment hook missed.
    if bridge_service.configured_connectors():
        asyncio.create_task(bridge_service.nightly_resync_loop())
        # Keeps every customer's ITL Bridge AI usage history (the servers only report "today").
        from app.services import usage_service

        asyncio.create_task(usage_service.usage_loop())
