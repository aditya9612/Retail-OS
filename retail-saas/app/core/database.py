
from datetime import datetime
from typing import Generator
from urllib.parse import unquote, urlparse

from sqlalchemy import DateTime, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from app.core.config import get_settings
from app.core.logger import logger


settings = get_settings()


def _connect_args(database_url: str) -> dict:
    if database_url.startswith("sqlite"):
        return {}

    return {"charset": "utf8mb4"}


def _engine_kwargs(database_url: str) -> dict:
    kwargs = {
        "echo": False,
        "connect_args": _connect_args(database_url),
    }

    if not database_url.startswith("sqlite"):
        kwargs.update(
            {
                "pool_pre_ping": True,
                "pool_recycle": 3600,
                "pool_size": 20,
                "max_overflow": 40,
                "pool_timeout": 30,
            }
        )

    return kwargs


engine = create_engine(
    settings.DATABASE_URL,
    **_engine_kwargs(settings.DATABASE_URL),
)


SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow,
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


def get_db() -> Generator:
    db = SessionLocal()

    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_database_name(database_url: str) -> str:
    parsed = urlparse(database_url)
    return unquote(parsed.path.lstrip("/"))


def ensure_database_exists(database_url: str | None = None) -> None:
    url = database_url or settings.DATABASE_URL

    db_name = get_database_name(url)

    if not db_name:
        raise ValueError("DATABASE_URL must include a database name")

    parsed = urlparse(url)

    server_url = (
        f"{parsed.scheme}://{parsed.netloc}/"
        if parsed.scheme
        else url.rsplit("/", 1)[0] + "/"
    )

    bootstrap_engine = create_engine(
        server_url,
        pool_pre_ping=True,
        connect_args={"charset": "utf8mb4"},
    )

    with bootstrap_engine.connect() as connection:
        connection.execute(
            text(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                "CHARACTER SET utf8mb4 "
                "COLLATE utf8mb4_unicode_ci"
            )
        )

        connection.commit()

    bootstrap_engine.dispose()


def ensure_schema_compatibility() -> None:
    if settings.DATABASE_URL.startswith("sqlite"):
        try:
            Base.metadata.create_all(bind=engine)
        except Exception:
            pass
        return

    try:
        # 1. Fetch existing tables and columns.
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT TABLE_NAME, COLUMN_NAME "
                    "FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE()"
                )
            ).fetchall()

        existing_cols: dict[str, set[str]] = {}

        for tname, cname in rows:
            existing_cols.setdefault(tname.lower(), set()).add(cname.lower())

        # 2. Legacy column compatibility.
        if "roles" in existing_cols:
            if "is_system" not in existing_cols["roles"]:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `roles` "
                                "ADD COLUMN `is_system` "
                                "TINYINT(1) NOT NULL DEFAULT 0"
                            )
                        )
                    existing_cols["roles"].add("is_system")
                except Exception as exc:
                    logger.warning("Could not add roles.is_system: %s", exc)

        if "users" in existing_cols:
            user_cols = existing_cols["users"]

            if "hashed_password" in user_cols and "password_hash" not in user_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `users` CHANGE COLUMN "
                                "`hashed_password` `password_hash` "
                                "VARCHAR(255) NOT NULL"
                            )
                        )
                    user_cols.discard("hashed_password")
                    user_cols.add("password_hash")
                except Exception as exc:
                    logger.warning("Could not rename hashed_password: %s", exc)

        if "tenants" in existing_cols:
            tenant_cols = existing_cols["tenants"]

            if "slug" in tenant_cols and "domain" not in tenant_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `tenants` CHANGE COLUMN "
                                "`slug` `domain` VARCHAR(255) NOT NULL"
                            )
                        )
                    tenant_cols.discard("slug")
                    tenant_cols.add("domain")
                except Exception as exc:
                    logger.warning("Could not rename tenants.slug: %s", exc)

            elif "domain" not in tenant_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `tenants` ADD COLUMN "
                                "`domain` VARCHAR(255) NOT NULL DEFAULT ''"
                            )
                        )
                    tenant_cols.add("domain")
                except Exception as exc:
                    logger.warning("Could not add tenants.domain: %s", exc)

            if "settings" not in tenant_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `tenants` "
                                "ADD COLUMN `settings` JSON NULL"
                            )
                        )
                    tenant_cols.add("settings")
                except Exception as exc:
                    logger.warning("Could not add tenants.settings: %s", exc)

            if "current_subscription_id" not in tenant_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `tenants` "
                                "ADD COLUMN `current_subscription_id` INT NULL"
                            )
                        )
                    tenant_cols.add("current_subscription_id")
                except Exception as exc:
                    logger.warning(
                        "Could not add tenants.current_subscription_id: %s",
                        exc,
                    )

        if "stores" in existing_cols:
            store_cols = existing_cols["stores"]

            store_additions = [
                ("email", "VARCHAR(255) NULL"),
                ("is_main", "TINYINT(1) NOT NULL DEFAULT 0"),
                ("code", "VARCHAR(50) NULL"),
                ("city", "VARCHAR(100) NULL"),
                ("state", "VARCHAR(100) NULL"),
                ("pincode", "VARCHAR(20) NULL"),
            ]

            for col_name, col_def in store_additions:
                if col_name not in store_cols:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"ALTER TABLE `stores` "
                                    f"ADD COLUMN `{col_name}` {col_def}"
                                )
                            )
                        store_cols.add(col_name)
                    except Exception as exc:
                        logger.warning(
                            "Could not add stores.%s: %s",
                            col_name,
                            exc,
                        )

        if "customers" in existing_cols:
            cust_cols = existing_cols["customers"]

            cust_additions = [
                ("status", "VARCHAR(20) NOT NULL DEFAULT 'active'"),
                ("segment", "VARCHAR(20) NOT NULL DEFAULT 'new'"),
                ("total_spend", "INT NOT NULL DEFAULT 0"),
                ("loyalty_points", "INT NOT NULL DEFAULT 0"),
                ("whatsapp_opt_in", "TINYINT(1) NOT NULL DEFAULT 1"),
                ("sms_opt_in", "TINYINT(1) NOT NULL DEFAULT 1"),
                ("gstin", "VARCHAR(20) NULL"),
            ]

            for col_name, col_def in cust_additions:
                if col_name not in cust_cols:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"ALTER TABLE `customers` "
                                    f"ADD COLUMN `{col_name}` {col_def}"
                                )
                            )
                        cust_cols.add(col_name)
                    except Exception as exc:
                        logger.warning(
                            "Could not add customers.%s: %s",
                            col_name,
                            exc,
                        )

        if "customer_feedback" in existing_cols:
            fb_cols = existing_cols["customer_feedback"]

            if "feedback" not in fb_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `customer_feedback` "
                                "ADD COLUMN `feedback` TEXT NULL"
                            )
                        )
                    fb_cols.add("feedback")
                except Exception as exc:
                    logger.warning(
                        "Could not add customer_feedback.feedback: %s",
                        exc,
                    )

        if "loyalty_points" in existing_cols:
            lp_cols = existing_cols["loyalty_points"]

            if "reason" not in lp_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `loyalty_points` "
                                "ADD COLUMN `reason` VARCHAR(500) NULL"
                            )
                        )
                    lp_cols.add("reason")
                except Exception as exc:
                    logger.warning(
                        "Could not add loyalty_points.reason: %s",
                        exc,
                    )

        if "document_settings" in existing_cols:
            doc_cols = existing_cols["document_settings"]
            doc_bool_additions = [
                ("show_footer", 1),
                ("show_company_stamp", 0),
                ("show_page_number", 1),
                ("show_powered_by", 1),
                ("show_cashier_name", 1),
            ]
            for col_name, default_bit in doc_bool_additions:
                if col_name not in doc_cols:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"ALTER TABLE `document_settings` "
                                    f"ADD COLUMN `{col_name}` TINYINT(1) NOT NULL DEFAULT {default_bit}"
                                )
                            )
                        doc_cols.add(col_name)
                    except Exception as exc:
                        logger.warning("Could not add document_settings.%s: %s", col_name, exc)
                else:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"UPDATE `document_settings` SET `{col_name}` = {default_bit} "
                                    f"WHERE `{col_name}` IS NULL"
                                )
                            )
                    except Exception as exc:
                        logger.warning("Could not backfill document_settings.%s: %s", col_name, exc)

        if "products" in existing_cols:
            prod_cols = existing_cols["products"]

            if "selling_price" not in prod_cols and "price" in prod_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `products` CHANGE COLUMN "
                                "`price` `selling_price` "
                                "NUMERIC(12,2) NOT NULL"
                            )
                        )
                    prod_cols.discard("price")
                    prod_cols.add("selling_price")
                except Exception as exc:
                    logger.warning("Could not rename products.price: %s", exc)

            if "tax_rate" not in prod_cols and "gst_rate" in prod_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `products` CHANGE COLUMN "
                                "`gst_rate` `tax_rate` "
                                "NUMERIC(5,2) NOT NULL DEFAULT 0.00"
                            )
                        )
                    prod_cols.discard("gst_rate")
                    prod_cols.add("tax_rate")
                except Exception as exc:
                    logger.warning("Could not rename products.gst_rate: %s", exc)

            prod_additions = [
                ("cost_price", "NUMERIC(10,2) NOT NULL DEFAULT 0.00"),
                ("min_stock_alert", "INT NOT NULL DEFAULT 5"),
                ("stock_status", "VARCHAR(20) NOT NULL DEFAULT 'in_stock'"),
                ("unit", "VARCHAR(20) NOT NULL DEFAULT 'pcs'"),
                ("mrp", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("track_batch", "TINYINT(1) NOT NULL DEFAULT 0"),
                ("track_expiry", "TINYINT(1) NOT NULL DEFAULT 0"),
                ("batch_number", "VARCHAR(100) NULL"),
                ("expiry_date", "DATE NULL"),
            ]

            for col_name, col_def in prod_additions:
                if col_name not in prod_cols:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"ALTER TABLE `products` "
                                    f"ADD COLUMN `{col_name}` {col_def}"
                                )
                            )
                        prod_cols.add(col_name)
                    except Exception as exc:
                        logger.warning(
                            "Could not add products.%s: %s",
                            col_name,
                            exc,
                        )

        if "orders" in existing_cols:
            order_cols = existing_cols["orders"]

            if "discount_amount" not in order_cols and "discount" in order_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `orders` CHANGE COLUMN "
                                "`discount` `discount_amount` "
                                "NUMERIC(12,2) NOT NULL DEFAULT 0.00"
                            )
                        )
                    order_cols.discard("discount")
                    order_cols.add("discount_amount")
                except Exception as exc:
                    logger.warning("Could not rename orders.discount: %s", exc)

            order_additions = [
                ("order_type", "VARCHAR(20) NOT NULL DEFAULT 'pos'"),
                ("discount_amount", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("tax_amount", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("delivery_address", "VARCHAR(500) NULL"),
                ("delivery_pincode", "VARCHAR(20) NULL"),
                ("coupon_code", "VARCHAR(50) NULL"),
                ("payment_method", "VARCHAR(30) NULL"),
                ("cgst_amount", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("sgst_amount", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("igst_amount", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
                ("round_off", "NUMERIC(12,2) NOT NULL DEFAULT 0.00"),
            ]

            for col_name, col_def in order_additions:
                if col_name not in order_cols:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f"ALTER TABLE `orders` "
                                    f"ADD COLUMN `{col_name}` {col_def}"
                                )
                            )
                        order_cols.add(col_name)
                    except Exception as exc:
                        logger.warning(
                            "Could not add orders.%s: %s",
                            col_name,
                            exc,
                        )

        if "order_items" in existing_cols:
            item_cols = existing_cols["order_items"]

            if "variant_id" not in item_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `order_items` "
                                "ADD COLUMN `variant_id` INT NULL"
                            )
                        )
                    item_cols.add("variant_id")
                except Exception as exc:
                    logger.warning(
                        "Could not add order_items.variant_id: %s",
                        exc,
                    )

            if "variant" not in item_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `order_items` "
                                "ADD COLUMN `variant` VARCHAR(100) NULL"
                            )
                        )
                    item_cols.add("variant")
                except Exception as exc:
                    logger.warning(
                        "Could not add order_items.variant: %s",
                        exc,
                    )

        if "storefront_settings" in existing_cols:
            sf_cols = existing_cols["storefront_settings"]

            if "maintenance_mode" in sf_cols and "is_maintenance_mode" not in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `storefront_settings` "
                                "CHANGE COLUMN `maintenance_mode` "
                                "`is_maintenance_mode` TINYINT(1) NOT NULL DEFAULT 0"
                            )
                        )
                    sf_cols.discard("maintenance_mode")
                    sf_cols.add("is_maintenance_mode")
                except Exception as exc:
                    logger.warning(
                        "Could not rename storefront_settings.maintenance_mode: %s",
                        exc,
                    )

            elif "maintenance_mode" in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `storefront_settings` "
                                "MODIFY COLUMN `maintenance_mode` "
                                "TINYINT(1) NULL DEFAULT 0"
                            )
                        )
                except Exception as exc:
                    logger.warning(
                        "Could not set default for storefront_settings.maintenance_mode: %s",
                        exc,
                    )

            if "terms_and_conditions" in sf_cols and "terms_conditions" not in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `storefront_settings` "
                                "CHANGE COLUMN `terms_and_conditions` "
                                "`terms_conditions` TEXT NULL"
                            )
                        )
                    sf_cols.discard("terms_and_conditions")
                    sf_cols.add("terms_conditions")
                except Exception as exc:
                    logger.warning(
                        "Could not rename storefront_settings.terms_and_conditions: %s",
                        exc,
                    )

            elif "terms_and_conditions" in sf_cols and "terms_conditions" in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE `storefront_settings` "
                                "SET `terms_conditions` = `terms_and_conditions` "
                                "WHERE `terms_conditions` IS NULL "
                                "AND `terms_and_conditions` IS NOT NULL"
                            )
                        )
                except Exception as exc:
                    logger.warning(
                        "Could not sync terms_conditions: %s",
                        exc,
                    )

            if "refund_policy" in sf_cols and "return_policy" not in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "ALTER TABLE `storefront_settings` "
                                "CHANGE COLUMN `refund_policy` "
                                "`return_policy` TEXT NULL"
                            )
                        )
                    sf_cols.discard("refund_policy")
                    sf_cols.add("return_policy")
                except Exception as exc:
                    logger.warning(
                        "Could not rename storefront_settings.refund_policy: %s",
                        exc,
                    )

            elif "refund_policy" in sf_cols and "return_policy" in sf_cols:
                try:
                    with engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE `storefront_settings` "
                                "SET `return_policy` = `refund_policy` "
                                "WHERE `return_policy` IS NULL "
                                "AND `refund_policy` IS NOT NULL"
                            )
                        )
                except Exception as exc:
                    logger.warning(
                        "Could not sync return_policy: %s",
                        exc,
                    )

        # 3. Automatically add missing columns across existing models.
        for table_name, table in Base.metadata.tables.items():
            t_lower = table_name.lower()

            if t_lower not in existing_cols:
                continue

            table_cols = existing_cols[t_lower]

            for col in table.columns:
                c_lower = col.name.lower()

                if c_lower not in table_cols:
                    try:
                        col_type = col.type.compile(engine.dialect)

                        sql = (
                            f"ALTER TABLE `{table_name}` "
                            f"ADD COLUMN `{col.name}` {col_type} NULL"
                        )

                        with engine.begin() as conn:
                            conn.execute(text(sql))

                        table_cols.add(c_lower)

                        logger.info(
                            "Auto-synced missing column: %s.%s (%s)",
                            table_name,
                            col.name,
                            col_type,
                        )

                    except Exception as exc:
                        logger.warning(
                            "Could not auto-sync column %s.%s: %s",
                            table_name,
                            col.name,
                            exc,
                        )

        # 4. Create newly defined tables.
        try:
            Base.metadata.create_all(bind=engine)
        except Exception as exc:
            logger.warning(
                "Base.metadata.create_all encountered an exception: %s",
                exc,
            )

    except Exception as exc:
        logger.error(
            "ensure_schema_compatibility encountered an error: %s",
            exc,
        )


def ensure_standard_roles(db=None) -> None:
    """
    Ensure standard roles exist for all active tenants.

    Synchronize new permissions into existing system Manager roles
    without modifying custom Manager roles.
    """
    close_db = False

    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        from app.models.tenant import Tenant
        from app.models.role import Role
        from app.utils.constants import (
            RoleEnum,
            DEFAULT_ROLE_PERMISSIONS,
            DEFAULT_ROLE_DESCRIPTIONS,
        )

        tenants = (
            db.query(Tenant)
            .filter(Tenant.is_active == True)  # noqa: E712
            .all()
        )

        unsafe_manager_permissions = {"*", "stores:write"}

        manager_defaults = DEFAULT_ROLE_PERMISSIONS.get("manager", [])

        safe_manager_defaults = [
            permission
            for permission in manager_defaults
            if isinstance(permission, str)
            and permission not in unsafe_manager_permissions
        ]

        for tenant in tenants:
            existing_roles = (
                db.query(Role)
                .filter(Role.tenant_id == tenant.id)
                .all()
            )

            roles_by_name = {
                role.name.lower(): role
                for role in existing_roles
                if role.name
            }

            for role_enum in RoleEnum:
                role_name = role_enum.value.lower()
                existing_role = roles_by_name.get(role_name)

                # Create missing official roles.
                if existing_role is None:
                    permissions = DEFAULT_ROLE_PERMISSIONS.get(
                        role_enum.value, []
                    )

                    new_role = Role(
                        tenant_id=tenant.id,
                        name=role_enum.value,
                        description=DEFAULT_ROLE_DESCRIPTIONS.get(
                            role_enum.value
                        ),
                        permissions=list(permissions or []),
                        is_system=True,
                    )

                    db.add(new_role)
                    roles_by_name[role_name] = new_role
                    continue

                # Update only existing system Manager roles.
                if (
                    role_name == "manager"
                    and existing_role.is_system is True
                ):
                    existing_permissions = existing_role.permissions or []

                    if not isinstance(existing_permissions, list):
                        existing_permissions = []

                    # Keep existing safe permissions.
                    merged_permissions = [
                        permission
                        for permission in existing_permissions
                        if isinstance(permission, str)
                        and permission not in unsafe_manager_permissions
                    ]

                    # Add missing Manager defaults.
                    for permission in safe_manager_defaults:
                        if permission not in merged_permissions:
                            merged_permissions.append(permission)

                    existing_role.permissions = merged_permissions

        db.commit()

    except Exception as exc:
        logger.warning(
            "ensure_standard_roles encountered an exception: %s",
            exc,
        )
        db.rollback()

    finally:
        if close_db:
            db.close()


def init_db() -> None:
    import app.models  # noqa: F401

    if not settings.DATABASE_URL.startswith("sqlite"):
        ensure_database_exists()
        ensure_schema_compatibility()
        ensure_standard_roles()
