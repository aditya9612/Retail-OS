from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    get_user_assigned_store_ids,
    resolve_effective_store_id,
)
from app.models.staff_attendance import ShiftSchedule, StaffAttendance
from app.models.store import Store
from app.models.user import User
from app.services.audit_service import AuditService
from app.utils.pagination import compute_total_pages


class StaffAttendanceService:
    def __init__(self, db: Session):
        self.db = db

    def _validate_target_staff(
        self,
        tenant_id: int,
        target_user_id: int,
        store_id: int,
    ) -> User:
        staff = (
            self.db.query(User)
            .filter(
                User.id == target_user_id,
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
            .first()
        )
        if not staff:
            raise NotFoundException("Staff member not found")
        staff_stores = get_user_assigned_store_ids(staff, self.db)
        if staff_stores and store_id not in staff_stores:
            raise ForbiddenException("Staff member is assigned to a different store")
        return staff

    def _validate_store(self, tenant_id: int, store_id: int) -> Store:
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id, Store.tenant_id == tenant_id, Store.is_active.is_(True))
            .first()
        )
        if not store:
            raise NotFoundException("Store not found or inactive")
        return store

    def create_schedule(self, tenant_id: int, actor: User, data) -> ShiftSchedule:
        effective_store_id = resolve_effective_store_id(
            self.db,
            actor,
            data.store_id,
            cross_store_msg="Access denied: cannot create shift roster for another store",
        )
        if not effective_store_id:
            raise AppException("store_id is required to create a shift schedule", status_code=422)

        self._validate_store(tenant_id, effective_store_id)
        self._validate_target_staff(tenant_id, data.user_id, effective_store_id)

        existing = (
            self.db.query(ShiftSchedule)
            .filter(
                ShiftSchedule.tenant_id == tenant_id,
                ShiftSchedule.store_id == effective_store_id,
                ShiftSchedule.user_id == data.user_id,
                ShiftSchedule.shift_date == data.shift_date,
                ShiftSchedule.status != "cancelled",
            )
            .first()
        )
        if existing is not None:
            raise ConflictException(
                f"Staff member already has an active shift scheduled on {data.shift_date.isoformat()}"
            )

        schedule = ShiftSchedule(
            tenant_id=tenant_id,
            store_id=effective_store_id,
            user_id=data.user_id,
            shift_date=data.shift_date,
            shift_name=data.shift_name,
            start_time=data.start_time,
            end_time=data.end_time,
            status="scheduled",
            notes=data.notes,
            created_by=actor.id,
        )
        self.db.add(schedule)
        self.db.commit()
        self.db.refresh(schedule)
        return schedule

    def list_schedules(
        self,
        tenant_id: int,
        actor: User,
        *,
        store_id: Optional[int] = None,
        user_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        effective_store_id = resolve_effective_store_id(self.db, actor, store_id)
        query = self.db.query(ShiftSchedule).filter(ShiftSchedule.tenant_id == tenant_id)
        if effective_store_id is not None:
            query = query.filter(ShiftSchedule.store_id == effective_store_id)
        if user_id is not None:
            query = query.filter(ShiftSchedule.user_id == user_id)
        if date_from is not None:
            query = query.filter(ShiftSchedule.shift_date >= date_from)
        if date_to is not None:
            query = query.filter(ShiftSchedule.shift_date <= date_to)
        if status:
            query = query.filter(ShiftSchedule.status == status.strip().lower())

        total = query.count()
        items = (
            query.order_by(ShiftSchedule.shift_date.desc(), ShiftSchedule.start_time.asc())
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

    def update_schedule(
        self,
        tenant_id: int,
        actor: User,
        schedule_id: int,
        data,
    ) -> ShiftSchedule:
        schedule = (
            self.db.query(ShiftSchedule)
            .filter(ShiftSchedule.id == schedule_id, ShiftSchedule.tenant_id == tenant_id)
            .first()
        )
        if schedule is None:
            raise NotFoundException("Shift schedule not found")
        enforce_single_store_access(
            self.db,
            actor,
            schedule.store_id,
            not_found_msg="Shift schedule not found",
            cross_store_msg="Access denied: shift schedule belongs to another store",
        )
        updates = data.model_dump(exclude_unset=True)
        new_start = updates.get("start_time", schedule.start_time)
        new_end = updates.get("end_time", schedule.end_time)
        if new_end <= new_start:
            raise AppException("end_time must be after start_time", status_code=422)

        for key, value in updates.items():
            setattr(schedule, key, value)

        self.db.commit()
        self.db.refresh(schedule)
        return schedule

    def delete_schedule(
        self,
        tenant_id: int,
        actor: User,
        schedule_id: int,
    ) -> dict:
        schedule = (
            self.db.query(ShiftSchedule)
            .filter(ShiftSchedule.id == schedule_id, ShiftSchedule.tenant_id == tenant_id)
            .first()
        )
        if schedule is None:
            raise NotFoundException("Shift schedule not found")
        enforce_single_store_access(
            self.db,
            actor,
            schedule.store_id,
            not_found_msg="Shift schedule not found",
            cross_store_msg="Access denied: shift schedule belongs to another store",
        )
        self.db.delete(schedule)
        self.db.commit()
        return {"success": True, "message": "Shift schedule deleted"}

    def check_in(self, tenant_id: int, actor: User, data) -> StaffAttendance:
        effective_store_id = resolve_effective_store_id(
            self.db,
            actor,
            data.store_id,
            cross_store_msg="Access denied: cannot check in for another store",
        )
        if not effective_store_id:
            raise AppException("store_id is required to check in", status_code=422)

        self._validate_store(tenant_id, effective_store_id)
        today = datetime.utcnow().date()

        existing = (
            self.db.query(StaffAttendance)
            .filter(
                StaffAttendance.tenant_id == tenant_id,
                StaffAttendance.user_id == actor.id,
                StaffAttendance.attendance_date == today,
            )
            .first()
        )
        if existing is not None and existing.check_in_at is not None:
            raise ConflictException("You have already checked in for today")

        now = datetime.utcnow()
        schedule = (
            self.db.query(ShiftSchedule)
            .filter(
                ShiftSchedule.tenant_id == tenant_id,
                ShiftSchedule.store_id == effective_store_id,
                ShiftSchedule.user_id == actor.id,
                ShiftSchedule.shift_date == today,
                ShiftSchedule.status == "scheduled",
            )
            .first()
        )

        status_val = "present"
        if schedule is not None and now.time() > schedule.start_time:
            status_val = "late"

        if existing is None:
            record = StaffAttendance(
                tenant_id=tenant_id,
                store_id=effective_store_id,
                user_id=actor.id,
                schedule_id=schedule.id if schedule else None,
                attendance_date=today,
                check_in_at=now,
                status=status_val,
                notes=data.notes,
                marked_by=actor.id,
            )
            self.db.add(record)
        else:
            existing.store_id = effective_store_id
            existing.schedule_id = schedule.id if schedule else existing.schedule_id
            existing.check_in_at = now
            existing.status = status_val
            if data.notes:
                existing.notes = data.notes
            record = existing

        self.db.commit()
        self.db.refresh(record)
        return record

    def check_out(self, tenant_id: int, actor: User, data) -> StaffAttendance:
        today = datetime.utcnow().date()
        record = (
            self.db.query(StaffAttendance)
            .filter(
                StaffAttendance.tenant_id == tenant_id,
                StaffAttendance.user_id == actor.id,
                StaffAttendance.attendance_date == today,
            )
            .first()
        )
        if record is None or record.check_in_at is None:
            raise NotFoundException("No active check-in found for today")
        if record.check_out_at is not None:
            raise ConflictException("You have already checked out for today")

        now = datetime.utcnow()
        record.check_out_at = now
        elapsed = int((now - record.check_in_at).total_seconds() // 60)
        record.worked_minutes = max(0, elapsed)
        if data.notes:
            record.notes = data.notes

        if record.schedule_id:
            schedule = (
                self.db.query(ShiftSchedule)
                .filter(ShiftSchedule.id == record.schedule_id)
                .first()
            )
            if schedule and schedule.status == "scheduled":
                schedule.status = "completed"

        self.db.commit()
        self.db.refresh(record)
        return record

    def mark_attendance(self, tenant_id: int, actor: User, data) -> StaffAttendance:
        effective_store_id = resolve_effective_store_id(
            self.db,
            actor,
            data.store_id,
            cross_store_msg="Access denied: cannot mark attendance for another store",
        )
        if not effective_store_id:
            raise AppException("store_id is required to mark attendance", status_code=422)

        self._validate_store(tenant_id, effective_store_id)
        self._validate_target_staff(tenant_id, data.user_id, effective_store_id)

        record = (
            self.db.query(StaffAttendance)
            .filter(
                StaffAttendance.tenant_id == tenant_id,
                StaffAttendance.user_id == data.user_id,
                StaffAttendance.attendance_date == data.attendance_date,
            )
            .first()
        )

        worked_minutes = None
        if data.check_in_at and data.check_out_at:
            if data.check_out_at < data.check_in_at:
                raise AppException("check_out_at cannot be before check_in_at", status_code=422)
            worked_minutes = int((data.check_out_at - data.check_in_at).total_seconds() // 60)

        if record is None:
            record = StaffAttendance(
                tenant_id=tenant_id,
                store_id=effective_store_id,
                user_id=data.user_id,
                attendance_date=data.attendance_date,
                check_in_at=data.check_in_at,
                check_out_at=data.check_out_at,
                worked_minutes=worked_minutes,
                status=data.status,
                notes=data.notes,
                marked_by=actor.id,
            )
            self.db.add(record)
        else:
            record.store_id = effective_store_id
            record.status = data.status
            record.marked_by = actor.id
            if data.check_in_at is not None:
                record.check_in_at = data.check_in_at
            if data.check_out_at is not None:
                record.check_out_at = data.check_out_at
            if worked_minutes is not None:
                record.worked_minutes = worked_minutes
            if data.notes is not None:
                record.notes = data.notes

        self.db.commit()
        self.db.refresh(record)

        AuditService(self.db).log(
            tenant_id=tenant_id,
            user_id=actor.id,
            store_id=effective_store_id,
            action="staff_attendance_marked",
            resource="staff_attendance",
            resource_id=record.id,
            details={
                "target_user_id": data.user_id,
                "attendance_date": data.attendance_date.isoformat(),
                "status": data.status,
                "store_id": effective_store_id,
            },
            commit=True,
        )
        return record

    def list_attendance(
        self,
        tenant_id: int,
        actor: User,
        *,
        store_id: Optional[int] = None,
        user_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        effective_store_id = resolve_effective_store_id(self.db, actor, store_id)
        query = self.db.query(StaffAttendance).filter(StaffAttendance.tenant_id == tenant_id)
        if effective_store_id is not None:
            query = query.filter(StaffAttendance.store_id == effective_store_id)
        if user_id is not None:
            query = query.filter(StaffAttendance.user_id == user_id)
        if date_from is not None:
            query = query.filter(StaffAttendance.attendance_date >= date_from)
        if date_to is not None:
            query = query.filter(StaffAttendance.attendance_date <= date_to)
        if status:
            query = query.filter(StaffAttendance.status == status.strip().lower())

        total = query.count()
        items = (
            query.order_by(StaffAttendance.attendance_date.desc(), StaffAttendance.id.desc())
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
