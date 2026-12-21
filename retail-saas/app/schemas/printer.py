from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PrinterBase(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="User-friendly printer name",
    )
    connection_type: Literal["usb", "bluetooth", "network"] = Field(
        default="usb",
        description="Connection type",
    )
    
    # USB fields
    usb_vendor_id: Optional[str] = Field(
        default=None,
        max_length=20,
        pattern=r"^[0-9A-Fa-f]{4}$",
        description="USB vendor ID (hex)",
    )
    usb_product_id: Optional[str] = Field(
        default=None,
        max_length=20,
        pattern=r"^[0-9A-Fa-f]{4}$",
        description="USB product ID (hex)",
    )
    usb_device_path: Optional[str] = Field(
        default=None,
        max_length=255,
        description="USB device path (e.g., /dev/usb/lp0 or COM3)",
    )
    
    # Bluetooth fields
    bluetooth_mac: Optional[str] = Field(
        default=None,
        max_length=20,
        pattern=r"^([0-9A-Fa-f]{2}[:-]){5}([0-9A-Fa-f]{2})$",
        description="Bluetooth MAC address",
    )
    bluetooth_name: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Bluetooth device name",
    )
    
    # Network fields (future)
    network_ip: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Network IP address",
    )
    network_port: Optional[int] = Field(
        default=None,
        ge=1,
        le=65535,
        description="Network port",
    )
    
    # Printer capabilities
    paper_width_mm: int = Field(
        default=80,
        ge=58,
        le=112,
        description="Paper width in mm (58, 80, 112)",
    )
    chars_per_line: int = Field(
        default=48,
        ge=24,
        le=64,
        description="Characters per line for 80mm paper",
    )
    supports_barcode: bool = Field(default=True)
    supports_qr: bool = Field(default=True)
    supports_image: bool = Field(default=False)
    
    # Printing preferences
    auto_cut: bool = Field(default=True)
    print_density: int = Field(default=100, ge=1, le=100)
    print_speed: int = Field(default=100, ge=1, le=100)


class PrinterCreate(PrinterBase):
    model_config = ConfigDict(extra="forbid")

    @field_validator("usb_vendor_id", "usb_product_id", mode="before")
    @classmethod
    def validate_hex_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        v = v.strip().upper()
        if not v:
            return None
        if not all(c in "0123456789ABCDEF" for c in v):
            raise ValueError("Must be valid hexadecimal")
        return v

    @field_validator("bluetooth_mac", mode="before")
    @classmethod
    def normalize_mac(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        v = v.strip().upper()
        if not v:
            return None
        # Normalize to colon-separated format
        v = v.replace("-", ":")
        parts = v.split(":")
        if len(parts) == 6 and all(len(p) == 2 for p in parts):
            return v
        raise ValueError("Invalid MAC address format")

    @field_validator("paper_width_mm", mode="after")
    @classmethod
    def validate_paper_width(cls, v: int) -> int:
        allowed = [58, 80, 112]
        if v not in allowed:
            raise ValueError(f"Paper width must be one of {allowed}")
        return v


class PrinterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    connection_type: Optional[Literal["usb", "bluetooth", "network"]] = None
    usb_vendor_id: Optional[str] = Field(default=None, max_length=20)
    usb_product_id: Optional[str] = Field(default=None, max_length=20)
    usb_device_path: Optional[str] = Field(default=None, max_length=255)
    bluetooth_mac: Optional[str] = Field(default=None, max_length=20)
    bluetooth_name: Optional[str] = Field(default=None, max_length=100)
    network_ip: Optional[str] = Field(default=None, max_length=50)
    network_port: Optional[int] = Field(default=None, ge=1, le=65535)
    paper_width_mm: Optional[int] = Field(default=None, ge=58, le=112)
    chars_per_line: Optional[int] = Field(default=None, ge=24, le=64)
    supports_barcode: Optional[bool] = None
    supports_qr: Optional[bool] = None
    supports_image: Optional[bool] = None
    auto_cut: Optional[bool] = None
    print_density: Optional[int] = Field(default=None, ge=1, le=100)
    print_speed: Optional[int] = Field(default=None, ge=1, le=100)
    is_active: Optional[bool] = None


class PrinterResponse(PrinterBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    tenant_id: int
    store_id: Optional[int] = None
    is_default: bool
    is_active: bool
    last_connected_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class PrinterTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    test_type: Literal["text", "receipt", "barcode", "qr", "image"] = Field(
        default="text",
        description="Type of test print",
    )
    custom_text: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Custom text for text test",
    )


class PrinterTestResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    message: str
    printer_id: int
    status: Literal["sent", "failed"]
    error_message: Optional[str] = None


class PrintJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_type: Literal["invoice", "receipt", "kitchen_order", "test"] = Field(
        default="receipt",
    )
    document_id: Optional[int] = Field(default=None, gt=0)
    copies: int = Field(default=1, ge=1, le=5)
    printer_id: Optional[int] = Field(default=None, gt=0, description="Override default printer")


class PrintJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    printer_id: int
    user_id: int
    document_type: str
    document_id: Optional[int] = None
    copies: int
    status: str
    error_message: Optional[str] = None
    sent_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime


class PrintJobListResponse(BaseModel):
    items: list[PrintJobResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class DiscoveredPrinter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_type: Literal["usb", "bluetooth", "network"]
    identifier: str  # USB device path, Bluetooth MAC, or IP
    name: str
    vendor_id: Optional[str] = None
    product_id: Optional[str] = None
    is_configured: bool = False


class PrinterDiscoverResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printers: list[DiscoveredPrinter]


class PrinterSetDefaultRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printer_id: int = Field(..., gt=0)
