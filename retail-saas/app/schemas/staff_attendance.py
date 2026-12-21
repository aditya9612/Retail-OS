from datetime import date, datetime, time
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


ShiftStatus = Literal["scheduled", "completed", "cancelled", "absent"]
AttendanceStatus = Literal["present", "late", "half_day", "absent", "on_leave"]


class ShiftScheduleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    user_id: int = Field(..., gt=0)
    store_id: Optional[int] = Field(default=None, gt=0)
    shift_date: date
    shift_name: str = Field(default="Regular", min_length=2, max_length=50)
    start_time: time
    end_time: time
    notes: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_times(self) -> "ShiftScheduleCreate":
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class ShiftScheduleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    shift_date: Optional[date] = None
    shift_name: Optional[str] = Field(default=None, min_length=2, max_length=50)
    start_time: Optional[time] = None
    end_time: Optional[time] = None
    status: Optional[ShiftStatus] = None
    notes: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_times(self) -> "ShiftScheduleUpdate":
        if self.start_time is not None and self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class ShiftScheduleResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: int
    user_id: int
    shift_date: date
    shift_name: str
    start_time: time
    end_time: time
    status: str
    notes: Optional[str] = None
    created_by: Optional[int] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ShiftScheduleListResponse(BaseModel):
    items: list[ShiftScheduleResponse]
    total: int
    page: int
    page_size: int
    total_pages: int = 0


class StaffCheckInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    store_id: Optional[int] = Field(default=None, gt=0)
    notes: Optional[str] = Field(default=None, max_length=500)


class StaffCheckOutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    notes: Optional[str] = Field(default=None, max_length=500)


class StaffAttendanceMarkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    user_id: int = Field(..., gt=0)
    store_id: Optional[int] = Field(default=None, gt=0)
    attendance_date: date
    status: AttendanceStatus
    check_in_at: Optional[datetime] = None
    check_out_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, max_length=500)


class StaffAttendanceResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: int
    user_id: int
    schedule_id: Optional[int] = None
    attendance_date: date
    check_in_at: Optional[datetime] = None
    check_out_at: Optional[datetime] = None
    worked_minutes: Optional[int] = None
    status: str
    notes: Optional[str] = None
    marked_by: Optional[int] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StaffAttendanceListResponse(BaseModel):
    items: list[StaffAttendanceResponse]
    total: int
    page: int
    page_size: int
    total_pages: int = 0
