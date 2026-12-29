from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models.store import Store


class StoreRepository:

    def __init__(self, db: Session):
        self.db = db

    def create(self, store: Store) -> Store:
        self.db.add(store)
        self.db.flush()
        return store

    def get_by_id(self, store_id: int, tenant_id: int, include_inactive: bool = False):
        query = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
            )
        )
        if not include_inactive:
            query = query.filter(Store.is_active == True)
        return query.first()

    def list_stores(
        self,
        tenant_id: int,
        include_inactive: bool = False,
        is_active: bool | None = None,
        search: str | None = None,
        is_warehouse: bool | None = None,
        store_ids: list[int] | None = None,
    ) -> list[Store]:
        query = self.db.query(Store).filter(Store.tenant_id == tenant_id)

        if store_ids is not None:
            if not store_ids:
                return []
            query = query.filter(Store.id.in_(store_ids))

        if is_active is True:
            query = query.filter(Store.is_active == True)
        elif is_active is False:
            query = query.filter(Store.is_active == False)
        elif not include_inactive:
            query = query.filter(Store.is_active == True)

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.filter(
                (Store.name.ilike(term))
                | (Store.code.ilike(term))
                | (Store.city.ilike(term))
                | (Store.district.ilike(term))
            )

        if is_warehouse is not None:
            query = query.filter(Store.is_warehouse == is_warehouse)

        return query.order_by(Store.id.desc()).all()

    def get_counts(
        self,
        tenant_id: int,
        store_id: int | None = None,
        store_ids: list[int] | None = None,
    ) -> dict[str, int]:
        """Return store status and type counts in a single query."""
        query = self.db.query(
            func.count(Store.id).label("total"),
            func.count(case((Store.is_active.is_(True), 1))).label("active"),
            func.count(case((Store.is_active.is_(False), 1))).label("inactive"),
            func.count(case((Store.is_warehouse.is_(False), 1))).label("retail_outlets"),
            func.count(case((Store.is_warehouse.is_(True), 1))).label("warehouses"),
        ).filter(Store.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Store.id == store_id)
        elif store_ids is not None:
            if not store_ids:
                return {
                    "total": 0,
                    "active": 0,
                    "inactive": 0,
                    "retail_outlets": 0,
                    "warehouses": 0,
                }
            query = query.filter(Store.id.in_(store_ids))
        row = query.one()
        return {
            "total": int(row.total or 0),
            "active": int(row.active or 0),
            "inactive": int(row.inactive or 0),
            "retail_outlets": int(row.retail_outlets or 0),
            "warehouses": int(row.warehouses or 0),
        }

    def update(self, store: Store) -> Store:
        self.db.commit()
        self.db.refresh(store)
        return store

    def soft_delete(self, store: Store) -> Store:

        store.is_active = False
        self.db.commit()
        self.db.refresh(store)
        return store

    def hard_delete(self, store: Store) -> None:
        self.db.delete(store)
        self.db.commit()

    def get_by_name(self, name: str, tenant_id: int):
        return (
            self.db.query(Store)
            .filter(Store.name == name, Store.tenant_id == tenant_id)
            .first()
        )

    def get_by_code(self, code: str | None, tenant_id: int):
        if not code:
            return None
        return (
            self.db.query(Store)
            .filter(Store.code == code, Store.tenant_id == tenant_id)
            .first()
        )