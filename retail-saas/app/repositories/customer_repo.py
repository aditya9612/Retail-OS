from datetime import datetime
from decimal import Decimal
from typing import Optional
from app.core.exceptions import AppException
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from app.models.customer import Customer
from app.models.order import Order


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
):
    query = db.query(Customer).filter(Customer.tenant_id == tenant_id)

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
        if seg_lower in ("new", "regular", "vip", "inactive"):
            query = query.filter(func.lower(Customer.segment) == seg_lower)

    query = query.order_by(Customer.id.desc())

    if page is not None or page_size is not None:
        p = page if (page is not None and page >= 1) else 1
        ps = page_size if (page_size is not None and page_size >= 1) else 20
        skip = (p - 1) * ps
        query = query.offset(skip).limit(ps)

    return query.all()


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


def get_customer_stats(db: Session, tenant_id: int):
    total_customers = (
        db.query(func.count(Customer.id))
        .filter(Customer.tenant_id == tenant_id)
        .scalar()
    ) or 0

    status_rows = (
        db.query(func.lower(Customer.status), func.count(Customer.id))
        .filter(Customer.tenant_id == tenant_id)
        .group_by(func.lower(Customer.status))
        .all()
    )
    status_counts = {str(st or "").strip().lower(): int(cnt) for st, cnt in status_rows}

    active_customers = status_counts.get("active", 0)
    inactive_customers = status_counts.get("inactive", 0)
    blocked_customers = status_counts.get("blocked", 0)

    now = datetime.utcnow()
    start_of_month = datetime(now.year, now.month, 1)

    new_this_month = (
        db.query(func.count(Customer.id))
        .filter(
            Customer.tenant_id == tenant_id,
            Customer.created_at >= start_of_month,
        )
        .scalar()
    ) or 0

    # Segments follow customers.segment directly (do not infer VIP from arbitrary spend thresholds)
    segment_rows = (
        db.query(func.lower(Customer.segment), func.count(Customer.id))
        .filter(Customer.tenant_id == tenant_id)
        .group_by(func.lower(Customer.segment))
        .all()
    )
    segment_counts = {str(seg or "").strip().lower(): int(cnt) for seg, cnt in segment_rows}

    vip_customers = segment_counts.get("vip", 0)
    regular_customers = segment_counts.get("regular", 0)
    new_customers = segment_counts.get("new", 0)

    total_revenue = (
        db.query(func.coalesce(func.sum(Order.total_amount), 0))
        .filter(Order.tenant_id == tenant_id)
        .scalar()
    ) or 0

    return {
        "total_customers": int(total_customers),
        "active_customers": int(active_customers),
        "inactive_customers": int(inactive_customers),
        "blocked_customers": int(blocked_customers),
        "new_customers": int(new_customers),
        "regular_customers": int(regular_customers),
        "vip_customers": int(vip_customers),
        "new_this_month": int(new_this_month),
        "total_revenue": int(total_revenue),
    }


def get_customers_for_export(db: Session, tenant_id: int, status="all"):
    query = db.query(Customer).filter(
        Customer.tenant_id == tenant_id
    )

    if status and status != "all":
        query = query.filter(Customer.status == status)

    return query.order_by(Customer.id.asc()).all()
