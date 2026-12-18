from datetime import date, datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import enforce_single_store_access, resolve_effective_store_id
from app.models.staff_attendance import ShiftSchedule, StaffAttendance
from app.models.store import Store
from app.models.user import User
from app.services.audit_service import AuditService
from app.utils.pagination import compute_total_pages


class StaffAttendanceService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _serialize_schedule(schedule: ShiftSchedule) -> dict:
        return {
            "id": schedule.id,
            "tenant_id": schedule.tenant_id,
            "store_id": schedule.store_id,
            "user_id": schedule.user_id,
            "staff_name": schedule.user.full_name if schedule.user else None,
            "shift_date": schedule.shift_date,
            "shift_name": schedule.shift_name,
            "start_time": schedule.start_time,
            "end_time": schedule.end_time,
            "status": schedule.status,
            "notes": schedule.notes,
            "created_by": schedule.created_by,
            "created_at": schedule.created_at,
        }

    @staticmethod
    def _serialize_attendance(record: StaffAttendance) -> dict:
        worked_mins = record.worked_minutes
        working_hours = round(worked_mins / 60.0, 2) if worked_mins is not None else None
        return {
            "id": record.id,
            "tenant_id": record.tenant_id,
            "store_id": record.store_id,
            "user_id": record.user_id,
            "staff_name": record.user.full_name if record.user else None,
            "schedule_id": record.schedule_id,
            "attendance_date": record.attendance_date,
            "check_in_at": record.check_in_at,
            "check_out_at": record.check_out_at,
            "worked_minutes": worked_mins,
            "working_hours": working_hours,
            "status": record.status,
            "is_late": record.status == "late",
            "notes": record.notes,
            "marked_by": record.marked_by,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }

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
        if staff.store_id is not None and staff.store_id != store_id:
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
        rows = (
            query.options(joinedload(ShiftSchedule.user))
            .order_by(ShiftSchedule.shift_date.desc(), ShiftSchedule.start_time.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": [self._serialize_schedule(s) for s in rows],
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
        rows = (
            query.options(joinedload(StaffAttendance.user))
            .order_by(StaffAttendance.attendance_date.desc(), StaffAttendance.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": [self._serialize_attendance(r) for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }

    def get_attendance_detail(
        self,
        tenant_id: int,
        actor: User,
        attendance_id: int,
    ) -> dict:
        record = (
            self.db.query(StaffAttendance)
            .options(joinedload(StaffAttendance.user))
            .filter(
                StaffAttendance.id == attendance_id,
                StaffAttendance.tenant_id == tenant_id,
            )
            .first()
        )
        if record is None:
            raise NotFoundException("Attendance record not found")

        enforce_single_store_access(
            self.db,
            actor,
            record.store_id,
            not_found_msg="Attendance record not found",
            cross_store_msg="Access denied: attendance record belongs to another store",
        )
        return self._serialize_attendance(record)

    def get_attendance_summary(
        self,
        tenant_id: int,
        actor: User,
        *,
        store_id: Optional[int] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> dict:
        effective_store_id = resolve_effective_store_id(self.db, actor, store_id)

        staff_query = self.db.query(func.count(User.id)).filter(
            User.tenant_id == tenant_id,
            User.is_deleted.is_(False),
            User.is_active.is_(True),
        )
        if effective_store_id is not None:
            staff_query = staff_query.filter(User.store_id == effective_store_id)
        total_staff = int(staff_query.scalar() or 0)

        att_query = self.db.query(
            StaffAttendance.status,
            func.count(StaffAttendance.id),
        ).filter(StaffAttendance.tenant_id == tenant_id)
        if effective_store_id is not None:
            att_query = att_query.filter(StaffAttendance.store_id == effective_store_id)
        if from_date is not None:
            att_query = att_query.filter(StaffAttendance.attendance_date >= from_date)
        if to_date is not None:
            att_query = att_query.filter(StaffAttendance.attendance_date <= to_date)

        counts = {status_key: int(cnt) for status_key, cnt in att_query.group_by(StaffAttendance.status).all()}
        return {
            "store_id": effective_store_id,
            "from_date": from_date,
            "to_date": to_date,
            "total_staff": total_staff,
            "present": counts.get("present", 0),
            "absent": counts.get("absent", 0),
            "late": counts.get("late", 0),
            "half_day": counts.get("half_day", 0),
            "on_leave": counts.get("on_leave", 0),
        }

    def get_staff_activity_report(
        self,
        tenant_id: int,
        actor: User,
        *,
        store_id: Optional[int] = None,
        staff_id: Optional[int] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        effective_store_id = resolve_effective_store_id(self.db, actor, store_id)

        staff_query = self.db.query(User).filter(
            User.tenant_id == tenant_id,
            User.is_deleted.is_(False),
        )
        if effective_store_id is not None:
            staff_query = staff_query.filter(User.store_id == effective_store_id)
        if staff_id is not None:
            staff_query = staff_query.filter(User.id == staff_id)

        total = staff_query.count()
        staff_members = (
            staff_query.order_by(User.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        if not staff_members:
            return {
                "items": [],
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": compute_total_pages(total, page_size),
            }

        staff_ids = [u.id for u in staff_members]
        att_query = self.db.query(StaffAttendance).filter(
            StaffAttendance.tenant_id == tenant_id,
            StaffAttendance.user_id.in_(staff_ids),
        )
        if effective_store_id is not None:
            att_query = att_query.filter(StaffAttendance.store_id == effective_store_id)
        if from_date is not None:
            att_query = att_query.filter(StaffAttendance.attendance_date >= from_date)
        if to_date is not None:
            att_query = att_query.filter(StaffAttendance.attendance_date <= to_date)

        records_by_user: dict[int, list[StaffAttendance]] = {uid: [] for uid in staff_ids}
        for rec in att_query.all():
            records_by_user.setdefault(rec.user_id, []).append(rec)

        items = []
        for u in staff_members:
            recs = records_by_user.get(u.id, [])
            worked_mins = sum(int(r.worked_minutes or 0) for r in recs)
            check_ins = [r.check_in_at for r in recs if r.check_in_at is not None]
            check_outs = [r.check_out_at for r in recs if r.check_out_at is not None]
            items.append(
                {
                    "staff_id": u.id,
                    "staff_name": u.full_name,
                    "store_id": u.store_id,
                    "total_days": len(recs),
                    "present_days": sum(1 for r in recs if r.status == "present"),
                    "late_days": sum(1 for r in recs if r.status == "late"),
                    "half_days": sum(1 for r in recs if r.status == "half_day"),
                    "absent_days": sum(1 for r in recs if r.status == "absent"),
                    "on_leave_days": sum(1 for r in recs if r.status == "on_leave"),
                    "total_worked_minutes": worked_mins,
                    "total_working_hours": round(worked_mins / 60.0, 2),
                    "last_check_in_at": max(check_ins) if check_ins else None,
                    "last_check_out_at": max(check_outs) if check_outs else None,
                }
            )

        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }
