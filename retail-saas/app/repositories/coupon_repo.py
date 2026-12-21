from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, joinedload, noload

from app.models.coupon import Coupon, CouponRedemption
from app.models.order import Order

IST = timezone(timedelta(hours=5, minutes=30))


def _ist_today() -> date:
    """Return the current calendar date in IST (UTC+05:30)."""
    return datetime.now(IST).date()


class CouponRepository:

    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        coupon: Coupon,
    ) -> Coupon:
        self.db.add(coupon)
        self.db.commit()
        self.db.refresh(coupon)
        return coupon

    def bulk_create(
        self,
        coupons: list[Coupon],
    ) -> list[Coupon]:
        self.db.add_all(coupons)
        self.db.commit()
        for c in coupons:
            self.db.refresh(c)
        return coupons

    def get_by_id(
        self,
        coupon_id: int,
        tenant_id: int,
    ) -> Coupon | None:
        return (
            self.db.query(Coupon)
            .filter(
                Coupon.id == coupon_id,
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
            )
            .first()
        )

    def get_by_code(
        self,
        code: str,
        tenant_id: int,
    ) -> Coupon | None:
        return (
            self.db.query(Coupon)
            .filter(
                Coupon.code == code,
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
            )
            .first()
        )

    def list_coupons(
        self,
        tenant_id: int,
        skip: int = 0,
        limit: Optional[int] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
    ) -> list[Coupon]:
        query = (
            self.db.query(Coupon)
            .filter(
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
            )
        )
        if store_id is not None:
            query = query.filter(Coupon.store_id == store_id)
        if is_active is not None:
            query = query.filter(Coupon.is_active == is_active)
        if search:
            s = f"%{search.strip()}%"
            query = query.filter(or_(Coupon.code.ilike(s), Coupon.description.ilike(s)))

        query = query.order_by(Coupon.created_at.desc())
        if skip:
            query = query.offset(skip)
        if limit:
            query = query.limit(limit)

        return query.all()

    def update(
        self,
        coupon: Coupon,
    ) -> Coupon:
        self.db.commit()
        self.db.refresh(coupon)
        return coupon

    def update_status(
        self,
        coupon: Coupon,
    ) -> Coupon:
        self.db.commit()
        self.db.refresh(coupon)
        return coupon

    def delete(
        self,
        coupon: Coupon,
    ) -> None:
        # If coupon has been used, soft-delete to preserve order audit history
        if coupon.used_count > 0:
            coupon.is_deleted = True
            coupon.is_active = False
            self.db.commit()
        else:
            self.db.delete(coupon)
            self.db.commit()

    def get_active_coupons(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> list[Coupon]:
        today = date.today()
        query = (
            self.db.query(Coupon)
            .filter(
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
                Coupon.is_active.is_(True),
                Coupon.start_date <= today,
                Coupon.end_date >= today,
            )
        )
        if store_id is not None:
            query = query.filter(Coupon.store_id == store_id)
        return (
            query.order_by(
                Coupon.end_date.asc()
            )
            .all()
        )

    def get_expired_coupons(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> list[Coupon]:
        today = date.today()
        query = (
            self.db.query(Coupon)
            .filter(
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
                Coupon.end_date < today,
            )
        )
        if store_id is not None:
            query = query.filter(Coupon.store_id == store_id)
        return (
            query.order_by(
                Coupon.end_date.desc()
            )
            .all()
        )

    def list_all_for_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> list[Coupon]:
        query = (
            self.db.query(Coupon)
            .filter(
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
            )
        )
        if store_id is not None:
            query = query.filter(Coupon.store_id == store_id)
        return query.all()

    # -------------------------------------------------------------
    # Redemptions Repository Methods
    # -------------------------------------------------------------
    def create_redemption(
        self,
        redemption: CouponRedemption,
    ) -> CouponRedemption:
        self.db.add(redemption)
        self.db.commit()
        self.db.refresh(redemption)
        return redemption

    def list_redemptions(
        self,
        tenant_id: int,
        coupon_id: Optional[int] = None,
        skip: int = 0,
        limit: int = 50,
        store_id: Optional[int] = None,
    ) -> list[CouponRedemption]:
        query = (
            self.db.query(CouponRedemption)
            .filter(CouponRedemption.tenant_id == tenant_id)
        )
        if coupon_id is not None:
            query = query.filter(CouponRedemption.coupon_id == coupon_id)
        if store_id is not None:
            query = (
                query.outerjoin(Order, Order.id == CouponRedemption.order_id)
                .outerjoin(Coupon, Coupon.id == CouponRedemption.coupon_id)
                .filter(
                    or_(
                        Order.store_id == store_id,
                        and_(Order.id.is_(None), Coupon.store_id == store_id),
                    )
                )
            )
        return query.order_by(CouponRedemption.redeemed_at.desc()).offset(skip).limit(limit).all()

    def count_customer_redemptions(
        self,
        tenant_id: int,
        coupon_id: int,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
    ) -> int:
        query = self.db.query(CouponRedemption).filter(
            CouponRedemption.tenant_id == tenant_id,
            CouponRedemption.coupon_id == coupon_id,
        )
        conditions = []
        if customer_id is not None:
            conditions.append(CouponRedemption.customer_id == customer_id)
        if customer_phone:
            conditions.append(CouponRedemption.customer_phone == customer_phone)

        if not conditions:
            return 0

        query = query.filter(or_(*conditions))
        return query.count()

    def get_for_export(
        self,
        tenant_id: int,
        status: Optional[str] = None,
        store_id: Optional[int] = None,
    ) -> list[Coupon]:
        """Return non-deleted tenant coupons for export with consistent descending order."""
        today = _ist_today()
        query = (
            self.db.query(Coupon)
            .options(noload(Coupon.store))
            .filter(
                Coupon.tenant_id == tenant_id,
                Coupon.is_deleted == False,
            )
        )
        if store_id is not None:
            query = query.filter(Coupon.store_id == store_id)
        if status == "active":
            query = query.filter(
                Coupon.is_active.is_(True),
                Coupon.start_date <= today,
                Coupon.end_date >= today,
            )
        elif status == "expired":
            query = query.filter(Coupon.end_date < today)
        elif status == "inactive":
            query = query.filter(
                Coupon.is_active.is_(False),
                Coupon.end_date >= today,
            )
        elif status == "scheduled":
            query = query.filter(
                Coupon.is_active.is_(True),
                Coupon.start_date > today,
            )

        return query.order_by(Coupon.created_at.desc(), Coupon.id.desc()).all()
