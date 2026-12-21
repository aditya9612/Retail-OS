from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, List, Optional

from fastapi import Depends
from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.core.security import get_current_user
from app.models.payment import Payment, PaymentGateway, Settlement
from app.models.store import Store
from app.models.user import User

settings = get_settings()


class SettlementService:
    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id

    def get_gateway_transactions(
        self,
        gateway_id: int,
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> List[dict]:
        query = self.db.query(Payment).filter(
            Payment.tenant_id == self.tenant_id,
            Payment.gateway_id == gateway_id,
            Payment.status.in_(["completed", "success"]),
            func.date(Payment.paid_at) >= start_date,
            func.date(Payment.paid_at) <= end_date,
        )
        if store_id:
            query = query.filter(Payment.store_id == store_id)

        payments = query.all()
        return [
            {
                "payment_id": p.id,
                "transaction_id": p.transaction_id,
                "gateway_transaction_id": p.gateway_transaction_id,
                "amount": float(p.amount),
                "payment_method": p.payment_method,
                "paid_at": p.paid_at.isoformat() if p.paid_at else None,
                "store_id": p.store_id,
            }
            for p in payments
        ]

    def get_gateway_summary(
        self,
        gateway_id: int,
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        query = self.db.query(
            func.count(Payment.id).label("count"),
            func.sum(Payment.amount).label("total_amount"),
            Payment.payment_method,
        ).filter(
            Payment.tenant_id == self.tenant_id,
            Payment.gateway_id == gateway_id,
            Payment.status.in_(["completed", "success"]),
            func.date(Payment.paid_at) >= start_date,
            func.date(Payment.paid_at) <= end_date,
        )
        if store_id:
            query = query.filter(Payment.store_id == store_id)

        results = query.group_by(Payment.payment_method).all()

        total_count = 0
        total_amount = Decimal("0.00")
        by_method = {}

        for row in results:
            total_count += row.count or 0
            total_amount += row.total_amount or Decimal("0.00")
            by_method[row.payment_method] = {
                "count": row.count,
                "amount": float(row.total_amount or 0),
            }

        return {
            "gateway_id": gateway_id,
            "period_start": start_date.isoformat(),
            "period_end": end_date.isoformat(),
            "total_transactions": total_count,
            "total_amount": float(total_amount),
            "by_payment_method": by_method,
        }

    def reconcile_gateway(
        self,
        gateway_id: int,
        settlement_date: date,
        gateway_reference: Optional[str] = None,
        expected_amount: Optional[Decimal] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> Settlement:
        gateway = self.db.query(PaymentGateway).filter(
            PaymentGateway.id == gateway_id,
            PaymentGateway.tenant_id == self.tenant_id,
        ).first()

        if not gateway:
            raise NotFoundException("Gateway not found")

        start_of_day = datetime.combine(settlement_date, datetime.min.time())
        end_of_day = datetime.combine(settlement_date, datetime.max.time())

        transactions = self.get_gateway_transactions(gateway_id, settlement_date, settlement_date, store_id)
        total_amount = sum(Decimal(str(t["amount"])) for t in transactions)
        total_count = len(transactions)

        variance = Decimal("0.00")
        if expected_amount is not None:
            variance = expected_amount - total_amount

        settlement = Settlement(
            tenant_id=self.tenant_id,
            store_id=store_id,
            gateway_id=gateway_id,
            settlement_date=settlement_date,
            total_amount=total_amount,
            status="pending",
            reference_no=gateway_reference,
            settlement_reference=f"SETT_{gateway.id}_{settlement_date.isoformat().replace('-', '')}",
        )

        self.db.add(settlement)
        self.db.commit()
        self.db.refresh(settlement)

        if variance != 0:
            settlement.status = "variance"
            settlement.charges = variance
        else:
            settlement.status = "completed"
            settlement.settled_at = datetime.utcnow()

        self.db.commit()
        self.db.refresh(settlement)

        return settlement

    def auto_reconcile_daily(
        self,
        settlement_date: Optional[date] = None,
        user=None,
    ) -> List[Settlement]:
        if settlement_date is None:
            settlement_date = date.today() - timedelta(days=1)

        gateways = self.db.query(PaymentGateway).filter(
            PaymentGateway.tenant_id == self.tenant_id,
            PaymentGateway.is_active == True,
        ).all()

        settlements = []
        for gateway in gateways:
            existing = self.db.query(Settlement).filter(
                Settlement.tenant_id == self.tenant_id,
                Settlement.gateway_id == gateway.id,
                Settlement.settlement_date == settlement_date,
            ).first()

            if existing:
                continue

            stores = self.db.query(Store).filter(
                Store.tenant_id == self.tenant_id,
                Store.is_active == True,
            ).all()

            for store in stores:
                store_id = store.id
                settlement = self.reconcile_gateway(
                    gateway_id=gateway.id,
                    settlement_date=settlement_date,
                    store_id=store_id,
                    user=user,
                )
                settlements.append(settlement)

        return settlements

    def get_settlement_report(
        self,
        start_date: date,
        end_date: date,
        gateway_id: Optional[int] = None,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> List[dict]:
        query = self.db.query(Settlement).filter(
            Settlement.tenant_id == self.tenant_id,
            Settlement.settlement_date >= start_date,
            Settlement.settlement_date <= end_date,
        )
        if gateway_id:
            query = query.filter(Settlement.gateway_id == gateway_id)
        if store_id:
            query = query.filter(Settlement.store_id == store_id)
        if status:
            query = query.filter(Settlement.status == status)

        query = query.order_by(Settlement.settlement_date.desc(), Settlement.id.desc())
        settlements = query.all()

        return [
            {
                "id": s.id,
                "settlement_date": s.settlement_date.isoformat(),
                "gateway_id": s.gateway_id,
                "gateway_name": s.gateway.name if s.gateway else None,
                "store_id": s.store_id,
                "store_name": s.store.name if s.store else None,
                "total_amount": float(s.total_amount),
                "status": s.status,
                "reference_no": s.reference_no,
                "settlement_reference": s.settlement_reference,
                "charges": float(s.charges) if s.charges else 0,
                "settled_at": s.settled_at.isoformat() if s.settled_at else None,
                "created_at": s.created_at.isoformat(),
            }
            for s in settlements
        ]

    def get_pending_settlements(self) -> List[dict]:
        query = self.db.query(Settlement).filter(
            Settlement.tenant_id == self.tenant_id,
            Settlement.status.in_(["pending", "variance"]),
        ).order_by(Settlement.settlement_date.asc(), Settlement.id.asc())

        settlements = query.all()

        return [
            {
                "id": s.id,
                "settlement_date": s.settlement_date.isoformat(),
                "gateway_id": s.gateway_id,
                "gateway_name": s.gateway.name if s.gateway else None,
                "store_id": s.store_id,
                "store_name": s.store.name if s.store else None,
                "total_amount": float(s.total_amount),
                "status": s.status,
                "reference_no": s.reference_no,
                "variance": float(s.charges) if s.charges else 0,
                "days_pending": (date.today() - s.settlement_date).days,
            }
            for s in settlements
        ]

    def mark_settlement_completed(
        self,
        settlement_id: int,
        reference_no: Optional[str] = None,
        settled_at: Optional[datetime] = None,
        user=None,
    ) -> Settlement:
        settlement = self.db.query(Settlement).filter(
            Settlement.id == settlement_id,
            Settlement.tenant_id == self.tenant_id,
        ).first()

        if not settlement:
            raise NotFoundException("Settlement not found")

        settlement.status = "completed"
        settlement.settled_at = settled_at or datetime.utcnow()
        if reference_no:
            settlement.reference_no = reference_no

        self.db.commit()
        self.db.refresh(settlement)

        return settlement

    def get_reconciliation_dashboard(self) -> dict:
        today = date.today()
        yesterday = today - timedelta(days=1)
        last_7_days = today - timedelta(days=7)
        last_30_days = today - timedelta(days=30)

        gateways = self.db.query(PaymentGateway).filter(
            PaymentGateway.tenant_id == self.tenant_id,
            PaymentGateway.is_active == True,
        ).all()

        gateway_summaries = []
        for gateway in gateways:
            yesterday_summary = self.get_gateway_summary(gateway.id, yesterday, yesterday)
            last_7_days_summary = self.get_gateway_summary(gateway.id, last_7_days, today)
            last_30_days_summary = self.get_gateway_summary(gateway.id, last_30_days, today)

            gateway_summaries.append({
                "gateway_id": gateway.id,
                "gateway_name": gateway.name,
                "provider": gateway.provider,
                "yesterday": yesterday_summary,
                "last_7_days": last_7_days_summary,
                "last_30_days": last_30_days_summary,
            })

        pending_settlements = self.get_pending_settlements()
        pending_count = len(pending_settlements)
        variance_count = len([s for s in pending_settlements if s["status"] == "variance"])

        return {
            "gateways": gateway_summaries,
            "pending_settlements": pending_count,
            "variance_settlements": variance_count,
            "total_gateways": len(gateways),
            "date": today.isoformat(),
        }


def get_settlement_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> SettlementService:
    return SettlementService(db, user.tenant_id)