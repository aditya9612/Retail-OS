from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from app.core.exceptions import AppException
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import and_, case, func, or_

from app.models.customer import Customer
from app.models.order import Order
from app.utils.pagination import paginate_query


def _store_customer_ids_subquery(db: Session, tenant_id: int, store_id: int):
    order_subq = (
        db.query(Order.customer_id)
        .filter(
            Order.tenant_id == tenant_id,
            Order.store_id == store_id,
            Order.customer_id.isnot(None),
        )
    )
    return (
        db.query(Customer.id)
        .filter(
            Customer.tenant_id == tenant_id,
            or_(
                Customer.store_id == store_id,
                Customer.id.in_(order_subq),
            ),
        )
    )


def _build_filtered_customers_query(
    db: Session,
    tenant_id: int,
    name: Optional[str] = None,
    mobile: Optional[str] = None,
    segment: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    store_id: Optional[int] = None,
):
    query = db.query(Customer).filter(Customer.tenant_id == tenant_id)
    if store_id is not None:
        query = query.filter(Customer.id.in_(_store_customer_ids_subquery(db, tenant_id, store_id)))

    if status:
        query = query.filter(func.lower(Customer.status) == status.strip().lower())

    if name:
        name_clean = name.strip()
        if name_clean:
            query = query.filter(Customer.name.ilike(f"%{name_clean}%"))

    if mobile:
        mobile_clean = mobile.strip()
        if mobile_clean:
            query = query.filter(Customer.phone.ilike(f"%{mobile_clean}%"))

    if search:
        search_clean = search.strip()
        if search_clean:
            query = query.filter(
                or_(
                    Customer.name.ilike(f"%{search_clean}%"),
                    Customer.phone.ilike(f"%{search_clean}%"),
                    Customer.email.ilike(f"%{search_clean}%"),
                )
            )

    if segment:
        seg_lower = segment.strip().lower()
        if seg_lower in ("new", "regular", "vip", "whatsapp", "inactive"):
            query = query.filter(func.lower(Customer.segment) == seg_lower)

    return query.order_by(Customer.id.desc())


def get_filtered_customers(
    db: Session,
    tenant_id: int,
    name: Optional[str] = None,
    mobile: Optional[str] = None,
    segment: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    store_id: Optional[int] = None,
):
    query = _build_filtered_customers_query(
        db=db,
        tenant_id=tenant_id,
        name=name,
        mobile=mobile,
        segment=segment,
        status=status,
        search=search,
        store_id=store_id,
    )

    if page is not None or page_size is not None:
        p = page if (page is not None and page >= 1) else 1
        ps = page_size if (page_size is not None and page_size >= 1) else 20
        skip = (p - 1) * ps
        query = query.offset(skip).limit(ps)

    return query.all()


def _ist_month_utc_bounds(reference_utc: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """Return naive UTC (start, next_month_start) bounds for the current Asia/Kolkata calendar month."""
    try:
        ist_tz = ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        ist_tz = timezone(timedelta(hours=5, minutes=30))

    if reference_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif reference_utc.tzinfo is None:
        now_utc = reference_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = reference_utc.astimezone(timezone.utc)

    now_ist = now_utc.astimezone(ist_tz)
    month_start_ist = datetime(now_ist.year, now_ist.month, 1, 0, 0, 0, tzinfo=ist_tz)
    if now_ist.month == 12:
        next_month_start_ist = datetime(now_ist.year + 1, 1, 1, 0, 0, 0, tzinfo=ist_tz)
    else:
        next_month_start_ist = datetime(now_ist.year, now_ist.month + 1, 1, 0, 0, 0, tzinfo=ist_tz)

    return (
        month_start_ist.astimezone(timezone.utc).replace(tzinfo=None),
        next_month_start_ist.astimezone(timezone.utc).replace(tzinfo=None),
    )


def get_customer_counts(
    db: Session,
    tenant_id: int,
    store_id: Optional[int] = None,
) -> dict[str, int]:
    """Return tenant-level (or store-scoped) customer status and active segment counts in one query."""
    active_cond = func.lower(Customer.status) == "active"
    seg_lower = func.lower(Customer.segment)
    query = db.query(
        func.count(Customer.id).label("total"),
        func.count(case((active_cond, 1))).label("active"),
        func.count(case((func.lower(Customer.status) == "inactive", 1))).label("inactive"),
        func.count(case((func.lower(Customer.status) == "blocked", 1))).label("blocked"),
        func.count(case((and_(active_cond, seg_lower == "new"), 1))).label("new"),
        func.count(case((and_(active_cond, seg_lower == "regular"), 1))).label("regular"),
        func.count(case((and_(active_cond, seg_lower == "vip"), 1))).label("vip"),
    ).filter(Customer.tenant_id == tenant_id)
    if store_id is not None:
        query = query.filter(Customer.id.in_(_store_customer_ids_subquery(db, tenant_id, store_id)))
    row = query.one()
    return {
        "total": int(row.total or 0),
        "active": int(row.active or 0),
        "inactive": int(row.inactive or 0),
        "blocked": int(row.blocked or 0),
        "new": int(row.new or 0),
        "regular": int(row.regular or 0),
        "vip": int(row.vip or 0),
    }


def get_filtered_customers_with_counts(
    db: Session,
    tenant_id: int,
    name: Optional[str] = None,
    mobile: Optional[str] = None,
    segment: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    store_id: Optional[int] = None,
):
    query = _build_filtered_customers_query(
        db=db,
        tenant_id=tenant_id,
        name=name,
        mobile=mobile,
        segment=segment,
        status=status,
        search=search,
        store_id=store_id,
    )
    items, total, eff_page, eff_size, total_pages = paginate_query(
        query, page=page, page_size=page_size
    )
    counts = get_customer_counts(db, tenant_id, store_id=store_id)
    return items, total, eff_page, eff_size, total_pages, counts


def delete_customer(db: Session, tenant_id: int, customer_id: int):
    customer = (
        db.query(Customer)
        .filter(
            Customer.id == customer_id,
            Customer.tenant_id == tenant_id
        )
        .first()
    )

    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if customer.outstanding_balance and customer.outstanding_balance > Decimal("0.00"):
        raise AppException("Cannot deactivate customer with outstanding dues")

    customer.status = "inactive"

    db.commit()
    db.refresh(customer)

    return customer


def get_customer_stats(db: Session, tenant_id: int, store_id: Optional[int] = None):
    counts = get_customer_counts(db, tenant_id, store_id=store_id)
    month_start_utc, next_month_start_utc = _ist_month_utc_bounds()

    new_q = db.query(func.count(Customer.id)).filter(
        Customer.tenant_id == tenant_id,
        func.lower(Customer.status) == "active",
        Customer.created_at >= month_start_utc,
        Customer.created_at < next_month_start_utc,
    )
    if store_id is not None:
        new_q = new_q.filter(Customer.id.in_(_store_customer_ids_subquery(db, tenant_id, store_id)))
    new_this_month = new_q.scalar() or 0

    rev_q = db.query(func.coalesce(func.sum(Order.total_amount), 0)).filter(
        Order.tenant_id == tenant_id
    )
    if store_id is not None:
        rev_q = rev_q.filter(Order.store_id == store_id)
    total_revenue = rev_q.scalar() or 0

    return {
        "total_customers": counts["total"],
        "active_customers": counts["active"],
        "inactive_customers": counts["inactive"],
        "blocked_customers": counts["blocked"],
        "new_customers": counts["new"],
        "regular_customers": counts["regular"],
        "vip_customers": counts["vip"],
        "new_this_month": int(new_this_month),
        "total_revenue": int(total_revenue),
    }


def get_customers_for_export(
    db: Session,
    tenant_id: int,
    status="all",
    store_id: Optional[int] = None,
):
    query = db.query(Customer).filter(
        Customer.tenant_id == tenant_id
    )
    if store_id is not None:
        query = query.filter(Customer.id.in_(_store_customer_ids_subquery(db, tenant_id, store_id)))

    if status and status != "all":
        query = query.filter(Customer.status == status)

    return query.order_by(Customer.id.asc()).all()
