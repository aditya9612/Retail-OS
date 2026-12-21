from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.schemas.staff_attendance import (
    ShiftScheduleCreate,
    ShiftScheduleListResponse,
    ShiftScheduleResponse,
    ShiftScheduleUpdate,
    StaffAttendanceListResponse,
    StaffAttendanceMarkRequest,
    StaffAttendanceResponse,
    StaffCheckInRequest,
    StaffCheckOutRequest,
)
from app.services.staff_attendance_service import StaffAttendanceService


router = APIRouter(
    prefix="/staff-attendance",
    tags=["Staff Attendance & Roster"],
)


@router.post(
    "/check-in",
    response_model=StaffAttendanceResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Staff Self Check-In",
)
def staff_check_in(
    payload: StaffCheckInRequest = StaffCheckInRequest(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).check_in(user.tenant_id, user, payload)


@router.post(
    "/check-out",
    response_model=StaffAttendanceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Staff Self Check-Out",
)
def staff_check_out(
    payload: StaffCheckOutRequest = StaffCheckOutRequest(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).check_out(user.tenant_id, user, payload)


@router.get(
    "",
    response_model=StaffAttendanceListResponse,
    summary="List Staff Attendance Records",
)
def list_staff_attendance(
    store_id: Optional[int] = Query(default=None, gt=0),
    user_id: Optional[int] = Query(default=None, gt=0),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(require_permission("users:read", "pos:shift_manage")),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).list_attendance(
        user.tenant_id,
        user,
        store_id=store_id,
        user_id=user_id,
        date_from=date_from,
        date_to=date_to,
        status=status_filter,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/mark",
    response_model=StaffAttendanceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Mark or Override Staff Attendance",
)
def mark_staff_attendance(
    payload: StaffAttendanceMarkRequest,
    user: User = Depends(require_permission("users:update", "pos:shift_manage")),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).mark_attendance(user.tenant_id, user, payload)


@router.post(
    "/rosters",
    response_model=ShiftScheduleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Create Staff Shift Schedule",
)
def create_shift_schedule(
    payload: ShiftScheduleCreate,
    user: User = Depends(require_permission("users:update", "pos:shift_manage")),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).create_schedule(user.tenant_id, user, payload)


@router.get(
    "/rosters",
    response_model=ShiftScheduleListResponse,
    summary="List Staff Shift Schedules",
)
def list_shift_schedules(
    store_id: Optional[int] = Query(default=None, gt=0),
    user_id: Optional[int] = Query(default=None, gt=0),
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    perms = (user.role.permissions if user.role and user.role.permissions else []) or []
    role_name = (user.role.name.lower() if user.role and user.role.name else "")
    can_view_all = (
        "*" in perms
        or "users:read" in perms
        or "pos:shift_manage" in perms
        or role_name in {"admin", "owner", "superadmin", "manager"}
    )
    scoped_user_id = user_id if can_view_all else user.id
    return StaffAttendanceService(db).list_schedules(
        user.tenant_id,
        user,
        store_id=store_id,
        user_id=scoped_user_id,
        date_from=date_from,
        date_to=date_to,
        status=status_filter,
        page=page,
        page_size=page_size,
    )


@router.put(
    "/rosters/{schedule_id}",
    response_model=ShiftScheduleResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Staff Shift Schedule",
)
def update_shift_schedule(
    schedule_id: int = Path(..., gt=0),
    payload: ShiftScheduleUpdate = ...,
    user: User = Depends(require_permission("users:update", "pos:shift_manage")),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).update_schedule(
        user.tenant_id,
        user,
        schedule_id,
        payload,
    )


@router.delete(
    "/rosters/{schedule_id}",
    dependencies=[Depends(require_operational_write)],
    summary="Delete Staff Shift Schedule",
)
def delete_shift_schedule(
    schedule_id: int = Path(..., gt=0),
    user: User = Depends(require_permission("users:update", "pos:shift_manage")),
    db: Session = Depends(get_db),
):
    return StaffAttendanceService(db).delete_schedule(user.tenant_id, user, schedule_id)
