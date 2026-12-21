from datetime import date
from typing import Optional

from app.core.database import SessionLocal
from app.services.report_service import ReportService
from app.tasks.celery_worker import celery_app


@celery_app.task(name="generate_monthly_report")
def generate_monthly_report_task(
    tenant_id: int,
    year: int,
    month: int,
    store_id: Optional[int] = None,
) -> dict:
    db = SessionLocal()
    try:
        service = ReportService(db)
        return service.monthly_sales(tenant_id, year, month, store_id=store_id)
    finally:
        db.close()


@celery_app.task(name="generate_gst_report")
def generate_gst_report_task(
    tenant_id: int,
    start_date: str,
    end_date: str,
    store_id: Optional[int] = None,
) -> dict:
    db = SessionLocal()
    try:
        service = ReportService(db)
        return service.gst_report(
            tenant_id,
            date.fromisoformat(start_date),
            date.fromisoformat(end_date),
            store_id=store_id,
        )
    finally:
        db.close()
