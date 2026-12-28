from datetime import datetime
from sqlalchemy import Boolean, Computed, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin


class User(Base, TimestampMixin):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_tenant_entitlement", "tenant_id", "is_deleted", "is_active"),
        UniqueConstraint("active_phone", name="uq_users_active_phone"),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    tenant_id: Mapped[int | None] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=True,
        index=True,
    )

    store_id: Mapped[int | None] = mapped_column(
        ForeignKey("stores.id"),
        nullable=True,
        index=True,
    )

    role_id: Mapped[int] = mapped_column(
        ForeignKey("roles.id"),
        nullable=False,
    )

    email: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        index=True,
    )

    password_hash: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    pin_hash: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    pin_set_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    @property
    def hashed_password(self) -> str:
        return self.password_hash

    @hashed_password.setter
    def hashed_password(self, val: str) -> None:
        self.password_hash = val

    full_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    phone: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )

    is_mobile_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
    )

    mobile_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    active_phone: Mapped[str | None] = mapped_column(
        String(20),
        Computed(
            "CASE WHEN is_deleted = 0 AND phone IS NOT NULL AND phone != '' THEN phone ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
    )

    pancard: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    addhar_card: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    profile_photo: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )

    pan_number: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )

    addhar_number: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
    )

    @property
    def aadhar_card(self) -> str | None:
        return self.addhar_card

    @aadhar_card.setter
    def aadhar_card(self, val: str | None) -> None:
        self.addhar_card = val

    @property
    def aadhar_number(self) -> str | None:
        return self.addhar_number

    @aadhar_number.setter
    def aadhar_number(self, val: str | None) -> None:
        self.addhar_number = val

    @property
    def pancard_number(self) -> str | None:
        return self.pan_number

    @pancard_number.setter
    def pancard_number(self, val: str | None) -> None:
        self.pan_number = val



    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        nullable=False,
    )

    is_deleted: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        nullable=False,
        index=True,
    )

    tenant: Mapped["Tenant | None"] = relationship(
        "Tenant",
        back_populates="users",
    )

    store: Mapped["Store | None"] = relationship(
        "Store",
        back_populates="users",
    )

    role: Mapped["Role"] = relationship(
        "Role",
        back_populates="users",
    )

    printers = relationship(
        "Printer",
        back_populates="user",
        cascade="all, delete-orphan",
    )

    store_assignments: Mapped[list["UserStore"]] = relationship(
        "UserStore",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="UserStore.id.asc()",
        lazy="selectin",
    )

    @property
    def store_ids(self) -> list[int]:
        """Return deduplicated list of assigned store IDs, with primary store_id first."""
        ids: list[int] = []
        if self.store_id is not None:
            ids.append(int(self.store_id))
        assignments = sorted(
            list(self.store_assignments or []),
            key=lambda ua: (not bool(ua.is_primary), ua.id or 0),
        )
        for ua in assignments:
            sid = int(ua.store_id)
            if sid not in ids:
                ids.append(sid)
        return ids

    @property
    def stores(self) -> list[dict]:
        """Return lightweight summaries of all stores assigned to this user."""
        result: list[dict] = []
        seen: set[int] = set()
        assignments = sorted(
            list(self.store_assignments or []),
            key=lambda ua: (
                int(ua.store_id) != (int(self.store_id) if self.store_id is not None else -1),
                not bool(ua.is_primary),
                ua.id or 0,
            ),
        )
        for ua in assignments:
            sid = int(ua.store_id)
            if sid in seen:
                continue
            seen.add(sid)
            st = getattr(ua, "store", None)
            result.append(
                {
                    "id": sid,
                    "name": st.name if st else None,
                    "code": st.code if st else None,
                    "is_primary": (sid == int(self.store_id)) if self.store_id is not None else bool(ua.is_primary),
                }
            )
        if self.store_id is not None and int(self.store_id) not in seen:
            st = getattr(self, "store", None)
            result.insert(
                0,
                {
                    "id": int(self.store_id),
                    "name": st.name if st else None,
                    "code": st.code if st else None,
                    "is_primary": True,
                },
            )
        return result