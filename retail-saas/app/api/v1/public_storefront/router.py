from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.schemas.public_storefront import (
    PublicCartItemAddRequest,
    PublicCartItemUpdateRequest,
    PublicCartResponse,
    PublicCheckoutRequest,
    PublicCheckoutResponse,
    PublicProductDetailResponse,
    PublicProductListResponse,
    PublicStoreProfileResponse,
)
from app.schemas.storefront import StorefrontCustomPageResponse
from app.services.public_storefront_service import PublicStorefrontService


router = APIRouter(
    prefix="/public/stores",
    tags=["Public Storefront"],
)


def get_public_service(db: Session = Depends(get_db)) -> PublicStorefrontService:
    return PublicStorefrontService(db)


@router.get(
    "/{store_ref}",
    response_model=PublicStoreProfileResponse,
    summary="Public Online Store Catalogue & Profile (No Auth)",
    description="Returns public store branding, categories, UPI availability, and catalogue metadata by store ID, code, or slug.",
)
def get_public_store_profile(
    store_ref: str,
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.get_public_store_profile(store_ref)


@router.get(
    "/{store_ref}/products",
    response_model=PublicProductListResponse,
    summary="List Store Active & Available Products (No Auth)",
    description="Lists active products in the selected online store with live store stock counts, filters, and shareable product paths.",
)
def list_public_store_products(
    store_ref: str,
    category_id: Optional[int] = Query(default=None, gt=0),
    search: Optional[str] = Query(default=None),
    in_stock: Optional[bool] = Query(default=None, description="Set true to show only in-stock products for this store"),
    sort: Literal["name_asc", "price_asc", "price_desc", "newest"] = Query(default="name_asc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=24, ge=1, le=100),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.list_public_products(
        store_ref=store_ref,
        category_id=category_id,
        search=search,
        in_stock=in_stock,
        sort=sort,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{store_ref}/products/{product_id}",
    response_model=PublicProductDetailResponse,
    summary="Public Product Detail / Share Link View (No Auth)",
    description="Returns full product details, images, active variants, pricing, and live stock in this store.",
)
def get_public_product_detail(
    store_ref: str,
    product_id: int,
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.get_public_product_detail(store_ref, product_id)


@router.get(
    "/{store_ref}/cart",
    response_model=PublicCartResponse,
    summary="Get Public Guest Shopping Cart (No Auth)",
)
def get_public_guest_cart(
    store_ref: str,
    guest_token: Optional[str] = Query(default=None),
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.get_guest_cart(store_ref, guest_token or x_guest_token)


@router.post(
    "/{store_ref}/cart/items",
    response_model=PublicCartResponse,
    summary="Add Product to Public Guest Cart (No Auth)",
)
def add_to_public_guest_cart(
    store_ref: str,
    payload: PublicCartItemAddRequest,
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.add_to_guest_cart(store_ref, payload, header_token=x_guest_token)


@router.put(
    "/{store_ref}/cart/items/{product_id}",
    response_model=PublicCartResponse,
    summary="Update Public Guest Cart Item Quantity (No Auth)",
)
def update_public_guest_cart_item(
    store_ref: str,
    product_id: int,
    payload: PublicCartItemUpdateRequest,
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.update_guest_cart_item(store_ref, product_id, payload, header_token=x_guest_token)


@router.delete(
    "/{store_ref}/cart/items/{product_id}",
    response_model=PublicCartResponse,
    summary="Remove Product from Public Guest Cart (No Auth)",
)
def remove_from_public_guest_cart(
    store_ref: str,
    product_id: int,
    variant_id: Optional[int] = Query(default=None, gt=0),
    guest_token: Optional[str] = Query(default=None),
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.remove_from_guest_cart(store_ref, product_id, variant_id, guest_token or x_guest_token)


@router.delete(
    "/{store_ref}/cart",
    response_model=PublicCartResponse,
    summary="Clear Public Guest Cart (No Auth)",
)
def clear_public_guest_cart(
    store_ref: str,
    guest_token: Optional[str] = Query(default=None),
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.clear_guest_cart(store_ref, guest_token or x_guest_token)


@router.post(
    "/{store_ref}/checkout",
    response_model=PublicCheckoutResponse,
    status_code=201,
    summary="Public Online Store Checkout (No Auth)",
    description="Places an online order from the guest cart or provided items with real store stock validation and optional store UPI QR.",
)
def public_store_checkout(
    store_ref: str,
    payload: PublicCheckoutRequest,
    x_guest_token: Optional[str] = Header(default=None, alias="X-Guest-Token"),
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.public_checkout(store_ref, payload, header_token=x_guest_token)


@router.get(
    "/{store_ref}/pages/{slug}",
    response_model=StorefrontCustomPageResponse,
    summary="Get Published Custom Store Page by Slug (No Auth)",
)
def get_public_custom_page(
    store_ref: str,
    slug: str,
    service: PublicStorefrontService = Depends(get_public_service),
):
    return service.get_public_custom_page(store_ref, slug)
