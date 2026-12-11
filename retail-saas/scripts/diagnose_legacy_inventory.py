"""Read-only diagnostic and classification script for legacy Inventory and ProductBatch data.

STRICTLY READ-ONLY: executes SELECT/inspection queries only and never commits or
modifies database records, schemas, or migrations.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, inspect, text
from sqlalchemy.orm import Session

import app.models  # noqa: F401 - ensure all ORM models are registered
from app.core.database import SessionLocal
from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal("0.0000")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _serialize_inventory_row(inv: Inventory) -> dict[str, Any]:
    return {
        "id": int(inv.id),
        "batch_id": int(inv.batch_id) if inv.batch_id is not None else None,
        "quantity": str(_dec(inv.quantity)),
        "min_stock_level": int(inv.min_stock_level or 0),
        "max_stock_level": int(inv.max_stock_level or 0),
        "reorder_point": int(inv.reorder_point or 0),
        "low_stock_threshold": int(getattr(inv, "low_stock_threshold", 0) or 0),
        "supplier_id": int(inv.supplier_id) if inv.supplier_id is not None else None,
        "expiry_date": inv.expiry_date.isoformat() if inv.expiry_date else None,
    }


def inspect_inventory_foreign_keys(db: Session) -> list[dict[str, Any]]:
    """Return any database foreign-key constraints referencing inventory.id (read-only)."""
    bind = db.get_bind()
    inspector = inspect(bind)
    refs: list[dict[str, Any]] = []
    for table_name in sorted(inspector.get_table_names()):
        for fk in inspector.get_foreign_keys(table_name):
            if fk.get("referred_table") == "inventory":
                refs.append(
                    {
                        "table": table_name,
                        "name": fk.get("name"),
                        "constrained_columns": list(fk.get("constrained_columns") or []),
                        "referred_columns": list(fk.get("referred_columns") or []),
                    }
                )
    return refs


def assess_reconciliation_rollback(
    db: Session,
    snapshot_max_movement_id: Optional[int],
) -> dict[str, Any]:
    """Check whether post-reconciliation StockMovements exist before any rollback."""
    current_max_id = db.query(func.coalesce(func.max(StockMovement.id), 0)).scalar() or 0
    current_max_id = int(current_max_id)
    if snapshot_max_movement_id is None:
        return {
            "snapshot_max_movement_id": None,
            "current_max_movement_id": current_max_id,
            "post_reconciliation_movements_count": None,
            "safe_direct_restore": None,
            "recommended_rollback_strategy": (
                "Record MAX(stock_movements.id) in any pre-change backup before considering rollback."
            ),
        }

    new_movements = int(
        db.query(func.count(StockMovement.id))
        .filter(StockMovement.id > snapshot_max_movement_id)
        .scalar()
        or 0
    )
    if new_movements == 0:
        return {
            "snapshot_max_movement_id": int(snapshot_max_movement_id),
            "current_max_movement_id": current_max_id,
            "post_reconciliation_movements_count": 0,
            "safe_direct_restore": True,
            "recommended_rollback_strategy": (
                "No post-reconciliation stock movements detected; direct snapshot restore is safe."
            ),
        }

    return {
        "snapshot_max_movement_id": int(snapshot_max_movement_id),
        "current_max_movement_id": current_max_id,
        "post_reconciliation_movements_count": new_movements,
        "safe_direct_restore": False,
        "recommended_rollback_strategy": (
            "UNSAFE_DIRECT_RESTORE: new stock_movements occurred after snapshot. "
            "Use a row-locked delta-compensating adjustment (old_qty - reconciled_qty) with a "
            "reversal StockMovement instead of overwriting Inventory.quantity."
        ),
    }


def _classify_non_batch_group(
    canonical_rows: list[Inventory],
    mirror_rows: list[Inventory],
    active_batches: list[ProductBatch],
    duplicate_mirror_batch_ids: list[int],
) -> tuple[str, list[str], str]:
    flags: list[str] = []
    if duplicate_mirror_batch_ids:
        flags.append("DUPLICATE_BATCH_MIRRORS")
    if active_batches:
        flags.append("ACTIVE_PRODUCT_BATCHES_PRESENT_WITH_TRACK_BATCH_FALSE")

    if len(canonical_rows) >= 2:
        flags.append("DUPLICATE_CANONICAL_ROWS")
        return (
            "DUPLICATE_CANONICAL_ROWS",
            flags,
            "Audit StockMovement provenance and FK references before consolidating duplicate canonical rows.",
        )

    if len(canonical_rows) == 1 and len(mirror_rows) == 0:
        return (
            "OK_CANONICAL_ONLY",
            flags,
            "No action required.",
        )

    if len(canonical_rows) == 0 and len(mirror_rows) == 1:
        return (
            "PROMOTE_LEGACY_NON_BATCH",
            flags,
            "DBA-reviewed candidate to set batch_id = NULL on the existing row while preserving its exact "
            "quantity, thresholds, supplier_id, and expiry_date. Never copy or sum ProductBatch quantities.",
        )

    if len(canonical_rows) == 0 and len(mirror_rows) >= 2:
        return (
            "MANUAL_AUDIT_NON_BATCH_MULTI_MIRROR",
            flags,
            "NEVER blindly sum mirror rows. Audit StockMovement/PO/GRN history to verify whether extra rows "
            "are duplicate mirrors or distinct stock receipts before manual reconciliation.",
        )

    return (
        "MANUAL_AUDIT_NON_BATCH_EXTRA_MIRRORS",
        flags,
        "Canonical row exists alongside mirror rows on a non-batch-tracked product. Audit movements and FKs "
        "before archiving or removing stale mirror rows.",
    )


def _classify_batch_group(
    canonical_rows: list[Inventory],
    mirror_rows: list[Inventory],
    active_batches: list[ProductBatch],
    duplicate_mirror_batch_ids: list[int],
) -> tuple[str, list[str], str]:
    flags: list[str] = []
    if duplicate_mirror_batch_ids:
        flags.append("DUPLICATE_BATCH_MIRRORS")

    if len(canonical_rows) >= 2:
        flags.append("DUPLICATE_CANONICAL_ROWS")
        return (
            "DUPLICATE_CANONICAL_ROWS",
            flags,
            "Audit StockMovement provenance and FK references before consolidating duplicate canonical rows.",
        )

    active_batch_map: dict[int, Decimal] = {
        int(b.id): _dec(b.remaining_quantity) for b in active_batches
    }
    active_batch_total = sum(active_batch_map.values(), Decimal("0.0000"))

    mirror_by_batch: dict[int, list[Inventory]] = defaultdict(list)
    for m in mirror_rows:
        if m.batch_id is not None:
            mirror_by_batch[int(m.batch_id)].append(m)

    missing_mirrors = [bid for bid in active_batch_map if bid not in mirror_by_batch]
    mismatched_mirrors = [
        bid
        for bid, expected_qty in active_batch_map.items()
        if bid in mirror_by_batch
        and (len(mirror_by_batch[bid]) != 1 or _dec(mirror_by_batch[bid][0].quantity) != expected_qty)
    ]
    stale_nonzero_mirrors = [
        bid
        for bid, rows in mirror_by_batch.items()
        if bid not in active_batch_map and any(_dec(r.quantity) != Decimal("0") for r in rows)
    ]

    if missing_mirrors:
        flags.append("MISSING_BATCH_MIRRORS")
    if mismatched_mirrors:
        flags.append("MIRROR_BATCH_QTY_MISMATCH")
    if stale_nonzero_mirrors:
        flags.append("STALE_NONZERO_MIRRORS")

    if len(canonical_rows) == 1:
        canonical_qty = _dec(canonical_rows[0].quantity)
        if canonical_qty != active_batch_total:
            flags.append("CANONICAL_VS_BATCH_TOTAL_MISMATCH")
        if (
            canonical_qty == active_batch_total
            and not duplicate_mirror_batch_ids
            and not missing_mirrors
            and not mismatched_mirrors
            and not stale_nonzero_mirrors
        ):
            return (
                "OK_BATCHED_SYNCED",
                flags,
                "No action required.",
            )
        return (
            "MANUAL_AUDIT_BATCH_MISMATCH",
            flags,
            "MANUAL_STOCK_AUDIT_REQUIRED: canonical Inventory, batch mirrors, and active ProductBatch totals "
            "differ. Perform physical count and StockMovement audit; never blindly overwrite canonical stock.",
        )

    # Zero canonical rows exist for track_batch=True
    if (
        len(mirror_rows) == 1
        and len(active_batches) == 1
        and int(mirror_rows[0].batch_id or -1) == int(active_batches[0].id)
        and _dec(mirror_rows[0].quantity) == active_batch_total
    ):
        flags.append("NO_CANONICAL_ROW")
        return (
            "CANDIDATE_CREATE_OR_PROMOTE_BATCHED",
            flags,
            "DBA-reviewed candidate after StockMovement verification: create canonical row (batch_id=NULL) "
            "matching verified balance and keep existing mirror synced to its ProductBatch.",
        )

    flags.append("NO_CANONICAL_ROW")
    return (
        "MANUAL_AUDIT_BATCH_MISMATCH",
        flags,
        "MANUAL_STOCK_AUDIT_REQUIRED: missing canonical row with multi-batch or mismatched mirror state. "
        "Never blindly copy legacy Inventory.quantity or sum ProductBatch rows without StockMovement proof.",
    )


def classify_legacy_inventory(
    db: Session,
    *,
    snapshot_max_movement_id: Optional[int] = None,
) -> dict[str, Any]:
    """Inspect Inventory, Product, and ProductBatch tables and classify all store-product groups."""
    products: dict[int, Product] = {
        int(p.id): p for p in db.query(Product).order_by(Product.id.asc()).all()
    }
    inventories = (
        db.query(Inventory)
        .order_by(Inventory.tenant_id.asc(), Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
        .all()
    )
    batches = (
        db.query(ProductBatch)
        .order_by(ProductBatch.tenant_id.asc(), ProductBatch.store_id.asc(), ProductBatch.product_id.asc(), ProductBatch.id.asc())
        .all()
    )

    inv_groups: dict[tuple[int, int, int], list[Inventory]] = defaultdict(list)
    for inv in inventories:
        inv_groups[(int(inv.tenant_id), int(inv.store_id), int(inv.product_id))].append(inv)

    batch_groups: dict[tuple[int, int, int], list[ProductBatch]] = defaultdict(list)
    for batch in batches:
        batch_groups[(int(batch.tenant_id), int(batch.store_id), int(batch.product_id))].append(batch)

    all_keys = sorted(set(inv_groups.keys()) | set(batch_groups.keys()))
    counts_by_classification: dict[str, int] = defaultdict(int)
    null_created_by_movements = int(
        db.query(func.count(StockMovement.id))
        .filter(StockMovement.created_by.is_(None))
        .scalar()
        or 0
    )

    items: list[dict[str, Any]] = []
    for key in all_keys:
        tenant_id, store_id, product_id = key
        group_invs = inv_groups.get(key, [])
        group_batches = batch_groups.get(key, [])
        prod = products.get(product_id)
        track_batch = bool(getattr(prod, "track_batch", False)) if prod else False
        track_expiry = bool(getattr(prod, "track_expiry", False)) if prod else False

        canonical_rows = [r for r in group_invs if r.batch_id is None]
        mirror_rows = [r for r in group_invs if r.batch_id is not None]
        active_batches = [b for b in group_batches if bool(b.is_active)]

        mirror_counts: dict[int, int] = defaultdict(int)
        for m in mirror_rows:
            mirror_counts[int(m.batch_id)] += 1
        duplicate_mirror_batch_ids = sorted(bid for bid, cnt in mirror_counts.items() if cnt >= 2)

        if track_batch:
            classification, flags, recommendation = _classify_batch_group(
                canonical_rows, mirror_rows, active_batches, duplicate_mirror_batch_ids
            )
        else:
            classification, flags, recommendation = _classify_non_batch_group(
                canonical_rows, mirror_rows, active_batches, duplicate_mirror_batch_ids
            )

        counts_by_classification[classification] += 1
        canonical_total = sum((_dec(r.quantity) for r in canonical_rows), Decimal("0.0000"))
        mirror_total = sum((_dec(r.quantity) for r in mirror_rows), Decimal("0.0000"))
        active_batch_total = sum((_dec(b.remaining_quantity) for b in active_batches), Decimal("0.0000"))

        items.append(
            {
                "tenant_id": tenant_id,
                "store_id": store_id,
                "product_id": product_id,
                "product_name": prod.name if prod else None,
                "product_sku": prod.sku if prod else None,
                "track_batch": track_batch,
                "track_expiry": track_expiry,
                "classification": classification,
                "flags": flags,
                "canonical_count": len(canonical_rows),
                "mirror_count": len(mirror_rows),
                "canonical_quantity_total": str(canonical_total),
                "mirror_quantity_total": str(mirror_total),
                "active_batch_count": len(active_batches),
                "inactive_batch_count": len(group_batches) - len(active_batches),
                "active_batch_remaining_total": str(active_batch_total),
                "canonical_rows": [_serialize_inventory_row(r) for r in canonical_rows],
                "mirror_rows": [_serialize_inventory_row(r) for r in mirror_rows],
                "recommended_action": recommendation,
            }
        )

    return {
        "read_only": True,
        "summary": {
            "total_store_product_groups": len(all_keys),
            "total_inventory_rows": len(inventories),
            "total_product_batches": len(batches),
            "stock_movements_missing_created_by": null_created_by_movements,
            "counts_by_classification": dict(sorted(counts_by_classification.items())),
        },
        "inventory_foreign_keys": inspect_inventory_foreign_keys(db),
        "rollback_assessment": assess_reconciliation_rollback(db, snapshot_max_movement_id),
        "groups": items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostic classifier for legacy Inventory and ProductBatch rows."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full structured JSON report.",
    )
    parser.add_argument(
        "--snapshot-max-movement-id",
        type=int,
        default=None,
        help="Optional pre-reconciliation StockMovement.id baseline to evaluate rollback safety.",
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        bind = db.get_bind()
        if bind.dialect.name == "mysql":
            db.execute(text("SET SESSION TRANSACTION READ ONLY"))
        report = classify_legacy_inventory(
            db,
            snapshot_max_movement_id=args.snapshot_max_movement_id,
        )
    finally:
        db.rollback()
        db.close()

    if args.json:
        print(json.dumps(report, indent=2))
        return

    summary = report["summary"]
    print("=== Retail-OS Legacy Inventory Read-Only Diagnostic ===")
    print(f"Store-product groups : {summary['total_store_product_groups']}")
    print(f"Inventory rows       : {summary['total_inventory_rows']}")
    print(f"Product batches      : {summary['total_product_batches']}")
    print(f"Movements w/o actor  : {summary['stock_movements_missing_created_by']}")
    print("Classifications:")
    for name, count in summary["counts_by_classification"].items():
        print(f"  - {name}: {count}")
    print(f"FKs referencing inventory.id: {len(report['inventory_foreign_keys'])}")
    rb = report["rollback_assessment"]
    print(f"Max StockMovement ID : {rb['current_max_movement_id']}")
    non_ok = [g for g in report["groups"] if not g["classification"].startswith("OK_")]
    if non_ok:
        print("\nNon-OK Groups:")
        for g in non_ok:
            print(
                f"  * (tenant={g['tenant_id']}, store={g['store_id']}, product={g['product_id']} "
                f"[{g['product_sku']}], track_batch={g['track_batch']}): {g['classification']} "
                f"| canonical={g['canonical_quantity_total']} ({g['canonical_count']} rows) "
                f"| mirror={g['mirror_quantity_total']} ({g['mirror_count']} rows) "
                f"| active_batches={g['active_batch_remaining_total']} ({g['active_batch_count']} rows)"
            )


if __name__ == "__main__":
    main()
