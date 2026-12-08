from datetime import datetime
from decimal import Decimal
from enum import Enum
import re
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator
from app.schemas.common import BasicStatusCounts


class CategoryExportIsActive(str, Enum):
    all = "all"
    true = "true"
    false = "false"


class CategoryExportFormat(str, Enum):
    excel = "excel"
    csv = "csv"


class CategorySortBy(str, Enum):
    newest = "newest"
    oldest = "oldest"
    name_asc = "name_asc"
    name_desc = "name_desc"
    display_order = "display_order"


class CategoryProductStockStatus(str, Enum):
    in_stock = "in_stock"
    low_stock = "low_stock"
    out_of_stock = "out_of_stock"


class CategoryProductSortBy(str, Enum):
    name_asc = "name_asc"
    name_desc = "name_desc"
    price_asc = "price_asc"
    price_desc = "price_desc"
    created_asc = "created_asc"
    created_desc = "created_desc"


PLACEHOLDER_VALUES = {
    "string",
    "null",
    "none",
    "undefined",
    "----",
    "---",
    "--",
    "- - -",
    "@#$%^",
    "!@#$%",
    "test",
    "sample",
    "temp",
    "n/a",
    "na",
}


def validate_category_name(v: str) -> str:
    if v is None:
        raise ValueError("Category name cannot be null")
    if not isinstance(v, str):
        raise ValueError("Category name must be a string")

    v = v.strip()
    if not v:
        raise ValueError("Category name cannot be empty or whitespace")

    if len(v) < 2 or len(v) > 255:
        raise ValueError("Category name must be between 2 and 255 characters")

    if v.lower() in PLACEHOLDER_VALUES:
        raise ValueError(f"Category name cannot be placeholder '{v}'")

    # Check for dangerous HTML / script content
    if re.search(r"<\s*script|javascript\s*:|onload\s*=", v, re.IGNORECASE):
        raise ValueError("Category name contains invalid script content")

    # Allow letters, digits, spaces, and standard retail punctuation ('&', '-', "'", ',')
    # Reject random special characters (!@#$, [], {}, (), //, \\, ||, <<, >>, ??, etc.)
    if not re.fullmatch(r"^[a-zA-Z0-9\s\-&',]+$", v):
        raise ValueError(
            "Category name contains invalid characters. Only letters, numbers, spaces, '-', '&', \"'\", and ',' are allowed"
        )

    # Reject consecutive or mixed punctuation symbols (e.g. '--', '&&', '&-', '-&', ',,', "''", '& -')
    if re.search(r"[-&',]\s*[-&',]", v):
        raise ValueError("Category name cannot contain consecutive or mixed symbols like '&-', '-&', '--', or ',,'")

    # Comma must be followed by a space (e.g. 'TV, Audio & Cameras', not 'Cat,Sub')
    if re.search(r",(?!\s)", v):
        raise ValueError("Comma in category name must be followed by a space")

    # Reject embedded digits glued inside letters (e.g. 'jhjkh88800soaps') while allowing '4K TVs', '5G Phones', '2-Wheeler'
    if re.search(r"[a-zA-Z]{2,}\d+[a-zA-Z]{2,}", v):
        raise ValueError("Category name cannot contain numbers embedded inside a word")

    # Cannot start or end with a symbol
    if v.startswith(("-", "&", "'", ",")) or v.endswith(("-", "&", "'", ",")):
        raise ValueError("Category name cannot start or end with a symbol")

    # Reject if numeric-only (e.g., "1234", "999")
    if v.isdigit() or bool(re.fullmatch(r"^\d+$", v)):
        raise ValueError("Category name cannot consist only of numbers")

    # Must contain at least 2 alphabetic characters
    alpha_count = sum(1 for c in v if c.isalpha())
    if alpha_count < 2:
        raise ValueError("Category name must contain at least 2 alphabetic letters")

    # Reject repeating identical characters (e.g., "PP", "AAA", "xxxx", "ZZZZ")
    cleaned = re.sub(r"[\s\-_&,']", "", v)
    if len(cleaned) > 1 and len(set(cleaned.lower())) == 1:
        raise ValueError("Category name cannot consist of repeating identical characters")

    return v


def validate_category_description(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("Description must be a string")

    v = v.strip()
    if not v:
        raise ValueError("Description cannot be empty or whitespace")

    if len(v) < 3 or len(v) > 500:
        raise ValueError("Description must be between 3 and 500 characters")

    if v.lower() in PLACEHOLDER_VALUES:
        raise ValueError(f"Description cannot be placeholder '{v}'")

    # Check for dangerous HTML / script content
    if re.search(r"<\s*script|javascript\s*:|onload\s*=", v, re.IGNORECASE):
        raise ValueError("Description contains invalid script content")

    # Only allow letters, numbers, spaces, and standard sentence punctuation (.,'\"&()\-/:;%)
    # Strictly reject random symbols like @, #, $, ^, *, ~, |, <, >, {, }, etc.
    if not re.fullmatch(r"^[a-zA-Z0-9\s.,'\"&()\-/:;%]+$", v):
        raise ValueError("Description contains invalid characters. Random symbols like '@', '#', '$' are not allowed")

    # Reject if numeric-only (e.g., "1234", "999")
    if v.isdigit() or bool(re.fullmatch(r"^\d+$", v)):
        raise ValueError("Description cannot consist only of numbers")

    # Must contain at least 3 alphabetic characters
    alpha_count = sum(1 for c in v if c.isalpha())
    if alpha_count < 3:
        raise ValueError("Description must contain at least 3 alphabetic letters")

    # Reject repeating identical characters (e.g., "aaaaa", "00000")
    cleaned = re.sub(r"[\s\-_.,/()0-9]", "", v)
    if len(cleaned) > 1 and len(set(cleaned.lower())) == 1:
        raise ValueError("Description cannot consist of repeating identical characters")

    return v


def validate_category_slug(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("Category slug must be a string")
    cleaned = re.sub(r"[\s_]+", "-", v.strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        raise ValueError("Category slug cannot be empty or whitespace")
    if len(cleaned) < 2 or len(cleaned) > 255:
        raise ValueError("Category slug must be between 2 and 255 characters")
    if cleaned in PLACEHOLDER_VALUES:
        raise ValueError(f"Category slug cannot be placeholder '{v}'")
    if not re.fullmatch(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", cleaned):
        raise ValueError("Category slug may contain only lowercase letters, numbers, and hyphens")
    return cleaned


def validate_category_image_url(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("Image URL must be a string")
    cleaned = v.strip()
    if not cleaned:
        raise ValueError("Image URL cannot be empty or whitespace")
    if len(cleaned) > 500:
        raise ValueError("Image URL cannot exceed 500 characters")
    if re.search(r"<\s*script|javascript\s*:|on\w+\s*=", cleaned, re.IGNORECASE):
        raise ValueError("Image URL contains invalid script content")
    if cleaned.lower() in PLACEHOLDER_VALUES:
        raise ValueError(f"Image URL cannot be placeholder '{v}'")
    if not (cleaned.startswith(("http://", "https://", "/"))):
        raise ValueError("Image URL must start with http://, https://, or /")
    return cleaned


class CategoryCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Organic Foods",
                "is_active": True,
                "description": "Organic grains, pulses, and natural pantry items",
                "parent_id": None,
                "slug": "organic-foods",
                "display_order": 0,
            }
        }
    )

    name: str = Field(..., min_length=2, max_length=255, description="Category name (2 to 255 characters)")
    is_active: bool = True
    description: Optional[str] = Field(default=None, min_length=3, max_length=500)
    parent_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Parent category ID must be greater than 0",
    )
    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID (omit or use X-Store-Id=all for tenant-wide categories)",
    )
    slug: Optional[str] = Field(default=None, min_length=2, max_length=255)
    display_order: int = Field(default=0, ge=0, le=100000, description="Display sort order (0 = default)")
    image_url: Optional[str] = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_category_name(value)

    @field_validator("description")
    @classmethod
    def validate_desc(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_description(value)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_slug(value)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_image_url(value)


class SubcategoryCreate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Herbal Teas",
                "is_active": True,
                "description": "Green tea, chamomile, and natural herbal infusions",
                "slug": "herbal-teas",
                "display_order": 1,
            }
        }
    )

    name: str = Field(..., min_length=2, max_length=255, description="Subcategory name (2 to 255 characters)")
    is_active: bool = True
    description: Optional[str] = Field(default=None, min_length=3, max_length=500)
    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID (inherits parent store or X-Store-Id when omitted)",
    )
    slug: Optional[str] = Field(default=None, min_length=2, max_length=255)
    display_order: int = Field(default=0, ge=0, le=100000, description="Display sort order (0 = default)")
    image_url: Optional[str] = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_category_name(value)

    @field_validator("description")
    @classmethod
    def validate_desc(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_description(value)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_slug(value)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_image_url(value)


class CategoryUpdate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Organic & Natural Foods",
                "is_active": True,
                "description": "Updated category description",
                "parent_id": None,
                "display_order": 1,
            }
        }
    )

    name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    is_active: Optional[bool] = None
    description: Optional[str] = Field(default=None, min_length=3, max_length=500)
    parent_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Parent category ID must be greater than 0",
    )
    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID to assign/reassign category",
    )
    slug: Optional[str] = Field(default=None, min_length=2, max_length=255)
    display_order: Optional[int] = Field(default=None, ge=0, le=100000)
    image_url: Optional[str] = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            raise ValueError("Category name cannot be null")
        return validate_category_name(value)

    @field_validator("is_active")
    @classmethod
    def validate_is_active(cls, value: Optional[bool]) -> Optional[bool]:
        if value is None:
            raise ValueError("is_active cannot be null")
        return value

    @field_validator("display_order")
    @classmethod
    def validate_display_order(cls, value: Optional[int]) -> Optional[int]:
        if value is None:
            raise ValueError("display_order cannot be null")
        return value

    @field_validator("description")
    @classmethod
    def validate_desc(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_description(value)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_slug(value)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_image_url(value)

    @model_validator(mode="after")
    def validate_non_empty_payload(self) -> "CategoryUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided for update")
        return self


SubcategoryUpdate = CategoryUpdate


class CategoryResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: Optional[int] = None
    parent_id: int | None = None
    name: str
    slug: str | None = None
    is_active: bool = True
    description: str | None = None
    display_order: int = 0
    image_url: str | None = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @field_validator("display_order", mode="before")
    @classmethod
    def coerce_display_order(cls, value: Optional[int]) -> int:
        return 0 if value is None else value

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": 1,
                "tenant_id": 1,
                "parent_id": None,
                "name": "Grocery & Gourmet",
                "is_active": True,
                "description": "Everyday kirana essentials, staples, packaged foods, and household items",
                "created_at": "2026-12-04T10:00:00Z",
                "updated_at": "2026-12-04T10:00:00Z",
            }
        },
    )


class CategoryDetailResponse(CategoryResponse):
    parent_name: str | None = None
    product_count: int = 0
    subcategory_count: int = 0

    @field_validator("display_order", mode="before")
    @classmethod
    def coerce_display_order(cls, value: Optional[int]) -> int:
        return 0 if value is None else value

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": 2,
                "tenant_id": 1,
                "parent_id": 1,
                "parent_name": "Grocery & Gourmet",
                "name": "Staples & Grains",
                "is_active": True,
                "description": "Rice, wheat flour, pulses, lentils, sugar, and salt",
                "product_count": 12,
                "subcategory_count": 0,
                "created_at": "2026-12-04T10:00:00Z",
                "updated_at": "2026-12-04T10:00:00Z",
            }
        },
    )


class CategoryListCounts(BasicStatusCounts):
    """Status and hierarchy counts for category listings."""

    categories_count: int = 0
    subcategories_count: int = 0


class CategoryListResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": True,
                "message": "Categories retrieved successfully",
                "total": 2,
                "page": 1,
                "page_size": 20,
                "total_pages": 1,
                "counts": {
                    "total": 2,
                    "active": 2,
                    "inactive": 0,
                    "categories_count": 1,
                    "subcategories_count": 1,
                },
                "categories": [
                    {
                        "id": 1,
                        "tenant_id": 1,
                        "parent_id": None,
                        "parent_name": None,
                        "name": "Grocery & Gourmet",
                        "is_active": True,
                        "description": "Everyday kirana essentials",
                        "product_count": 0,
                        "subcategory_count": 1,
                        "created_at": "2026-12-04T10:00:00Z",
                        "updated_at": "2026-12-04T10:00:00Z",
                    }
                ],
                "subcategories": [
                    {
                        "id": 2,
                        "tenant_id": 1,
                        "parent_id": 1,
                        "parent_name": "Grocery & Gourmet",
                        "name": "Staples & Grains",
                        "is_active": True,
                        "description": "Rice, wheat flour, and pulses",
                        "product_count": 12,
                        "subcategory_count": 0,
                        "created_at": "2026-12-04T10:00:00Z",
                        "updated_at": "2026-12-04T10:00:00Z",
                    }
                ],
                "data": [],
            }
        }
    )

    success: bool = True
    message: str
    total: Optional[int] = None
    page: Optional[int] = None
    page_size: Optional[int] = None
    total_pages: Optional[int] = None
    counts: CategoryListCounts = Field(default_factory=CategoryListCounts)
    categories: list[CategoryDetailResponse] = Field(default_factory=list)
    subcategories: list[CategoryDetailResponse] = Field(default_factory=list)
    data: list[CategoryDetailResponse] = Field(default_factory=list)


class CategoryTreeNode(BaseModel):
    id: int
    tenant_id: int
    store_id: Optional[int] = None
    parent_id: Optional[int] = None
    name: str
    slug: Optional[str] = None
    is_active: bool = True
    description: Optional[str] = None
    display_order: int = 0
    image_url: Optional[str] = None
    product_count: int = 0
    total_product_count: int = 0
    children: list["CategoryTreeNode"] = Field(
        default_factory=list,
        json_schema_extra={
            "example": [
                {
                    "id": 2,
                    "tenant_id": 1,
                    "parent_id": 1,
                    "name": "Staples & Grains",
                    "is_active": True,
                    "description": "Rice, wheat flour, pulses, and lentils",
                    "product_count": 12,
                    "total_product_count": 12,
                    "children": [],
                    "created_at": "2026-12-04T10:00:00Z",
                    "updated_at": "2026-12-04T10:00:00Z",
                }
            ]
        },
    )
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @field_validator("display_order", mode="before")
    @classmethod
    def coerce_display_order(cls, value: Optional[int]) -> int:
        return 0 if value is None else value

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": 1,
                "tenant_id": 1,
                "parent_id": None,
                "name": "Grocery & Gourmet",
                "is_active": True,
                "description": "Everyday kirana essentials and staples",
                "product_count": 0,
                "total_product_count": 12,
                "children": [
                    {
                        "id": 2,
                        "tenant_id": 1,
                        "parent_id": 1,
                        "name": "Staples & Grains",
                        "is_active": True,
                        "description": "Rice, wheat flour, pulses, and lentils",
                        "product_count": 12,
                        "total_product_count": 12,
                        "children": [],
                        "created_at": "2026-12-04T10:00:00Z",
                        "updated_at": "2026-12-04T10:00:00Z",
                    }
                ],
                "created_at": "2026-12-04T10:00:00Z",
                "updated_at": "2026-12-04T10:00:00Z",
            }
        },
    )


class CategoryTreeResponse(BaseModel):
    success: bool = True
    message: str = "Category tree retrieved successfully"
    categories_count: int = 0
    subcategories_count: int = 0
    data: list[CategoryTreeNode] = Field(default_factory=list)


class CategorySubcategoryListResponse(BaseModel):
    success: bool = True
    message: str = "Subcategories retrieved successfully"
    total: Optional[int] = None
    page: Optional[int] = None
    page_size: Optional[int] = None
    total_pages: Optional[int] = None
    counts: BasicStatusCounts = Field(default_factory=BasicStatusCounts)
    data: list[CategoryDetailResponse] = Field(default_factory=list)


class CategoryTopItem(BaseModel):
    id: int
    store_id: Optional[int] = None
    name: str
    slug: Optional[str] = None
    parent_id: Optional[int] = None
    parent_name: Optional[str] = None
    is_active: bool = True
    display_order: int = 0
    image_url: Optional[str] = None
    product_count: int = 0
    subcategory_count: int = 0

    @field_validator("display_order", mode="before")
    @classmethod
    def coerce_display_order(cls, value: Optional[int]) -> int:
        return 0 if value is None else value


class CategorySummaryData(BaseModel):
    total: int = 0
    active: int = 0
    inactive: int = 0
    categories_count: int = 0
    subcategories_count: int = 0
    empty_categories_count: int = 0
    categorized_products_count: int = 0
    top_categories: list[CategoryTopItem] = Field(default_factory=list)


class CategorySummaryResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": True,
                "message": "Category summary retrieved successfully",
                "data": {
                    "total": 59,
                    "active": 59,
                    "inactive": 0,
                    "categories_count": 11,
                    "subcategories_count": 48,
                    "empty_categories_count": 40,
                    "categorized_products_count": 120,
                    "top_categories": [
                        {
                            "id": 2,
                            "name": "Staples & Grains",
                            "parent_id": 1,
                            "parent_name": "Grocery & Gourmet",
                            "is_active": True,
                            "product_count": 45,
                            "subcategory_count": 0,
                        }
                    ],
                },
            }
        }
    )

    success: bool = True
    message: str = "Category summary retrieved successfully"
    data: CategorySummaryData


class CategoryProductItem(BaseModel):
    id: int
    name: str
    sku: str
    barcode: Optional[str] = None
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    parent_category_id: Optional[int] = None
    parent_category_name: Optional[str] = None
    price: Optional[Decimal] = None
    selling_price: Optional[Decimal] = None
    cost_price: Optional[Decimal] = None
    is_active: bool = True
    stock_status: Optional[str] = None
    available_stock: Optional[Decimal] = None
    brand: Optional[str] = None

    @field_serializer(
        "price",
        "selling_price",
        "cost_price",
        "available_stock",
        mode="plain",
        check_fields=False,
    )
    def serialize_optional_decimal(self, v: Optional[Decimal]) -> Optional[float]:
        return float(v) if v is not None else None

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "id": 101,
                "name": "India Gate Basmati Rice 5kg",
                "sku": "RICE-IG-5KG",
                "barcode": "8901234567890",
                "category_id": 2,
                "category_name": "Staples & Grains",
                "parent_category_id": 1,
                "parent_category_name": "Grocery & Gourmet",
                "price": 450.0,
                "selling_price": 450.0,
                "cost_price": 380.0,
                "is_active": True,
                "stock_status": "in_stock",
                "available_stock": 25.0,
                "brand": "India Gate",
            }
        },
    )


class CategoryProductsResponse(BaseModel):
    success: bool = True
    message: str = "Category products retrieved successfully"
    total: int = 0
    page: int = 1
    page_size: int = 50
    total_pages: int = 0
    category_id: int
    category_name: str
    include_subcategories: bool = True
    data: list[CategoryProductItem] = Field(default_factory=list)


class CategoryDeleteData(BaseModel):
    id: int


class CategoryDeleteResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": True,
                "message": "Category deleted successfully",
                "data": {"id": 12},
            }
        }
    )

    success: bool = True
    message: str = "Category deleted successfully"
    data: CategoryDeleteData


class CategoryTemplateType(str, Enum):
    ALL = "all"
    GROCERY = "grocery"
    FASHION = "fashion"
    ELECTRONICS = "electronics"
    HOME_KITCHEN = "home_kitchen"
    BEAUTY_PERSONAL_CARE = "beauty_personal_care"
    PHARMACY = "pharmacy"
    BOOKS_STATIONERY = "books_stationery"
    SPORTS_TOYS = "sports_toys"
    AUTOMOTIVE = "automotive"


class CategoryTemplateSubcategoryPreview(BaseModel):
    name: str
    description: Optional[str] = None


class CategoryTemplateRootPreview(BaseModel):
    name: str
    description: Optional[str] = None
    subcategories: list[CategoryTemplateSubcategoryPreview] = Field(default_factory=list)


class CategoryTemplateInfo(BaseModel):
    key: str
    label: str
    description: str
    root_count: int
    subcategory_count: int
    total_categories: int
    seeded_count: int = 0
    already_seeded: bool = False
    categories: list[CategoryTemplateRootPreview] = Field(default_factory=list)


class CategoryTemplateListResponse(BaseModel):
    success: bool = True
    message: str = "Default category templates fetched successfully"
    total_templates: int
    total_categories: int
    data: list[CategoryTemplateInfo] = Field(default_factory=list)


class CategorySeedRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "templates": ["all"],
                "include_subcategories": True,
                "is_active": True,
            }
        }
    )

    templates: list[CategoryTemplateType] = Field(
        default_factory=lambda: [CategoryTemplateType.ALL],
        min_length=1,
        description="Industry templates to seed (e.g. ['all'] or ['grocery', 'fashion'])",
    )
    include_subcategories: bool = Field(
        default=True,
        description="Whether to also create subcategories defined in each template",
    )
    is_active: bool = Field(
        default=True,
        description="Active status assigned to newly created categories",
    )


class CategorySeedData(BaseModel):
    templates_applied: list[str] = Field(default_factory=list)
    seeded_count: int
    skipped_count: int
    total_categories: int
    categories: list[CategoryTreeNode] = Field(default_factory=list)


class CategorySeedResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": True,
                "message": "Seeded 10 categories (0 skipped)",
                "data": {
                    "templates_applied": ["grocery"],
                    "seeded_count": 10,
                    "skipped_count": 0,
                    "total_categories": 10,
                    "categories": [
                        {
                            "id": 1,
                            "tenant_id": 1,
                            "parent_id": None,
                            "name": "Grocery & Gourmet",
                            "is_active": True,
                            "description": "Everyday kirana essentials",
                            "product_count": 0,
                            "total_product_count": 0,
                            "children": [
                                {
                                    "id": 2,
                                    "tenant_id": 1,
                                    "parent_id": 1,
                                    "name": "Staples & Grains",
                                    "is_active": True,
                                    "description": "Rice, wheat flour, and pulses",
                                    "product_count": 0,
                                    "total_product_count": 0,
                                    "children": [],
                                    "created_at": "2026-12-04T10:00:00Z",
                                    "updated_at": "2026-12-04T10:00:00Z",
                                }
                            ],
                            "created_at": "2026-12-04T10:00:00Z",
                            "updated_at": "2026-12-04T10:00:00Z",
                        }
                    ],
                },
            }
        }
    )

    success: bool = True
    message: str
    data: CategorySeedData


class CategoryBulkImportItem(BaseModel):
    name: str = Field(..., min_length=2, max_length=255, description="Category name (2 to 255 characters)")
    description: Optional[str] = Field(default=None, min_length=3, max_length=500)
    slug: Optional[str] = Field(default=None, min_length=2, max_length=255)
    display_order: int = Field(default=0, ge=0, le=100000)
    image_url: Optional[str] = Field(default=None, max_length=500)
    parent_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Existing parent category ID (mutually exclusive with parent_name)",
    )
    parent_name: Optional[str] = Field(
        default=None,
        min_length=2,
        max_length=255,
        description="Parent category name from existing categories or this batch",
    )
    is_active: bool = True
    subcategories: list["CategoryBulkImportItem"] = Field(
        default_factory=list,
        description="Optional nested subcategories created automatically under this category",
        json_schema_extra={
            "example": [
                {
                    "name": "Herbal Teas",
                    "description": "Green tea, chamomile, and herbal infusions",
                    "is_active": True,
                }
            ]
        },
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_category_name(value)

    @field_validator("parent_name")
    @classmethod
    def validate_parent_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return validate_category_name(value)

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_description(value)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_slug(value)

    @field_validator("image_url")
    @classmethod
    def validate_image_url(cls, value: Optional[str]) -> Optional[str]:
        return validate_category_image_url(value)

    @model_validator(mode="after")
    def validate_hierarchy(self) -> "CategoryBulkImportItem":
        if self.parent_id is not None and self.parent_name is not None:
            raise ValueError("Provide either parent_id or parent_name, not both.")
        if self.parent_name is not None and self.parent_name.strip().lower() == self.name.strip().lower():
            raise ValueError("Category cannot be its own parent.")
        for child in self.subcategories:
            if child.parent_id is not None or child.parent_name is not None:
                raise ValueError(
                    "Nested subcategories inherit their parent automatically; omit parent_id and parent_name."
                )
        return self


CategoryBulkImportItem.model_rebuild()


class CategoryBulkImportRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "categories": [
                    {
                        "name": "Organic Beverages",
                        "description": "Natural teas, coffees, and cold-pressed juices",
                        "is_active": True,
                        "subcategories": [
                            {
                                "name": "Herbal Teas",
                                "description": "Green tea and herbal infusions",
                                "is_active": True,
                            }
                        ],
                    }
                ],
                "skip_existing": True,
                "update_existing": False,
            }
        }
    )

    categories: list[CategoryBulkImportItem] = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Flat or nested list of categories to create/update",
    )
    skip_existing: bool = Field(
        default=True,
        description="Skip categories whose names already exist (ignored if update_existing=True)",
    )
    update_existing: bool = Field(
        default=False,
        description="Update description, active status, and optional parent for matching existing categories",
    )

    @model_validator(mode="after")
    def validate_batch(self) -> "CategoryBulkImportRequest":
        seen_names: set[str] = set()
        total_nodes = 0

        def _walk(items: list[CategoryBulkImportItem], depth: int) -> None:
            nonlocal total_nodes
            if depth > 10:
                raise ValueError("Category nesting depth cannot exceed 10 levels.")
            for item in items:
                total_nodes += 1
                if total_nodes > 500:
                    raise ValueError("Bulk import supports at most 500 total categories per request.")
                lower_name = item.name.strip().lower()
                if lower_name in seen_names:
                    raise ValueError(f"Duplicate category name '{item.name}' in bulk import request.")
                seen_names.add(lower_name)
                if item.subcategories:
                    _walk(item.subcategories, depth + 1)

        _walk(self.categories, 1)
        return self


class CategoryBulkImportData(BaseModel):
    created_count: int
    updated_count: int
    skipped_count: int
    total_processed: int
    categories: list[CategoryTreeNode] = Field(default_factory=list)


class CategoryBulkImportResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": True,
                "message": "Processed 2 categories: 2 created, 0 updated, 0 skipped",
                "data": {
                    "created_count": 2,
                    "updated_count": 0,
                    "skipped_count": 0,
                    "total_processed": 2,
                    "categories": [
                        {
                            "id": 1,
                            "tenant_id": 1,
                            "parent_id": None,
                            "name": "Organic Beverages",
                            "is_active": True,
                            "description": "Natural teas, coffees, and juices",
                            "product_count": 0,
                            "total_product_count": 0,
                            "children": [
                                {
                                    "id": 2,
                                    "tenant_id": 1,
                                    "parent_id": 1,
                                    "name": "Herbal Teas",
                                    "is_active": True,
                                    "description": "Green tea and herbal infusions",
                                    "product_count": 0,
                                    "total_product_count": 0,
                                    "children": [],
                                    "created_at": "2026-12-04T10:00:00Z",
                                    "updated_at": "2026-12-04T10:00:00Z",
                                }
                            ],
                            "created_at": "2026-12-04T10:00:00Z",
                            "updated_at": "2026-12-04T10:00:00Z",
                        }
                    ],
                },
            }
        }
    )

    success: bool = True
    message: str
    data: CategoryBulkImportData
