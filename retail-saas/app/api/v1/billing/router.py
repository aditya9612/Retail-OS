from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.models.user import User
from app.schemas.billing import (
    InvoiceCreate,
    InvoicePreviewRequest,
    InvoicePreviewResponse,
    PendingCartOrderRequest,
    PendingCartOrderResponse,
    PendingOrderCompleteRequest,
    PendingOrderFailRequest,
    PendingOrderFailResponse,
    PendingOrderListResponse,
    PendingOrderStatusResponse,
    ReturnItemRequest,
    TenderChangeRequest,
    TenderChangeResponse,
)
from app.schemas.order import InvoiceResponse
from app.schemas.cart import (
    CartBillInfoUpdate,
    CartCustomerResponse,
    CartCustomerSetRequest,
    CartDiscountApply,
    CartItemCreate,
    CartItemListResponse,
    CartItemUpdate,
    CartScanRequest,
    CartStockValidationResponse,
    CartSummaryResponse,
)
from app.schemas.printer import PrintJobRequest, PrintJobResponse
from app.schemas.pos_held_cart import (
    POSHeldCartListResponse,
    POSHeldCartResponse,
    POSHoldCartRequest,
    POSRecallCartRequest,
)
from app.services.billing_service import BillingService
from app.services.cart_service import CartService
from app.services.pos_held_cart_service import POSHeldCartService


router = APIRouter(
    prefix="/billing",
    tags=["billing"],
)


def _to_cart_response(
    cart: dict,
) -> CartSummaryResponse:
    gst_amount = Decimal(
        str(cart.get("gst_amount", "0.00"))
    )
    cgst_amount = Decimal(
        str(cart.get("cgst_amount", "0.00"))
    )
    sgst_amount = Decimal(
        str(cart.get("sgst_amount", "0.00"))
    )
    igst_amount = Decimal(
        str(cart.get("igst_amount", "0.00"))
    )
    same_state = bool(
        cart.get("same_state", True)
    )

    if same_state:
        if igst_amount != Decimal("0.00"):
            raise AppException(
                "IGST must be zero for intra-state billing"
            )

        if cgst_amount + sgst_amount != gst_amount:
            raise AppException(
                "Total GST amount does not match the sum of CGST and SGST amounts"
            )
    else:
        if (
            cgst_amount != Decimal("0.00")
            or sgst_amount != Decimal("0.00")
        ):
            raise AppException(
                "CGST and SGST must be zero for inter-state billing"
            )

        if igst_amount != gst_amount:
            raise AppException(
                "Total GST amount does not match IGST amount"
            )

    return CartSummaryResponse(
        cart_id=cart.get("cart_id"),
        store_id=int(
            cart.get("store_id") or 0
        ),
        customer_id=cart.get("customer_id"),
        items=[
            {
                **item,
                "cart_item_id": item.get("cart_item_id", idx + 1),
                "cart_id": cart.get("cart_id"),
                "quantity": Decimal(
                    item["quantity"]
                ),
                "unit_price": Decimal(
                    item["unit_price"]
                ),
                "discount": Decimal(
                    item.get("discount", "0.00")
                ),
                "gst_rate": Decimal(
                    item["gst_rate"]
                ),
                "gst_amount": Decimal(
                    item["gst_amount"]
                ),
                "cgst_amount": Decimal(
                    item["cgst_amount"]
                ),
                "sgst_amount": Decimal(
                    item["sgst_amount"]
                ),
                "igst_amount": Decimal(
                    item["igst_amount"]
                ),
                "total_amount": Decimal(
                    item["total_amount"]
                ),
            }
            for idx, item in enumerate(cart.get("items", []))
        ],
        subtotal=Decimal(
            str(cart.get("subtotal", "0.00"))
        ),
        discount_amount=Decimal(
            str(
                cart.get(
                    "discount_amount",
                    "0.00",
                )
            )
        ),
        gst_amount=gst_amount,
        cgst_amount=cgst_amount,
        sgst_amount=sgst_amount,
        igst_amount=igst_amount,
        grand_total=Decimal(
            str(
                cart.get(
                    "grand_total",
                    "0.00",
                )
            )
        ),
        same_state=same_state,
        coupon_code=cart.get("coupon_code"),
        store_name=cart.get("store_name"),
        store_address=cart.get("store_address"),
        store_phone=cart.get("store_phone"),
        store_gstin=cart.get("store_gstin"),
        store_state=cart.get("store_state"),
        store_upi_id=cart.get("store_upi_id"),
        store_upi_payee_name=cart.get("store_upi_payee_name"),
        customer_name=cart.get("customer_name"),
        customer_phone=cart.get("customer_phone"),
        customer_email=cart.get("customer_email"),
        customer_gstin=cart.get("customer_gstin"),
        customer_address=cart.get("customer_address"),
        payment_method=cart.get("payment_method") or "cash",
        place_of_supply=cart.get("place_of_supply"),
        bill_date=cart.get("bill_date"),
        notes=cart.get("notes"),
        total_items=int(cart.get("total_items", len(cart.get("items", [])))),
        total_quantity=Decimal(str(cart.get("total_quantity", "0.000"))),
        pending_order_id=cart.get("pending_order_id"),
        pending_order_number=cart.get("pending_order_number"),
        payment_id=cart.get("payment_id"),
    )


def _ensure_price_override_allowed(
    user: User,
    db: Session,
    tenant_id: int,
    product_id: int,
    unit_price: Decimal | None,
    variant_id: int | None = None,
    supervisor_override_token: str | None = None,
) -> None:
    if unit_price is None:
        return

    if unit_price <= 0:
        raise AppException(
            "Unit price must be greater than zero"
        )

    product = (
        db.query(Product)
        .filter(
            Product.id == product_id,
            Product.tenant_id == tenant_id,
        )
        .first()
    )

    if not product:
        raise AppException(
            "Product not found"
        )

    if hasattr(product, "is_active") and not product.is_active:
        raise AppException(
            "Product is inactive"
        )

    reference_price = product.selling_price
    if variant_id is not None:
        variant = (
            db.query(ProductVariant)
            .filter(
                ProductVariant.id == variant_id,
                ProductVariant.product_id == product_id,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )
        if not variant:
            raise AppException(
                "Product variant not found"
            )
        if not variant.is_active:
            raise AppException(
                "Product variant is inactive"
            )
        if variant.selling_price is not None:
            reference_price = variant.selling_price

    if unit_price != reference_price:
        permissions = (
            user.role.permissions
            if user.role
            else []
        )

        if (
            "*" not in permissions
            and "billing:price_override"
            not in permissions
            and not is_tenant_wide_authorized(user, db)
        ):
            if supervisor_override_token:
                from app.services.auth_service import AuthService

                AuthService(db).consume_supervisor_override_token(
                    user,
                    supervisor_override_token,
                    expected_actions={"price_override", "discount"},
                    resource_id=product_id,
                )
            else:
                raise ForbiddenException(
                    "Price override not allowed for your role"
                )

        cost_price = product.cost_price or Decimal("0.00")
        if cost_price > 0 and unit_price < cost_price:
            raise AppException(
                f"Unit price cannot be lower than product cost price ({cost_price:.2f})"
            )


def _resolve_cart_store(
    db: Session,
    user: User,
    cart_svc: CartService,
    requested_store_id: Optional[int] = None,
    *,
    allow_tenant_default: bool = False,
    cross_store_msg: str = "Access denied: cannot access another store's cart",
) -> Optional[int]:
    if allow_tenant_default:
        return resolve_authorized_store_id(
            db,
            user,
            requested_store_id,
            allow_tenant_default=True,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg=cross_store_msg,
        )
    return resolve_effective_store_id(
        db,
        user,
        requested_store_id,
        missing_store_msg="Access denied: user has no assigned store",
        cross_store_msg=cross_store_msg,
    )


def _apply_empty_store_context(cart: dict, effective_store_id: Optional[int]) -> dict:
    if effective_store_id is not None and not cart.get("store_id"):
        cart["store_id"] = effective_store_id
    return cart


@router.post(
    "/cart/add-item",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_add_item(
    payload: CartItemCreate,
    store_id: Optional[int] = Query(default=None, gt=0),
    same_state: Optional[bool] = Query(default=None),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(
        require_permission("billing:create")
    ),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id or store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot add cart items for another store",
    )

    effective_same_state = payload.same_state if payload.same_state is not None else (same_state if same_state is not None else True)

    _ensure_price_override_allowed(
        user,
        db,
        user.tenant_id,
        payload.product_id,
        payload.unit_price,
        variant_id=payload.variant_id,
        supervisor_override_token=getattr(payload, "supervisor_override_token", None),
    )

    cart = cart_svc.add_item(
        user.tenant_id,
        user.id,
        effective_store_id,
        payload.product_id,
        payload.quantity,
        payload.unit_price,
        payload.discount,
        effective_same_state,
        variant_id=payload.variant_id,
        cart_id=payload.cart_id or cart_id,
    )

    return _to_cart_response(cart)


@router.post(
    "/cart/scan",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_scan_item(
    payload: CartScanRequest,
    store_id: Optional[int] = Query(default=None, gt=0),
    same_state: Optional[bool] = Query(default=None),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Rapid barcode/SKU scanner endpoint: Looks up product by barcode or SKU and adds/increments it in active cart."""
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id or store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot add cart items for another store",
    )

    effective_same_state = payload.same_state if payload.same_state is not None else (same_state if same_state is not None else True)

    cart = cart_svc.scan_barcode(
        tenant_id=user.tenant_id,
        user_id=user.id,
        store_id=effective_store_id,
        barcode=payload.barcode,
        sku=payload.sku,
        quantity=payload.quantity,
        unit_price=payload.unit_price,
        discount=payload.discount,
        same_state=effective_same_state,
        price_override_validator=lambda pid, up, vid: _ensure_price_override_allowed(
            user,
            db,
            user.tenant_id,
            pid,
            up,
            variant_id=vid,
            supervisor_override_token=getattr(payload, "supervisor_override_token", None),
        ),
        cart_id=payload.cart_id or cart_id,
    )

    return _to_cart_response(cart)


@router.put(
    "/cart/update-item",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_update_item(
    payload: CartItemUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(
        require_permission("billing:update")
    ),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id or store_id,
        cross_store_msg="Access denied: cannot modify another store's cart",
    )

    if payload.quantity is not None and payload.quantity == Decimal("0"):
        cart = cart_svc.remove_item(
            user.tenant_id,
            user.id,
            payload.product_id,
            variant_id=payload.variant_id,
            store_id=effective_store_id,
            cart_id=payload.cart_id or cart_id,
        )
        return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))

    _ensure_price_override_allowed(
        user,
        db,
        user.tenant_id,
        payload.product_id,
        payload.unit_price,
        variant_id=payload.variant_id,
        supervisor_override_token=getattr(payload, "supervisor_override_token", None),
    )

    cart = cart_svc.update_item(
        user.tenant_id,
        user.id,
        payload.product_id,
        payload.quantity,
        payload.unit_price,
        payload.discount,
        variant_id=payload.variant_id,
        store_id=effective_store_id,
        same_state=payload.same_state,
        cart_id=payload.cart_id or cart_id,
    )

    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.delete(
    "/cart/remove-item",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_remove_item(
    product_id: int = Query(..., gt=0),
    variant_id: Optional[int] = Query(default=None, gt=0),
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(
        require_permission("billing:delete")
    ),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot modify another store's cart",
    )
    cart = cart_svc.remove_item(
        user.tenant_id,
        user.id,
        product_id,
        variant_id=variant_id,
        store_id=effective_store_id,
        cart_id=cart_id,
    )

    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.delete(
    "/cart/clear",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_clear(
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    force: bool = Query(
        default=False,
        description="If true, discards active cart and cancels any linked pending order even when switching stores.",
    ),
    user: User = Depends(require_permission("billing:delete")),
    db: Session = Depends(get_db),
):
    """Empties/discards the current active cart completely (and cancels any linked unpaid pending order)."""
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot clear another store's cart",
    )
    cart_svc.clear_cart(user.tenant_id, user.id, store_id=effective_store_id, force=force, cart_id=cart_id)
    empty_cart = cart_svc.get_cart(user.tenant_id, user.id, store_id=effective_store_id, cart_id=cart_id)
    return _to_cart_response(_apply_empty_store_context(empty_cart, effective_store_id))


@router.get(
    "/cart",
    response_model=CartSummaryResponse,
)
def get_cart(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Return the current cart for this store",
    ),
    cart_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Return a specific cart by cart identifier",
    ),
    user: User = Depends(
        require_permission("billing:read")
    ),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot view another store's cart",
    )

    cart = cart_svc.get_cart(
        user.tenant_id,
        user.id,
        store_id=effective_store_id,
        cart_id=cart_id,
    )
    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.get(
    "/cart/{cart_id}/items",
    response_model=CartItemListResponse,
)
def list_cart_items(
    cart_id: int,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    """Retrieve items belonging to a specific cart."""
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot view another store's cart",
    )

    cart = cart_svc.get_cart(
        user.tenant_id,
        user.id,
        store_id=effective_store_id,
        cart_id=cart_id,
    )

    if not cart.get("cart_id"):
        raise NotFoundException(f"Cart {cart_id} not found")

    return CartItemListResponse(
        cart_id=int(cart["cart_id"]),
        store_id=int(cart.get("store_id") or 0),
        total_items=len(cart.get("items", [])),
        items=[
            {
                **item,
                "cart_item_id": item.get("cart_item_id", idx + 1),
                "cart_id": cart.get("cart_id"),
                "quantity": Decimal(item["quantity"]),
                "unit_price": Decimal(item["unit_price"]),
                "discount": Decimal(item.get("discount", "0.00")),
                "gst_rate": Decimal(item["gst_rate"]),
                "gst_amount": Decimal(item["gst_amount"]),
                "cgst_amount": Decimal(item["cgst_amount"]),
                "sgst_amount": Decimal(item["sgst_amount"]),
                "igst_amount": Decimal(item["igst_amount"]),
                "total_amount": Decimal(item["total_amount"]),
            }
            for idx, item in enumerate(cart.get("items", []))
        ],
    )


@router.put(
    "/cart/bill-info",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def update_cart_bill_info(
    payload: CartBillInfoUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Updates POS Current Order bill information fields (customer info, payment method, GST place of supply, notes)."""
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id or store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot update bill info for another store",
    )
    bill_data = payload.model_dump(exclude_unset=True)
    bill_data.pop("store_id", None)
    cart = cart_svc.update_bill_info(
        user.tenant_id,
        user.id,
        effective_store_id,
        bill_data,
        cart_id=payload.cart_id or cart_id,
    )
    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.post(
    "/cart/customer",
    response_model=CartCustomerResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_set_customer(
    payload: CartCustomerSetRequest,
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Associates a customer to the active cart by ID or phone number."""
    from app.models.customer import Customer
    from app.services.customer_service import CustomerService

    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot modify another store's cart",
    )

    customer_obj = None
    if payload.customer_id:
        customer_obj = (
            db.query(Customer)
            .filter(
                Customer.id == payload.customer_id,
                Customer.tenant_id == user.tenant_id,
            )
            .first()
        )
        if not customer_obj:
            raise NotFoundException(f"Customer {payload.customer_id} not found")
    elif payload.phone:
        clean_phone = payload.phone.strip()
        customer_obj = (
            db.query(Customer)
            .filter(
                Customer.tenant_id == user.tenant_id,
                Customer.phone == clean_phone,
            )
            .first()
        )
        if not customer_obj:
            raise NotFoundException(f"Customer with phone '{clean_phone}' not found")
    else:
        raise AppException("Either customer_id or phone must be provided")

    if effective_store_id is not None:
        customer_obj = CustomerService(db).get_customer(
            user.tenant_id,
            customer_obj.id,
            user=user,
            store_id=effective_store_id,
        )

    cart = cart_svc.set_customer(
        user.tenant_id,
        user.id,
        customer_obj.id,
        store_id=effective_store_id,
        cart_id=payload.cart_id or cart_id,
    )

    return CartCustomerResponse(
        customer_id=customer_obj.id,
        name=customer_obj.name,
        phone=customer_obj.phone,
        email=customer_obj.email,
        loyalty_points=getattr(customer_obj, "loyalty_points", Decimal("0.00")),
        credit_balance=getattr(customer_obj, "wallet_balance", getattr(customer_obj, "credit_limit", Decimal("0.00"))),
        cart=_to_cart_response(_apply_empty_store_context(cart, effective_store_id)),
    )


@router.delete(
    "/cart/customer",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_remove_customer(
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    force: bool = Query(
        default=False,
        description="If true and active cart belongs to another store, resets stale cart for the requested store.",
    ),
    user: User = Depends(require_permission("billing:delete")),
    db: Session = Depends(get_db),
):
    """Detaches/removes the customer from the active cart."""
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot modify another store's cart",
    )
    cart = cart_svc.clear_customer(user.tenant_id, user.id, store_id=effective_store_id, force=force, cart_id=cart_id)
    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.get(
    "/cart/validate-stock",
    response_model=CartStockValidationResponse,
)
def cart_validate_stock(
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    """Validates real-time inventory availability for all items in the active cart before checkout."""
    cart_svc = CartService(db)
    scoped_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        allow_tenant_default=False,
        cross_store_msg="Access denied: cannot validate stock for another store",
    )
    cart_store_id = cart_svc.get_cart(user.tenant_id, user.id, store_id=scoped_store_id, cart_id=cart_id).get("store_id")
    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        scoped_store_id or cart_store_id,
        allow_tenant_default=True,
        require_active=False,
        cross_store_msg="Access denied: cannot validate stock for another store",
    )
    return cart_svc.validate_stock(
        tenant_id=user.tenant_id,
        user_id=user.id,
        store_id=effective_store_id,
        cart_id=cart_id,
    )


@router.post(
    "/cart/apply-discount",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def cart_apply_discount(
    payload: CartDiscountApply,
    store_id: Optional[int] = Query(default=None, gt=0),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Cart identifier to target a specific cart"),
    user: User = Depends(
        require_permission("billing:create")
    ),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot apply discount to another store's cart",
    )
    cart = cart_svc.apply_discount(
        user.tenant_id,
        user.id,
        payload.discount_type,
        payload.value,
        payload.coupon_code,
        store_id=effective_store_id,
        user=user,
        cart_id=payload.cart_id or cart_id,
    )

    return _to_cart_response(_apply_empty_store_context(cart, effective_store_id))


@router.post(
    "/preview",
    response_model=InvoicePreviewResponse,
)
def billing_preview(
    payload: InvoicePreviewRequest,
    user: User = Depends(require_permission("billing:create", "invoices:create")),
    db: Session = Depends(get_db),
):
    """Previews invoice totals, product metadata, GST split, and live store stock before POS checkout."""
    return BillingService(db).preview_invoice(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


@router.post(
    "/checkout",
    response_model=InvoiceResponse,
    status_code=201,
    dependencies=[Depends(require_operational_write)],
)
def billing_checkout(
    payload: InvoiceCreate,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Direct POS Checkout: Finalizes sale directly from active cart or provided line items, creating an invoice and linking payments."""
    cart_svc = CartService(db)
    scoped_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id,
        allow_tenant_default=False,
        cross_store_msg="Access denied: cannot create invoice for another store",
    )
    cart_store_id = cart_svc.get_cart(user.tenant_id, user.id, store_id=scoped_store_id).get("store_id")
    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        scoped_store_id or cart_store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot create invoice for another store",
    )

    payload.store_id = effective_store_id
    return BillingService(db).create_invoice_from_cart(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


@router.post(
    "/cart/pending-order",
    response_model=PendingCartOrderResponse,
    status_code=201,
    dependencies=[Depends(require_operational_write)],
    summary="Create Pending POS Order & Store UPI QR Before Payment",
)
def billing_create_pending_order(
    payload: PendingCartOrderRequest,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Creates a pending POS order + pending payment from the active cart/items and returns store-specific UPI QR."""
    cart_svc = CartService(db)
    scoped_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot create pending order for another store",
    )
    payload.store_id = scoped_store_id
    return BillingService(db).create_pending_order_from_cart(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


@router.put(
    "/cart/pending-order/{order_id}",
    response_model=PendingCartOrderResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Pending POS Order & Refresh UPI QR",
    description="Updates an existing unpaid pending POS order's items, customer, discount, and QR payload in place.",
)
def billing_update_pending_order(
    order_id: int,
    payload: PendingCartOrderRequest,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    cart_svc = CartService(db)
    scoped_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        payload.store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot update pending order for another store",
    )
    payload.store_id = scoped_store_id
    return BillingService(db).update_pending_order(
        user.tenant_id,
        user.id,
        order_id,
        payload,
        user=user,
    )


@router.get(
    "/pending-orders/{order_id}/status",
    response_model=PendingOrderStatusResponse,
    summary="Poll Pending Order / UPI Payment Verification Status",
    description="Checks live payment settlement and webhook verification status for a pending POS order.",
)
def billing_get_pending_order_status(
    order_id: int,
    force_check: bool = Query(default=False, description="Force reconciliation against gateway webhook logs"),
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    return BillingService(db).get_pending_order_status(
        user.tenant_id,
        user.id,
        order_id,
        force_check=force_check,
        user=user,
    )


@router.get(
    "/pending-orders",
    response_model=PendingOrderListResponse,
    summary="List Pending POS Orders",
    description="Lists unpaid/pending POS orders awaiting UPI or card completion for the active store.",
)
def list_pending_pos_orders(
    store_id: Optional[int] = Query(default=None, gt=0, description="Filter pending orders by store ID"),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100, description="Search by order number, customer name, or phone"),
    date_from: Optional[datetime] = Query(default=None, description="Filter orders created on or after date/timestamp"),
    date_to: Optional[datetime] = Query(default=None, description="Filter orders created on or before date/timestamp"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must be earlier than or equal to date_to")
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view pending orders for another store",
    )
    return BillingService(db).list_pending_orders(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
        user=user,
    )


@router.post(
    "/pending-orders/{order_id}/complete",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Verify Payment & Complete Pending Order Into Invoice",
)
def billing_complete_pending_order(
    order_id: int,
    payload: PendingOrderCompleteRequest,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Verifies UPI/card/cash payment for a pending order, deducts store stock atomically, and issues the final invoice."""
    return BillingService(db).complete_pending_order(
        user.tenant_id,
        user.id,
        order_id,
        payload,
        user=user,
    )


@router.post(
    "/pending-orders/{order_id}/fail",
    response_model=PendingOrderFailResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Mark Pending Payment Failed / Cancel Pending Order",
)
def billing_fail_pending_order(
    order_id: int,
    payload: PendingOrderFailRequest,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Cancels an unpaid pending order and marks pending payment(s) as failed without deducting stock or creating a sale."""
    return BillingService(db).fail_pending_order(
        user.tenant_id,
        user.id,
        order_id,
        payload,
        user=user,
    )


@router.post(
    "/returns",
    response_model=dict,
    dependencies=[Depends(require_operational_write)],
)
def process_item_return(
    payload: ReturnItemRequest,
    user: User = Depends(
        require_permission("billing:refund")
    ),
    db: Session = Depends(get_db),
):
    return BillingService(db).process_return(
        user.tenant_id,
        payload.invoice_id,
        payload.product_id,
        payload.return_quantity,
        payload.reason,
        user=user,
        condition=payload.condition,
        idempotency_key=payload.idempotency_key,
        issue_credit_note=payload.issue_credit_note,
        refund_method=payload.refund_method,
    )


# ============================================================================
# POS HOLD / PARK CART ENDPOINTS (Phase 4.2)
# ============================================================================

@router.post(
    "/cart/hold",
    response_model=POSHeldCartResponse,
    dependencies=[Depends(require_operational_write)],
)
def hold_cart(
    payload: POSHoldCartRequest,
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Parks the user's active cart and assigns a unique hold reference."""
    return POSHeldCartService(db).hold_active_cart(user, payload)


@router.get(
    "/cart/held",
    response_model=POSHeldCartListResponse,
)
def list_held_carts(
    store_id: Optional[int] = Query(default=None, gt=0),
    status: Optional[Literal["held", "recalled", "cancelled", "expired", "all"]] = Query(default="held"),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100),
    user_id: Optional[int] = Query(default=None, gt=0, description="Filter held carts by cashier user ID"),
    date_from: Optional[datetime] = Query(default=None, description="Filter held carts created on or after date/timestamp"),
    date_to: Optional[datetime] = Query(default=None, description="Filter held carts created on or before date/timestamp"),
    page: int = Query(default=1, gt=0),
    page_size: int = Query(default=20, gt=0, le=100),
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    """Lists held/parked carts for the tenant/store."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must be earlier than or equal to date_to")
    return POSHeldCartService(db).list_held_carts(
        user,
        store_id=store_id,
        status=status,
        search=search,
        user_id=user_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/cart/held/{hold_id}",
    response_model=POSHeldCartResponse,
)
def get_held_cart(
    hold_id: int,
    user: User = Depends(require_permission("billing:read")),
    db: Session = Depends(get_db),
):
    """Retrieves specific held cart details."""
    return POSHeldCartService(db).get_held_cart(user, hold_id)


@router.post(
    "/cart/held/{hold_id}/recall",
    response_model=CartSummaryResponse,
    dependencies=[Depends(require_operational_write)],
)
def recall_held_cart(
    hold_id: int,
    payload: POSRecallCartRequest = POSRecallCartRequest(),
    user: User = Depends(require_permission("billing:create")),
    db: Session = Depends(get_db),
):
    """Restores a held cart back into the active cart for checkout."""
    recalled_cart = POSHeldCartService(db).recall_held_cart(user, hold_id, payload)
    return _to_cart_response(recalled_cart)


@router.delete(
    "/cart/held/{hold_id}",
    response_model=POSHeldCartResponse,
    dependencies=[Depends(require_operational_write)],
)
def cancel_held_cart(
    hold_id: int,
    reason: Optional[str] = Query(default=None),
    user: User = Depends(require_permission("billing:delete")),
    db: Session = Depends(get_db),
):
    """Cancels/discards a held cart."""
    return POSHeldCartService(db).cancel_held_cart(user, hold_id, reason)


# ============================================================================
# TENDER CASH / CHANGE CALCULATION ENDPOINT (Phase 4.3)
# ============================================================================

@router.post(
    "/tender-change/calculate",
    response_model=TenderChangeResponse,
)
def calculate_tender_change(
    payload: TenderChangeRequest,
    user: User = Depends(require_permission("billing:read")),
):
    """Validates cash tendered and calculates change returned to customer, with optional split tender and denomination breakdown."""
    other_payments_total = Decimal("0.00")
    if payload.other_payments:
        other_payments_total = sum(
            Decimal(str(p.amount)) for p in payload.other_payments
        )

    net_payable_cash = max(Decimal("0.00"), payload.payable_amount - other_payments_total)

    if payload.tendered_amount < net_payable_cash:
        raise AppException(
            f"Insufficient cash tendered: tendered amount ({payload.tendered_amount}) is less than payable amount ({net_payable_cash})"
        )

    change_due = (payload.tendered_amount - net_payable_cash).quantize(Decimal("0.01"))
    is_exact = change_due == Decimal("0.00")

    denominations = None
    if payload.calculate_denominations and change_due > Decimal("0.00"):
        denoms = [500, 200, 100, 50, 20, 10, 5, 2, 1]
        remaining = int(change_due)
        breakdown = {}
        for d in denoms:
            if remaining >= d:
                count = remaining // d
                remaining %= d
                breakdown[str(d)] = count
        fraction = float((change_due - Decimal(str(int(change_due)))).quantize(Decimal("0.01")))
        if fraction > 0:
            breakdown["coins"] = fraction
        denominations = breakdown

    return TenderChangeResponse(
        payable_amount=payload.payable_amount,
        tendered_amount=payload.tendered_amount,
        other_payments_total=other_payments_total.quantize(Decimal("0.01")),
        net_payable_cash=net_payable_cash.quantize(Decimal("0.01")),
        change_due=change_due,
        is_exact=is_exact,
        denominations=denominations,
        status="success",
    )


@router.post(
    "/cart/print",
    response_model=PrintJobResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Print Cart Receipt",
    description="Prints the current active cart as a receipt using the user's default thermal printer. Useful for printing before creating invoice.",
)
def print_cart_receipt(
    store_id: Optional[int] = Query(default=None, gt=0, description="Store ID for cart"),
    cart_id: Optional[int] = Query(default=None, gt=0, description="Specific cart ID to print"),
    copies: int = Query(default=1, ge=1, le=5, description="Number of copies"),
    user: User = Depends(require_permission("billing:print", "printer:print")),
    db: Session = Depends(get_db),
):
    from app.services.printer_service import PrinterService
    from app.services.cart_service import CartService
    
    cart_svc = CartService(db)
    effective_store_id = _resolve_cart_store(
        db,
        user,
        cart_svc,
        store_id,
        cross_store_msg="Access denied: cannot print cart for another store",
    )
    
    cart = cart_svc.get_cart(
        user.tenant_id,
        user.id,
        store_id=effective_store_id,
        cart_id=cart_id,
    )
    
    if not cart.get("items"):
        raise HTTPException(status_code=400, detail="Cart is empty")
    
    printer_service = PrinterService(db)
    print_data = PrintJobRequest(
        document_type="receipt",
        document_id=cart.get("cart_id"),
        copies=copies,
    )
    
    return printer_service.print_document(user.tenant_id, user.id, print_data)

