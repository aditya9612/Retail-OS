from typing import Any, Optional
import csv
import logging
from datetime import datetime
from decimal import Decimal
import html as html_lib
from io import BytesIO, StringIO

from openpyxl import load_workbook
from sqlalchemy import func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.attributes import flag_modified

from app.core.export_utils import sanitize_csv_cell
from app.services.document_settings_service import DocumentSettingsService
from app.services.excel_export_service import ExcelExportService

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.security import enforce_single_store_access, resolve_authorized_store_id, resolve_effective_store_id
from app.models.delivery import Delivery
from app.models.delivery_method import DeliveryMethod
from app.models.delivery_zone import DeliveryZone
from app.models.delivery_partner import DeliveryPartner
from app.models.order import Order, OrderTracking
from app.models.store import Store
from app.repositories.delivery_repo import DeliveryRepository
from app.schemas.delivery import (
    DeliveryLabelData,
    DeliveryMethodCreate,
    DeliveryMethodUpdate,
    DeliveryPartnerCreate,
    DeliveryPartnerUpdate,
    DeliveryStatsData,
    DeliveryStatsResponse,
    DeliveryTrackingData,
    DeliveryZoneCreate,
    DeliveryZoneUpdate,
    ServiceabilityData,
    ServiceabilityUploadData,
)
from app.utils.barcode_generator import generate_barcode
from app.utils.constants import OrderStatus

logger = logging.getLogger(__name__)


DELIVERY_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"assigned", "out_for_delivery", "delivered", "cancelled"},
    "assigned": {"out_for_delivery", "delivered", "cancelled"},
    "out_for_delivery": {"delivered", "cancelled"},
    "delivered": set(),
    "cancelled": set(),
}


class DeliveryService:

    def __init__(self, db):
        self.db = db
        self.repo = DeliveryRepository(db)

    def _notify_delivery_sms(
        self,
        tenant_id: int,
        delivery: Delivery,
        status_label: str,
        failure_reason: Optional[str] = None,
    ) -> None:
        order = getattr(delivery, "order", None)
        if not order:
            return
        try:
            from app.services.sms_service import SMSService

            SMSService(self.db).send_delivery_status_sms(
                tenant_id=tenant_id,
                store_id=order.store_id,
                customer_id=order.customer_id,
                order_id=order.id,
                order_number=order.order_number,
                delivery_status=status_label,
                failure_reason=failure_reason,
                tracking_number=delivery.tracking_number,
            )
        except Exception as exc:
            logger.warning("Could not queue delivery SMS for order %s: %s", order.id, exc)

    def list_deliveries(
        self,
        tenant_id: int,
        page: int | None = None,
        page_size: int | None = None,
        status: str | None = None,
        delivery_person: str | None = None,
        partner_id: int | None = None,
        order_id: int | None = None,
        is_cod: bool | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        search: str | None = None,
        store_id: int | None = None,
        user=None,
    ) -> tuple[list[Delivery], int]:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view deliveries for another store",
            )
        return self.repo.list_deliveries(
            tenant_id=tenant_id,
            page=page,
            page_size=page_size,
            status=status,
            delivery_person=delivery_person,
            partner_id=partner_id,
            order_id=order_id,
            is_cod=is_cod,
            date_from=date_from,
            date_to=date_to,
            search=search,
            store_id=store_id,
        )

    def get_delivery(self, tenant_id: int, delivery_id: int, user=None):
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.repo.get_by_id(delivery_id, tenant_id)

        if not delivery:
            raise NotFoundException("Delivery not found")

        if user is not None:
            order_store_id = delivery.order.store_id if getattr(delivery, "order", None) else None
            if order_store_id is None and delivery.order_id:
                order_obj = (
                    self.db.query(Order.store_id)
                    .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                    .first()
                )
                order_store_id = order_obj[0] if order_obj else None
            enforce_single_store_access(
                self.db,
                user,
                order_store_id,
                cross_store_msg="Access denied: delivery belongs to another store",
                not_found_msg="Delivery not found",
            )

        return delivery

    def update_status(
        self,
        tenant_id: int,
        delivery_id: int,
        status: str,
        user=None,
        commit: bool = True,
    ):
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(
            tenant_id,
            delivery_id,
            user=user,
        )

        target_status = status.strip().lower()
        order_id = delivery.order_id
        from app.models.customer import Customer, LoyaltyPoint
        from app.services.inventory_service import InventoryService

        try:
            with self.db.begin_nested():
                # 1. Strict global lock order: Order -> Delivery -> Customer
                order = None
                if order_id is not None:
                    order = (
                        self.db.query(Order)
                        .filter(
                            Order.id == order_id,
                            Order.tenant_id == tenant_id,
                        )
                        .with_for_update()
                        .first()
                    )
                    if order is not None and (order.status or "").strip().lower() in ("cancelled", "canceled"):
                        raise ConflictException(
                            f"Cannot update delivery status for cancelled order #{order.order_number}"
                        )

                locked_delivery = (
                    self.db.query(Delivery)
                    .filter(
                        Delivery.id == delivery_id,
                        Delivery.tenant_id == tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                if not locked_delivery:
                    raise NotFoundException("Delivery not found")

                current_status = (
                    locked_delivery.status.strip().lower() if locked_delivery.status else "pending"
                )

                if target_status == current_status:
                    raise ConflictException(f"Delivery is already {current_status}")

                allowed_next = DELIVERY_STATUS_TRANSITIONS.get(current_status, set())
                if target_status not in allowed_next:
                    raise ConflictException(
                        f"Cannot change delivery status from '{current_status}' to '{target_status}'"
                    )

                claimed = (
                    self.db.query(Delivery)
                    .filter(
                        Delivery.id == delivery_id,
                        Delivery.tenant_id == tenant_id,
                        func.lower(func.coalesce(Delivery.status, "pending")) == current_status,
                    )
                    .update({Delivery.status: target_status}, synchronize_session=False)
                )
                if claimed == 0:
                    raise ConflictException(
                        "Delivery status update conflict: delivery status was already modified"
                    )

                locked_delivery.status = target_status

                if target_status == "delivered":
                    if not locked_delivery.delivered_at:
                        locked_delivery.delivered_at = datetime.utcnow()
                    if locked_delivery.is_cod and not locked_delivery.cod_collected:
                        locked_delivery.cod_collected = True
                        locked_delivery.cod_collected_at = datetime.utcnow()

                if order is not None:
                    previous_order_status = (order.status or "").strip().lower()
                    if previous_order_status in ("cancelled", "canceled"):
                        raise ConflictException(
                            f"Cannot update delivery status for cancelled order #{order.order_number}"
                        )

                    order.delivery_status = target_status
                    if target_status == "delivered" and previous_order_status in {
                        OrderStatus.CONFIRMED.value,
                        OrderStatus.PROCESSING.value,
                        OrderStatus.SHIPPED.value,
                    }:
                        order.status = OrderStatus.DELIVERED.value
                    elif target_status == "out_for_delivery" and previous_order_status in {
                        OrderStatus.CONFIRMED.value,
                        OrderStatus.PROCESSING.value,
                    }:
                        order.status = OrderStatus.SHIPPED.value
                    elif target_status == "assigned" and previous_order_status == OrderStatus.CONFIRMED.value:
                        order.status = OrderStatus.PROCESSING.value

                    # Award loyalty points consistently if transitioning order into DELIVERED
                    if (
                        target_status == "delivered"
                        and order.status == OrderStatus.DELIVERED.value
                        and previous_order_status != OrderStatus.DELIVERED.value
                        and order.customer_id is not None
                    ):
                        customer = (
                            self.db.query(Customer)
                            .filter(
                                Customer.id == order.customer_id,
                                Customer.tenant_id == tenant_id,
                            )
                            .with_for_update()
                            .first()
                        )
                        if customer:
                            pts = int(Decimal(str(order.total_amount or 0)) // Decimal("100"))
                            if pts > 0:
                                customer.loyalty_points = (customer.loyalty_points or 0) + pts
                                self.db.add(
                                    LoyaltyPoint(
                                        customer_id=customer.id,
                                        points_earned=pts,
                                        points_redeemed=0,
                                        balance_points=customer.loyalty_points,
                                    )
                                )

                tracking = OrderTracking(
                    order_id=locked_delivery.order_id,
                    status=target_status,
                    remarks=f"Order {target_status.replace('_', ' ')}",
                )
                self.db.add(tracking)
                self.repo.update(locked_delivery, commit=False)

            if commit:
                self.db.commit()
                self.db.refresh(locked_delivery)
                if target_status in {"assigned", "out_for_delivery", "delivered", "cancelled"}:
                    self._notify_delivery_sms(tenant_id, locked_delivery, target_status)
            else:
                self.db.flush()
            return locked_delivery
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

    def create_delivery(
        self,
        tenant_id: int,
        order_id: int,
        delivery_person: str | None = None,
        tracking_number: str | None = None,
        partner_id: int | None = None,
        delivery_method_id: int | None = None,
        zone_id: int | None = None,
        is_cod: bool | None = None,
        cod_amount: Decimal | None = None,
        delivery_slot: str | None = None,
        estimated_delivery_time: datetime | None = None,
        dispatched_at: datetime | None = None,
        user=None,
    ) -> Delivery:
        if not isinstance(order_id, int) or order_id <= 0:
            raise AppException(
                "Order ID must be a positive integer",
                status_code=422,
            )

        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")

        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order.store_id,
                cross_store_msg="Access denied: cannot create delivery for another store",
                not_found_msg="Order not found",
            )

        if order.delivery is not None:
            raise ConflictException(f"Delivery already exists for order {order_id}")

        order_status = (order.status or "").strip().lower()
        if order_status in {"cancelled", "returned", "refunded"}:
            raise ConflictException(
                f"Cannot create delivery for order in '{order_status}' status"
            )

        partner = None
        if partner_id is not None:
            partner = self.get_partner(tenant_id, partner_id)
            if not partner.is_active:
                raise ConflictException(f"Delivery partner '{partner.name}' is inactive")
            if not delivery_person:
                delivery_person = partner.name

        if delivery_method_id is not None:
            method = self.get_method(tenant_id, delivery_method_id)
            if not method.is_active:
                raise ConflictException(f"Delivery method '{method.name}' is inactive")

        if zone_id is not None:
            zone = self.get_zone(tenant_id, zone_id)
            if not zone.is_active:
                raise ConflictException(f"Delivery zone '{zone.name}' is inactive")

        order_is_cod = False
        if is_cod is not None:
            order_is_cod = is_cod
        elif getattr(order, "payment_status", None) == "pending":
            order_is_cod = True

        final_cod_amount = Decimal("0.00")
        if order_is_cod:
            if cod_amount is not None:
                final_cod_amount = cod_amount
            elif getattr(order, "total_amount", None) is not None:
                final_cod_amount = order.total_amount

        import secrets
        delivery_otp = f"{secrets.randbelow(900000) + 100000}"

        status = "assigned" if delivery_person else "pending"
        delivery = Delivery(
            tenant_id=tenant_id,
            order_id=order_id,
            status=status,
            delivery_person=delivery_person,
            tracking_number=tracking_number,
            partner_id=partner_id,
            delivery_method_id=delivery_method_id,
            zone_id=zone_id,
            is_cod=order_is_cod,
            cod_amount=final_cod_amount,
            delivery_slot=delivery_slot,
            estimated_delivery_time=estimated_delivery_time,
            dispatched_at=dispatched_at,
            delivery_otp=delivery_otp,
        )
        self.repo.create(delivery)

        order.delivery_status = status
        tracking = OrderTracking(
            order_id=order_id,
            status=status,
            remarks=f"Delivery created with status '{status}'" + (f" via {partner.name}" if partner else ""),
        )
        self.db.add(tracking)
        self.db.commit()
        self.db.refresh(delivery)
        return delivery

    def cancel_delivery(
        self,
        tenant_id: int,
        delivery_id: int,
        reason: str | None = None,
        user=None,
    ) -> Delivery:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        current_status = (delivery.status or "pending").strip().lower()

        if current_status == "cancelled":
            raise ConflictException("Delivery is already cancelled")

        if current_status == "delivered":
            raise ConflictException("Cannot cancel a delivered shipment")

        allowed_next = DELIVERY_STATUS_TRANSITIONS.get(current_status, set())
        if "cancelled" not in allowed_next:
            raise ConflictException(
                f"Cannot cancel delivery in '{current_status}' status"
            )

        delivery.status = "cancelled"
        if delivery.order:
            delivery.order.delivery_status = "cancelled"

        remarks = f"Delivery cancelled: {reason}" if reason else "Delivery cancelled"
        tracking = OrderTracking(
            order_id=delivery.order_id,
            status="cancelled",
            remarks=remarks,
        )
        self.db.add(tracking)

        updated = self.repo.update(delivery)
        self._notify_delivery_sms(tenant_id, updated, "cancelled", failure_reason=reason)
        return updated

    def assign_partner(
        self,
        tenant_id: int,
        delivery_id: int,
        delivery_person: str | None = None,
        tracking_number: str | None = None,
        partner_id: int | None = None,
        user=None,
    ) -> Delivery:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        current_status = (delivery.status or "pending").strip().lower()

        if current_status in {"delivered", "cancelled"}:
            raise ConflictException(
                f"Cannot assign delivery partner to delivery in '{current_status}' status"
            )

        if partner_id is not None:
            partner = self.get_partner(tenant_id, partner_id)
            if not partner.is_active:
                raise ConflictException(f"Delivery partner '{partner.name}' is inactive")
            delivery.partner_id = partner.id
            if not delivery_person:
                delivery_person = partner.name

        if delivery_person:
            delivery.delivery_person = delivery_person

        if tracking_number:
            delivery.tracking_number = tracking_number

        if current_status == "pending":
            delivery.status = "assigned"
            if delivery.order:
                delivery.order.delivery_status = "assigned"

        assigned_name = delivery.delivery_person or "Delivery Partner"
        remarks = f"Delivery assigned to {assigned_name}"
        if tracking_number:
            remarks += f" (Tracking: {tracking_number})"
        tracking = OrderTracking(
            order_id=delivery.order_id,
            status=delivery.status,
            remarks=remarks,
        )
        self.db.add(tracking)

        return self.repo.update(delivery)

    def record_failed_attempt(
        self,
        tenant_id: int,
        delivery_id: int,
        reason: str,
        remarks: str | None = None,
        reschedule_date: datetime | None = None,
        user=None,
    ) -> Delivery:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        current_status = (delivery.status or "pending").strip().lower()

        if current_status in {"delivered", "cancelled"}:
            raise ConflictException(
                f"Cannot record failed delivery attempt for delivery in '{current_status}' status"
            )

        delivery.attempt_count = (delivery.attempt_count or 0) + 1
        delivery.failure_reason = reason
        if reschedule_date:
            delivery.estimated_delivery_time = reschedule_date

        msg = f"Delivery attempt #{delivery.attempt_count} failed: {reason}"
        if remarks:
            msg += f" (Remarks: {remarks})"
        if reschedule_date:
            msg += f" [Rescheduled: {reschedule_date.strftime('%Y-%m-%d %H:%M')}]"

        tracking = OrderTracking(
            order_id=delivery.order_id,
            status=delivery.status,
            remarks=msg,
        )
        self.db.add(tracking)

        updated = self.repo.update(delivery)
        self._notify_delivery_sms(tenant_id, updated, "failed", failure_reason=reason)
        return updated

    def _resolve_store_sender_branding(self, tenant_id: int, order: Optional[Order]) -> tuple[Optional[str], Optional[str], Optional[str], str]:
        branding = None
        try:
            branding = DocumentSettingsService(self.db).resolve_branding(
                tenant_id=tenant_id,
                store_id=getattr(order, "store_id", None) if order else None,
            )
        except Exception:
            branding = None
        sender_name = (getattr(branding, "business_name", None) or "").strip() or None
        sender_addr = (getattr(branding, "address", None) or "").strip() or None
        sender_phone = (getattr(branding, "phone", None) or "").strip() or None
        currency_symbol = (getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        return sender_name, sender_addr, sender_phone, currency_symbol

    def get_thermal_label_html(
        self,
        tenant_id: int,
        delivery_id: int,
        auto_print: bool = True,
        user=None,
    ) -> str:
        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        order = delivery.order
        if not order:
            order = (
                self.db.query(Order)
                .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                .first()
            )
        if not order:
            raise NotFoundException("Associated order not found")

        recipient_name = delivery.recipient_name or "Customer"
        recipient_phone = delivery.recipient_phone or "N/A"
        delivery_address = delivery.delivery_address or "No address provided"
        barcode = generate_barcode(f"{order.order_number}-{delivery.id}")
        awb_no = delivery.tracking_number or f"TRK-{order.order_number}"
        carrier_name = delivery.partner_name or delivery.delivery_person or "Standard Fleet"
        date_str = delivery.created_at.strftime("%d-%b-%Y")
        sender_name, sender_addr, sender_phone, curr = self._resolve_store_sender_branding(tenant_id, order)
        cod_badge = f'<div class="badge cod">COD: {html_lib.escape(curr)}{delivery.cod_amount:.2f}</div>' if delivery.is_cod else '<div class="badge prepaid">PREPAID</div>'

        sender_html = ""
        if sender_name or sender_addr or sender_phone:
            sender_parts = [html_lib.escape(sender_name)] if sender_name else []
            if sender_addr:
                sender_parts.append(html_lib.escape(sender_addr))
            if sender_phone:
                sender_parts.append(f"Tel: {html_lib.escape(sender_phone)}")
            sender_html = (
                '<div class="address-section" style="padding: 4px 0;">'
                '<div class="sec-title">SHIP FROM:</div>'
                f'<div style="font-size: 10px; line-height: 1.25;">{" | ".join(sender_parts)}</div>'
                '</div>'
            )

        body_tag = '<body onload="window.print()">' if auto_print else '<body>'
        html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Shipping Label - {html_lib.escape(str(order.order_number))}</title>
<style>
  @page {{ size: 4in 6in; margin: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
    margin: 0;
    padding: 10px;
    background: #fff;
    color: #111;
    width: 3.8in;
    box-sizing: border-box;
  }}
  .label-container {{
    border: 2px solid #000;
    padding: 8px;
    height: 5.7in;
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    border-bottom: 2px solid #000;
    padding-bottom: 6px;
  }}
  .carrier-title {{
    font-size: 16px;
    font-weight: 800;
    text-transform: uppercase;
  }}
  .badge {{
    padding: 4px 8px;
    font-size: 12px;
    font-weight: 800;
    border: 2px solid #000;
    border-radius: 4px;
    text-align: center;
  }}
  .badge.cod {{ background: #000; color: #fff; }}
  .badge.prepaid {{ background: #fff; color: #000; }}
  .barcode-section {{
    text-align: center;
    padding: 8px 0;
    border-bottom: 1px dashed #666;
  }}
  .barcode-img {{
    max-width: 90%;
    height: 50px;
  }}
  .awb-text {{
    font-family: monospace;
    font-size: 12px;
    font-weight: bold;
    margin-top: 3px;
    letter-spacing: 1px;
  }}
  .address-section {{
    border-bottom: 1px solid #000;
    padding: 6px 0;
  }}
  .sec-title {{
    font-size: 9px;
    text-transform: uppercase;
    color: #555;
    font-weight: bold;
    margin-bottom: 2px;
  }}
  .recipient-name {{
    font-size: 14px;
    font-weight: bold;
  }}
  .address-text {{
    font-size: 11px;
    line-height: 1.3;
    margin: 3px 0;
  }}
  .phone-text {{
    font-size: 11px;
    font-weight: bold;
  }}
  .footer-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
    padding-top: 6px;
    border-top: 2px solid #000;
    font-size: 10px;
  }}
  .footer-cell {{
    display: flex;
    flex-direction: column;
  }}
</style>
</head>
{body_tag}
  <div class="label-container">
    <div class="header">
      <div class="carrier-title">{html_lib.escape(str(carrier_name))}</div>
      {cod_badge}
    </div>

    <div class="barcode-section">
      <img class="barcode-img" src="data:image/png;base64,{barcode}" alt="AWB Barcode" />
      <div class="awb-text">{html_lib.escape(str(awb_no))}</div>
    </div>

    {sender_html}

    <div class="address-section">
      <div class="sec-title">SHIP TO / DELIVER TO:</div>
      <div class="recipient-name">{html_lib.escape(str(recipient_name))}</div>
      <div class="address-text">{html_lib.escape(str(delivery_address))}</div>
      <div class="phone-text">Contact: {html_lib.escape(str(recipient_phone))}</div>
    </div>

    <div class="footer-grid">
      <div class="footer-cell">
        <span class="sec-title">ORDER #</span>
        <strong>{html_lib.escape(str(order.order_number))}</strong>
      </div>
      <div class="footer-cell">
        <span class="sec-title">DISPATCH DATE</span>
        <span>{html_lib.escape(str(date_str))}</span>
      </div>
      <div class="footer-cell">
        <span class="sec-title">DELIVERY ID</span>
        <span>#{delivery.id}</span>
      </div>
      <div class="footer-cell">
        <span class="sec-title">STATUS</span>
        <span>{html_lib.escape(str(delivery.status).upper())}</span>
      </div>
    </div>
  </div>
</body>
</html>"""
        return html

    def get_thermal_label_image(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> bytes:
        from app.utils.barcode_generator import generate_thermal_shipping_label_image

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        order = delivery.order
        if not order:
            order = (
                self.db.query(Order)
                .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                .first()
            )
        if not order:
            raise NotFoundException("Associated order not found")

        recipient_name = delivery.recipient_name or "Retail Customer"
        recipient_phone = delivery.recipient_phone or "N/A"
        delivery_address = delivery.delivery_address or "No address provided"
        barcode_val = generate_barcode(f"{order.order_number}-{delivery.id}")
        awb_no = delivery.tracking_number or f"TRK-{order.order_number}"
        carrier_name = delivery.partner_name or delivery.delivery_person or "Standard Fleet"
        date_str = (
            delivery.dispatched_at.strftime("%d-%b-%Y")
            if delivery.dispatched_at
            else (delivery.created_at.strftime("%d-%b-%Y") if delivery.created_at else "N/A")
        )
        cod_amount = float(delivery.cod_amount or 0.0)

        sender_name, sender_addr, sender_phone, curr = self._resolve_store_sender_branding(tenant_id, order)
        return generate_thermal_shipping_label_image(
            carrier_name=carrier_name,
            is_cod=bool(delivery.is_cod),
            cod_amount=cod_amount,
            awb_number=awb_no,
            barcode_data=barcode_val,
            recipient_name=recipient_name,
            address=delivery_address,
            phone=recipient_phone,
            order_number=order.order_number,
            dispatch_date=date_str,
            delivery_id=delivery.id,
            status=delivery.status or "PENDING",
            sender_name=sender_name,
            sender_address=sender_addr,
            sender_phone=sender_phone,
            currency_symbol=curr,
        )

    def get_thermal_label_pdf(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> bytes:
        img_bytes = self.get_thermal_label_image(tenant_id, delivery_id, user=user)
        from reportlab.pdfgen import canvas
        from reportlab.lib.units import inch
        from reportlab.lib.utils import ImageReader
        import io

        pdf_buf = io.BytesIO()
        c = canvas.Canvas(pdf_buf, pagesize=(4 * inch, 6 * inch))
        c.drawImage(ImageReader(io.BytesIO(img_bytes)), 0, 0, width=4 * inch, height=6 * inch)
        c.showPage()
        c.save()
        return pdf_buf.getvalue()

    def get_thermal_label_text(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> str:
        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        order = delivery.order
        if not order and delivery.order_id:
            from app.models.order import Order

            order = (
                self.db.query(Order)
                .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                .first()
            )
        order_number = (
            order.order_number
            if order and order.order_number
            else f"ORD-{delivery.order_id}"
        )
        awb_no = delivery.tracking_number or f"TRK-{order_number}"
        carrier_name = delivery.partner_name or delivery.delivery_person or "Standard Fleet"
        recipient_name = delivery.recipient_name or "Retail Customer"
        recipient_phone = delivery.recipient_phone or "N/A"
        delivery_address = delivery.delivery_address or "No address provided"
        sender_name, sender_addr, sender_phone, curr = self._resolve_store_sender_branding(tenant_id, order)
        cod_str = f"COD: {curr}{delivery.cod_amount:.2f}" if delivery.is_cod else "PREPAID"
        dt_str = (
            delivery.dispatched_at.strftime("%Y-%m-%d %H:%M")
            if delivery.dispatched_at
            else (
                delivery.created_at.strftime("%Y-%m-%d %H:%M")
                if delivery.created_at
                else ""
            )
        )

        sep = "=" * 32
        dashes = "-" * 32
        lines = [
            sep,
            "SHIPPING LABEL (4x6 / 80mm)".center(32),
            sep,
            f"CARRIER : {carrier_name}",
            f"AWB NO  : {awb_no}",
            f"ORDER NO: {order_number}",
            f"TYPE    : {cod_str}",
        ]
        if sender_name or sender_addr or sender_phone:
            lines.append(dashes)
            lines.append("SHIP FROM:")
            if sender_name:
                lines.append(f"  {sender_name}")
            if sender_addr:
                lines.append(f"  {sender_addr[:60]}")
            if sender_phone:
                lines.append(f"  Tel: {sender_phone}")
        lines.extend([
            dashes,
            "SHIP TO:",
            f"  {recipient_name}",
            f"  Tel: {recipient_phone}",
            f"  {delivery_address[:60]}",
            dashes,
            f"DATE    : {dt_str}",
            sep,
            f"BARCODE : *{awb_no}*",
            sep,
        ])
        return "\n".join(lines)

    def collect_cod(
        self,
        tenant_id: int,
        delivery_id: int,
        amount_collected: Decimal | None = None,
        user=None,
    ) -> Delivery:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        if not delivery.is_cod:
            raise ConflictException("Delivery is not marked as Cash On Delivery (COD)")

        if delivery.cod_collected:
            raise ConflictException("COD cash has already been collected for this delivery")

        delivery.cod_collected = True
        delivery.cod_collected_at = datetime.utcnow()
        if amount_collected is not None:
            delivery.cod_amount = amount_collected

        tracking = OrderTracking(
            order_id=delivery.order_id,
            status=delivery.status,
            remarks=f"COD payment collected: ₹{delivery.cod_amount:.2f}",
        )
        self.db.add(tracking)
        return self.repo.update(delivery)

    def get_cod_reconciliation(
        self,
        tenant_id: int,
        delivery_person: str | None = None,
        partner_id: int | None = None,
        status: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view COD reconciliation for another store",
            )
        return self.repo.get_cod_reconciliation(
            tenant_id=tenant_id,
            delivery_person=delivery_person,
            partner_id=partner_id,
            status=status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
        )

    def update_address(
        self,
        tenant_id: int,
        delivery_id: int,
        delivery_address: str,
        user=None,
    ) -> Delivery:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        current_status = (delivery.status or "pending").strip().lower()

        if current_status in {"delivered", "cancelled"}:
            raise ConflictException(
                f"Cannot update delivery address for delivery in '{current_status}' status"
            )

        order = delivery.order
        if not order:
            order = (
                self.db.query(Order)
                .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                .first()
            )
        if not order:
            raise NotFoundException("Associated order not found")

        order.delivery_address = delivery_address

        tracking = OrderTracking(
            order_id=delivery.order_id,
            status=delivery.status,
            remarks=f"Delivery address updated: {delivery_address}",
        )
        self.db.add(tracking)

        return self.repo.update(delivery)

    def get_label(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> DeliveryLabelData:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        order = delivery.order
        if not order:
            order = (
                self.db.query(Order)
                .filter(Order.id == delivery.order_id, Order.tenant_id == tenant_id)
                .first()
            )
        if not order:
            raise NotFoundException("Associated order not found")

        if order.customer:
            recipient_name = order.customer.name
            recipient_phone = order.customer.phone
        else:
            recipient_name = "Retail Customer"
            recipient_phone = None

        raw_barcode = generate_barcode(f"{order.order_number}-{delivery.id}")

        return DeliveryLabelData(
            delivery_id=delivery.id,
            order_id=order.id,
            order_number=order.order_number,
            tracking_number=delivery.tracking_number,
            delivery_person=delivery.delivery_person,
            status=delivery.status,
            recipient_name=recipient_name,
            recipient_phone=recipient_phone,
            delivery_address=order.delivery_address,
            barcode=raw_barcode,
            created_at=delivery.created_at,
        )

    def get_tracking(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> DeliveryTrackingData:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        latest_tracking = self.repo.get_latest_tracking(delivery.order_id)

        if latest_tracking:
            return DeliveryTrackingData(
                delivery_id=delivery.id,
                order_id=delivery.order_id,
                status=delivery.status,
                tracking_number=delivery.tracking_number,
                delivery_person=delivery.delivery_person,
                tracking_id=latest_tracking.id,
                remarks=latest_tracking.remarks,
                updated_at=latest_tracking.created_at,
            )

        return DeliveryTrackingData(
            delivery_id=delivery.id,
            order_id=delivery.order_id,
            status=delivery.status,
            tracking_number=delivery.tracking_number,
            delivery_person=delivery.delivery_person,
            tracking_id=None,
            remarks=None,
            updated_at=delivery.updated_at or delivery.created_at,
        )

    def get_history(
        self,
        tenant_id: int,
        delivery_id: int,
        user=None,
    ) -> list[OrderTracking]:
        if not isinstance(delivery_id, int) or delivery_id <= 0:
            raise AppException(
                "Delivery ID must be a positive integer",
                status_code=422,
            )

        delivery = self.get_delivery(tenant_id, delivery_id, user=user)
        raw_history = self.repo.get_tracking_history(delivery.order_id)
        valid_delivery_statuses = set(DELIVERY_STATUS_TRANSITIONS.keys())
        delivery_history = [
            h for h in raw_history
            if (h.status or "").strip().lower() in valid_delivery_statuses
        ]

        # If order tracking only contains order lifecycle events (e.g. "confirmed")
        # and no delivery status was logged, return matching delivery.status in-memory without database mutation
        if not delivery_history and raw_history:
            current_status = (delivery.status or "pending").strip().lower()
            return [
                OrderTracking(
                    id=raw_history[0].id,
                    order_id=delivery.order_id,
                    status=current_status,
                    remarks=f"Delivery created with status '{current_status}'",
                    created_at=delivery.created_at or datetime.utcnow(),
                )
            ]

        return delivery_history

    def get_stats(self, tenant_id: int, store_id: Optional[int] = None, user=None) -> DeliveryStatsResponse:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view delivery stats for another store",
            )
        stats_dict = self.repo.get_stats(tenant_id, store_id=store_id)
        data = DeliveryStatsData(**stats_dict)
        return DeliveryStatsResponse(
            success=True,
            message="Delivery statistics retrieved successfully",
            data=data,
        )

    @staticmethod
    def _sanitize_csv_cell(value: Any) -> Any:
        """Neutralizes CSV formula injection and strips null bytes for safe spreadsheet viewing."""
        if value is None:
            return ""
        if isinstance(value, str):
            cleaned = value.replace("\x00", "")
            if cleaned and cleaned[0] in ("=", "+", "-", "@", "\t", "\r") and cleaned != "-":
                return f"'{cleaned}"
            return cleaned
        return value

    @staticmethod
    def _format_store_address(store: Optional[Store]) -> str:
        """Assemble an honest, deduplicated store address from real DB Store columns."""
        if store is None:
            return ""
        base_addr = (getattr(store, "address", None) or "").strip()
        parts: list[str] = [base_addr] if base_addr else []
        lower_base = base_addr.lower()
        for attr in ("city", "district", "state", "pincode"):
            val = (getattr(store, attr, None) or "").strip()
            if val and val.lower() not in lower_base:
                parts.append(val)
        return ", ".join(parts)

    def _resolve_real_export_context(
        self,
        tenant_id: int,
        store_id: Optional[int],
        deliveries: list[Delivery],
    ) -> dict[str, Any]:
        """Resolve real Tenant, Store, and DocumentSetting details without mock Storefront fallbacks."""
        from app.models.document_setting import DocumentSetting
        from app.models.tenant import Tenant
        from app.schemas.document_setting import BrandingContext

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        tenant_settings = tenant.settings if (tenant and isinstance(tenant.settings, dict)) else {}

        tenant_ds = (
            self.db.query(DocumentSetting)
            .filter(
                DocumentSetting.tenant_id == tenant_id,
                DocumentSetting.store_id.is_(None),
            )
            .first()
        )
        store_ds = None
        store_obj = None
        if store_id is not None:
            store_obj = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            store_ds = (
                self.db.query(DocumentSetting)
                .filter(
                    DocumentSetting.tenant_id == tenant_id,
                    DocumentSetting.store_id == store_id,
                )
                .first()
            )

        def _clean(val: Optional[str]) -> str:
            return str(val).strip() if val is not None and str(val).strip() else ""

        business_name = (
            _clean(getattr(store_ds, "business_name", None))
            or _clean(getattr(tenant_ds, "business_name", None))
            or _clean(getattr(tenant, "name", None))
        )

        # Respect explicit DocumentSetting.show_gstin=False when configured
        show_gstin = True
        if store_ds is not None:
            show_gstin = bool(getattr(store_ds, "show_gstin", True))
        elif tenant_ds is not None:
            show_gstin = bool(getattr(tenant_ds, "show_gstin", True))

        if store_id is not None:
            store_name = _clean(getattr(store_obj, "name", None))
            store_code = _clean(getattr(store_obj, "code", None))
            address = (
                self._format_store_address(store_obj)
                or _clean(getattr(store_ds, "address", None))
                or _clean(getattr(tenant_ds, "address", None))
                or _clean(tenant_settings.get("address"))
            )
            phone = (
                _clean(getattr(store_obj, "phone", None))
                or _clean(getattr(store_ds, "phone", None))
                or _clean(getattr(tenant_ds, "phone", None))
                or _clean(tenant_settings.get("phone"))
            )
            email = (
                _clean(getattr(store_obj, "email", None))
                or _clean(getattr(store_ds, "email", None))
                or _clean(getattr(tenant_ds, "email", None))
                or _clean(tenant_settings.get("email"))
            )
            raw_gstin = (
                _clean(getattr(store_ds, "gstin", None))
                or _clean(getattr(store_obj, "gstin", None))
                or _clean(getattr(tenant_ds, "gstin", None))
                or _clean(tenant_settings.get("gstin"))
            )
            gstin = raw_gstin if show_gstin else ""
            logo_path = _clean(getattr(store_ds, "logo_path", None)) or _clean(getattr(tenant_ds, "logo_path", None))
            footer_text = _clean(getattr(store_ds, "footer_text", None)) or _clean(getattr(tenant_ds, "footer_text", None))
            store_label = f"{store_name} ({store_code})" if (store_name and store_code) else (store_name or f"Store #{store_id}")
        else:
            store_name = "All Stores"
            store_code = ""
            address = _clean(getattr(tenant_ds, "address", None)) or _clean(tenant_settings.get("address"))
            phone = _clean(getattr(tenant_ds, "phone", None)) or _clean(tenant_settings.get("phone"))
            email = _clean(getattr(tenant_ds, "email", None)) or _clean(tenant_settings.get("email"))
            raw_gstin = _clean(getattr(tenant_ds, "gstin", None)) or _clean(tenant_settings.get("gstin"))
            gstin = raw_gstin if show_gstin else ""
            logo_path = _clean(getattr(tenant_ds, "logo_path", None))
            footer_text = _clean(getattr(tenant_ds, "footer_text", None))
            store_label = "All Stores"

        # Multi-store breakdown from the actual exported deliveries (no cross-store contamination)
        store_map: dict[int, dict[str, Any]] = {}
        store_ds_by_id: dict[int, DocumentSetting] = {}
        if store_id is None and deliveries:
            ds_rows = (
                self.db.query(DocumentSetting)
                .filter(
                    DocumentSetting.tenant_id == tenant_id,
                    DocumentSetting.store_id.isnot(None),
                )
                .all()
            )
            for ds in ds_rows:
                if ds.store_id is not None:
                    store_ds_by_id[ds.store_id] = ds

        for d in deliveries:
            order = getattr(d, "order", None)
            st = getattr(order, "store", None) if order else None
            sid = getattr(order, "store_id", None) if order else None
            if sid is None or st is None:
                continue
            entry = store_map.get(sid)
            if entry is None:
                st_ds = store_ds_by_id.get(sid)
                st_show_gstin = bool(getattr(st_ds, "show_gstin", show_gstin)) if st_ds is not None else show_gstin
                st_gstin = (
                    _clean(getattr(st_ds, "gstin", None))
                    or _clean(getattr(st, "gstin", None))
                )
                entry = {
                    "store_id": sid,
                    "store_name": _clean(getattr(st, "name", None)) or f"Store #{sid}",
                    "store_code": _clean(getattr(st, "code", None)),
                    "address": self._format_store_address(st) or _clean(getattr(st_ds, "address", None)),
                    "phone": _clean(getattr(st, "phone", None)) or _clean(getattr(st_ds, "phone", None)),
                    "email": _clean(getattr(st, "email", None)) or _clean(getattr(st_ds, "email", None)),
                    "gstin": st_gstin if st_show_gstin else "",
                    "delivery_count": 0,
                    "delivered_count": 0,
                }
                store_map[sid] = entry
            entry["delivery_count"] += 1
            if (d.status or "").strip().lower() == "delivered":
                entry["delivered_count"] += 1

        store_breakdown = sorted(store_map.values(), key=lambda x: (x["store_name"].lower(), x["store_id"]))

        branding = BrandingContext(
            business_name=business_name,
            branch_name="" if store_id is None else store_name,
            branch_code=store_code,
            address=address,
            phone=phone,
            email=email,
            gstin=gstin,
            show_gstin=show_gstin,
            footer_text=footer_text,
            logo_url=logo_path or None,
        )

        return {
            "business_name": business_name,
            "store_id": store_id,
            "store_name": store_name,
            "store_code": store_code,
            "store_label": store_label,
            "address": address,
            "phone": phone,
            "email": email,
            "gstin": gstin,
            "show_gstin": show_gstin,
            "logo_path": logo_path,
            "footer_text": footer_text,
            "is_multi_store": store_id is None,
            "store_breakdown": store_breakdown,
            "branding": branding,
        }

    @staticmethod
    def _build_delivery_export_records(
        deliveries: list[Delivery],
        tracking_by_order: Optional[dict[int, list[Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Build structured, fact-checked export records from Delivery and eager-loaded relations."""
        tracking_map = tracking_by_order or {}
        records: list[dict[str, Any]] = []

        for d in deliveries:
            order = getattr(d, "order", None)
            store = getattr(order, "store", None) if order else None
            customer = getattr(order, "customer", None) if order else None
            partner = getattr(d, "partner", None)
            method = getattr(d, "delivery_method", None)
            zone = getattr(d, "zone", None)

            tracking_events = tracking_map.get(d.order_id, []) if d.order_id is not None else []
            assigned_at = None
            out_for_delivery_at = None
            latest_tracking_remark = ""
            for ev in tracking_events:
                ev_status = (getattr(ev, "status", None) or "").strip().lower()
                if ev_status == "assigned" and assigned_at is None:
                    assigned_at = getattr(ev, "created_at", None)
                if ev_status == "out_for_delivery" and out_for_delivery_at is None:
                    out_for_delivery_at = getattr(ev, "created_at", None)
                ev_rem = (getattr(ev, "remarks", None) or "").strip()
                if ev_rem:
                    latest_tracking_remark = ev_rem

            pickup_at = d.dispatched_at or out_for_delivery_at

            charges_val: Optional[Decimal] = None
            if method is not None and getattr(method, "cost", None) is not None:
                charges_val = Decimal(str(method.cost))

            cod_val: Optional[Decimal] = None
            if getattr(d, "is_cod", False) and getattr(d, "cod_amount", None) is not None:
                cod_val = Decimal(str(d.cod_amount))

            if getattr(d, "is_cod", False):
                payment_status = "COD - Collected" if getattr(d, "cod_collected", False) else "COD - Pending"
            else:
                raw_ps = (getattr(order, "payment_status", None) or "").strip() if order else ""
                payment_status = raw_ps.replace("_", " ").title() if raw_ps else ""

            remark_parts: list[str] = []
            for candidate in (
                getattr(d, "failure_reason", None),
                getattr(order, "notes", None) if order else None,
                latest_tracking_remark,
            ):
                clean_rem = str(candidate).strip() if candidate is not None else ""
                if clean_rem and clean_rem not in remark_parts:
                    remark_parts.append(clean_rem)

            records.append({
                "delivery_id": d.id,
                "order_id": d.order_id,
                "order_number": (order.order_number.strip() if (order and order.order_number) else ""),
                "store_name": (store.name.strip() if (store and store.name) else ""),
                "customer_name": (customer.name.strip() if (customer and customer.name) else ""),
                "customer_phone": (customer.phone.strip() if (customer and customer.phone) else ""),
                "delivery_address": (order.delivery_address.strip() if (order and order.delivery_address) else ""),
                "delivery_person": (d.delivery_person.strip() if d.delivery_person else ""),
                "partner_name": (partner.name.strip() if (partner and partner.name) else ""),
                "delivery_method": (method.name.strip() if (method and method.name) else ""),
                "zone_name": (zone.name.strip() if (zone and zone.name) else ""),
                "tracking_number": (d.tracking_number.strip() if d.tracking_number else ""),
                "status": (d.status.strip() if d.status else ""),
                "assigned_at": assigned_at,
                "pickup_at": pickup_at,
                "delivered_at": d.delivered_at,
                "created_at": d.created_at,
                "delivery_charges": charges_val,
                "payment_status": payment_status,
                "cod_amount": cod_val,
                "is_cod": bool(getattr(d, "is_cod", False)),
                "remarks": " | ".join(remark_parts),
            })

        return records

    @staticmethod
    def _build_export_table(
        deliveries: list[Delivery],
        empty_placeholder: str = "",
        tracking_by_order: Optional[dict[int, list[Any]]] = None,
    ) -> tuple[list[str], list[list[Any]]]:
        """Builds unified headers and tabular rows for Excel and CSV delivery exports."""
        headers = [
            "Delivery ID",
            "Order ID",
            "Order Number",
            "Store Name",
            "Customer Name",
            "Customer Phone",
            "Delivery Address",
            "Delivery Person",
            "Courier Partner",
            "Delivery Method",
            "Delivery Zone",
            "Tracking Number",
            "Delivery Status",
            "Assigned Date",
            "Pickup Date",
            "Delivered Date",
            "Created Date",
            "Delivery Charges (INR)",
            "Payment Status",
            "COD Amount (INR)",
            "Remarks",
        ]
        records = DeliveryService._build_delivery_export_records(
            deliveries,
            tracking_by_order=tracking_by_order,
        )
        rows: list[list[Any]] = []
        for rec in records:
            rows.append([
                rec["delivery_id"],
                rec["order_id"] if rec["order_id"] is not None else empty_placeholder,
                rec["order_number"] or empty_placeholder,
                rec["store_name"] or empty_placeholder,
                rec["customer_name"] or empty_placeholder,
                rec["customer_phone"] or empty_placeholder,
                rec["delivery_address"] or empty_placeholder,
                rec["delivery_person"] or empty_placeholder,
                rec["partner_name"] or empty_placeholder,
                rec["delivery_method"] or empty_placeholder,
                rec["zone_name"] or empty_placeholder,
                rec["tracking_number"] or empty_placeholder,
                rec["status"] or empty_placeholder,
                rec["assigned_at"].strftime("%Y-%m-%d %H:%M:%S") if rec["assigned_at"] else empty_placeholder,
                rec["pickup_at"].strftime("%Y-%m-%d %H:%M:%S") if rec["pickup_at"] else empty_placeholder,
                rec["delivered_at"].strftime("%Y-%m-%d %H:%M:%S") if rec["delivered_at"] else empty_placeholder,
                rec["created_at"].strftime("%Y-%m-%d %H:%M:%S") if rec["created_at"] else empty_placeholder,
                f"{rec['delivery_charges']:.2f}" if rec["delivery_charges"] is not None else empty_placeholder,
                rec["payment_status"] or empty_placeholder,
                f"{rec['cod_amount']:.2f}" if rec["cod_amount"] is not None else empty_placeholder,
                rec["remarks"] or empty_placeholder,
            ])
        return headers, rows

    @staticmethod
    def _build_delivery_csv_bytes(
        headers: list[str],
        rows: list[list[Any]],
        *,
        store_context: dict[str, Any],
        generated_at_str: str,
        date_filter_str: str,
        status_filter_str: str,
        total_records: int,
    ) -> bytes:
        """Build structured UTF-8 BOM CSV with clean title, metadata rows, headings, and formula sanitization."""
        buf = StringIO()
        writer = csv.writer(buf)

        writer.writerow(["DELIVERY MANAGEMENT REPORT"])
        writer.writerow(["Business Name", sanitize_csv_cell(store_context.get("business_name") or "N/A")])
        writer.writerow(["Store", sanitize_csv_cell(store_context.get("store_label") or "All Stores")])
        if not store_context.get("is_multi_store"):
            if store_context.get("address"):
                writer.writerow(["Store Address", sanitize_csv_cell(store_context["address"])])
            if store_context.get("phone"):
                writer.writerow(["Store Phone", sanitize_csv_cell(store_context["phone"])])
            if store_context.get("email"):
                writer.writerow(["Store Email", sanitize_csv_cell(store_context["email"])])
            if store_context.get("gstin"):
                writer.writerow(["Store GSTIN", sanitize_csv_cell(store_context["gstin"])])
        writer.writerow(["Generated At", generated_at_str])
        writer.writerow(["Date Filter", date_filter_str])
        writer.writerow(["Delivery Status Filter", status_filter_str])
        writer.writerow(["Total Records", str(total_records)])
        writer.writerow([])
        writer.writerow([sanitize_csv_cell(h) for h in headers])
        for row in rows:
            writer.writerow([sanitize_csv_cell(cell) for cell in row])

        return buf.getvalue().encode("utf-8-sig")

    def export_deliveries(
        self,
        tenant_id: int,
        status: str | None = None,
        format: str = "excel",
        store_id: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        user=None,
    ) -> tuple[BytesIO, str, str]:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise AppException("date_from cannot be later than date_to", status_code=422)

        if store_id is not None:
            if not isinstance(store_id, int) or store_id <= 0:
                raise AppException("Store ID must be a positive integer", status_code=422)
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot export deliveries for another store",
                not_found_msg=f"Store with ID {store_id} not found for this tenant" if store_id is not None else None,
            )
        elif store_id is not None:
            from app.models.store import Store
            store_exists = (
                self.db.query(Store.id)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store_exists:
                raise NotFoundException(f"Store with ID {store_id} not found for this tenant")

        deliveries = self.repo.get_for_export(
            tenant_id,
            status=status,
            store_id=store_id,
            date_from=date_from,
            date_to=date_to,
        )
        order_ids = [d.order_id for d in deliveries if d.order_id is not None]
        tracking_by_order = self.repo.get_order_tracking_for_orders(order_ids)

        store_context = self._resolve_real_export_context(
            tenant_id=tenant_id,
            store_id=store_id,
            deliveries=deliveries,
        )
        branding = store_context["branding"]

        generated_at_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        status_filter_str = status.replace("_", " ").title() if status else "All"
        if date_from and date_to:
            date_filter_str = f"{date_from.strftime('%Y-%m-%d %H:%M:%S')} to {date_to.strftime('%Y-%m-%d %H:%M:%S')}"
        elif date_from:
            date_filter_str = f"From {date_from.strftime('%Y-%m-%d %H:%M:%S')}"
        elif date_to:
            date_filter_str = f"Up to {date_to.strftime('%Y-%m-%d %H:%M:%S')}"
        else:
            date_filter_str = "All Dates"

        export_meta = {
            "Status Filter": status_filter_str,
            "Date Filter": date_filter_str,
            "Store": store_context["store_label"],
            "Store ID": str(store_id) if store_id is not None else "All Stores",
            "Total Records": str(len(deliveries)),
            "Exported At": generated_at_str,
        }

        if format == "excel":
            headers, rows = self._build_export_table(
                deliveries,
                empty_placeholder="",
                tracking_by_order=tracking_by_order,
            )
            output = ExcelExportService().export_to_stream(
                sheet_title="Deliveries",
                headers=headers,
                rows=rows,
                report_type="deliveries_export",
                branding=branding,
                metadata=export_meta,
            )
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "deliveries.xlsx",
            )

        elif format == "csv":
            headers, rows = self._build_export_table(
                deliveries,
                empty_placeholder="",
                tracking_by_order=tracking_by_order,
            )
            csv_bytes = self._build_delivery_csv_bytes(
                headers=headers,
                rows=rows,
                store_context=store_context,
                generated_at_str=generated_at_str,
                date_filter_str=date_filter_str,
                status_filter_str=status_filter_str,
                total_records=len(deliveries),
            )
            bytes_output = BytesIO(csv_bytes)
            bytes_output.seek(0)
            return (
                bytes_output,
                "text/csv; charset=utf-8",
                "deliveries.csv",
            )

        elif format == "pdf":
            from app.services.document_renderer_service import DocumentRenderer

            records = self._build_delivery_export_records(
                deliveries,
                tracking_by_order=tracking_by_order,
            )
            st_counts = {
                k: sum(1 for d in deliveries if (d.status or "").strip().lower() == k)
                for k in ("pending", "assigned", "out_for_delivery", "delivered", "cancelled")
            }
            in_prog_cnt = st_counts["assigned"] + st_counts["out_for_delivery"]
            kpis = [
                {"label": "Total Deliveries", "value": len(deliveries), "tint": "blue"},
                {"label": "Delivered", "value": st_counts["delivered"], "tint": "green"},
                {"label": "Pending / In Transit", "value": st_counts["pending"] + in_prog_cnt, "tint": "orange"},
                {"label": "Cancelled", "value": st_counts["cancelled"], "tint": "purple"},
            ]

            pdf_payload = {
                "report_title": "Delivery Management Report",
                "subtitle": "Order Fulfillment, Dispatch & Delivery Tracking Summary",
                "generated_at": generated_at_str,
                "status_filter": status_filter_str,
                "date_filter": date_filter_str,
                "total_records": len(deliveries),
                "store_context": store_context,
                "store_breakdown": store_context["store_breakdown"],
                "kpis": kpis,
                "records": records,
            }
            pdf_bytes = DocumentRenderer().render_delivery_report_pdf(pdf_payload)
            bytes_output = BytesIO(pdf_bytes)
            bytes_output.seek(0)
            return (
                bytes_output,
                "application/pdf",
                "deliveries.pdf",
            )

        raise AppException(f"Unsupported format: '{format}'", status_code=422)

    def _enforce_config_store_scope(
        self,
        record_store_id: Optional[int],
        *,
        user: Optional[Any],
        store_id: Optional[int],
        not_found_msg: str,
        cross_store_msg: str,
    ) -> None:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg=cross_store_msg,
            )
            if user is not None
            else store_id
        )
        if effective_store_id is not None and record_store_id is not None and record_store_id != effective_store_id:
            if user is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    record_store_id,
                    active_store_id=store_id,
                    cross_store_msg=cross_store_msg,
                    not_found_msg=not_found_msg,
                )
            else:
                raise NotFoundException(not_found_msg)

    def _resolve_config_write_store_id(
        self,
        user: Optional[Any],
        requested_store_id: Optional[int],
        *,
        cross_store_msg: str,
    ) -> Optional[int]:
        if user is not None:
            return resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg=cross_store_msg,
            )
        return requested_store_id

    def list_methods(
        self,
        tenant_id: int,
        is_active: bool | None = None,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> list[DeliveryMethod]:
        if is_active is not None and not isinstance(is_active, bool):
            raise AppException("is_active filter must be a boolean or None", status_code=422)
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view delivery methods for another store",
            )
            if user is not None
            else store_id
        )
        return self.repo.list_methods(tenant_id, is_active=is_active, store_id=effective_store_id)

    def get_method(
        self,
        tenant_id: int,
        method_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryMethod:
        if not isinstance(method_id, int) or method_id <= 0:
            raise AppException(
                "Delivery method ID must be a positive integer",
                status_code=422,
            )

        method = self.repo.get_method_by_id(method_id, tenant_id)
        if not method:
            raise NotFoundException("Delivery method not found")

        self._enforce_config_store_scope(
            method.store_id,
            user=user,
            store_id=store_id,
            not_found_msg="Delivery method not found",
            cross_store_msg="Access denied: delivery method belongs to another store",
        )
        return method

    def create_method(
        self,
        tenant_id: int,
        data: DeliveryMethodCreate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryMethod:
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        effective_store_id = self._resolve_config_write_store_id(
            user,
            requested_store_id,
            cross_store_msg="Access denied: cannot create delivery method for another store",
        )
        existing = self.repo.get_method_by_code(data.code, tenant_id)
        if existing:
            raise ConflictException(
                f"Delivery method with code '{data.code}' already exists"
            )

        method = DeliveryMethod(
            tenant_id=tenant_id,
            store_id=effective_store_id,
            name=data.name,
            code=data.code,
            description=data.description,
            cost=data.cost,
            estimated_days=data.estimated_days,
            is_active=data.is_active,
        )
        return self.repo.create_method(method)

    def update_method(
        self,
        tenant_id: int,
        method_id: int,
        data: DeliveryMethodUpdate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryMethod:
        method = self.get_method(tenant_id, method_id, store_id=store_id, user=user)

        if "store_id" in getattr(data, "model_fields_set", set()):
            method.store_id = self._resolve_config_write_store_id(
                user,
                data.store_id,
                cross_store_msg="Access denied: cannot assign delivery method to another store",
            ) if data.store_id is not None else None

        if data.code is not None and data.code != method.code:
            existing = self.repo.get_method_by_code(data.code, tenant_id)
            if existing and existing.id != method.id:
                raise ConflictException(
                    f"Delivery method with code '{data.code}' already exists"
                )
            method.code = data.code

        if data.name is not None:
            method.name = data.name

        if data.description is not None:
            method.description = data.description

        if data.cost is not None:
            method.cost = data.cost

        if data.estimated_days is not None:
            method.estimated_days = data.estimated_days

        if data.is_active is not None:
            method.is_active = data.is_active

        return self.repo.update_method(method)

    def delete_method(
        self,
        tenant_id: int,
        method_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> None:
        method = self.get_method(tenant_id, method_id, store_id=store_id, user=user)
        self.repo.delete_method(method)

    def list_zones(
        self,
        tenant_id: int,
        is_active: bool | None = None,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> list[DeliveryZone]:
        if is_active is not None and not isinstance(is_active, bool):
            raise AppException("is_active filter must be a boolean or None", status_code=422)
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view delivery zones for another store",
            )
            if user is not None
            else store_id
        )
        return self.repo.list_zones(tenant_id, is_active=is_active, store_id=effective_store_id)

    def get_zone(
        self,
        tenant_id: int,
        zone_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryZone:
        if not isinstance(zone_id, int) or zone_id <= 0:
            raise AppException(
                "Delivery zone ID must be a positive integer",
                status_code=422,
            )

        zone = self.repo.get_zone_by_id(zone_id, tenant_id)
        if not zone:
            raise NotFoundException("Delivery zone not found")

        self._enforce_config_store_scope(
            zone.store_id,
            user=user,
            store_id=store_id,
            not_found_msg="Delivery zone not found",
            cross_store_msg="Access denied: delivery zone belongs to another store",
        )
        return zone

    def create_zone(
        self,
        tenant_id: int,
        data: DeliveryZoneCreate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryZone:
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        effective_store_id = self._resolve_config_write_store_id(
            user,
            requested_store_id,
            cross_store_msg="Access denied: cannot create delivery zone for another store",
        )
        existing = self.repo.get_zone_by_code(data.code, tenant_id)
        if existing:
            raise ConflictException(
                f"Delivery zone with code '{data.code}' already exists"
            )

        zone = DeliveryZone(
            tenant_id=tenant_id,
            store_id=effective_store_id,
            name=data.name,
            code=data.code,
            description=data.description,
            city=data.city,
            state=data.state,
            pincodes=data.pincodes,
            is_active=data.is_active,
        )
        return self.repo.create_zone(zone)

    def update_zone(
        self,
        tenant_id: int,
        zone_id: int,
        data: DeliveryZoneUpdate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryZone:
        zone = self.get_zone(tenant_id, zone_id, store_id=store_id, user=user)

        if "store_id" in getattr(data, "model_fields_set", set()):
            zone.store_id = self._resolve_config_write_store_id(
                user,
                data.store_id,
                cross_store_msg="Access denied: cannot assign delivery zone to another store",
            ) if data.store_id is not None else None

        if data.code is not None and data.code != zone.code:
            existing = self.repo.get_zone_by_code(data.code, tenant_id)
            if existing and existing.id != zone.id:
                raise ConflictException(
                    f"Delivery zone with code '{data.code}' already exists"
                )
            zone.code = data.code
        effective_state = data.state if data.state is not None else zone.state
        effective_pincodes = data.pincodes if data.pincodes is not None else zone.pincodes
        effective_city = data.city if data.city is not None else zone.city

        from app.utils.validators import validate_zone_pincodes_match_state, MAJOR_INDIAN_CITIES_STATE_MAP
        if (effective_state or effective_city) and effective_pincodes:
            try:
                validate_zone_pincodes_match_state(effective_pincodes, state=effective_state, city=effective_city)
            except ValueError as e:
                raise AppException(str(e), status_code=422)

        if effective_city and effective_state:
            c_low = effective_city.strip().lower()
            s_low = effective_state.strip().lower()
            if c_low in MAJOR_INDIAN_CITIES_STATE_MAP:
                exp_st = MAJOR_INDIAN_CITIES_STATE_MAP[c_low]
                if exp_st.lower() != s_low:
                    raise AppException(
                        f"City '{effective_city}' belongs to state '{exp_st}', not '{effective_state}'",
                        status_code=422,
                    )

        if data.name is not None:
            zone.name = data.name

        if data.description is not None:
            zone.description = data.description

        if data.city is not None:
            zone.city = data.city

        if data.state is not None:
            zone.state = data.state

        if data.pincodes is not None:
            zone.pincodes = data.pincodes

        if data.is_active is not None:
            zone.is_active = data.is_active

        return self.repo.update_zone(zone)

    def delete_zone(
        self,
        tenant_id: int,
        zone_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> None:
        zone = self.get_zone(tenant_id, zone_id, store_id=store_id, user=user)
        self.repo.delete_zone(zone)

    def list_partners(
        self,
        tenant_id: int,
        is_active: bool | None = None,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> list[DeliveryPartner]:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view delivery partners for another store",
            )
            if user is not None
            else store_id
        )
        return self.repo.list_partners(tenant_id, is_active=is_active, store_id=effective_store_id)

    def get_partner(
        self,
        tenant_id: int,
        partner_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryPartner:
        if not isinstance(partner_id, int) or partner_id <= 0:
            raise AppException(
                "Delivery partner ID must be a positive integer",
                status_code=422,
            )

        partner = self.repo.get_partner_by_id(partner_id, tenant_id)
        if not partner:
            raise NotFoundException("Delivery partner not found")

        self._enforce_config_store_scope(
            partner.store_id,
            user=user,
            store_id=store_id,
            not_found_msg="Delivery partner not found",
            cross_store_msg="Access denied: delivery partner belongs to another store",
        )
        return partner

    def create_partner(
        self,
        tenant_id: int,
        data: DeliveryPartnerCreate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryPartner:
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        effective_store_id = self._resolve_config_write_store_id(
            user,
            requested_store_id,
            cross_store_msg="Access denied: cannot create delivery partner for another store",
        )
        existing = self.repo.get_partner_by_code(data.code, tenant_id)
        if existing:
            raise ConflictException(
                f"Delivery partner with code '{data.code}' already exists"
            )

        partner = DeliveryPartner(
            tenant_id=tenant_id,
            store_id=effective_store_id,
            name=data.name,
            code=data.code,
            description=data.description,
            contact_email=data.contact_email,
            contact_phone=data.contact_phone,
            api_key=data.api_key,
            api_secret=data.api_secret,
            tracking_url_template=data.tracking_url_template,
            is_active=data.is_active,
        )
        return self.repo.create_partner(partner)

    def update_partner(
        self,
        tenant_id: int,
        partner_id: int,
        data: DeliveryPartnerUpdate,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> DeliveryPartner:
        partner = self.get_partner(tenant_id, partner_id, store_id=store_id, user=user)

        if "store_id" in getattr(data, "model_fields_set", set()):
            partner.store_id = self._resolve_config_write_store_id(
                user,
                data.store_id,
                cross_store_msg="Access denied: cannot assign delivery partner to another store",
            ) if data.store_id is not None else None

        if data.code is not None and data.code != partner.code:
            existing = self.repo.get_partner_by_code(data.code, tenant_id)
            if existing and existing.id != partner.id:
                raise ConflictException(
                    f"Delivery partner with code '{data.code}' already exists"
                )
            partner.code = data.code

        if data.name is not None:
            partner.name = data.name

        if data.description is not None:
            partner.description = data.description

        if data.contact_email is not None:
            partner.contact_email = data.contact_email

        if data.contact_phone is not None:
            partner.contact_phone = data.contact_phone

        if data.api_key is not None:
            partner.api_key = data.api_key

        if data.api_secret is not None:
            partner.api_secret = data.api_secret

        if data.tracking_url_template is not None:
            partner.tracking_url_template = data.tracking_url_template

        if data.is_active is not None:
            partner.is_active = data.is_active

        return self.repo.update_partner(partner)

    def delete_partner(
        self,
        tenant_id: int,
        partner_id: int,
        store_id: int | None = None,
        user: Optional[Any] = None,
    ) -> None:
        partner = self.get_partner(tenant_id, partner_id, store_id=store_id, user=user)
        self.repo.delete_partner(partner)

    def check_serviceability(
        self,
        tenant_id: int,
        pincode: str,
    ) -> ServiceabilityData:
        if not isinstance(pincode, str):
            raise AppException("Pincode must be a string", status_code=422)
        p = pincode.strip()
        if not p.isdigit() or len(p) != 6 or not (100000 <= int(p) <= 999999):
            raise AppException(
                f"Invalid pincode: '{pincode}'. Pincode must contain exactly 6 numeric digits (100000-999999)",
                status_code=422,
            )

        active_zone = self.repo.find_active_zone_by_pincode(tenant_id, p)
        if active_zone:
            return ServiceabilityData(
                pincode=p,
                is_serviceable=True,
                zone_id=active_zone.id,
                zone_name=active_zone.name,
                zone_code=active_zone.code,
                city=active_zone.city,
                state=active_zone.state,
            )

        return ServiceabilityData(
            pincode=p,
            is_serviceable=False,
            zone_id=None,
            zone_name=None,
            zone_code=None,
            city=None,
            state=None,
        )

    def upload_serviceability(
        self,
        tenant_id: int,
        filename: str,
        contents: bytes,
    ) -> ServiceabilityUploadData:
        filename_clean = (filename or "").strip().lower()
        if not (filename_clean.endswith(".csv") or filename_clean.endswith(".xlsx")):
            raise AppException(
                "Unsupported file format. Only CSV (.csv) and Excel (.xlsx) files are supported",
                status_code=422,
            )

        if not contents or len(contents) == 0:
            raise AppException("Uploaded file is empty", status_code=422)

        raw_rows: list[dict[str, Any]] = []

        if filename_clean.endswith(".csv"):
            try:
                text = contents.decode("utf-8-sig")
            except UnicodeDecodeError:
                try:
                    text = contents.decode("latin-1")
                except Exception:
                    raise AppException("Malformed or unreadable CSV file", status_code=422)

            reader = csv.DictReader(StringIO(text))
            if not reader.fieldnames:
                raise AppException("Uploaded CSV file has no header row", status_code=422)

            field_map = {name.strip().lower(): name for name in reader.fieldnames if name}
            if "pincode" not in field_map or "zone_code" not in field_map:
                raise AppException(
                    "CSV file is missing required columns. Both 'zone_code' and 'pincode' columns are required",
                    status_code=422,
                )

            for row in reader:
                if not any(v.strip() for v in row.values() if isinstance(v, str)):
                    continue
                raw_rows.append({
                    "zone_code": row.get(field_map["zone_code"]),
                    "pincode": row.get(field_map["pincode"]),
                })
        else:
            try:
                wb = load_workbook(filename=BytesIO(contents), data_only=True)
                ws = wb.active
            except Exception:
                raise AppException("Malformed or corrupted Excel file", status_code=422)

            rows_iter = ws.iter_rows(values_only=True)
            try:
                header_row = next(rows_iter)
            except StopIteration:
                raise AppException("Uploaded Excel file is empty", status_code=422)

            if not header_row:
                raise AppException("Uploaded Excel file has no header row", status_code=422)

            col_map: dict[str, int] = {}
            for idx, col_name in enumerate(header_row):
                if col_name is not None:
                    col_map[str(col_name).strip().lower()] = idx

            if "pincode" not in col_map or "zone_code" not in col_map:
                raise AppException(
                    "Excel file is missing required columns. Both 'zone_code' and 'pincode' columns are required",
                    status_code=422,
                )

            for row in rows_iter:
                if not any(row):
                    continue
                raw_rows.append({
                    "zone_code": row[col_map["zone_code"]],
                    "pincode": row[col_map["pincode"]],
                })

        if not raw_rows:
            raise AppException("Uploaded file contains no data rows", status_code=422)

        all_zones = self.repo.list_zones(tenant_id)
        zones_by_code: dict[str, DeliveryZone] = {
            z.code.strip().upper(): z for z in all_zones
        }

        db_pincode_to_zone: dict[str, str] = {}
        for z in all_zones:
            z_code = z.code.strip().upper()
            for p in (z.pincodes or []):
                db_pincode_to_zone[p] = z_code

        file_pincode_to_zone: dict[str, str] = {}
        parsed_items: list[tuple[str, str]] = []

        for row_idx, r in enumerate(raw_rows, start=2):
            raw_zone_code = r.get("zone_code")
            if raw_zone_code is None:
                raise AppException(f"Missing zone_code at row {row_idx}", status_code=422)
            zone_code = str(raw_zone_code).strip().upper()
            if not zone_code:
                raise AppException(f"Empty zone_code at row {row_idx}", status_code=422)

            if zone_code not in zones_by_code:
                raise AppException(
                    f"Delivery zone with code '{zone_code}' does not exist for this tenant (row {row_idx})",
                    status_code=422,
                )

            raw_p = r.get("pincode")
            if raw_p is None:
                raise AppException(f"Missing pincode at row {row_idx}", status_code=422)

            if isinstance(raw_p, float) or isinstance(raw_p, bool):
                raise AppException(
                    f"Invalid pincode '{raw_p}' at row {row_idx}. Pincode must be exactly 6 numeric digits (floats/booleans not allowed)",
                    status_code=422,
                )

            p_str = str(raw_p).strip()
            if not p_str.isdigit() or len(p_str) != 6 or not (100000 <= int(p_str) <= 999999):
                raise AppException(
                    f"Invalid pincode '{raw_p}' at row {row_idx}. Pincode must contain exactly 6 numeric digits (100000-999999)",
                    status_code=422,
                )

            if p_str in file_pincode_to_zone and file_pincode_to_zone[p_str] != zone_code:
                raise ConflictException(
                    f"Pincode '{p_str}' is assigned to multiple zones ('{file_pincode_to_zone[p_str]}' and '{zone_code}') in upload file (row {row_idx})"
                )
            file_pincode_to_zone[p_str] = zone_code

            if p_str in db_pincode_to_zone and db_pincode_to_zone[p_str] != zone_code:
                raise ConflictException(
                    f"Pincode '{p_str}' is already assigned to delivery zone '{db_pincode_to_zone[p_str]}'"
                )

            parsed_items.append((zone_code, p_str))

        zone_pincodes_map: dict[str, list[str]] = {
            z_code: list(z.pincodes or []) for z_code, z in zones_by_code.items()
        }

        total_rows_processed = len(parsed_items)
        pincodes_added = 0
        pincodes_existing = 0
        zones_affected: set[str] = set()

        for zone_code, p_str in parsed_items:
            current_list = zone_pincodes_map[zone_code]
            if p_str in current_list:
                pincodes_existing += 1
            else:
                current_list.append(p_str)
                pincodes_added += 1
                zones_affected.add(zone_code)

        try:
            for zone_code in zones_affected:
                zone = zones_by_code[zone_code]
                zone.pincodes = zone_pincodes_map[zone_code]
                flag_modified(zone, "pincodes")
            self.db.commit()
            for zone_code in zones_affected:
                self.db.refresh(zones_by_code[zone_code])
        except Exception as exc:
            self.db.rollback()
            raise exc

        return ServiceabilityUploadData(
            total_rows_processed=total_rows_processed,
            pincodes_added=pincodes_added,
            pincodes_existing=pincodes_existing,
            zones_updated=sorted(list(zones_affected)),
        )

