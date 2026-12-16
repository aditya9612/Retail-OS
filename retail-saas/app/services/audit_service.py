from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.utils.pagination import compute_total_pages


class AuditService:
    def __init__(self, db: Session):
        self.db = db

    def log(
        self,
        tenant_id: int,
        user_id: int | None,
        action: str,
        resource: str,
        resource_id: int | None = None,
        details: dict | None = None,
        store_id: int | None = None,
        ip_address: str | None = None,
        commit: bool = True,
    ) -> AuditLog:
        resolved_store_id = store_id
        if resolved_store_id is None and isinstance(details, dict):
            raw_sid = details.get("store_id")
            if isinstance(raw_sid, int) and raw_sid > 0:
                resolved_store_id = raw_sid

        entry = AuditLog(
            tenant_id=tenant_id,
            store_id=resolved_store_id,
            user_id=user_id,
            action=action,
            resource=resource,
            resource_id=resource_id,
            details=details,
            ip_address=ip_address,
        )
        self.db.add(entry)
        if commit:
            self.db.commit()
            self.db.refresh(entry)
        else:
            self.db.flush()
        return entry

    def list_audit_logs(
        self,
        tenant_id: int,
        *,
        store_id: Optional[int] = None,
        action: Optional[str] = None,
        entity_type: Optional[str] = None,
        user_id: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query = self.db.query(AuditLog).filter(AuditLog.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(AuditLog.store_id == store_id)
        if action:
            query = query.filter(AuditLog.action == action.strip())
        if entity_type:
            query = query.filter(AuditLog.entity_type == entity_type.strip())
        if user_id is not None:
            query = query.filter(AuditLog.user_id == user_id)
        if date_from is not None:
            query = query.filter(AuditLog.created_at >= date_from)
        if date_to is not None:
            query = query.filter(AuditLog.created_at <= date_to)

        total = query.count()
        items = (
            query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }
