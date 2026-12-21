from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from jose import JWTError, jwt
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core import redis_client
from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
)
from app.core.logger import logger
from app.models.coupon import Coupon
from app.models.customer import Customer, CustomerWallet
from app.models.delivery import Delivery
from app.models.delivery_method import DeliveryMethod
from app.models.delivery_zone import DeliveryZone
from app.models.document_setting import DocumentSetting
from app.models.inventory import Inventory
from app.models.invoice import Invoice
from app.models.order import Order, OrderTracking
from app.models.order_item import OrderItem
from app.models.order_return import OrderReturn, OrderReturnItem
from app.models.payment import Payment, PaymentGateway
from app.models.product import Product
from app.schemas._decimal import serialize_quantity_json, to_decimal_quantity
from app.models.role import Role
from app.models.store import Store
from app.models.storefront_setting import StorefrontSetting
from app.models.tenant import Tenant
from app.models.user import User
from app.models.whatsapp import WhatsAppSetting
from app.schemas.customer_support import (
    CustomerInvoiceDownloadResponse,
    CustomerOrderTrackResponse,
    CustomerReturnResponse,
    CustomerSupportQueryResponse,
    FAQItem,
    OrderItemSummary,
    OrderTrackingEventSummary,
    ReturnItemDetail,
    ReturnItemSummary,
    SupportStoreItem,
    SupportStoreListResponse,
)
from app.services.whatsapp_service import normalize_whatsapp_phone
from app.utils.constants import OrderStatus
from app.utils.validators import validate_quantity_for_uom

settings = get_settings()

_ALLOWED_CHAT_INTENTS = {
    "order_tracking",
    "invoice_download",
    "return_request",
    "return_status",
    "faq_store_info",
    "product_inquiry",
    "account_info",
    "human_handoff",
    "greeting",
    "general",
}
_RETURN_ELIGIBLE_STATUSES = {
    OrderStatus.DELIVERED.value,
    OrderStatus.PARTIALLY_RETURNED.value,
    "completed",
}
_MANAGER_ROLE_NAMES = ("manager", "store_manager", "admin", "owner", "crm_support")
_SF_PLACEHOLDER_NAMES = {"RetailOS Shop"}
_SF_PLACEHOLDER_ADDRS = {"123 MG Road, Bangalore, KA 560001"}
_SF_PLACEHOLDER_PHONES = {"+91 98765 43210"}
_SF_PLACEHOLDER_EMAILS = {"support@retailos-shop.in"}
_MEM_SESSION_STORE: Dict[str, Dict[str, Any]] = {}
_SESSION_TTL_SECONDS = 7200
_PDF_TOKEN_EXPIRE_MINUTES = 30
_PRODUCT_STOPWORDS = {
    "price", "stock", "available", "rate", "cost", "check", "is", "are", "the", "for",
    "in", "store", "have", "do", "you", "sell", "what", "of", "please", "tell", "me",
    "किंमत", "भाव", "स्टॉक", "आहे", "का", "मिळेल", "मिळते", "उपलब्ध", "काय", "मला", "सांगा",
    "कीमत", "दाम", "है", "क्या", "मिलेगा", "उपलब्धता", "बताएं", "बताओ",
}


def _to_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


class CustomerSupportService:
    def __init__(
        self,
        db: Session,
        tenant_id: Optional[int] = None,
        store_id: Optional[int] = None,
    ):
        self.db = db
        self._tenant_explicit = tenant_id is not None
        self._store_explicit = store_id is not None
        self.tenant_id = tenant_id or 1
        self.store_id = store_id

    # --------------------------------------------------------------------------
    # SIGNED PUBLIC INVOICE TOKEN HELPERS
    # --------------------------------------------------------------------------

    @staticmethod
    def create_invoice_pdf_token(
        invoice: Invoice,
        expires_minutes: int = _PDF_TOKEN_EXPIRE_MINUTES,
    ) -> Tuple[str, datetime]:
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=expires_minutes)
        payload = {
            "purpose": "support_invoice_pdf",
            "invoice_id": invoice.id,
            "tenant_id": invoice.tenant_id,
            "order_id": invoice.order_id,
            "exp": expires_at,
        }
        token = jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
        return token, expires_at

    @staticmethod
    def verify_invoice_pdf_token(token: str, invoice_id: int) -> Tuple[int, int]:
        try:
            payload = jwt.decode(
                token,
                settings.SECRET_KEY,
                algorithms=[settings.JWT_ALGORITHM],
            )
        except JWTError:
            raise UnauthorizedException("Invalid or expired invoice download token.")

        if payload.get("purpose") != "support_invoice_pdf":
            raise UnauthorizedException("Invalid invoice download token purpose.")

        token_invoice_id = payload.get("invoice_id")
        token_tenant_id = payload.get("tenant_id")
        if token_invoice_id != invoice_id or not token_tenant_id:
            raise UnauthorizedException("Invoice token does not match requested invoice.")

        return int(token_tenant_id), int(token_invoice_id)

    # --------------------------------------------------------------------------
    # PHONE, TENANT & CUSTOMER-STORE DB RESOLUTION
    # --------------------------------------------------------------------------

    @staticmethod
    def _clean_10_digit_phone(raw_phone: Optional[str]) -> Optional[str]:
        if not raw_phone:
            return None
        digits = re.sub(r"\D", "", raw_phone)
        if len(digits) < 10:
            return None
        return digits[-10:]

    @staticmethod
    def _phone_variants(phone_10: str) -> Tuple[str, str, str]:
        clean_e164 = normalize_whatsapp_phone(phone_10)
        return phone_10, clean_e164, f"+{clean_e164}"

    def _find_tenant_customer_ids_by_phone(
        self, phone_10: str, tenant_id: Optional[int] = None
    ) -> List[int]:
        t_id = tenant_id if tenant_id is not None else self.tenant_id
        p10, p91, pplus = self._phone_variants(phone_10)
        rows = (
            self.db.query(Customer.id)
            .filter(
                Customer.tenant_id == t_id,
                or_(
                    Customer.phone == p10,
                    Customer.phone == p91,
                    Customer.phone == pplus,
                ),
            )
            .all()
        )
        return [r[0] for r in rows]

    def _find_assigned_user_store(
        self, phone_10: str, tenant_id: Optional[int] = None
    ) -> Optional[Tuple[int, int]]:
        """Check if a customer/user with this phone has an explicit store_id assigned in `users`."""
        p10, p91, pplus = self._phone_variants(phone_10)
        q = (
            self.db.query(User)
            .filter(
                User.is_active.is_(True),
                User.is_deleted.is_(False),
                User.store_id.isnot(None),
                or_(
                    User.phone == p10,
                    User.phone == p91,
                    User.phone == pplus,
                ),
            )
        )
        if tenant_id is not None:
            q = q.filter(User.tenant_id == tenant_id)
        user = q.order_by(User.id.asc()).first()
        if user and user.store_id:
            store = (
                self.db.query(Store)
                .filter(Store.id == user.store_id, Store.is_active.is_(True))
                .first()
            )
            if store and (tenant_id is None or store.tenant_id == tenant_id):
                return store.tenant_id, store.id
        return None

    def _find_latest_ordered_store(
        self, phone_10: str, tenant_id: Optional[int] = None
    ) -> Optional[Tuple[int, int]]:
        """Resolve store from the customer's most recent order in `orders`."""
        p10, p91, pplus = self._phone_variants(phone_10)
        q = (
            self.db.query(Order)
            .join(Customer, Customer.id == Order.customer_id)
            .filter(
                Order.store_id.isnot(None),
                or_(
                    Customer.phone == p10,
                    Customer.phone == p91,
                    Customer.phone == pplus,
                ),
            )
        )
        if tenant_id is not None:
            q = q.filter(Order.tenant_id == tenant_id, Customer.tenant_id == tenant_id)
        latest_order = q.order_by(Order.created_at.desc(), Order.id.desc()).first()
        if latest_order and latest_order.store_id:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == latest_order.store_id,
                    Store.tenant_id == latest_order.tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )
            if store:
                return store.tenant_id, store.id
        return None

    def _resolve_customer_store_context(
        self,
        *,
        customer_phone: Optional[str] = None,
        order_number: Optional[str] = None,
        order_id: Optional[int] = None,
        strict_explicit_store: bool = False,
    ) -> Tuple[Optional[Tenant], Optional[Store], Optional[str]]:
        """
        Deterministically resolves Tenant + Store from live DB records:
        1) Explicit order_number (verified by phone if available) -> Order.store_id
        2) Explicit store_id (validated in DB within tenant)
        3) Customer's assigned store (`users.store_id`) matching verified phone
        4) Customer's latest ordered store (`orders.store_id`) matching verified phone
        5) Fallback to tenant's active primary retail store (`stores.is_main DESC`)

        Returns: (tenant, store, resolution_source)
        """
        phone_10 = self._clean_10_digit_phone(customer_phone)
        resolved_source = "tenant_default"

        # 1. Explicit order ID, order number, or invoice number lookup (when supplied with verified phone)
        if phone_10 and (order_id is not None or (order_number and order_number.strip())):
            ord_obj = None
            if order_id is not None:
                q = self.db.query(Order).filter(Order.id == order_id)
                if self._tenant_explicit:
                    q = q.filter(Order.tenant_id == self.tenant_id)
                ord_obj = q.first()
            if not ord_obj and order_number and order_number.strip():
                clean_ref = order_number.strip().upper()
                q = self.db.query(Order).filter(func.upper(Order.order_number) == clean_ref)
                if self._tenant_explicit:
                    q = q.filter(Order.tenant_id == self.tenant_id)
                ord_obj = q.first()
                if not ord_obj and clean_ref.isdigit():
                    q_id = self.db.query(Order).filter(Order.id == int(clean_ref))
                    if self._tenant_explicit:
                        q_id = q_id.filter(Order.tenant_id == self.tenant_id)
                    ord_obj = q_id.first()
                if not ord_obj:
                    inv_q = self.db.query(Invoice).filter(func.upper(Invoice.invoice_number) == clean_ref)
                    if self._tenant_explicit:
                        inv_q = inv_q.filter(Invoice.tenant_id == self.tenant_id)
                    inv_obj = inv_q.first()
                    if inv_obj and inv_obj.order:
                        ord_obj = inv_obj.order
            if ord_obj and ord_obj.customer and self._clean_10_digit_phone(ord_obj.customer.phone) == phone_10:
                if ord_obj.store_id:
                    ord_store = (
                        self.db.query(Store)
                        .filter(
                            Store.id == ord_obj.store_id,
                            Store.tenant_id == ord_obj.tenant_id,
                            Store.is_active.is_(True),
                        )
                        .first()
                    )
                    if ord_store:
                        self.tenant_id = ord_store.tenant_id
                        self.store_id = ord_store.id
                        tenant = self.db.query(Tenant).filter(Tenant.id == self.tenant_id).first()
                        return tenant, ord_store, "order_store"

        # 2. Explicit store_id requested
        if self.store_id:
            q = self.db.query(Store).filter(Store.id == self.store_id, Store.is_active.is_(True))
            if self._tenant_explicit:
                q = q.filter(Store.tenant_id == self.tenant_id)
            store = q.first()
            if store:
                if not self._tenant_explicit:
                    self.tenant_id = store.tenant_id
                tenant = self.db.query(Tenant).filter(Tenant.id == self.tenant_id).first()
                return tenant, store, "selected_store"
            if strict_explicit_store:
                raise NotFoundException(f"Store #{self.store_id} not found.")
            self.store_id = None

        # 3 & 4. Resolve from Customer's DB Store Assignment (`users.store_id`) or Latest Order (`orders.store_id`)
        if phone_10:
            scope_tid = self.tenant_id if self._tenant_explicit else None

            # Check default tenant first if tenant wasn't explicit, then unique DB match
            assigned = self._find_assigned_user_store(phone_10, tenant_id=scope_tid)
            if assigned:
                t_id, s_id = assigned
                self.tenant_id = t_id
                self.store_id = s_id
                store = self.db.query(Store).filter(Store.id == s_id).first()
                tenant = self.db.query(Tenant).filter(Tenant.id == t_id).first()
                return tenant, store, "assigned_user_store"

            ordered = self._find_latest_ordered_store(phone_10, tenant_id=scope_tid)
            if ordered:
                t_id, s_id = ordered
                self.tenant_id = t_id
                self.store_id = s_id
                store = self.db.query(Store).filter(Store.id == s_id).first()
                tenant = self.db.query(Tenant).filter(Tenant.id == t_id).first()
                return tenant, store, "customer_order_store"

        # 5. Tenant default active retail store
        tenant = self.db.query(Tenant).filter(Tenant.id == self.tenant_id).first()
        store = (
            self.db.query(Store)
            .filter(
                Store.tenant_id == self.tenant_id,
                Store.is_active.is_(True),
                Store.is_warehouse.is_(False),
            )
            .order_by(Store.is_main.desc(), Store.id.asc())
            .first()
        )
        if not store:
            store = (
                self.db.query(Store)
                .filter(Store.tenant_id == self.tenant_id, Store.is_active.is_(True))
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
        if store:
            self.store_id = store.id
            resolved_source = "tenant_primary_store"
        return tenant, store, resolved_source

    def _resolve_context(self) -> Tuple[Optional[Tenant], Optional[Store]]:
        tenant, store, _ = self._resolve_customer_store_context()
        return tenant, store

    # --------------------------------------------------------------------------
    # STORE-SCOPED DB CONFIG LOADERS (ZERO HARDCODING)
    # --------------------------------------------------------------------------

    def _get_document_setting(self, store_id: Optional[int]) -> Optional[DocumentSetting]:
        if store_id is not None:
            ds = (
                self.db.query(DocumentSetting)
                .filter(DocumentSetting.tenant_id == self.tenant_id, DocumentSetting.store_id == store_id)
                .first()
            )
            if ds:
                return ds
        return (
            self.db.query(DocumentSetting)
            .filter(DocumentSetting.tenant_id == self.tenant_id, DocumentSetting.store_id.is_(None))
            .first()
        )

    def _get_storefront_setting(self, store_id: Optional[int]) -> Optional[StorefrontSetting]:
        if store_id is not None:
            sf = (
                self.db.query(StorefrontSetting)
                .filter(StorefrontSetting.tenant_id == self.tenant_id, StorefrontSetting.store_id == store_id)
                .first()
            )
            if sf:
                return sf
        return (
            self.db.query(StorefrontSetting)
            .filter(StorefrontSetting.tenant_id == self.tenant_id, StorefrontSetting.store_id.is_(None))
            .first()
        )

    def _get_whatsapp_setting(self, store_id: Optional[int]) -> Optional[WhatsAppSetting]:
        if store_id is not None:
            wa = (
                self.db.query(WhatsAppSetting)
                .filter(WhatsAppSetting.tenant_id == self.tenant_id, WhatsAppSetting.store_id == store_id)
                .first()
            )
            if wa:
                return wa
        return (
            self.db.query(WhatsAppSetting)
            .filter(WhatsAppSetting.tenant_id == self.tenant_id, WhatsAppSetting.store_id.is_(None))
            .first()
        )

    def _get_store_manager(self, store_id: Optional[int]) -> Optional[User]:
        if not store_id:
            return None
        staff = (
            self.db.query(User)
            .join(Role, Role.id == User.role_id)
            .filter(
                User.tenant_id == self.tenant_id,
                User.store_id == store_id,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
                func.lower(Role.name).in_(_MANAGER_ROLE_NAMES),
            )
            .all()
        )
        if not staff:
            return None
        priority = {name: idx for idx, name in enumerate(_MANAGER_ROLE_NAMES)}
        staff.sort(key=lambda u: (priority.get((u.role.name or "").lower(), 99), u.id))
        return staff[0]

    @staticmethod
    def _get_operating_hours_from_db(
        tenant: Optional[Tenant], store_id: Optional[int], lang: str
    ) -> Optional[str]:
        if tenant and isinstance(tenant.settings, dict):
            store_hours = tenant.settings.get("store_hours")
            if isinstance(store_hours, dict) and store_id is not None:
                val = store_hours.get(str(store_id)) or store_hours.get(store_id)
                if val:
                    return str(val)
            val = tenant.settings.get("operating_hours") or tenant.settings.get("business_hours")
            if val:
                return str(val)
        return None

    def _get_return_policy_and_window(
        self,
        tenant: Optional[Tenant],
        store_id: Optional[int],
        doc_setting: Optional[DocumentSetting],
        sf_setting: Optional[StorefrontSetting],
    ) -> Tuple[Optional[str], Optional[int]]:
        window_days: Optional[int] = None
        if tenant and isinstance(tenant.settings, dict):
            per_store = tenant.settings.get("store_return_window_days")
            if isinstance(per_store, dict) and store_id is not None:
                raw_days = per_store.get(str(store_id)) or per_store.get(store_id)
                if raw_days is not None:
                    try:
                        window_days = int(raw_days)
                    except (TypeError, ValueError):
                        pass
            if window_days is None and tenant.settings.get("return_window_days") is not None:
                try:
                    window_days = int(tenant.settings["return_window_days"])
                except (TypeError, ValueError):
                    pass

        policy_text: Optional[str] = None
        if sf_setting and sf_setting.return_policy and sf_setting.return_policy.strip():
            policy_text = sf_setting.return_policy.strip()
        elif doc_setting and doc_setting.terms_and_conditions and doc_setting.terms_and_conditions.strip():
            policy_text = doc_setting.terms_and_conditions.strip()

        if window_days is None and policy_text:
            m = re.search(r"(\d+)\s*(?:day|days|दिवस|दिवसां|दिन)", policy_text, re.IGNORECASE)
            if m:
                window_days = int(m.group(1))

        return policy_text, window_days

    def _get_payment_methods_from_db(
        self,
        store_id: Optional[int],
        wa_setting: Optional[WhatsAppSetting],
    ) -> List[str]:
        methods: List[str] = []
        seen = set()

        def _add(label: str) -> None:
            clean = label.strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                methods.append(clean)

        if wa_setting and wa_setting.upi_vpa:
            payee = f" - {wa_setting.upi_payee_name}" if wa_setting.upi_payee_name else ""
            _add(f"UPI ({wa_setting.upi_vpa}{payee})")

        if wa_setting and wa_setting.ai_khata_reminders_enabled:
            _add("Store Credit / Khata")

        gateways = (
            self.db.query(PaymentGateway)
            .filter(PaymentGateway.tenant_id == self.tenant_id, PaymentGateway.is_active.is_(True))
            .order_by(PaymentGateway.id.asc())
            .all()
        )
        for gw in gateways:
            _add(f"{gw.name} ({gw.provider})")

        # Payment methods actually recorded on orders for this store (or tenant if branch has none yet)
        pm_q = (
            self.db.query(Payment.payment_method)
            .join(Order, Order.id == Payment.order_id)
            .filter(Payment.tenant_id == self.tenant_id)
        )
        if store_id is not None:
            store_methods = pm_q.filter(Order.store_id == store_id).distinct().all()
            if not store_methods:
                store_methods = pm_q.distinct().all()
        else:
            store_methods = pm_q.distinct().all()

        label_map = {
            "upi": "UPI",
            "cash": "Cash",
            "card": "Card",
            "wallet": "Store Wallet",
            "qr": "UPI QR",
        }
        for (raw_pm,) in store_methods:
            if raw_pm:
                _add(label_map.get(raw_pm.lower(), raw_pm.upper()))

        return methods

    def _get_store_profile(
        self,
        tenant: Optional[Tenant],
        store: Optional[Store],
        lang: str = "mr",
    ) -> Dict[str, Any]:
        store_id = store.id if store else self.store_id
        doc_setting = self._get_document_setting(store_id)
        sf_setting = self._get_storefront_setting(store_id)
        wa_setting = self._get_whatsapp_setting(store_id)
        manager = self._get_store_manager(store_id)

        # Store Name: DocumentSetting -> Store -> non-placeholder StorefrontSetting -> Tenant
        store_name = None
        if doc_setting and doc_setting.business_name:
            store_name = doc_setting.business_name
        elif store and store.name:
            store_name = store.name
        elif sf_setting and sf_setting.store_name and sf_setting.store_name not in _SF_PLACEHOLDER_NAMES:
            store_name = sf_setting.store_name
        elif tenant and tenant.name:
            store_name = tenant.name

        # Address: Store address fields -> DocumentSetting -> Tenant.settings -> non-placeholder StorefrontSetting
        addr_components = (
            [part for part in [store.address, store.city, store.state, store.pincode] if part]
            if store
            else []
        )
        address = ", ".join(addr_components) if addr_components else None
        if not address and doc_setting and doc_setting.address:
            address = doc_setting.address
        if not address and tenant and isinstance(tenant.settings, dict) and tenant.settings.get("address"):
            address = str(tenant.settings["address"])
        if not address and sf_setting and sf_setting.address and sf_setting.address not in _SF_PLACEHOLDER_ADDRS:
            address = sf_setting.address

        # Phone: Store.phone -> DocumentSetting.phone -> Manager phone -> non-placeholder StorefrontSetting -> Tenant.phone
        phone = None
        if store and store.phone:
            phone = store.phone
        elif doc_setting and doc_setting.phone:
            phone = doc_setting.phone
        elif manager and manager.phone:
            phone = manager.phone
        elif sf_setting and sf_setting.contact_phone and sf_setting.contact_phone not in _SF_PLACEHOLDER_PHONES:
            phone = sf_setting.contact_phone
        elif tenant and tenant.phone:
            phone = tenant.phone

        # Email: Store.email -> DocumentSetting.email -> Manager email -> non-placeholder StorefrontSetting -> Tenant.email
        email = None
        if store and store.email:
            email = store.email
        elif doc_setting and doc_setting.email:
            email = doc_setting.email
        elif manager and manager.email:
            email = manager.email
        elif sf_setting and sf_setting.contact_email and sf_setting.contact_email not in _SF_PLACEHOLDER_EMAILS:
            email = sf_setting.contact_email
        elif tenant and tenant.email:
            email = tenant.email

        # WhatsApp number
        wa_phone = None
        if store and store.phone:
            wa_phone = store.phone
        elif (
            sf_setting
            and sf_setting.whatsapp_number
            and sf_setting.whatsapp_number not in _SF_PLACEHOLDER_PHONES
        ):
            wa_phone = sf_setting.whatsapp_number
        elif phone:
            wa_phone = phone

        operating_hours = self._get_operating_hours_from_db(tenant, store_id, lang)
        payment_methods_list = self._get_payment_methods_from_db(store_id, wa_setting)
        return_policy_db, return_window_days = self._get_return_policy_and_window(
            tenant, store_id, doc_setting, sf_setting
        )

        # Delivery methods & zones
        del_methods = (
            self.db.query(DeliveryMethod)
            .filter(DeliveryMethod.tenant_id == self.tenant_id, DeliveryMethod.is_active.is_(True))
            .order_by(DeliveryMethod.id.asc())
            .all()
        )
        all_zones = (
            self.db.query(DeliveryZone)
            .filter(DeliveryZone.tenant_id == self.tenant_id, DeliveryZone.is_active.is_(True))
            .order_by(DeliveryZone.id.asc())
            .all()
        )
        store_city = (store.city or "").strip().lower() if store else ""
        matching_zones = (
            [z for z in all_zones if (z.city or "").strip().lower() == store_city]
            if store_city
            else all_zones
        )
        if not matching_zones:
            matching_zones = all_zones

        return {
            "store_id": store.id if store else None,
            "tenant_id": self.tenant_id,
            "store_name": store_name,
            "address": address,
            "city": store.city if store else None,
            "state": store.state if store else None,
            "pincode": store.pincode if store else None,
            "phone": phone,
            "email": email,
            "wa_phone": wa_phone,
            "wa_setting": wa_setting,
            "sf_setting": sf_setting,
            "doc_setting": doc_setting,
            "manager": manager,
            "operating_hours": operating_hours,
            "payment_methods_list": payment_methods_list,
            "return_policy": return_policy_db,
            "return_window_days": return_window_days,
            "delivery_methods": del_methods,
            "delivery_zones": matching_zones,
            "all_delivery_zones": all_zones,
        }

    # --------------------------------------------------------------------------
    # SESSION & VERIFICATION HELPERS
    # --------------------------------------------------------------------------

    def _session_key(self, session_id: str) -> str:
        tenant_scope = self.tenant_id if self._tenant_explicit else "auto"
        return f"support_session:{tenant_scope}:{session_id}"

    def _load_session(self, session_id: Optional[str]) -> Tuple[str, Dict[str, Any]]:
        sid = (session_id or "").strip() or f"sup_{uuid.uuid4().hex}"
        key = self._session_key(sid)
        state: Dict[str, Any] = {}
        try:
            raw = redis_client.get_redis().get(key)
            if raw:
                state = json.loads(raw)
        except Exception:
            pass
        if not state:
            state = dict(_MEM_SESSION_STORE.get(key, {}))
        # Prevent cross-tenant session reuse if tenant_id was bound in session state
        bound_tid = state.get("tenant_id")
        if bound_tid is not None and self._tenant_explicit and int(bound_tid) != int(self.tenant_id):
            return f"sup_{uuid.uuid4().hex}", {}
        return sid, state

    def _save_session(self, session_id: str, state: Dict[str, Any]) -> None:
        key = self._session_key(session_id)
        _MEM_SESSION_STORE[key] = dict(state)
        try:
            redis_client.get_redis().setex(key, _SESSION_TTL_SECONDS, json.dumps(state))
        except Exception:
            pass

    def _verify_customer_phone(
        self,
        order: Order,
        customer_phone: Optional[str],
        *,
        mismatch_as_bad_request: bool = False,
    ) -> str:
        supplied_10 = self._clean_10_digit_phone(customer_phone)
        if not supplied_10:
            raise ForbiddenException(
                "Registered 10-digit customer phone number is required for verification."
            )

        customer = order.customer
        if not customer or not (customer.phone or "").strip():
            msg = "This order does not have a registered customer phone number for self-service verification."
            if mismatch_as_bad_request:
                raise BadRequestException(msg)
            raise ForbiddenException(msg)

        record_10 = self._clean_10_digit_phone(customer.phone)
        if not record_10 or record_10 != supplied_10:
            msg = "Phone number does not match the order customer record."
            if mismatch_as_bad_request:
                raise AppException(msg)
            raise ForbiddenException(msg)

        return supplied_10

    def _get_remaining_returnable_map(self, order: Order) -> Dict[int, Decimal]:
        if not order.items:
            return {}
        item_ids = [oi.id for oi in order.items]
        rows = (
            self.db.query(OrderReturnItem.order_item_id, func.coalesce(func.sum(OrderReturnItem.quantity), 0))
            .join(OrderReturn, OrderReturn.id == OrderReturnItem.order_return_id)
            .filter(
                OrderReturnItem.tenant_id == self.tenant_id,
                OrderReturnItem.order_item_id.in_(item_ids),
                OrderReturn.status.in_(["requested", "pending", "approved", "completed"]),
            )
            .group_by(OrderReturnItem.order_item_id)
            .all()
        )
        returned_map = {int(oi_id): Decimal(str(qty or 0)) for oi_id, qty in rows}
        return {
            oi.id: max(Decimal("0"), Decimal(str(oi.quantity or 0)) - returned_map.get(oi.id, Decimal("0")))
            for oi in order.items
        }

    def _build_pdf_urls(
        self, invoice: Invoice, base_url: Optional[str] = None
    ) -> Tuple[str, str, datetime]:
        token, expires_at = self.create_invoice_pdf_token(invoice)
        pdf_path = f"/api/v1/support/invoices/{invoice.id}/pdf?token={token}"
        clean_base = base_url.rstrip("/") if base_url else ""
        download_link = f"{clean_base}{pdf_path}" if clean_base else pdf_path
        return pdf_path, download_link, expires_at

    # --------------------------------------------------------------------------
    # 0. PUBLIC STORES LISTING
    # --------------------------------------------------------------------------

    def list_public_stores(
        self,
        *,
        tenant_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        city: Optional[str] = None,
        include_warehouses: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> SupportStoreListResponse:
        resolved_tenant_id = tenant_id
        preferred_store_id: Optional[int] = None

        phone_10 = self._clean_10_digit_phone(customer_phone)
        if phone_10:
            assigned = self._find_assigned_user_store(phone_10, tenant_id=resolved_tenant_id)
            ordered = self._find_latest_ordered_store(phone_10, tenant_id=resolved_tenant_id)
            match = assigned or ordered
            if match:
                resolved_tenant_id = match[0]
                preferred_store_id = match[1]

        if resolved_tenant_id is None:
            resolved_tenant_id = 1

        q = self.db.query(Store).filter(Store.is_active.is_(True), Store.tenant_id == resolved_tenant_id)
        if not include_warehouses:
            q = q.filter(Store.is_warehouse.is_(False))
        if city and city.strip():
            q = q.filter(func.lower(Store.city) == city.strip().lower())

        total = q.count()
        stores = (
            q.order_by(Store.is_main.desc(), Store.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        if preferred_store_id:
            stores.sort(key=lambda s: (0 if s.id == preferred_store_id else 1, 0 if s.is_main else 1, s.id))

        tenant_cache: Dict[int, Optional[Tenant]] = {}
        items: List[SupportStoreItem] = []
        for s in stores:
            if s.tenant_id not in tenant_cache:
                tenant_cache[s.tenant_id] = self.db.query(Tenant).filter(Tenant.id == s.tenant_id).first()
            t_obj = tenant_cache[s.tenant_id]
            prev_tid = self.tenant_id
            self.tenant_id = s.tenant_id
            mgr = self._get_store_manager(s.id)
            hours = self._get_operating_hours_from_db(t_obj, s.id, "en")
            self.tenant_id = prev_tid

            items.append(
                SupportStoreItem(
                    id=s.id,
                    name=s.name,
                    code=s.code,
                    city=s.city,
                    state=s.state,
                    pincode=s.pincode,
                    address=s.address,
                    phone=s.phone,
                    email=s.email,
                    operating_hours=hours,
                    manager_name=mgr.full_name if mgr else None,
                    tenant_id=s.tenant_id,
                    is_main=s.is_main,
                )
            )
        return SupportStoreListResponse(
            success=True,
            items=items,
            total=total,
            page=page,
            page_size=page_size,
        )

    # --------------------------------------------------------------------------
    # 1. LIVE ORDER TRACKING
    # --------------------------------------------------------------------------

    def track_order(
        self,
        order_number: Optional[str] = None,
        customer_phone: Optional[str] = None,
        base_url: Optional[str] = None,
        lang: str = "mr",
        order_id: Optional[int] = None,
    ) -> CustomerOrderTrackResponse:
        supplied_10 = self._clean_10_digit_phone(customer_phone)
        if not supplied_10:
            raise ForbiddenException(
                "Registered 10-digit customer phone number is required to view order tracking."
            )

        if not self._tenant_explicit:
            self._resolve_customer_store_context(
                customer_phone=supplied_10,
                order_number=order_number,
                order_id=order_id,
            )

        query = self.db.query(Order).filter(Order.tenant_id == self.tenant_id)
        target_order: Optional[Order] = None

        if order_id is not None:
            target_order = query.filter(Order.id == order_id).first()
            if not target_order:
                raise NotFoundException(f"Order ID '{order_id}' not found in our records.")
            self._verify_customer_phone(target_order, supplied_10)
        elif order_number and order_number.strip():
            clean_ord = order_number.strip().upper()
            target_order = query.filter(func.upper(Order.order_number) == clean_ord).first()
            if not target_order and clean_ord.isdigit():
                target_order = query.filter(Order.id == int(clean_ord)).first()
            if not target_order:
                raise NotFoundException(f"Order '{order_number}' not found in our records.")
            self._verify_customer_phone(target_order, supplied_10)
        else:
            cust_ids = self._find_tenant_customer_ids_by_phone(supplied_10)
            if cust_ids:
                target_order = (
                    query.filter(Order.customer_id.in_(cust_ids))
                    .order_by(Order.created_at.desc(), Order.id.desc())
                    .first()
                )
            if not target_order:
                raise NotFoundException(f"No order found for phone '{supplied_10}'.")

        order_store = target_order.store or (
            self.db.query(Store).filter(Store.id == target_order.store_id).first()
            if target_order.store_id
            else None
        )
        tenant = self.db.query(Tenant).filter(Tenant.id == self.tenant_id).first()
        doc_setting = self._get_document_setting(target_order.store_id)
        sf_setting = self._get_storefront_setting(target_order.store_id)
        _, window_days = self._get_return_policy_and_window(
            tenant, target_order.store_id, doc_setting, sf_setting
        )
        effective_window = window_days if window_days is not None else 14

        delivery = self.db.query(Delivery).filter(Delivery.order_id == target_order.id).first()
        delivery_status = delivery.status if delivery else target_order.delivery_status
        partner_name = delivery.partner.name if delivery and delivery.partner else None
        tracking_num = delivery.tracking_number if delivery else None
        delivered_at = delivery.delivered_at if delivery else None
        eta = (
            delivery.estimated_delivery_time.strftime("%d %b %Y, %I:%M %p")
            if delivery and delivery.estimated_delivery_time
            else None
        )

        active_return = (
            self.db.query(OrderReturn)
            .filter(
                OrderReturn.tenant_id == self.tenant_id,
                OrderReturn.order_id == target_order.id,
                OrderReturn.status.in_(["requested", "pending", "approved"]),
            )
            .order_by(OrderReturn.id.desc())
            .first()
        )
        window_anchor = _to_naive_utc(delivered_at or target_order.created_at)
        days_since = (datetime.utcnow() - window_anchor).days
        remaining_map = self._get_remaining_returnable_map(target_order)
        has_returnable_qty = any(qty > 0 for qty in remaining_map.values()) or not target_order.items
        is_delivered = target_order.status.lower() in _RETURN_ELIGIBLE_STATUSES
        is_return_eligible = (
            is_delivered
            and 0 <= days_since <= effective_window
            and active_return is None
            and has_returnable_qty
        )

        invoice = (
            self.db.query(Invoice)
            .filter(Invoice.order_id == target_order.id, Invoice.tenant_id == self.tenant_id)
            .first()
        )
        invoice_pdf_url = None
        if invoice:
            pdf_path, _, _ = self._build_pdf_urls(invoice, base_url=base_url)
            invoice_pdf_url = pdf_path

        items_summary = [
            OrderItemSummary(
                order_item_id=it.id,
                product_id=it.product_id,
                product_name=it.product_name or (it.product.name if it.product else "Item"),
                quantity=Decimal(str(it.quantity or 0)),
                unit_price=float(it.unit_price or 0.0),
                total=float(it.total_amount if it.total_amount is not None else it.total or 0.0),
            )
            for it in target_order.items
        ]

        tracking_rows = (
            self.db.query(OrderTracking)
            .filter(OrderTracking.order_id == target_order.id)
            .order_by(OrderTracking.created_at.asc(), OrderTracking.id.asc())
            .all()
        )
        timeline = [
            OrderTrackingEventSummary(
                status=row.status,
                notes=row.notes,
                timestamp=row.created_at,
            )
            for row in tracking_rows
        ]

        status_desc = self._get_status_description(target_order.status, delivery_status, eta, lang=lang)

        return CustomerOrderTrackResponse(
            order_id=target_order.id,
            order_number=target_order.order_number,
            store_id=order_store.id if order_store else target_order.store_id,
            store_name=order_store.name if order_store else None,
            store_phone=order_store.phone if order_store else None,
            store_city=order_store.city if order_store else None,
            status=target_order.status,
            payment_status=target_order.payment_status,
            payment_method=target_order.payment_method,
            currency="INR",
            subtotal=float(target_order.subtotal or 0.0),
            discount_amount=float(target_order.discount_amount or 0.0),
            tax_amount=float(target_order.tax_amount or 0.0),
            total_amount=float(target_order.total_amount),
            order_date=target_order.created_at,
            items=items_summary,
            delivery_status=delivery_status,
            delivery_partner=partner_name,
            tracking_number=tracking_num,
            estimated_delivery=eta,
            delivered_at=delivered_at,
            invoice_pdf_url=invoice_pdf_url,
            is_return_eligible=is_return_eligible,
            return_window_days=effective_window,
            active_return_number=active_return.return_number if active_return else None,
            timeline=timeline,
            status_description=status_desc,
        )

    # --------------------------------------------------------------------------
    # 2. INVOICE RE-FETCH & SIGNED DOWNLOAD
    # --------------------------------------------------------------------------

    def get_invoice_download(
        self,
        order_or_invoice: str,
        customer_phone: Optional[str] = None,
        base_url: Optional[str] = None,
        order_id: Optional[int] = None,
    ) -> CustomerInvoiceDownloadResponse:
        supplied_10 = self._clean_10_digit_phone(customer_phone)
        if not supplied_10:
            raise ForbiddenException(
                "Registered 10-digit customer phone number is required to download tax invoices."
            )

        if not self._tenant_explicit:
            self._resolve_customer_store_context(
                customer_phone=supplied_10,
                order_number=order_or_invoice,
                order_id=order_id,
            )

        clean_input = order_or_invoice.strip().upper()
        invoice = None
        if order_id is not None:
            invoice = (
                self.db.query(Invoice)
                .filter(Invoice.order_id == order_id, Invoice.tenant_id == self.tenant_id)
                .first()
            )
        if not invoice:
            invoice = (
                self.db.query(Invoice)
                .filter(
                    Invoice.tenant_id == self.tenant_id,
                    func.upper(Invoice.invoice_number) == clean_input,
                )
                .first()
            )

        if not invoice:
            order = (
                self.db.query(Order)
                .filter(
                    Order.tenant_id == self.tenant_id,
                    func.upper(Order.order_number) == clean_input,
                )
                .first()
            )
            if not order and clean_input.isdigit():
                order = (
                    self.db.query(Order)
                    .filter(
                        Order.tenant_id == self.tenant_id,
                        Order.id == int(clean_input),
                    )
                    .first()
                )
            if order:
                invoice = (
                    self.db.query(Invoice)
                    .filter(Invoice.order_id == order.id, Invoice.tenant_id == self.tenant_id)
                    .first()
                )

        if not invoice:
            raise NotFoundException(f"Invoice for '{order_or_invoice}' not found.")

        order = invoice.order
        if not order:
            raise NotFoundException(f"Associated order for invoice '{invoice.invoice_number}' not found.")
        self._verify_customer_phone(order, supplied_10)

        store_obj = invoice.store or order.store
        pdf_path, full_pdf_url, expires_at = self._build_pdf_urls(invoice, base_url=base_url)

        return CustomerInvoiceDownloadResponse(
            invoice_id=invoice.id,
            invoice_number=invoice.invoice_number,
            order_number=order.order_number,
            store_id=store_obj.id if store_obj else (invoice.store_id or order.store_id),
            store_name=store_obj.name if store_obj else None,
            currency="INR",
            subtotal=float(invoice.subtotal or 0.0),
            discount_amount=float(invoice.discount_amount or 0.0),
            tax_amount=float(invoice.tax_amount or 0.0),
            cgst_amount=float(invoice.cgst_amount or 0.0),
            sgst_amount=float(invoice.sgst_amount or 0.0),
            igst_amount=float(invoice.igst_amount or 0.0),
            total_amount=float(invoice.total_amount),
            date=invoice.created_at,
            pdf_url=pdf_path,
            download_link=full_pdf_url,
            expires_at=expires_at,
            status=invoice.status,
        )

    # --------------------------------------------------------------------------
    # 3. SELF-SERVICE RETURN REQUEST INITIATION
    # --------------------------------------------------------------------------

    def initiate_customer_return(
        self,
        order_number: str,
        customer_phone: str,
        reason: str,
        items: Optional[List[ReturnItemDetail]] = None,
        remarks: Optional[str] = None,
        refund_preference: str = "store_credit",
        upi_id: Optional[str] = None,
    ) -> CustomerReturnResponse:
        clean_ord = order_number.strip().upper()
        if not self._tenant_explicit:
            self._resolve_customer_store_context(
                customer_phone=customer_phone,
                order_number=clean_ord,
            )
        order = (
            self.db.query(Order)
            .filter(Order.tenant_id == self.tenant_id, func.upper(Order.order_number) == clean_ord)
            .first()
        )
        if not order:
            raise NotFoundException(f"Order '{order_number}' not found.")

        self._verify_customer_phone(order, customer_phone, mismatch_as_bad_request=True)
        customer = order.customer

        if order.status.lower() not in _RETURN_ELIGIBLE_STATUSES:
            raise BadRequestException(
                f"Order #{order.order_number} cannot be returned while status is '{order.status}'. "
                "Only delivered orders are eligible for return."
            )

        tenant = self.db.query(Tenant).filter(Tenant.id == self.tenant_id).first()
        doc_setting = self._get_document_setting(order.store_id)
        sf_setting = self._get_storefront_setting(order.store_id)
        _, db_window_days = self._get_return_policy_and_window(
            tenant, order.store_id, doc_setting, sf_setting
        )
        effective_window = db_window_days if db_window_days is not None else 14

        delivery = self.db.query(Delivery).filter(Delivery.order_id == order.id).first()
        window_anchor = _to_naive_utc(
            (delivery.delivered_at if delivery and delivery.delivered_at else None) or order.created_at
        )
        days_since = (datetime.utcnow() - window_anchor).days
        if days_since > effective_window:
            raise AppException(
                f"Order #{order.order_number} is past the store's {effective_window}-day return window ({days_since} days ago). "
                "Please contact your store directly for special assistance."
            )

        existing_return = (
            self.db.query(OrderReturn)
            .filter(
                OrderReturn.tenant_id == self.tenant_id,
                OrderReturn.order_id == order.id,
                OrderReturn.status.in_(["requested", "pending", "approved"]),
            )
            .first()
        )
        if existing_return:
            raise ConflictException(
                f"Return request #{existing_return.return_number} is already active for order #{order.order_number} "
                f"(status: {existing_return.status})."
            )

        if not order.items:
            raise BadRequestException(f"Order #{order.order_number} has no line items available to return.")

        remaining_map = self._get_remaining_returnable_map(order)
        total_refund = Decimal("0.00")
        items_to_create: List[Dict[str, Any]] = []
        seen_item_ids: Dict[int, Decimal] = {}

        if items:
            for req_item in items:
                matched_oi = self._match_order_item(order.items, req_item)
                if not matched_oi:
                    label = req_item.order_item_id or req_item.product_id or req_item.product_name
                    raise BadRequestException(
                        f"Requested return item '{label}' does not belong to order #{order.order_number}."
                    )

                prod = matched_oi.product or (
                    self.db.query(Product)
                    .filter(
                        Product.id == matched_oi.product_id,
                        Product.tenant_id == self.tenant_id,
                    )
                    .first()
                )
                try:
                    req_qty = validate_quantity_for_uom(
                        req_item.quantity,
                        unit=(getattr(prod, "unit", None) or "pcs") if prod else "pcs",
                        field_name=f"Return quantity ({matched_oi.product_name or matched_oi.product_id})",
                        allow_zero=False,
                        max_decimal_places=3,
                        max_value=Decimal("1000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                already_requested_in_payload = seen_item_ids.get(matched_oi.id, Decimal("0"))
                available_qty = remaining_map.get(matched_oi.id, Decimal("0")) - already_requested_in_payload
                if available_qty <= Decimal("0") or req_qty > available_qty:
                    raise BadRequestException(
                        f"Cannot return {req_qty} unit(s) of '{matched_oi.product_name}'. "
                        f"Only {max(Decimal('0'), available_qty)} unit(s) remain returnable."
                    )

                seen_item_ids[matched_oi.id] = already_requested_in_payload + req_qty
                unit_refund, sub = self._compute_item_refund(matched_oi, req_qty)
                total_refund += sub
                items_to_create.append(
                    {
                        "order_item_id": matched_oi.id,
                        "product_id": matched_oi.product_id,
                        "product_name": matched_oi.product_name or "Item",
                        "quantity": req_qty,
                        "unit_price": unit_refund,
                        "total_amount": sub,
                        "reason": (req_item.reason or reason)[:255],
                    }
                )
        else:
            for oi in order.items:
                available_qty = remaining_map.get(oi.id, Decimal("0"))
                if available_qty <= Decimal("0"):
                    continue
                unit_refund, sub = self._compute_item_refund(oi, available_qty)
                total_refund += sub
                items_to_create.append(
                    {
                        "order_item_id": oi.id,
                        "product_id": oi.product_id,
                        "product_name": oi.product_name or "Item",
                        "quantity": available_qty,
                        "unit_price": unit_refund,
                        "total_amount": sub,
                        "reason": reason[:255],
                    }
                )

        if not items_to_create:
            raise BadRequestException(
                f"All items in order #{order.order_number} have already been returned."
            )

        if order.total_amount and order.total_amount > Decimal("0.00"):
            total_refund = min(total_refund, Decimal(str(order.total_amount)))

        upi_note = f" UPI: {upi_id.strip()}." if upi_id and upi_id.strip() else ""
        full_remarks = (
            f"Self-service return via AI Support Bot. Mode: {refund_preference}.{upi_note} {remarks or ''}"
        ).strip()

        new_return = OrderReturn(
            tenant_id=self.tenant_id,
            order_id=order.id,
            customer_id=customer.id,
            return_type="refund",
            reason=reason[:100],
            remarks=full_remarks,
            status="requested",
            total_amount=total_refund,
            refund_amount=total_refund,
        )
        self.db.add(new_return)
        self.db.flush()

        for it in items_to_create:
            self.db.add(
                OrderReturnItem(
                    tenant_id=self.tenant_id,
                    order_return_id=new_return.id,
                    order_item_id=it["order_item_id"],
                    product_id=it["product_id"],
                    quantity=it["quantity"],
                    unit_price=it["unit_price"],
                    total_amount=it["total_amount"],
                    reason=it["reason"],
                )
            )

        self.db.commit()
        self.db.refresh(new_return)

        item_summaries = [
            ReturnItemSummary(
                order_item_id=it["order_item_id"],
                product_id=it["product_id"],
                product_name=it["product_name"],
                quantity=it["quantity"],
                unit_price=float(it["unit_price"]),
                refund_amount=float(it["total_amount"]),
            )
            for it in items_to_create
        ]

        refund_timeline = None
        if tenant and isinstance(tenant.settings, dict):
            refund_timeline = tenant.settings.get("refund_timeline") or tenant.settings.get("refund_sla")

        store_obj = order.store or (
            self.db.query(Store).filter(Store.id == order.store_id).first()
            if order.store_id
            else None
        )

        return CustomerReturnResponse(
            return_id=new_return.id,
            return_number=new_return.return_number or f"RET-{new_return.id}",
            order_number=order.order_number,
            store_id=store_obj.id if store_obj else order.store_id,
            store_name=store_obj.name if store_obj else None,
            status=new_return.status,
            total_refund_amount=float(total_refund),
            currency="INR",
            refund_preference=refund_preference,
            items=item_summaries,
            estimated_refund_timeline=str(refund_timeline) if refund_timeline else None,
            created_at=new_return.created_at,
            message="Return request initiated successfully. Our support team will inspect and process your refund/store credit.",
        )

    @staticmethod
    def _match_order_item(order_items: List[OrderItem], req_item: ReturnItemDetail) -> Optional[OrderItem]:
        for oi in order_items:
            if req_item.order_item_id and oi.id == req_item.order_item_id:
                return oi
        for oi in order_items:
            if req_item.product_id and oi.product_id == req_item.product_id:
                return oi
        if req_item.product_name:
            needle = req_item.product_name.strip().lower()
            for oi in order_items:
                if needle and needle in (oi.product_name or "").lower():
                    return oi
        return None

    @staticmethod
    def _compute_item_refund(oi: OrderItem, qty: Decimal) -> Tuple[Decimal, Decimal]:
        if oi.total_amount and oi.total_amount > Decimal("0.00") and oi.quantity > 0:
            per_unit = (Decimal(str(oi.total_amount)) / Decimal(str(oi.quantity))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            subtotal = (Decimal(str(oi.total_amount)) * Decimal(str(qty)) / Decimal(str(oi.quantity))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            return per_unit, subtotal
        unit_price = Decimal(str(oi.unit_price or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return unit_price, (unit_price * Decimal(str(qty))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # --------------------------------------------------------------------------
    # 4. STORE FAQ & INFORMATION (100% DB-DRIVEN FOR CUSTOMER'S ASSIGNED STORE)
    # --------------------------------------------------------------------------

    def get_store_faq(
        self,
        lang: str = "mr",
        customer_phone: Optional[str] = None,
    ) -> Dict[str, Any]:
        tenant, store, _ = self._resolve_customer_store_context(
            customer_phone=customer_phone,
            strict_explicit_store=self._store_explicit,
        )
        if not store and not tenant:
            raise NotFoundException("No active store found in database for the requested context.")

        profile = self._get_store_profile(tenant, store, lang=lang)
        not_configured = {
            "en": "Not configured in database",
            "hi": "डेटाबेस में दर्ज नहीं है",
            "mr": "डेटाबेसमध्ये नोंदवलेले नाही",
        }.get(lang, "डेटाबेसमध्ये नोंदवलेले नाही")

        s_name = profile["store_name"] or not_configured
        full_addr = profile["address"] or not_configured
        s_city = profile["city"] or not_configured
        s_phone = profile["phone"] or not_configured
        s_email = profile["email"] or not_configured
        hours_val = profile["operating_hours"] or not_configured

        pay_list = profile["payment_methods_list"]
        pay_str = ", ".join(pay_list) if pay_list else not_configured

        wa_setting: Optional[WhatsAppSetting] = profile["wa_setting"]
        wa_phone = profile["wa_phone"]
        if wa_setting and wa_setting.is_enabled and wa_setting.ai_ordering_enabled and wa_phone:
            wa_text = {
                "en": f"Enabled on WhatsApp {wa_phone} for {s_name}.",
                "hi": f"{s_name} के लिए WhatsApp ({wa_phone}) पर ऑर्डर उपलब्ध है।",
                "mr": f"{s_name} साठी `{wa_phone}` या WhatsApp नंबरवर ऑर्डर सुविधा चालू आहे.",
            }.get(lang, f"{s_name} साठी `{wa_phone}` या WhatsApp नंबरवर ऑर्डर सुविधा चालू आहे.")
        elif wa_setting and not wa_setting.is_enabled:
            wa_text = {
                "en": "WhatsApp ordering is currently disabled for this store.",
                "hi": "इस स्टोर के लिए WhatsApp ऑर्डर फिलहाल बंद है।",
                "mr": "या स्टोअरसाठी WhatsApp ऑर्डर सुविधा सध्या बंद आहे.",
            }.get(lang, "या स्टोअरसाठी WhatsApp ऑर्डर सुविधा सध्या बंद आहे.")
        elif wa_phone and (not wa_setting or wa_setting.ai_ordering_enabled):
            wa_text = {
                "en": f"Store contact number for orders: {wa_phone}.",
                "hi": f"ऑर्डर के लिए स्टोर नंबर: {wa_phone}.",
                "mr": f"ऑर्डरसाठी स्टोअर नंबर: `{wa_phone}`.",
            }.get(lang, f"ऑर्डरसाठी स्टोअर नंबर: `{wa_phone}`.")
        else:
            wa_text = not_configured

        ret_policy = profile["return_policy"] or not_configured

        delivery_methods_list = [
            f"{dm.name} (₹{dm.cost}, {dm.estimated_days or '-'}d)"
            for dm in profile["delivery_methods"]
        ]
        delivery_zones_list = [
            f"{z.name}" + (f" ({z.city})" if z.city else "")
            for z in profile["delivery_zones"]
        ]

        mgr: Optional[User] = profile["manager"]
        faqs: List[FAQItem] = []
        if profile["address"] or profile["operating_hours"]:
            faqs.append(
                FAQItem(
                    question="Store Address & Hours" if lang == "en" else "स्टोअर पत्ता आणि वेळ",
                    answer=f"{full_addr} | {hours_val}",
                )
            )
        if pay_list:
            faqs.append(
                FAQItem(
                    question="Payment Methods" if lang == "en" else "पेमेंट पर्याय",
                    answer=pay_str,
                )
            )
        if profile["return_policy"]:
            faqs.append(
                FAQItem(
                    question="Return Policy" if lang == "en" else "रिटर्न पॉलिसी",
                    answer=ret_policy,
                )
            )
        if delivery_methods_list or delivery_zones_list:
            faqs.append(
                FAQItem(
                    question="Delivery Options" if lang == "en" else "डिलिव्हरी सेवा",
                    answer=", ".join(delivery_methods_list + delivery_zones_list),
                )
            )

        return {
            "store_id": profile["store_id"],
            "tenant_id": profile["tenant_id"],
            "store_name": s_name,
            "address": full_addr,
            "city": s_city,
            "state": profile["state"],
            "pincode": profile["pincode"],
            "phone": s_phone,
            "email": s_email,
            "operating_hours": hours_val,
            "manager_name": mgr.full_name if mgr else None,
            "manager_phone": mgr.phone if mgr else None,
            "payment_methods": pay_str,
            "payment_methods_list": pay_list,
            "delivery_methods_list": delivery_methods_list,
            "delivery_zones_list": delivery_zones_list,
            "whatsapp_ordering": wa_text,
            "return_policy": ret_policy,
            "return_window_days": profile["return_window_days"],
            "faqs": [f.model_dump() for f in faqs],
        }

    # --------------------------------------------------------------------------
    # 5. NATURAL LANGUAGE AI DISPATCHER (100% DB-CONNECTED & STORE-SCOPED)
    # --------------------------------------------------------------------------

    def _call_gemini_support(
        self, query_str: str, store_info: dict, language: str = "mr"
    ) -> Optional[CustomerSupportQueryResponse]:
        api_key = getattr(settings, "GEMINI_API_KEY", "")
        if not api_key:
            return None

        import urllib.request

        lang_label = {"en": "English", "hi": "Hindi", "mr": "Marathi"}.get(language, "Marathi")
        system_instruction = (
            "You are Retail-OS AI Customer Care Bot, grounded strictly in live store database records.\n"
            "Rules:\n"
            f"1. Language Matching: Respond primarily in {lang_label}, matching the user's dialect.\n"
            "2. Use ONLY these verified database facts for the customer's assigned store:\n"
            f"   - Store Name: {store_info.get('store_name')}\n"
            f"   - Address: {store_info.get('address')}\n"
            f"   - Phone: {store_info.get('phone')}\n"
            f"   - Hours: {store_info.get('operating_hours')}\n"
            f"   - Payment Options: {store_info.get('payment_methods')}\n"
            f"   - Return Policy: {store_info.get('return_policy')}\n"
            f"   - Delivery Methods: {', '.join(store_info.get('delivery_methods_list') or [])}\n"
            "3. Never fabricate prices, discounts, timings, or phone numbers.\n"
            '4. Return strict JSON: {"intent": "general", "reply": "markdown answer", "speech_text": "plain text for TTS", "suggested_actions": ["Action 1", "Action 2"]}'
        )
        url = (
            f"{settings.GEMINI_API_URL}/models/"
            f"{getattr(settings, 'GEMINI_MODEL', 'gemini-1.5-flash')}:generateContent?key={api_key}"
        )
        payload = {
            "contents": [{"parts": [{"text": query_str}]}],
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"},
        }
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                text_content = res_data["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text_content)
                raw_intent = str(parsed.get("intent", "general"))
                safe_intent = raw_intent if raw_intent in _ALLOWED_CHAT_INTENTS else "general"
                actions = parsed.get("suggested_actions")
                if not isinstance(actions, list):
                    actions = ["Track Order", "Store Timings & Address"]
                return CustomerSupportQueryResponse(
                    intent=safe_intent,
                    reply=str(parsed.get("reply") or ""),
                    speech_text=parsed.get("speech_text"),
                    suggested_actions=[str(a) for a in actions[:5]],
                )
        except Exception as e:
            logger.info("Gemini support call failed or skipped: %s", e)
            return None

    def process_query(
        self,
        query: str,
        customer_phone: Optional[str] = None,
        order_number: Optional[str] = None,
        language: str = "mr",
        session_id: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> CustomerSupportQueryResponse:
        lang = language if language in {"mr", "hi", "en"} else "mr"
        q_clean = query.strip()
        q_lower = q_clean.lower()

        sid, sess = self._load_session(session_id)

        # Extract phone from text
        digits_only = re.sub(r"\D", "", q_clean)
        inline_phone = None
        if len(digits_only) == 10 and digits_only[0] in "6789":
            inline_phone = digits_only
        elif len(digits_only) == 12 and digits_only.startswith("91") and digits_only[2] in "6789":
            inline_phone = digits_only[2:]
        else:
            phone_match = re.search(r"\b(?:\+91|91|0)?([6-9]\d{9})\b", re.sub(r"[\s\-()]+", "", q_clean))
            if phone_match:
                inline_phone = phone_match.group(1)

        explicit_or_inline_phone = self._clean_10_digit_phone(customer_phone) or inline_phone
        sess_phone = self._clean_10_digit_phone(sess.get("customer_phone"))
        phone_changed = bool(explicit_or_inline_phone and explicit_or_inline_phone != sess_phone)
        effective_phone = explicit_or_inline_phone or sess_phone

        if not self._store_explicit and not phone_changed:
            if sess.get("store_source") in {
                "selected_store",
                "assigned_user_store",
                "customer_order_store",
                "order_store",
                "mentioned_branch",
            } and sess.get("store_id"):
                self.store_id = sess.get("store_id")

        # Extract order / invoice / RMA identifiers (distinguish explicit mention in THIS turn vs remembered session order)
        explicit_ord_in_msg = order_number.strip().upper() if order_number and order_number.strip() else None
        if not explicit_ord_in_msg:
            ord_match = re.search(
                r"#?\b((?:ORD|INV|EXCH|POS|WEB|SALE)[-_A-Z0-9]+)\b",
                q_clean,
                re.IGNORECASE,
            )
            if ord_match:
                explicit_ord_in_msg = ord_match.group(1).upper()
        extracted_ord = explicit_ord_in_msg or (
            sess.get("order_number") if not phone_changed else None
        )

        rma_match = re.search(r"#?\b((?:RMA|RET)[-_A-Z0-9]+)\b", q_clean, re.IGNORECASE)
        extracted_rma = rma_match.group(1).upper() if rma_match else None

        # Resolve customer's exact assigned/ordered Store & Tenant from DB
        tenant, store, store_source = self._resolve_customer_store_context(
            customer_phone=effective_phone,
            order_number=extracted_ord,
            strict_explicit_store=bool(self._store_explicit),
        )

        # Also check if user explicitly mentioned a branch name/code/city inside THIS tenant
        tenant_stores = (
            self.db.query(Store)
            .filter(
                Store.tenant_id == self.tenant_id,
                Store.is_active.is_(True),
                Store.is_warehouse.is_(False),
            )
            .order_by(Store.is_main.desc(), Store.id.asc())
            .all()
        )
        for s in tenant_stores:
            name_match = bool(s.name and len(s.name.strip()) >= 3 and s.name.lower() in q_lower)
            code_match = bool(s.code and len(s.code.strip()) >= 3 and re.search(rf"\b{re.escape(s.code.lower())}\b", q_lower))
            city_match = bool(s.city and len(s.city.strip()) >= 3 and re.search(rf"\b{re.escape(s.city.lower())}\b", q_lower))
            if name_match or code_match or city_match:
                store = s
                self.store_id = s.id
                store_source = "mentioned_branch"
                break

        profile = self._get_store_profile(tenant, store, lang=lang)
        store_name = profile["store_name"] or "Retail Store"
        store_phone = profile["phone"]

        def _finalize(resp: CustomerSupportQueryResponse) -> CustomerSupportQueryResponse:
            resp.session_id = sid
            resp.store_id = self.store_id
            resp.store_name = store_name
            self._save_session(
                sid,
                {
                    "tenant_id": self.tenant_id,
                    "customer_phone": effective_phone,
                    "order_number": extracted_ord,
                    "store_id": self.store_id,
                    "store_source": store_source,
                    "language": lang,
                    "last_intent": resp.intent,
                },
            )
            return resp

        # ---------------------------------------------------------
        # PRIORITY 1: PURE PHONE NUMBER ENTERED -> VERIFIED ORDER / ASSIGNED STORE CONTEXT
        # ---------------------------------------------------------
        is_pure_phone_msg = inline_phone is not None and len(re.sub(r"[\s+\-()]", "", q_clean)) in {10, 11, 12, 13}
        if is_pure_phone_msg and effective_phone:
            cust_ids = self._find_tenant_customer_ids_by_phone(effective_phone)
            latest = None
            if cust_ids:
                latest = (
                    self.db.query(Order)
                    .filter(Order.tenant_id == self.tenant_id, Order.customer_id.in_(cust_ids))
                    .order_by(Order.created_at.desc(), Order.id.desc())
                    .first()
                )
            if latest:
                extracted_ord = latest.order_number
                track_data = self.track_order(
                    order_number=latest.order_number,
                    customer_phone=effective_phone,
                    base_url=base_url,
                    lang=lang,
                )
                reply = self._format_order_track_reply(track_data, track_data.store_name or store_name, lang)
                track_dict = track_data.model_dump()
                track_dict["store_resolution"] = store_source
                return _finalize(
                    CustomerSupportQueryResponse(
                        intent="order_tracking",
                        reply=reply,
                        speech_text=self._track_speech(track_data, track_data.store_name or store_name, lang),
                        data=track_dict,
                        suggested_actions=self._post_track_actions(lang),
                    )
                )

            reply = self._no_order_for_phone_reply(effective_phone, store_name, store_phone, lang)
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="order_tracking",
                    reply=reply,
                    speech_text=reply,
                    data={
                        "phone": effective_phone,
                        "store_id": self.store_id,
                        "store_name": store_name,
                        "store_resolution": store_source,
                    },
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 2: HOW TO ORDER (USING REAL STORE WHATSAPP & STOREFRONT DB STATUS)
        # ---------------------------------------------------------
        new_order_keywords = [
            "saman order", "order karaych", "order karaycha", "order kashi", "order kasa",
            "kashi book", "kasa book", "online order", "नवीन ऑर्डर", "ऑर्डर कशी करायची",
            "ऑर्डर करायची", "माल मागवायचा", "सामान मागवायचे", "किराणा ऑर्डर", "kirana order",
            "माल कसा मागवायचा", "कशी मागवायची", "order book", "booking", "बुक कशी", "बुक करू",
            "order dyaychi", "order deychi", "खरेदी कशी", "saman pahije", "kirana pahije", "mal pahije",
            "whatsapp varun", "whatsapp वरून", "चिठ्ठी", "किराणा यादी", "how to order", "place order",
        ]
        if any(k in q_lower for k in new_order_keywords) and not any(
            k in q_lower for k in ["track", "status", "कुठे आहे", "kuthe", "कधी येईल", "पोहोचली", "कहाँ है"]
        ):
            reply = self._how_to_order_reply_from_db(profile, lang)
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=reply,
                    speech_text=reply,
                    data={
                        "store_id": profile["store_id"],
                        "store_name": store_name,
                        "whatsapp_number": profile["wa_phone"],
                        "store_address": profile["address"],
                    },
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 3: RETURN STATUS CHECK
        # ---------------------------------------------------------
        return_status_keywords = ["रिटर्न स्थिती", "return status", "rma-", "ret-", "refund status", "रिफंड स्थिती"]
        if extracted_rma or any(k in q_lower for k in return_status_keywords):
            return _finalize(
                self._handle_return_status_query(
                    extracted_rma=extracted_rma,
                    extracted_ord=extracted_ord,
                    effective_phone=effective_phone,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 4: INVOICE / BILL DOWNLOAD
        # ---------------------------------------------------------
        bill_keywords = [
            "bill", "invoice", "पावती", "बिल", "पावती हवी", "tax invoice",
            "receipt", "रसीद", "bill dya", "bill pahije", "bill download",
        ]
        if any(k in q_lower for k in bill_keywords):
            return _finalize(
                self._handle_invoice_query(
                    extracted_ord=extracted_ord,
                    effective_phone=effective_phone,
                    base_url=base_url,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 5: RETURN / EXCHANGE INITIATION OR POLICY
        # ---------------------------------------------------------
        return_policy_keywords = ["रिटर्न पॉलिसी", "return policy", "नियम", "policy"]
        if any(k in q_lower for k in return_policy_keywords) and not extracted_ord:
            pol = profile["return_policy"] or (
                "Return policy is not configured in the database for this store."
                if lang == "en"
                else "या स्टोअरची रिटर्न पॉलिसी डेटाबेसमध्ये नोंदवलेली नाही."
            )
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=f"🔄 **{store_name} - Return Policy**\n\n{pol}",
                    speech_text=pol,
                    data={"store_id": self.store_id, "store_name": store_name, "return_policy": pol},
                    suggested_actions=self._general_actions(lang),
                )
            )

        return_keywords = [
            "return", "रिटर्न", "बदलून", "exchange", "खराब", "तक्रार",
            "damage", "faulty", "परत", "return karaych", "vapas",
        ]
        if any(k in q_lower for k in return_keywords):
            return _finalize(
                self._handle_return_initiate_query(
                    q_clean=q_clean,
                    explicit_ord=explicit_ord_in_msg,
                    active_ord=extracted_ord,
                    effective_phone=effective_phone,
                    profile=profile,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 6: LIVE ORDER TRACKING (only on tracking query or explicit order ID in message)
        # ---------------------------------------------------------
        track_keywords = [
            "track", "ट्रॅक", "ऑर्डर ट्रॅक", "ट्रैक", "status", "कुठे आहे", "कधी येईल",
            "कधी मिळणार", "पोहोचली", "पार्सल", "delivery status", "order status",
            "where is my order", "kuthe", "kadhi yeil", "order kuthe", "order kadhi",
            "पार्सल कुठे", "माझी ऑर्डर", "माझे पार्सल", "order chi mahiti", "कहाँ है", "मेरा ऑर्डर",
        ]
        if any(k in q_lower for k in track_keywords) or explicit_ord_in_msg:
            return _finalize(
                self._handle_order_track_query(
                    extracted_ord=extracted_ord,
                    effective_phone=effective_phone,
                    store_name=store_name,
                    base_url=base_url,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 7: CUSTOMER LOYALTY / WALLET / KHATA ACCOUNT (VERIFIED DB LOOKUP)
        # ---------------------------------------------------------
        account_keywords = [
            "loyalty", "points", "wallet", "balance", "khata", "udhari",
            "पॉइंट्स", "वॉलेट", "शिल्लक", "खाते", "उधारी", "बॅलन्स",
        ]
        if any(k in q_lower for k in account_keywords):
            return _finalize(
                self._handle_account_info_query(
                    effective_phone=effective_phone,
                    store_name=store_name,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 8: ALL STORES LIST IN TENANT
        # ---------------------------------------------------------
        all_store_keywords = [
            "सर्व शाखा", "सर्व दुकान", "सर्व स्टोअर", "दुकानांची यादी",
            "all stores", "branches", "इतर शाखा", "इतर दुकान", "सभी शाखा",
        ]
        if any(k in q_lower for k in all_store_keywords):
            lines = []
            for idx, s in enumerate(tenant_stores[:10], 1):
                b_type = "Main Store" if s.is_main else "Branch"
                if lang == "mr":
                    b_type = "मुख्य स्टोअर" if s.is_main else "रिटेल शाखा"
                addr_parts = [p for p in [s.address, s.city, s.state, s.pincode] if p]
                addr_str = ", ".join(addr_parts) if addr_parts else "-"
                lines.append(
                    f"{idx}. 🏪 **{s.name}**"
                    + (f" ({s.city})" if s.city else "")
                    + f"\n   • 📍 {addr_str}\n   • 📞 `{s.phone or '-'}`\n   • 🏢 {b_type}"
                )
            header = (
                f"🏢 **Active Store Branches ({len(tenant_stores)})**"
                if lang == "en"
                else f"🏢 **आमच्या सर्व शाखांची यादी (एकूण {len(tenant_stores)})**"
            )
            reply = f"{header}\n\n" + ("\n\n".join(lines) if lines else "No active retail stores found in database.")
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=reply,
                    speech_text=reply,
                    data={
                        "stores": [
                            {"id": s.id, "name": s.name, "city": s.city, "phone": s.phone, "address": s.address}
                            for s in tenant_stores
                        ]
                    },
                    suggested_actions=[s.name for s in tenant_stores[:5]] + self._general_actions(lang)[:2],
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 9: DELIVERY METHODS, ZONES & PINCODE CHECK (FROM DB)
        # ---------------------------------------------------------
        pincode_match = re.search(r"\b(\d{6})\b", q_clean)
        delivery_keywords = [
            "होम डिलिव्हरी", "home delivery", "घरपोच", "डिलिव्हरी शुल्क",
            "delivery charges", "किती वेळात डिलिव्हरी", "डिलिव्हरी", "shipping", "pincode", "zone",
        ]
        if pincode_match or any(k in q_lower for k in delivery_keywords):
            return _finalize(
                self._handle_delivery_query(
                    profile=profile,
                    store_name=store_name,
                    pincode=pincode_match.group(1) if pincode_match else None,
                    lang=lang,
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 10: PAYMENT METHODS (100% FROM DB)
        # ---------------------------------------------------------
        pay_keywords = [
            "पेमेंट पर्याय", "payment modes", "payment options", "payment method", "payment",
            "कसे पैसे", "कार्ड चालते का", "gpay", "phonepe", "पेमेंट", "upi",
        ]
        if any(k in q_lower for k in pay_keywords):
            pay_list = profile["payment_methods_list"]
            if pay_list:
                title = f"💳 **Accepted Payment Modes ({store_name})**" if lang == "en" else f"💳 **उपलब्ध पेमेंट पर्याय ({store_name})**"
                bullets = "\n".join(f"• {pm}" for pm in pay_list)
                reply = f"{title}\n\n{bullets}"
            else:
                reply = (
                    f"💳 **{store_name}**: No payment methods are configured in the database yet."
                    if lang == "en"
                    else f"💳 **{store_name}**: डेटाबेसमध्ये सध्या कोणतेही पेमेंट पर्याय नोंदवलेले नाहीत."
                )
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=reply,
                    speech_text=reply,
                    data={"store_id": profile["store_id"], "store_name": store_name, "payment_modes": pay_list},
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 11: STORE-SCOPED OFFERS & COUPONS (FROM DB)
        # ---------------------------------------------------------
        offer_keywords = ["offer", "offers", "discount", "सवलत", "ऑफर", "स्कीम", "किंमत कमी", "coupon"]
        if any(k in q_lower for k in offer_keywords):
            sf_setting: Optional[StorefrontSetting] = profile["sf_setting"]
            if sf_setting and sf_setting.enable_coupons is False:
                reply = (
                    f"🎁 **{store_name}**: Coupon discounts are currently disabled in store settings."
                    if lang == "en"
                    else f"🎁 **{store_name}**: या स्टोअरसाठी सध्या कूपन सवलत बंद आहे."
                )
                return _finalize(
                    CustomerSupportQueryResponse(
                        intent="faq_store_info",
                        reply=reply,
                        data={"store_id": profile["store_id"], "offers": []},
                        suggested_actions=self._general_actions(lang),
                    )
                )

            today = date.today()
            coupon_q = self.db.query(Coupon).filter(
                Coupon.tenant_id == self.tenant_id,
                Coupon.is_active.is_(True),
                Coupon.is_deleted.is_(False),
                Coupon.start_date <= today,
                Coupon.end_date >= today,
                Coupon.used_count < Coupon.usage_limit,
            )
            if profile["store_id"] is not None:
                coupon_q = coupon_q.filter(
                    or_(Coupon.store_id == profile["store_id"], Coupon.store_id.is_(None))
                )
            else:
                coupon_q = coupon_q.filter(Coupon.store_id.is_(None))

            active_coupons = coupon_q.order_by(Coupon.id.desc()).all()
            if active_coupons:
                coupon_lines = []
                for c in active_coupons:
                    if c.discount_type == "percentage":
                        disc_str = f"{c.discount_value}% OFF" if lang == "en" else f"{c.discount_value}% सूट"
                    else:
                        disc_str = f"₹{c.discount_value} OFF" if lang == "en" else f"₹{c.discount_value} सूट"
                    min_amt = getattr(c, "minimum_order_amount", None)
                    min_str = (
                        f" (Min order: ₹{min_amt})" if (min_amt and lang == "en")
                        else (f" (किमान खरेदी: ₹{min_amt})" if min_amt else "")
                    )
                    coupon_lines.append(f"• 🏷️ **`{c.code}`** — **{disc_str}**{min_str}\n   {c.description or ''}")
                header = f"🎁 **Active Offers ({store_name})**" if lang == "en" else f"🎁 **आजच्या चालू ऑफर्स व सवलती ({store_name})**"
                reply = f"{header}\n\n" + "\n".join(coupon_lines)
                coupon_data = [
                    {
                        "code": c.code,
                        "discount": float(c.discount_value),
                        "discount_type": c.discount_type,
                        "store_id": c.store_id,
                    }
                    for c in active_coupons
                ]
            else:
                reply = (
                    f"🎁 **Offers ({store_name})**\n\nNo active coupon offers found in the database for {store_name}."
                    if lang == "en"
                    else f"🎁 **सवलती व ऑफर्स ({store_name})**\n\nसध्या {store_name} साठी डेटाबेसमध्ये कोणतीही सक्रिय ऑफर उपलब्ध नाही."
                )
                coupon_data = []
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=reply,
                    speech_text=reply,
                    data={"store_id": profile["store_id"], "store_name": store_name, "offers": coupon_data},
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 12: STORE MANAGER & HELPLINE (FROM `users` + `stores` DB)
        # ---------------------------------------------------------
        manager_keywords = ["मॅनेजर", "manager", "helpline", "कॉल करायचा", "मदतनीस", "थेट बोलायचे", "हेल्पलाईन", "human", "agent"]
        if any(k in q_lower for k in manager_keywords):
            mgr: Optional[User] = profile["manager"]
            lines = [f"• 🏪 **{store_name}**"]
            if mgr:
                role_label = mgr.role.name.title() if mgr.role else "Manager"
                lines.append(f"• 👤 **{role_label}:** {mgr.full_name}")
                if mgr.phone:
                    lines.append(f"• 📞 **Manager Phone:** `{mgr.phone}`")
                if mgr.email:
                    lines.append(f"• ✉️ **Manager Email:** `{mgr.email}`")
            if profile["address"]:
                lines.append(f"• 📍 {profile['address']}")
            if store_phone and (not mgr or store_phone != mgr.phone):
                lines.append(f"• 📱 **Store Phone / WhatsApp:** `{store_phone}`")
            if profile["email"] and (not mgr or profile["email"] != mgr.email):
                lines.append(f"• ✉️ **Store Email:** `{profile['email']}`")
            if not mgr and not store_phone and not profile["email"]:
                lines.append("• ⚠️ No manager or contact number configured in store database.")

            header = f"📞 **Store Management Contact ({store_name})**" if lang == "en" else f"📞 **स्टोअर व्यवस्थापन संपर्क ({store_name})**"
            reply = f"{header}\n\n" + "\n".join(lines)
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="human_handoff",
                    reply=reply,
                    speech_text=reply,
                    data={
                        "store_id": profile["store_id"],
                        "store_name": store_name,
                        "manager_name": mgr.full_name if mgr else None,
                        "manager_phone": (mgr.phone if mgr else None) or store_phone,
                        "manager_email": (mgr.email if mgr else None) or profile["email"],
                    },
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 13: STORE FAQ, TIMINGS & ADDRESS (STRICTLY DB)
        # ---------------------------------------------------------
        faq_keywords = [
            "पत्ता", "address", "वेळ", "timing", "hours", "कधी चालू", "उघडे", "open",
            "phone", "फोन", "नंबर", "संपर्क", "contact", "location", "कुठे आहे दुकान",
            "patta", "vel", "kadhi ughadte", "पता", "समय",
        ]
        if any(k in q_lower for k in faq_keywords):
            faq = self.get_store_faq(lang=lang, customer_phone=effective_phone)
            lines = [
                f"• 📍 **पत्ता / Address:** {faq['address']}",
                f"• ⏰ **वेळ / Hours:** {faq['operating_hours']}",
                f"• 📞 **फोन / Phone:** `{faq['phone']}`",
                f"• ✉️ **ईमेल / Email:** `{faq['email']}`",
                f"• 💳 **पेमेंट / Payments:** {faq['payment_methods']}",
                f"• 🔄 **रिटर्न / Returns:** {faq['return_policy']}",
            ]
            reply = f"🏪 **{faq['store_name']}**\n\n" + "\n".join(lines)
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="faq_store_info",
                    reply=reply,
                    speech_text=f"{faq['store_name']} — {faq['address']}",
                    data=faq,
                    suggested_actions=self._general_actions(lang),
                )
            )

        # ---------------------------------------------------------
        # PRIORITY 14: PRODUCT PRICE & LIVE STORE INVENTORY CHECK
        # ---------------------------------------------------------
        product_keywords = [
            "price", "stock", "available", "rate", "किंमत", "भाव",
            "स्टॉक", "मिळेल", "आहे का", "उपलब्ध", "कीमत", "दाम",
        ]
        if any(k in q_lower for k in product_keywords):
            prod_resp = self._handle_product_inventory_query(
                q_clean=q_clean,
                store=store,
                store_name=store_name,
                lang=lang,
            )
            if prod_resp:
                return _finalize(prod_resp)

        # ---------------------------------------------------------
        # PRIORITY 15: GEMINI GENAI FALLBACK (GROUNDED IN DB FAQ)
        # ---------------------------------------------------------
        faq_data = self.get_store_faq(lang=lang, customer_phone=effective_phone)
        gemini_res = self._call_gemini_support(q_clean, faq_data, lang)
        if gemini_res:
            return _finalize(gemini_res)

        # ---------------------------------------------------------
        # PRIORITY 16: GREETINGS & GENERAL FALLBACK
        # ---------------------------------------------------------
        greeting_words = ["hi", "hello", "namaste", "namaskar", "नमस्कार", "नमस्ते", "हेल्प", "help"]
        if any(w in q_lower for w in greeting_words) or len(q_clean) < 4:
            reply = self._greeting_reply(store_name, lang)
            return _finalize(
                CustomerSupportQueryResponse(
                    intent="greeting",
                    reply=reply,
                    speech_text=reply,
                    data={"store_id": self.store_id, "store_name": store_name, "store_resolution": store_source},
                    suggested_actions=self._general_actions(lang),
                )
            )

        reply = self._fallback_reply(store_name, store_phone, lang)
        return _finalize(
            CustomerSupportQueryResponse(
                intent="general",
                reply=reply,
                speech_text=reply,
                data={"store_id": self.store_id, "store_name": store_name, "store_resolution": store_source},
                suggested_actions=self._general_actions(lang),
            )
        )

    # --------------------------------------------------------------------------
    # CHAT INTENT SUB-HANDLERS (ALL DB-BACKED)
    # --------------------------------------------------------------------------

    def _handle_order_track_query(
        self,
        *,
        extracted_ord: Optional[str],
        effective_phone: Optional[str],
        store_name: str,
        base_url: Optional[str],
        lang: str,
    ) -> CustomerSupportQueryResponse:
        if not effective_phone:
            prompt = {
                "en": "🔒 To verify your identity and show order status, please enter your **registered 10-digit mobile number** along with your order number (e.g., `ORD-1001 9876543210`).",
                "hi": "🔒 आपकी सुरक्षा के लिए, कृपया ऑर्डर नंबर के साथ अपना **पंजीकृत 10-अंकीय मोबाइल नंबर** दर्ज करें (उदा. `ORD-1001 9876543210`)।",
                "mr": "🔒 आपल्या सुरक्षेसाठी, कृपया आपला **नोंदणीकृत १०-अंकी मोबाईल नंबर** किंवा ऑर्डर क्रमांकासोबत मोबाईल नंबर येथे टाईप करा (उदा. `9876543210`).",
            }.get(lang)
            return CustomerSupportQueryResponse(
                intent="order_tracking",
                reply=prompt,
                speech_text=prompt,
                data={"requires_phone_verification": True, "order_number": extracted_ord},
                suggested_actions=self._general_actions(lang),
            )

        try:
            track_data = self.track_order(
                order_number=extracted_ord,
                customer_phone=effective_phone,
                base_url=base_url,
                lang=lang,
            )
            order_store_name = track_data.store_name or store_name
            if track_data.store_id:
                self.store_id = track_data.store_id
            track_dict = track_data.model_dump()
            return CustomerSupportQueryResponse(
                intent="order_tracking",
                reply=self._format_order_track_reply(track_data, order_store_name, lang),
                speech_text=self._track_speech(track_data, order_store_name, lang),
                data=track_dict,
                suggested_actions=self._post_track_actions(lang),
            )
        except Exception as exc:
            msg = getattr(exc, "detail", None)
            err_msg = msg.get("message") if isinstance(msg, dict) else str(exc)
            return CustomerSupportQueryResponse(
                intent="order_tracking",
                reply=f"⚠️ {err_msg}",
                speech_text=err_msg,
                suggested_actions=self._general_actions(lang),
            )

    def _handle_invoice_query(
        self,
        *,
        extracted_ord: Optional[str],
        effective_phone: Optional[str],
        base_url: Optional[str],
        lang: str,
    ) -> CustomerSupportQueryResponse:
        if not effective_phone:
            reply = {
                "en": "🔒 Please share your **registered 10-digit mobile number** and **Order/Invoice number** to get your Tax Invoice PDF link.",
                "hi": "🔒 टैक्स इनवॉइस डाउनलोड करने के लिए कृपया अपना **10-अंकीय मोबाइल नंबर** और **ऑर्डर/बिल नंबर** बताएं।",
                "mr": "🔒 आपले टॅक्स इनव्हॉइस सुरक्षितपणे डाऊनलोड करण्यासाठी कृपया आपला **नोंदणीकृत १०-अंकी मोबाईल नंबर** आणि **ऑर्डर किंवा बिल क्रमांक** सांगा.",
            }.get(lang)
            return CustomerSupportQueryResponse(
                intent="invoice_download",
                reply=reply,
                speech_text=reply,
                data={"requires_phone_verification": True, "order_number": extracted_ord},
                suggested_actions=self._general_actions(lang),
            )

        target_id = extracted_ord
        if not target_id:
            cust_ids = self._find_tenant_customer_ids_by_phone(effective_phone)
            if cust_ids:
                latest_ord = (
                    self.db.query(Order)
                    .filter(Order.tenant_id == self.tenant_id, Order.customer_id.in_(cust_ids))
                    .order_by(Order.created_at.desc(), Order.id.desc())
                    .first()
                )
                if latest_ord:
                    target_id = latest_ord.order_number

        if not target_id:
            reply = (
                "No order or invoice found in database for your phone number."
                if lang == "en"
                else "आपल्या मोबाईल नंबरवर डेटाबेसमध्ये कोणतेही बिल किंवा ऑर्डर सापडली नाही."
            )
            return CustomerSupportQueryResponse(
                intent="invoice_download",
                reply=reply,
                speech_text=reply,
                suggested_actions=self._general_actions(lang),
            )

        try:
            inv_data = self.get_invoice_download(target_id, effective_phone, base_url=base_url)
            if inv_data.store_id:
                self.store_id = inv_data.store_id
            store_label = f" ({inv_data.store_name})" if inv_data.store_name else ""
            if lang == "en":
                reply = (
                    f"🧾 **Tax Invoice - #{inv_data.invoice_number}{store_label}**\n\n"
                    f"• **Order:** #{inv_data.order_number}\n"
                    f"• **Amount:** ₹{inv_data.total_amount:,.2f} (Tax: ₹{inv_data.tax_amount:,.2f})\n"
                    f"• **Date:** {inv_data.date.strftime('%d %b %Y')}\n\n"
                    f"📄 [Download Tax Invoice PDF]({inv_data.download_link})"
                )
            else:
                reply = (
                    f"🧾 **टॅक्स इनव्हॉइस (Tax Invoice) - #{inv_data.invoice_number}{store_label}**\n\n"
                    f"• **ऑर्डर क्रमांक:** #{inv_data.order_number}\n"
                    f"• **एकूण रक्कम:** ₹{inv_data.total_amount:,.2f}\n"
                    f"• **दिनांक:** {inv_data.date.strftime('%d %b %Y')}\n\n"
                    f"📄 [Download Tax Invoice PDF]({inv_data.download_link})"
                )
            return CustomerSupportQueryResponse(
                intent="invoice_download",
                reply=reply,
                speech_text=reply,
                data=inv_data.model_dump(),
                suggested_actions=self._post_track_actions(lang),
            )
        except Exception as exc:
            msg = getattr(exc, "detail", None)
            err_msg = msg.get("message") if isinstance(msg, dict) else str(exc)
            return CustomerSupportQueryResponse(
                intent="invoice_download",
                reply=f"⚠️ {err_msg}",
                speech_text=err_msg,
                suggested_actions=self._general_actions(lang),
            )

    def _handle_return_initiate_query(
        self,
        *,
        q_clean: str,
        explicit_ord: Optional[str],
        active_ord: Optional[str],
        effective_phone: Optional[str],
        profile: Dict[str, Any],
        lang: str,
    ) -> CustomerSupportQueryResponse:
        if explicit_ord and effective_phone:
            try:
                ret_res = self.initiate_customer_return(
                    order_number=explicit_ord,
                    customer_phone=effective_phone,
                    reason=q_clean,
                    refund_preference="store_credit",
                )
                if ret_res.store_id:
                    self.store_id = ret_res.store_id
                if lang == "en":
                    reply = (
                        f"🔄 **Return Initiated - #{ret_res.return_number}**\n\n"
                        f"• **Store:** {ret_res.store_name or profile['store_name']}\n"
                        f"• **Order:** #{ret_res.order_number}\n"
                        f"• **Refund Amount:** ₹{ret_res.total_refund_amount:,.2f}"
                    )
                else:
                    reply = (
                        f"🔄 **रिटर्न रिक्वेस्ट नोंदवली गेली (Return Initiated)**\n\n"
                        f"• **स्टोअर:** {ret_res.store_name or profile['store_name']}\n"
                        f"• **रिटर्न कोड:** **#{ret_res.return_number}**\n"
                        f"• **ऑर्डर क्रमांक:** #{ret_res.order_number}\n"
                        f"• **परतावा रक्कम:** ₹{ret_res.total_refund_amount:,.2f}"
                    )
                return CustomerSupportQueryResponse(
                    intent="return_request",
                    reply=reply,
                    speech_text=reply,
                    data=ret_res.model_dump(),
                    suggested_actions=self._post_track_actions(lang),
                )
            except Exception as exc:
                msg = getattr(exc, "detail", None)
                err_msg = msg.get("message") if isinstance(msg, dict) else str(exc)
                return CustomerSupportQueryResponse(
                    intent="return_request",
                    reply=f"⚠️ {err_msg}",
                    speech_text=err_msg,
                    suggested_actions=self._general_actions(lang),
                )

        policy_note = profile["return_policy"] or (
            f"Returns are checked against {profile['store_name']}'s delivery record."
            if lang == "en"
            else f"{profile['store_name']} च्या रिटर्न पॉलिसीनुसार विनंती तपासली जाते."
        )
        ord_hint = active_ord or "ORD-1001"
        reply = (
            f"🔄 **{policy_note}**\n\nTo submit a return, type your **Order Number** and **reason** (e.g., `Return {ord_hint} damaged item`)."
            if lang == "en"
            else f"🔄 **{policy_note}**\n\nरिटर्न विनंती नोंदवण्यासाठी कृपया **ऑर्डर क्रमांक** व **कारण** पाठवा (उदा. `रिटर्न {ord_hint} वस्तू खराब आहे`)."
        )
        return CustomerSupportQueryResponse(
            intent="return_request",
            reply=reply,
            speech_text=reply,
            data={"requires_phone_verification": not bool(effective_phone), "order_number": active_ord},
            suggested_actions=self._general_actions(lang),
        )

    def _handle_return_status_query(
        self,
        *,
        extracted_rma: Optional[str],
        extracted_ord: Optional[str],
        effective_phone: Optional[str],
        lang: str,
    ) -> CustomerSupportQueryResponse:
        if not effective_phone:
            msg = "🔒 Please share your registered 10-digit phone number to check your return status." if lang == "en" else "🔒 रिटर्न स्थिती तपासण्यासाठी कृपया आपला नोंदणीकृत १०-अंकी मोबाईल नंबर सांगा."
            return CustomerSupportQueryResponse(
                intent="return_status",
                reply=msg,
                speech_text=msg,
                data={"requires_phone_verification": True},
                suggested_actions=self._general_actions(lang),
            )

        cust_ids = self._find_tenant_customer_ids_by_phone(effective_phone)
        q = self.db.query(OrderReturn).filter(OrderReturn.tenant_id == self.tenant_id)
        if extracted_rma:
            q = q.filter(func.upper(OrderReturn.return_number) == extracted_rma)
        elif extracted_ord:
            ord_obj = (
                self.db.query(Order)
                .filter(Order.tenant_id == self.tenant_id, func.upper(Order.order_number) == extracted_ord)
                .first()
            )
            if not ord_obj:
                return CustomerSupportQueryResponse(
                    intent="return_status",
                    reply=f"⚠️ Order '{extracted_ord}' not found.",
                    suggested_actions=self._general_actions(lang),
                )
            self._verify_customer_phone(ord_obj, effective_phone)
            q = q.filter(OrderReturn.order_id == ord_obj.id)
        elif cust_ids:
            q = q.filter(OrderReturn.customer_id.in_(cust_ids))
        else:
            return CustomerSupportQueryResponse(
                intent="return_status",
                reply="No return requests found in database for your mobile number." if lang == "en" else "आपल्या मोबाईल नंबरवर कोणतीही रिटर्न विनंती आढळली नाही.",
                suggested_actions=self._general_actions(lang),
            )

        ret = q.order_by(OrderReturn.id.desc()).first()
        if not ret or (ret.customer_id not in cust_ids and not (ret.order and ret.order.customer_id in cust_ids)):
            return CustomerSupportQueryResponse(
                intent="return_status",
                reply="No matching return request found for your verified number." if lang == "en" else "आपल्या नंबरशी जुळणारी रिटर्न विनंती सापडली नाही.",
                suggested_actions=self._general_actions(lang),
            )

        store_obj = ret.order.store if ret.order else None
        if store_obj:
            self.store_id = store_obj.id
        reply = (
            f"🔄 **Return Status - #{ret.return_number}**\n"
            + (f"• **Store:** {store_obj.name}\n" if store_obj else "")
            + f"• **Status:** `{ret.status.upper()}`\n"
            f"• **Refund Amount:** ₹{float(ret.refund_amount or ret.total_amount):,.2f}\n"
            f"• **Reason:** {ret.reason}"
        )
        return CustomerSupportQueryResponse(
            intent="return_status",
            reply=reply,
            speech_text=f"Return {ret.return_number} status is {ret.status}.",
            data={
                "return_id": ret.id,
                "return_number": ret.return_number,
                "store_id": store_obj.id if store_obj else None,
                "store_name": store_obj.name if store_obj else None,
                "status": ret.status,
                "refund_amount": float(ret.refund_amount or ret.total_amount),
            },
            suggested_actions=self._post_track_actions(lang),
        )

    def _handle_delivery_query(
        self,
        *,
        profile: Dict[str, Any],
        store_name: str,
        pincode: Optional[str],
        lang: str,
    ) -> CustomerSupportQueryResponse:
        del_methods: List[DeliveryMethod] = profile["delivery_methods"]
        all_zones: List[DeliveryZone] = profile["all_delivery_zones"]
        matching_zones: List[DeliveryZone] = profile["delivery_zones"]
        sf_setting: Optional[StorefrontSetting] = profile["sf_setting"]

        if pincode:
            served_zones = [
                z for z in all_zones if isinstance(z.pincodes, list) and pincode in [str(p).strip() for p in z.pincodes]
            ]
            if served_zones:
                zone_names = ", ".join(z.name for z in served_zones)
                reply = (
                    f"📍 **Yes! Delivery is available to pincode `{pincode}`** (Zone: {zone_names})."
                    if lang == "en"
                    else f"📍 **होय! पिनकोड `{pincode}` साठी डिलिव्हरी सेवा उपलब्ध आहे** (झोन: {zone_names})."
                )
            else:
                reply = (
                    f"📍 Pincode `{pincode}` is not listed in active delivery zones in our database."
                    if lang == "en"
                    else f"📍 पिनकोड `{pincode}` सध्या डेटाबेसमधील सक्रिय डिलिव्हरी झोनमध्ये नोंदवलेला नाही."
                )
            return CustomerSupportQueryResponse(
                intent="faq_store_info",
                reply=reply,
                speech_text=reply,
                data={"pincode": pincode, "available": bool(served_zones), "zones": [z.name for z in served_zones]},
                suggested_actions=self._general_actions(lang),
            )

        lines: List[str] = []
        if del_methods:
            for dm in del_methods:
                charge_val = getattr(dm, "cost", Decimal("0.00"))
                charge_str = f"₹{charge_val}" if charge_val else ("Free" if lang == "en" else "मोफत")
                days = dm.estimated_days or 1
                if lang == "en":
                    lines.append(f"• 🚚 **{dm.name}:** Charge: {charge_str} | ETA: {days} day(s)")
                else:
                    lines.append(f"• 🚚 **{dm.name}:** दर: {charge_str} | अंदाजे वेळ: {days} दिवस")
        if matching_zones:
            z_lines = [f"{z.name}" + (f" ({z.city})" if z.city else "") for z in matching_zones]
            lines.append(
                ("• 📍 **Service Zones:** " if lang == "en" else "• 📍 **डिलिव्हरी झोन्स:** ")
                + ", ".join(z_lines)
            )
        if sf_setting and sf_setting.shipping_policy:
            lines.append(f"• 📋 {sf_setting.shipping_policy}")

        if lines:
            title = f"🛵 **Delivery Details ({store_name})**" if lang == "en" else f"🛵 **डिलिव्हरी माहिती ({store_name})**"
            reply = f"{title}\n\n" + "\n".join(lines)
        else:
            reply = (
                f"🛵 **{store_name}**: No delivery methods or zones are configured in the database yet."
                if lang == "en"
                else f"🛵 **{store_name}**: डेटाबेसमध्ये सध्या कोणतीही डिलिव्हरी पद्धत किंवा झोन नोंदवलेला नाही."
            )

        return CustomerSupportQueryResponse(
            intent="faq_store_info",
            reply=reply,
            speech_text=reply,
            data={
                "store_id": profile["store_id"],
                "store_name": store_name,
                "delivery_methods": [
                    {"name": dm.name, "cost": float(dm.cost), "estimated_days": dm.estimated_days}
                    for dm in del_methods
                ],
                "delivery_zones": [
                    {"name": z.name, "city": z.city, "pincodes": z.pincodes}
                    for z in matching_zones
                ],
            },
            suggested_actions=self._general_actions(lang),
        )

    def _handle_account_info_query(
        self,
        *,
        effective_phone: Optional[str],
        store_name: str,
        lang: str,
    ) -> CustomerSupportQueryResponse:
        if not effective_phone:
            msg = (
                "🔒 Please share your **registered 10-digit mobile number** to check your loyalty points, wallet balance, and khata details."
                if lang == "en"
                else "🔒 तुमचे लॉयल्टी पॉइंट्स, वॉलेट शिल्लक आणि खाते तपशील पाहण्यासाठी कृपया आपला **नोंदणीकृत १०-अंकी मोबाईल नंबर** टाका."
            )
            return CustomerSupportQueryResponse(
                intent="account_info",
                reply=msg,
                speech_text=msg,
                data={"requires_phone_verification": True},
                suggested_actions=self._general_actions(lang),
            )

        cust_ids = self._find_tenant_customer_ids_by_phone(effective_phone)
        cust = (
            self.db.query(Customer)
            .filter(Customer.id.in_(cust_ids), Customer.tenant_id == self.tenant_id)
            .first()
            if cust_ids
            else None
        )
        if not cust:
            msg = (
                "No customer account found in database for your mobile number."
                if lang == "en"
                else "या मोबाईल नंबरवर डेटाबेसमध्ये ग्राहक खाते सापडले नाही."
            )
            return CustomerSupportQueryResponse(
                intent="account_info",
                reply=msg,
                suggested_actions=self._general_actions(lang),
            )

        wallet = (
            self.db.query(CustomerWallet)
            .filter(CustomerWallet.customer_id == cust.id)
            .first()
        )
        wallet_bal = float(wallet.current_balance) if wallet else 0.0
        outstanding = float(cust.outstanding_balance or 0.0)
        order_count_q = self.db.query(Order).filter(Order.tenant_id == self.tenant_id, Order.customer_id == cust.id)
        if self.store_id:
            order_count_q = order_count_q.filter(Order.store_id == self.store_id)
        store_orders_count = order_count_q.count()

        if lang == "en":
            reply = (
                f"👤 **Customer Account ({cust.name}) — {store_name}**\n\n"
                f"• ⭐ **Loyalty Points:** {cust.loyalty_points}\n"
                f"• 👛 **Wallet Balance:** ₹{wallet_bal:,.2f}\n"
                f"• 📓 **Outstanding Khata Balance:** ₹{outstanding:,.2f}\n"
                f"• 📦 **Orders at {store_name}:** {store_orders_count}"
            )
        else:
            reply = (
                f"👤 **ग्राहक खाते तपशील ({cust.name}) — {store_name}**\n\n"
                f"• ⭐ **लॉयल्टी पॉइंट्स:** {cust.loyalty_points}\n"
                f"• 👛 **वॉलेट शिल्लक:** ₹{wallet_bal:,.2f}\n"
                f"• 📓 **बाकी उधारी (Khata):** ₹{outstanding:,.2f}\n"
                f"• 📦 **{store_name} मधील ऑर्डर्स:** {store_orders_count}"
            )

        return CustomerSupportQueryResponse(
            intent="account_info",
            reply=reply,
            speech_text=reply,
            data={
                "customer_id": cust.id,
                "customer_name": cust.name,
                "store_id": self.store_id,
                "store_name": store_name,
                "loyalty_points": cust.loyalty_points,
                "wallet_balance": wallet_bal,
                "outstanding_balance": outstanding,
                "store_orders_count": store_orders_count,
            },
            suggested_actions=self._general_actions(lang),
        )

    def _handle_product_inventory_query(
        self,
        *,
        q_clean: str,
        store: Optional[Store],
        store_name: str,
        lang: str,
    ) -> Optional[CustomerSupportQueryResponse]:
        tokens = [
            re.sub(r"[^\w\u0900-\u097F]", "", tok).lower()
            for tok in q_clean.split()
        ]
        terms = [t for t in tokens if len(t) >= 2 and t not in _PRODUCT_STOPWORDS]
        if not terms:
            return None

        prod_or_filters = [Product.name.ilike(f"%{t}%") for t in terms[:4]]
        prod_and_filters = [Product.name.ilike(f"%{t}%") for t in terms[:4]]

        products: List[Product] = []
        seen_pids = set()

        # 1. Prioritize products actively stocked / registered in Inventory for the customer's assigned store
        if store:
            for match_expr in (and_(*prod_and_filters), or_(*prod_or_filters)):
                store_prods = (
                    self.db.query(Product)
                    .join(
                        Inventory,
                        and_(
                            Inventory.product_id == Product.id,
                            Inventory.store_id == store.id,
                            Inventory.tenant_id == self.tenant_id,
                            Inventory.batch_id.is_(None),
                        ),
                    )
                    .filter(
                        Product.tenant_id == self.tenant_id,
                        Product.is_active.is_(True),
                        match_expr,
                    )
                    .order_by(Inventory.quantity.desc(), Product.id.desc())
                    .limit(5)
                    .all()
                )
                for p in store_prods:
                    if p.id not in seen_pids:
                        seen_pids.add(p.id)
                        products.append(p)
                if len(products) >= 5:
                    break

        # 2. Fill remaining slots from active tenant catalog if < 5 store inventory matches
        if len(products) < 5:
            for match_expr in (and_(*prod_and_filters), or_(*prod_or_filters)):
                cat_prods = (
                    self.db.query(Product)
                    .filter(
                        Product.tenant_id == self.tenant_id,
                        Product.is_active.is_(True),
                        match_expr,
                    )
                    .order_by(Product.id.desc())
                    .limit(5)
                    .all()
                )
                for p in cat_prods:
                    if p.id not in seen_pids:
                        seen_pids.add(p.id)
                        products.append(p)
                    if len(products) >= 5:
                        break
                if len(products) >= 5:
                    break
        if not products:
            reply = (
                f"🔍 No matching active products found in {store_name}'s database catalog."
                if lang == "en"
                else f"🔍 {store_name} च्या डेटाबेस कॅटलॉगमध्ये संबंधित उत्पादन सापडले नाही."
            )
            return CustomerSupportQueryResponse(
                intent="product_inquiry",
                reply=reply,
                data={"store_id": self.store_id, "store_name": store_name, "products": []},
                suggested_actions=self._general_actions(lang),
            )

        prod_ids = [p.id for p in products]
        inv_map: Dict[int, Decimal] = {}
        if store:
            inv_rows = (
                self.db.query(Inventory.product_id, func.coalesce(func.sum(Inventory.quantity), 0))
                .filter(
                    Inventory.tenant_id == self.tenant_id,
                    Inventory.store_id == store.id,
                    Inventory.product_id.in_(prod_ids),
                    Inventory.batch_id.is_(None),
                )
                .group_by(Inventory.product_id)
                .all()
            )
            inv_map = {int(pid): to_decimal_quantity(qty) for pid, qty in inv_rows}

        lines = []
        prod_data = []
        for p in products:
            stock_qty = inv_map.get(p.id, Decimal("0"))
            in_stock = stock_qty > Decimal("0")
            stock_display = serialize_quantity_json(stock_qty)
            stock_label = (
                f"In Stock ({stock_display:g} {p.unit})"
                if in_stock
                else ("Out of Stock" if lang == "en" else "स्टॉक उपलब्ध नाही")
            )
            lines.append(
                f"• 📦 **{p.name}** — **₹{float(p.selling_price):,.2f}** / {p.unit} ({stock_label})"
            )
            prod_data.append(
                {
                    "product_id": p.id,
                    "name": p.name,
                    "sku": p.sku,
                    "selling_price": float(p.selling_price),
                    "unit": p.unit,
                    "store_id": store.id if store else None,
                    "stock_quantity": stock_display,
                    "in_stock": in_stock,
                }
            )

        header = (
            f"🛒 **Live Store Catalog & Stock ({store_name})**"
            if lang == "en"
            else f"🛒 **{store_name} - थेट वस्तू दर व स्टॉक माहिती**"
        )
        reply = f"{header}\n\n" + "\n".join(lines)
        return CustomerSupportQueryResponse(
            intent="product_inquiry",
            reply=reply,
            speech_text=reply,
            data={"store_id": store.id if store else None, "store_name": store_name, "products": prod_data},
            suggested_actions=self._general_actions(lang),
        )

    # --------------------------------------------------------------------------
    # FORMATTING HELPERS (STORE-AWARE, NO HARDCODED NUMBERS OR POLICIES)
    # --------------------------------------------------------------------------

    @staticmethod
    def _general_actions(lang: str) -> List[str]:
        if lang == "en":
            return ["Track Order", "Download Tax Invoice", "Store Hours & Address", "Talk to Manager"]
        if lang == "hi":
            return ["ऑर्डर ट्रैक करें", "टैक्स इनवॉइस डाउनलोड", "दुकान का पता व समय", "मैनेजर से बात करें"]
        return ["ऑर्डर ट्रॅक करा", "जीएसटी बिल डाऊनलोड", "दुकान वेळ व पत्ता", "मॅनेजरशी बोला"]

    @staticmethod
    def _post_track_actions(lang: str) -> List[str]:
        if lang == "en":
            return ["Download Tax Invoice", "Check return status", "Talk to Manager"]
        return ["जीएसटी बिल डाऊनलोड", "रिटर्न स्थिती तपासा", "मॅनेजरशी बोला"]

    @staticmethod
    def _format_order_track_reply(
        track_data: CustomerOrderTrackResponse, store_name: str, lang: str
    ) -> str:
        if lang == "en":
            reply = (
                f"📦 **Order Status - #{track_data.order_number}**\n\n"
                f"• **Store:** {store_name}\n"
                f"• **Status:** `{track_data.status.upper()}`\n"
                f"• **Details:** {track_data.status_description}\n"
                f"• **Total:** ₹{track_data.total_amount:,.2f}\n"
                f"• **Order Date:** {track_data.order_date.strftime('%d %b %Y, %I:%M %p')}\n"
            )
            if track_data.delivery_partner:
                reply += f"• **Delivery Partner:** {track_data.delivery_partner}\n"
            if track_data.tracking_number:
                reply += f"• **Tracking #:** `{track_data.tracking_number}`\n"
            if track_data.estimated_delivery:
                reply += f"• **ETA:** {track_data.estimated_delivery}\n"
            return reply

        reply = (
            f"📦 **ऑर्डर स्थिती (Order Status) - #{track_data.order_number}**\n\n"
            f"• 🏪 **स्टोअर:** {store_name}\n"
            f"• **सध्याची स्थिती:** **{track_data.status.upper()}**\n"
            f"• **तपशील:** {track_data.status_description}\n"
            f"• **एकूण रक्कम:** ₹{track_data.total_amount:,.2f}\n"
            f"• **ऑर्डर दिनांक:** {track_data.order_date.strftime('%d %b %Y, %I:%M %p')}\n"
        )
        if track_data.delivery_partner:
            reply += f"• **डिलिव्हरी पार्टनर:** {track_data.delivery_partner}\n"
        if track_data.tracking_number:
            reply += f"• **ट्रॅकिंग नंबर:** `{track_data.tracking_number}`\n"
        if track_data.estimated_delivery:
            reply += f"• **अंदाजे वेळ:** {track_data.estimated_delivery}\n"
        return reply

    @staticmethod
    def _track_speech(track_data: CustomerOrderTrackResponse, store_name: str, lang: str) -> str:
        if lang == "en":
            return f"Order {track_data.order_number} from {store_name} is currently {track_data.status}."
        return f"आपली {store_name} ची ऑर्डर क्रमांक {track_data.order_number} सध्या {track_data.status} स्थितीत आहे."

    @staticmethod
    def _no_order_for_phone_reply(phone: str, store_name: str, store_phone: Optional[str], lang: str) -> str:
        if lang == "en":
            return f"📱 Phone `{phone}` verified for **{store_name}**, but no orders were found in the database for this number."
        return (
            f"📱 **मोबाईल नंबर नोंदवला गेला: {phone} ({store_name})**\n\n"
            f"या नंबरवर डेटाबेसमध्ये सध्या कोणतीही ऑर्डर सापडली नाही.\n"
            + (f"📞 स्टोअर संपर्क: `{store_phone}`" if store_phone else "")
        )

    @staticmethod
    def _how_to_order_reply_from_db(profile: Dict[str, Any], lang: str) -> str:
        store_name = profile["store_name"] or "Store"
        wa_setting: Optional[WhatsAppSetting] = profile["wa_setting"]
        wa_phone = profile["wa_phone"]
        sf_setting: Optional[StorefrontSetting] = profile["sf_setting"]

        channels: List[str] = []
        if wa_setting and wa_setting.is_enabled and wa_setting.ai_ordering_enabled and wa_phone:
            channels.append(
                f"1. 💬 **WhatsApp:** `{wa_phone}`"
                if lang == "en"
                else f"1. 💬 **WhatsApp द्वारे ऑर्डर:** `{wa_phone}` वर किराणा यादी पाठवा."
            )
        if sf_setting and sf_setting.is_online:
            channels.append(
                "2. 🌐 **Online Storefront:** Add items to cart and checkout."
                if lang == "en"
                else "2. 🌐 **ऑनलाइन स्टोअरफ्रंटवरून:** कार्टमध्ये वस्तू जोडून ऑर्डर करा."
            )
        if profile["address"]:
            channels.append(
                f"3. 🏪 **Visit Store:** {profile['address']}"
                if lang == "en"
                else f"3. 🏪 **थेट स्टोअरला भेट द्या:** {profile['address']}"
            )
        if not channels:
            return (
                f"🛒 **{store_name}**: Ordering channels are not yet configured in the database."
                if lang == "en"
                else f"🛒 **{store_name}**: ऑर्डरिंग माध्यमे सध्या डेटाबेसमध्ये नोंदवलेली नाहीत."
            )
        header = f"🛒 **How to Order ({store_name})**" if lang == "en" else f"🛒 **ऑर्डर कशी करावी? ({store_name})**"
        return f"{header}\n\n" + "\n".join(channels)

    @staticmethod
    def _greeting_reply(store_name: str, lang: str) -> str:
        if lang == "en":
            return (
                f"🙏 **Hello! Welcome to {store_name} AI Customer Support.**\n\n"
                "I am connected directly to your store's database to help with:\n"
                "1. 📦 **Live Order Tracking & Invoice PDF**\n"
                "2. 🔄 **Self-Service Returns & Status**\n"
                "3. 🏪 **Store Address, Hours, Manager Contact & Offers**\n"
                "4. 🛒 **Live Product Stock & Account Balance**"
            )
        return (
            f"🙏 **नमस्कार! मी {store_name} चा AI ग्राहक सेवा सहाय्यक आहे.**\n\n"
            "मी थेट स्टोअर डेटाबेसशी जोडलेला असून तुम्हाला पुढील माहिती देऊ शकतो:\n"
            "1. 📦 **ऑर्डर ट्रॅकिंग व टॅक्स इनव्हॉइस PDF**\n"
            "2. 🔄 **रिटर्न विनंती व स्थिती**\n"
            "3. 🏪 **स्टोअर पत्ता, वेळ, मॅनेजर संपर्क व चालू ऑफर्स**\n"
            "4. 🛒 **स्टोअरमधील वस्तूंचा स्टॉक, लॉयल्टी पॉइंट्स व वॉलेट शिल्लक**"
        )

    @staticmethod
    def _fallback_reply(store_name: str, store_phone: Optional[str], lang: str) -> str:
        if lang == "en":
            contact = f"Call `{store_phone}`" if store_phone else f"select an option for {store_name}"
            return f"🙏 **{store_name} Support**\n\nAsk about order tracking, GST invoice, returns, product stock, or {contact}."
        contact = f"किंवा `{store_phone}` वर संपर्क साधा" if store_phone else ""
        return (
            f"🙏 **{store_name} ग्राहक सेवा**\n\n"
            f"कृपया ऑर्डर ट्रॅकिंग, बिल डाऊनलोड, रिटर्न, स्टोअर वेळ/पत्ता किंवा वस्तू स्टॉकबद्दल विचारा {contact}."
        )

    def _get_status_description(
        self, order_status: str, delivery_status: Optional[str], eta: Optional[str], lang: str = "mr"
    ) -> str:
        s = order_status.lower()
        if lang == "en":
            if s in ["confirmed", "processing"]:
                return "Your order is being packed at the store."
            if s in ["dispatched", "out_for_delivery"] or delivery_status == "out_for_delivery":
                return f"Your order is out for delivery.{f' ETA: {eta}' if eta else ''}"
            if s in ["delivered", "completed"] or delivery_status == "delivered":
                return "Your order has been delivered."
            if s == "cancelled":
                return "This order has been cancelled."
            return f"Order status: {order_status.title()}."

        if s in ["confirmed", "processing"]:
            return "आपली ऑर्डर दुकानात पॅक केली जात आहे (Packing in Progress)."
        elif s in ["dispatched", "out_for_delivery"] or delivery_status == "out_for_delivery":
            return f"आपली ऑर्डर डिलिव्हरीसाठी बाहेर पडली आहे (Out for Delivery). {f'अंदाजे वेळ: {eta}' if eta else ''}"
        elif s in ["delivered", "completed"] or delivery_status == "delivered":
            return "आपली ऑर्डर यशस्वीरीत्या पोहोचवली गेली आहे (Delivered). खरेदीबद्दल धन्यवाद!"
        elif s == "cancelled":
            return "ही ऑर्डर रद्द करण्यात आली आहे (Cancelled)."
        return f"ऑर्डर स्थिती: {order_status.title()}."
