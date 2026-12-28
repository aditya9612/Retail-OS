
from enum import Enum


class RoleEnum(str, Enum):
    ADMIN = "admin"
    OWNER = "owner"
    MANAGER = "manager"
    CASHIER = "cashier"
    INVENTORY_MANAGER = "inventory_manager"
    WAREHOUSE_STAFF = "warehouse_staff"
    PURCHASE_MANAGER = "purchase_manager"
    SALES_EXECUTIVE = "sales_executive"
    CRM_SUPPORT = "crm_support"
    CUSTOMER = "customer"


class UserRole(str, Enum):
    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    OWNER = "owner"
    MANAGER = "manager"
    CASHIER = "cashier"
    INVENTORY_MANAGER = "inventory_manager"
    WAREHOUSE_STAFF = "warehouse_staff"
    PURCHASE_MANAGER = "purchase_manager"
    SALES_EXECUTIVE = "sales_executive"
    CRM_SUPPORT = "crm_support"
    CUSTOMER = "customer"
    ACCOUNTANT = "accountant"
    STAFF = "staff"


OFFICIAL_ROLES = [r.value for r in RoleEnum]


class OrderStatus(str, Enum):
    DRAFT = "draft"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    PARTIALLY_RETURNED = "partially_returned"
    RETURNED = "returned"
    REFUNDED = "refunded"


class OrderType(str, Enum):
    POS = "pos"
    ECOMMERCE = "ecommerce"
    ONLINE = "online"


class PaymentMethod(str, Enum):
    CASH = "cash"
    UPI = "upi"
    CARD = "card"
    WALLET = "wallet"
    QR = "qr"


class PaymentStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    REFUNDED = "refunded"


class StockMovementType(str, Enum):
    STOCK_IN = "stock_in"
    STOCK_OUT = "stock_out"
    TRANSFER = "transfer"
    ADJUSTMENT = "adjustment"
    RETURN = "return"
    ALLOCATION = "allocation"


class InvoiceStatus(str, Enum):
    DRAFT = "draft"
    ISSUED = "issued"
    CANCELLED = "cancelled"


class RefundMethod(str, Enum):
    CASH = "cash"
    UPI = "upi"
    STORE_CREDIT = "store_credit"


class RefundStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class RefundSettlementStatus(str, Enum):
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_TRANSFER = "awaiting_transfer"
    INITIATED = "initiated"
    COMPLETED = "completed"
    FAILED = "failed"
    REJECTED = "rejected"


class POSShiftStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"


class POSCashMovementType(str, Enum):
    CASH_DROP = "CASH_DROP"
    CASH_PAYOUT = "CASH_PAYOUT"
    CASH_IN = "CASH_IN"


DEFAULT_ROLE_PERMISSIONS = {
    UserRole.SUPERADMIN: ["*"],
    UserRole.ADMIN: ["*"],
    UserRole.OWNER: ["*"],

    UserRole.MANAGER: [
        "billing:create", "billing:read", "billing:update",
        "billing:delete", "billing:refund", "billing:price_override",

        "invoices:create", "invoices:read", "invoices:update", "invoices:delete",
        "credit_notes:create", "credit_notes:read", "credit_notes:update",

        "gst_rates:read", "gst_rates:create", "gst_rates:update",

        "payments:create", "payments:read", "payments:update",

        "orders:create", "orders:read", "orders:update",

        "sales:create", "sales:read", "sales:update", "sales:delete",

        "delivery:create", "delivery:read", "delivery:update",

        "inventory:create", "inventory:read", "inventory:update",

        "batches:create", "batches:read", "batches:update",
        "warehouses:read",

        "purchase_orders:create", "purchase_orders:read", "purchase_orders:update",

        "grn:create", "grn:read",
        "suppliers:read",

        "products:create", "products:read", "products:update",
        "categories:create", "categories:read", "categories:update",

        "coupons:create", "coupons:read", "coupons:update",

        "customers:create", "customers:read", "customers:update",

        "reviews:read", "reviews:update",

        "whatsapp:read", "whatsapp:send", "whatsapp:create",

        "stores:read",

        "users:create", "users:read", "users:update", "users:delete",

        "store_targets:create", "store_targets:read",
        "store_targets:update", "store_targets:delete",

        "store_expenses:create", "store_expenses:read",
        "store_expenses:update",

        "dashboard:read", "dashboard:view",
        "reports:read", "analytics:read", "ai:read",
        "settings:read", "ecommerce:read",

        "pos:shift_manage",

        "store_transfers:read", "store_transfers:update",
        "refunds:read", "refunds:update",
        "order_returns:read", "order_returns:update",

        "notifications:read", "notifications:create",
        "notifications:update", "notifications:delete",
        "notifications:logs",
    ],

    UserRole.ACCOUNTANT: [
        "billing:read", "invoices:read",
        "credit_notes:create", "credit_notes:read", "credit_notes:update",
        "payments:read", "orders:read", "sales:read",
        "purchase_orders:read", "grn:read", "suppliers:read",
        "customers:read",
        "gst_rates:read", "gst_rates:create", "gst_rates:update",
        "store_expenses:create", "store_expenses:read",
        "store_expenses:update",
        "dashboard:read", "dashboard:view",
        "reports:read", "analytics:read",
    ],

    UserRole.CASHIER: [
        "billing:create", "billing:read", "billing:update", "billing:delete",
        "invoices:create", "invoices:read", "invoices:delete",
        "credit_notes:read", "credit_notes:update",
        "gst_rates:read", "payments:create", "payments:read",
        "orders:create", "orders:read",
        "sales:create", "sales:read",
        "inventory:read", "products:read", "categories:read",
        "coupons:read",
        "customers:read", "customers:create", "customers:update",
        "whatsapp:send", "pos:shift_manage",
    ],

    UserRole.INVENTORY_MANAGER: [
        "inventory:create", "inventory:read", "inventory:update", "inventory:delete",
        "batches:create", "batches:read", "batches:update",
        "warehouses:create", "warehouses:read",
        "products:create", "products:read", "products:update",
        "categories:create", "categories:read", "categories:update",
        "purchase_orders:create", "purchase_orders:read",
    ],

    UserRole.WAREHOUSE_STAFF: [
        "inventory:read", "inventory:update",
        "batches:read", "warehouses:read",
        "products:read", "categories:read",
    ],

    UserRole.PURCHASE_MANAGER: [
        "purchase_orders:create", "purchase_orders:read",
        "purchase_orders:update",
        "suppliers:create", "suppliers:read",
        "categories:read", "gst_rates:read",
    ],

    UserRole.SALES_EXECUTIVE: [
        "orders:create", "orders:read",
        "sales:create", "sales:read",
        "invoices:create", "invoices:read",
        "products:read", "categories:read",
        "coupons:read", "gst_rates:read", "customers:read",
    ],

    UserRole.CRM_SUPPORT: [
        "customers:read", "customers:update",
        "reviews:read", "reviews:update",
        "coupons:read", "whatsapp:read", "whatsapp:send",
    ],

    UserRole.STAFF: [
        "billing:read", "invoices:read",
        "orders:read", "sales:read",
        "inventory:read", "products:read", "categories:read",
        "customers:read", "stores:read", "gst_rates:read",
    ],

    UserRole.CUSTOMER: [
        "orders:read",
    ],
}



for _r, _p in list(DEFAULT_ROLE_PERMISSIONS.items()):
    if isinstance(_r, UserRole):
        DEFAULT_ROLE_PERMISSIONS[_r.value] = _p


DEFAULT_ROLE_DESCRIPTIONS = {
    UserRole.SUPERADMIN: "Platform super administrator with unrestricted global system access.",
    UserRole.ADMIN: "Tenant administrator with full control over store settings, users, and organization.",
    UserRole.OWNER: "Store business owner with full management access across all retail operations.",
    UserRole.MANAGER: "Store branch manager overseeing daily store operations, billing, targets, purchases, and staff.",
    UserRole.CASHIER: "POS cashier responsible for fast checkout, scanning barcodes, and collecting payments.",
    UserRole.ACCOUNTANT: "Financial accountant managing invoices, tax GST filings, credit notes, and ledgers.",
    UserRole.INVENTORY_MANAGER: "Inventory controller managing stock levels, audits, batches, and purchase orders.",
    UserRole.WAREHOUSE_STAFF: "Warehouse handler managing stock movements, bin locations, and dispatch.",
    UserRole.PURCHASE_MANAGER: "Procurement manager handling vendor relations, purchase orders, and GRN receipts.",
    UserRole.SALES_EXECUTIVE: "Store sales associate handling counter sales, customer quotes, and discounts.",
    UserRole.CRM_SUPPORT: "Customer relationship specialist managing reviews, loyalty, and customer feedback.",
    UserRole.STAFF: "General retail staff handling front-desk store tasks and orders.",
    UserRole.CUSTOMER: "Retail store customer account with access to personal orders, loyalty, and profile.",
}


for _r, _d in list(DEFAULT_ROLE_DESCRIPTIONS.items()):
    if isinstance(_r, UserRole):
        DEFAULT_ROLE_DESCRIPTIONS[_r.value] = _d
