from decimal import Decimal
import logging
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models.notification import NotificationCategory, NotificationPriority
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)


def emit_order_event(
    db: Session,
    *,
    order: Any,
    event_type: str,
    actor_user_id: Optional[int] = None,
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """Dispatch role-wise & customer notification for order lifecycle events."""
    if not order:
        return

    order_num = getattr(order, "order_number", f"#{order.id}")
    total_amt = getattr(order, "total_amount", Decimal("0.00"))
    store_id = getattr(order, "store_id", None)
    tenant_id = getattr(order, "tenant_id", None)
    customer_id = getattr(order, "customer_id", None)

    event_map: dict[str, tuple[str, str, str, list[str]]] = {
        "online_placed": (
            NotificationPriority.HIGH.value,
            f"New Online Order {order_num}",
            f"New online order {order_num} received for Rs. {total_amt}.",
            ["owner", "admin", "manager", "sales_executive", "cashier", "warehouse_staff"],
        ),
        "confirmed": (
            NotificationPriority.NORMAL.value,
            f"Order Confirmed: {order_num}",
            f"Order {order_num} (Rs. {total_amt}) has been confirmed and queued for fulfillment.",
            ["owner", "admin", "manager", "cashier", "warehouse_staff", "sales_executive"],
        ),
        "pos_completed": (
            NotificationPriority.NORMAL.value,
            f"POS Sale Completed: {order_num}",
            f"POS checkout completed for order {order_num} (Rs. {total_amt}).",
            ["owner", "admin", "manager", "accountant", "cashier"],
        ),
        "processing": (
            NotificationPriority.NORMAL.value,
            f"Order Processing: {order_num}",
            f"Order {order_num} is now being packed and processed.",
            ["owner", "admin", "manager", "warehouse_staff"],
        ),
        "shipped": (
            NotificationPriority.NORMAL.value,
            f"Order Shipped: {order_num}",
            f"Order {order_num} has been shipped and is out for delivery.",
            ["owner", "admin", "manager", "sales_executive"],
        ),
        "delivered": (
            NotificationPriority.NORMAL.value,
            f"Order Delivered: {order_num}",
            f"Order {order_num} has been delivered successfully.",
            ["owner", "admin", "manager", "accountant"],
        ),
        "cancelled": (
            NotificationPriority.HIGH.value,
            f"Order Cancelled: {order_num}",
            f"Order {order_num} (Rs. {total_amt}) was cancelled.",
            ["owner", "admin", "manager", "cashier", "inventory_manager"],
        ),
    }

    priority, title, message, roles = event_map.get(
        event_type,
        (
            NotificationPriority.NORMAL.value,
            f"Order Update: {order_num}",
            f"Order {order_num} status updated to {event_type}.",
            ["owner", "admin", "manager"],
        ),
    )

    payload = {
        "order_id": order.id,
        "order_number": order_num,
        "store_id": store_id,
        "total_amount": str(total_amt),
        "status": getattr(order, "status", event_type),
        **(extra or {}),
    }

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=f"order.{event_type}",
        category=NotificationCategory.ORDER.value,
        priority=priority,
        title=title,
        message=message,
        target_roles=roles,
        include_tenant_admins=True,
        customer_id=customer_id,
        entity_type="order",
        entity_id=order.id,
        data_payload=payload,
        idempotency_key=f"order:{order.id}:{event_type}",
        actor_user_id=actor_user_id,
    )


def emit_payment_event(
    db: Session,
    *,
    payment: Any,
    tenant_id: int,
    order: Any = None,
    actor_user_id: Optional[int] = None,
) -> None:
    if not payment:
        return
    status_val = (getattr(payment, "status", "") or "").strip().lower()
    if status_val not in ("completed", "failed"):
        return

    store_id = getattr(order, "store_id", None) if order else None
    customer_id = getattr(order, "customer_id", None) if order else getattr(payment, "customer_id", None)
    order_num = getattr(order, "order_number", f"Payment #{payment.id}")
    amount = getattr(payment, "amount", Decimal("0.00"))
    is_failed = status_val == "failed"

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=f"payment.{status_val}",
        category=NotificationCategory.PAYMENT.value,
        priority=NotificationPriority.HIGH.value if is_failed else NotificationPriority.NORMAL.value,
        title=f"Payment {'Failed' if is_failed else 'Received'}: {order_num}",
        message=(
            f"Payment of Rs. {amount} for {order_num} failed."
            if is_failed
            else f"Payment of Rs. {amount} received for {order_num}."
        ),
        target_roles=["owner", "admin", "manager", "accountant", "cashier"],
        include_tenant_admins=True,
        customer_id=customer_id,
        entity_type="payment",
        entity_id=payment.id,
        data_payload={
            "payment_id": payment.id,
            "order_id": getattr(payment, "order_id", None),
            "order_number": order_num,
            "amount": str(amount),
            "status": status_val,
        },
        idempotency_key=f"payment:{payment.id}:{status_val}",
        actor_user_id=actor_user_id,
    )


def emit_refund_event(
    db: Session,
    *,
    refund: Any,
    invoice: Any,
    event_type: str,
    customer_id: Optional[int] = None,
    actor_user_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> None:
    if not refund or not invoice:
        return

    inv_no = getattr(invoice, "invoice_number", f"#{invoice.id}")
    amount = getattr(refund, "refund_amount", Decimal("0.00"))
    store_id = getattr(invoice, "store_id", None)
    tenant_id = getattr(invoice, "tenant_id", None)

    if event_type == "requested":
        roles = ["owner", "admin", "manager", "accountant"]
        priority = NotificationPriority.HIGH.value
        title = f"Refund Approval Needed: {inv_no}"
        msg = f"Refund of Rs. {amount} requested for invoice {inv_no}."
        target_customer = None
    elif event_type == "approved":
        roles = ["owner", "admin", "manager", "accountant", "cashier"]
        priority = NotificationPriority.NORMAL.value
        title = f"Refund Approved: {inv_no}"
        msg = f"Refund of Rs. {amount} for invoice {inv_no} has been approved."
        target_customer = customer_id
    else:
        roles = ["owner", "admin", "manager", "accountant", "cashier"]
        priority = NotificationPriority.HIGH.value
        title = f"Refund Rejected: {inv_no}"
        msg = f"Refund of Rs. {amount} for invoice {inv_no} was rejected." + (f" Reason: {reason}" if reason else "")
        target_customer = customer_id

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=f"refund.{event_type}",
        category=NotificationCategory.PAYMENT.value,
        priority=priority,
        title=title,
        message=msg,
        target_roles=roles,
        include_tenant_admins=True,
        customer_id=target_customer,
        entity_type="refund",
        entity_id=refund.id,
        data_payload={
            "refund_id": refund.id,
            "invoice_id": invoice.id,
            "invoice_number": inv_no,
            "refund_amount": str(amount),
            "store_id": store_id,
        },
        idempotency_key=f"refund:{refund.id}:{event_type}",
        actor_user_id=actor_user_id,
    )


def emit_return_event(
    db: Session,
    *,
    order_return: Any,
    event_type: str,
    actor_user_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> None:
    if not order_return:
        return

    ret_no = getattr(order_return, "return_number", f"RET-{order_return.id}")
    store_id = getattr(order_return, "store_id", None)
    tenant_id = getattr(order_return, "tenant_id", None)
    customer_id = getattr(order_return, "customer_id", None)

    roles_map = {
        "requested": (
            NotificationPriority.HIGH.value,
            f"Return Requested: {ret_no}",
            f"New customer return {ret_no} is awaiting review.",
            ["owner", "admin", "manager", "crm_support"],
        ),
        "approved": (
            NotificationPriority.NORMAL.value,
            f"Return Approved: {ret_no}",
            f"Return request {ret_no} has been approved.",
            ["owner", "admin", "manager", "cashier", "crm_support"],
        ),
        "rejected": (
            NotificationPriority.HIGH.value,
            f"Return Rejected: {ret_no}",
            f"Return request {ret_no} was rejected." + (f" Reason: {reason}" if reason else ""),
            ["owner", "admin", "manager", "crm_support"],
        ),
        "completed": (
            NotificationPriority.NORMAL.value,
            f"Return Completed: {ret_no}",
            f"Return {ret_no} has been completed and stock/refund reconciled.",
            ["owner", "admin", "manager", "inventory_manager", "accountant", "cashier"],
        ),
    }
    priority, title, msg, roles = roles_map.get(
        event_type,
        (
            NotificationPriority.NORMAL.value,
            f"Return Update: {ret_no}",
            f"Return {ret_no} status changed to {event_type}.",
            ["owner", "admin", "manager"],
        ),
    )

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=f"return.{event_type}",
        category=NotificationCategory.ORDER.value,
        priority=priority,
        title=title,
        message=msg,
        target_roles=roles,
        include_tenant_admins=True,
        customer_id=customer_id,
        entity_type="order_return",
        entity_id=order_return.id,
        data_payload={
            "return_id": order_return.id,
            "return_number": ret_no,
            "store_id": store_id,
            "status": event_type,
        },
        idempotency_key=f"return:{order_return.id}:{event_type}",
        actor_user_id=actor_user_id,
    )


def emit_low_stock_alert(
    db: Session,
    *,
    tenant_id: int,
    store_id: int,
    product: Any,
    previous_stock: Decimal,
    new_stock: Decimal,
    threshold: Decimal,
    actor_user_id: Optional[int] = None,
) -> None:
    if not product:
        return
    if new_stock > threshold:
        return
    # Fire when crossing threshold OR hitting zero
    if previous_stock <= threshold and new_stock > 0:
        return

    is_out = new_stock <= Decimal("0")
    event_code = "inventory.out_of_stock" if is_out else "inventory.low_stock"
    priority = NotificationPriority.CRITICAL.value if is_out else NotificationPriority.HIGH.value
    prod_name = getattr(product, "name", f"Product #{product.id}")
    title = f"Out of Stock: {prod_name}" if is_out else f"Low Stock Alert: {prod_name}"
    msg = (
        f"'{prod_name}' is now OUT OF STOCK in store #{store_id}."
        if is_out
        else f"'{prod_name}' stock dropped to {new_stock} (reorder level: {threshold}) in store #{store_id}."
    )

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=event_code,
        category=NotificationCategory.INVENTORY.value,
        priority=priority,
        title=title,
        message=msg,
        target_roles=["owner", "admin", "manager", "inventory_manager", "purchase_manager", "warehouse_staff"],
        include_tenant_admins=True,
        entity_type="product",
        entity_id=product.id,
        data_payload={
            "product_id": product.id,
            "product_name": prod_name,
            "sku": getattr(product, "sku", None),
            "store_id": store_id,
            "new_stock": str(new_stock),
            "threshold": str(threshold),
        },
        actor_user_id=actor_user_id,
    )


def emit_purchase_order_event(
    db: Session,
    *,
    purchase_order: Any,
    event_type: str,
    actor_user_id: Optional[int] = None,
) -> None:
    if not purchase_order:
        return
    po_no = getattr(purchase_order, "order_number", f"PO-{purchase_order.id}")
    store_id = getattr(purchase_order, "store_id", None)
    tenant_id = getattr(purchase_order, "tenant_id", None)

    if event_type == "approved":
        roles = ["owner", "admin", "manager", "purchase_manager", "inventory_manager", "warehouse_staff", "accountant"]
        title = f"Purchase Order Approved: {po_no}"
        msg = f"Purchase order {po_no} has been approved and is ready for receiving."
    elif event_type == "received":
        roles = ["owner", "admin", "manager", "purchase_manager", "inventory_manager", "accountant"]
        title = f"Purchase Order Received: {po_no}"
        msg = f"Stock for purchase order {po_no} has been received."
    else:
        roles = ["owner", "admin", "manager", "purchase_manager"]
        title = f"Purchase Order Update: {po_no}"
        msg = f"Purchase order {po_no} status updated to {event_type}."

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=store_id,
        event_code=f"purchase_order.{event_type}",
        category=NotificationCategory.PROCUREMENT.value,
        priority=NotificationPriority.NORMAL.value,
        title=title,
        message=msg,
        target_roles=roles,
        include_tenant_admins=True,
        entity_type="purchase_order",
        entity_id=purchase_order.id,
        data_payload={
            "purchase_order_id": purchase_order.id,
            "order_number": po_no,
            "store_id": store_id,
            "status": getattr(purchase_order, "status", event_type),
        },
        idempotency_key=f"po:{purchase_order.id}:{event_type}",
        actor_user_id=actor_user_id,
    )


def emit_grn_event(
    db: Session,
    *,
    grn: Any,
    tenant_id: int,
    store_id: Optional[int] = None,
    actor_user_id: Optional[int] = None,
) -> None:
    if not grn:
        return
    grn_no = getattr(grn, "grn_number", f"GRN-{grn.id}")
    eff_store = store_id if store_id is not None else getattr(grn, "store_id", None)

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=eff_store,
        event_code="grn.received",
        category=NotificationCategory.PROCUREMENT.value,
        priority=NotificationPriority.NORMAL.value,
        title=f"GRN Stock Inwarded: {grn_no}",
        message=f"Goods Receipt Note {grn_no} has been received and inventory updated.",
        target_roles=["owner", "admin", "manager", "inventory_manager", "purchase_manager", "warehouse_staff", "accountant"],
        include_tenant_admins=True,
        entity_type="grn",
        entity_id=grn.id,
        data_payload={"grn_id": grn.id, "grn_number": grn_no, "store_id": eff_store},
        idempotency_key=f"grn:{grn.id}:received",
        actor_user_id=actor_user_id,
    )


def emit_transfer_event(
    db: Session,
    *,
    transfer: Any,
    tenant_id: int,
    event_type: str,
    actor_user_id: Optional[int] = None,
    reason: Optional[str] = None,
) -> None:
    if not transfer:
        return
    trf_no = getattr(transfer, "transfer_number", f"TRF-{transfer.id}")
    src_store = getattr(transfer, "source_store_id", None)
    dst_store = getattr(transfer, "destination_store_id", None)

    if event_type == "requested":
        target_store = src_store
        roles = ["owner", "admin", "manager", "inventory_manager", "warehouse_staff"]
        priority = NotificationPriority.HIGH.value
        title = f"Store Transfer Requested: {trf_no}"
        msg = f"New store transfer {trf_no} from store #{src_store} to store #{dst_store} awaits approval."
    elif event_type == "approved":
        target_store = src_store
        roles = ["owner", "admin", "manager", "inventory_manager", "warehouse_staff"]
        priority = NotificationPriority.NORMAL.value
        title = f"Store Transfer Approved: {trf_no}"
        msg = f"Store transfer {trf_no} has been approved and is ready for dispatch."
    elif event_type == "rejected":
        target_store = dst_store
        roles = ["owner", "admin", "manager", "inventory_manager", "warehouse_staff"]
        priority = NotificationPriority.HIGH.value
        title = f"Store Transfer Rejected: {trf_no}"
        msg = f"Store transfer {trf_no} was rejected." + (f" Reason: {reason}" if reason else "")
    elif event_type == "dispatched":
        target_store = dst_store
        roles = ["owner", "admin", "manager", "inventory_manager", "warehouse_staff"]
        priority = NotificationPriority.NORMAL.value
        title = f"Incoming Transfer Dispatched: {trf_no}"
        msg = f"Transfer {trf_no} has been dispatched from store #{src_store} to store #{dst_store}."
    else:
        target_store = src_store
        roles = ["owner", "admin", "manager", "inventory_manager"]
        priority = NotificationPriority.NORMAL.value
        title = f"Store Transfer Received: {trf_no}"
        msg = f"Transfer {trf_no} has been received at store #{dst_store}."

    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=target_store,
        event_code=f"transfer.{event_type}",
        category=NotificationCategory.INVENTORY.value,
        priority=priority,
        title=title,
        message=msg,
        target_roles=roles,
        include_tenant_admins=True,
        entity_type="store_transfer",
        entity_id=transfer.id,
        data_payload={
            "transfer_id": transfer.id,
            "transfer_number": trf_no,
            "source_store_id": src_store,
            "destination_store_id": dst_store,
            "status": event_type,
        },
        idempotency_key=f"transfer:{transfer.id}:{event_type}",
        actor_user_id=actor_user_id,
    )


def emit_saas_lifecycle_event(
    db: Session,
    *,
    tenant_id: int,
    event_type: str,
    title: str,
    message: str,
    priority: str = NotificationPriority.HIGH.value,
    entity_type: str = "saas_subscription",
    entity_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> None:
    NotificationService.emit_event(
        db,
        tenant_id=tenant_id,
        store_id=None,
        event_code=f"saas.{event_type}",
        category=NotificationCategory.BILLING.value,
        priority=priority,
        title=title,
        message=message,
        target_roles=["owner", "admin"],
        include_tenant_admins=True,
        entity_type=entity_type,
        entity_id=entity_id,
        idempotency_key=idempotency_key,
    )
