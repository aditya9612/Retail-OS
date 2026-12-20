
from contextlib import asynccontextmanager
from pathlib import Path
import json

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.v1.ai.router import router as ai_router
from app.api.v1.analytics.router import router as analytics_router
from app.api.v1.auth.router import router as auth_router
from app.api.v1.billing.router import router as billing_router
from app.api.v1.credit_notes.router import router as credit_notes_router
from app.api.v1.customers.router import router as customers_router
from app.api.v1.dashboard.router import router as dashboard_router
from app.api.v1.manager.router import router as manager_router
from app.api.v1.audit_logs.router import router as audit_logs_router
from app.api.v1.staff_attendance.router import router as staff_attendance_router
from app.api.v1.ecommerce.router import router as ecommerce_router
from app.api.v1.coupons.router import router as coupons_router
from app.api.v1.delivery.router import router as delivery_router
from app.api.v1.gst_rates.router import router as gst_rates_router
from app.api.v1.grn.router import router as grn_router
from app.api.v1.inventory.router import router as inventory_router
from app.api.v1.invoices.router import router as invoices_router
from app.api.v1.orders.router import router as orders_router
from app.api.v1.order_returns.router import router as order_returns_router
from app.api.v1.payments.router import router as payments_router
from app.api.v1.printer.router import router as printer_router
from app.api.v1.realtime.router import router as realtime_router
from app.api.v1.settlements.router import router as settlements_router
from app.api.v1.store_operations.router import router as store_operations_router
from app.api.v1.upi.router import router as upi_router
from app.api.v1.products.router import router as products_router
from app.api.v1.categories.router import router as categories_router
from app.api.v1.purchase_orders.router import router as purchase_orders_router
from app.api.v1.purchase_order_returns.router import router as purchase_order_returns_router
from app.api.v1.reviews.router import router as reviews_router
from app.api.v1.refunds.router import router as refunds_router
from app.api.v1.reports.router import router as reports_router
from app.api.v1.stores.router import router as stores_router
from app.api.v1.sales import router as sales_router
from app.api.v1.store_transfers import router as store_transfers_router
from app.api.v1.store_target import router as store_target_router
from app.api.store_expenses import router as store_expenses_router
from app.api.v1.suppliers.router import router as suppliers_router
from app.api.v1.users.router import router as users_router
from app.api.v1.roles.router import router as roles_router
from app.api.v1.warehouses.router import router as warehouses_router
from app.api.v1.whatsapp.router import router as whatsapp_router
from app.api.v1.super_admins.router import router as super_admin_router
from app.api.v1.saas_billing.router import router as saas_billing_router
from app.api.v1.saas.router import router as saas_router
from app.api.v1.sms.router import router as sms_router
from app.api.v1.multi_store.router import router as multi_store_router
from app.api.v1.document_settings.router import router as document_settings_router
from app.api.v1.pos.router import router as pos_router
from app.api.v1.variants.router import router as variants_router
from app.api.v1.customer_support.router import router as customer_support_router
from app.api.v1.storefront.router import router as storefront_router
from app.api.v1.public_storefront.router import router as public_storefront_router
from app.api.v1.notifications.router import router as notifications_router

from app.core.config import get_settings
from app.core.database import init_db, SessionLocal
from app.core.logger import logger
from app.core.middleware import TenantMiddleware

from fastapi.openapi.docs import get_swagger_ui_oauth2_redirect_html
from app.models import *

settings = get_settings()


if settings.APP_ENV == "production" and getattr(settings, "AUTH_FIXED_OTP_ENABLED", False):
    raise RuntimeError("Fixed OTP must be disabled in production.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        init_db()
        logger.info("Database connected and tables verified")
        from app.services.super_admin_service import seed_initial_super_admin

        seed_initial_super_admin()
    except Exception as exc:
        logger.error("Database initialization failed: %s", exc)
        raise

    yield


openapi_tags = [
    # --- Top: Core Operational Setup & Masters ---
    {
        "name": "auth",
        "description": "Authentication, user login, OTP verification, and JWT session tokens.",
    },
    {
        "name": "Users",
        "description": "User and employee accounts, credentials, and store assignments.",
    },
    {
        "name": "Roles",
        "description": "Role-based access control (RBAC) and permissions management.",
    },
    {
        "name": "Stores",
        "description": "Store outlets, retail branch locations, and store settings.",
    },
    {
        "name": "Store Targets",
        "description": "Store revenue and sales performance targets.",
    },
    {
        "name": "Store Transfers",
        "description": "Inter-store inventory transfer and stock allocation requests.",
    },
    {
        "name": "Store Expenses",
        "description": "Store-level daily operational expense logs and accounting.",
    },
    {
        "name": "products",
        "description": "Product catalog, SKU definitions, pricing, barcodes, and master records.",
    },
    {
        "name": "product-variants",
        "description": "Product size, color, and attribute variant matrices.",
    },
    {
        "name": "categories",
        "description": "Product categorization, hierarchy, and taxonomy.",
    },
    {
        "name": "inventory",
        "description": "Stock level tracking, adjustments, audits, and warehouse positions.",
    },
    {
        "name": "suppliers",
        "description": "Supplier directory, vendor contacts, and vendor terms.",
    },
    {
        "name": "warehouses",
        "description": "Warehouse facilities and physical inventory holding hubs.",
    },
    {
        "name": "grn",
        "description": "Goods Received Notes (GRN) for inbound supplier shipments.",
    },
    # --- Centre: Procurement, Orders, POS, Invoices & Documents ---
    {
        "name": "Purchase Orders",
        "description": "Supplier Purchase Order management, fulfillment tracking, and PO PDF exports.",
    },
    {
        "name": "purchase-order-returns",
        "description": "Purchase order return to vendor workflows.",
    },
    {
        "name": "delivery",
        "description": "Delivery tracking, dispatch schedules, and courier management.",
    },
    {
        "name": "Coupons",
        "description": "Discount vouchers, promotional codes, and coupon redemption.",
    },
    {
        "name": "orders",
        "description": "Sales orders, cart checkout, and customer transactions.",
    },
    {
        "name": "Order Returns",
        "description": "Customer returns, exchange items, and restocking.",
    },
    {
        "name": "billing",
        "description": "POS billing engine, barcode scanning, and fast cashier checkout.",
    },
    {
        "name": "pos-shifts",
        "description": "POS cash registers, cashier drawer shifts, opening/closing floats, and shift Z-Reports.",
    },
    {
        "name": "invoices",
        "description": "Tax Invoices, invoice status, billing history, and PDF invoice / POS bill generation.",
    },
    {
        "name": "gst-rates",
        "description": "GST tax slab definitions and HSN/SAC rate configurations.",
    },
    {
        "name": "refunds",
        "description": "Order refunds, returns, and payment reversals.",
    },
    {
        "name": "Credit Notes",
        "description": "Credit Note management, refund allocations, and Credit Note PDF exports.",
    },
    {
        "name": "payments",
        "description": "Customer payment processing, split tenders, and payment records.",
    },
    {
        "name": "customers",
        "description": "Customer directory, loyalty points, customer ledger, credit limits, and directory exports.",
    },
    {
        "name": "Document Settings",
        "description": "Customizable branding, invoice prefix/padding sequence rules, terms, and visual document styling.",
    },
    # --- Centre-Lower: Reports & Business Analytics ---
    {
        "name": "Report Exports",
        "description": "Unified on-demand document export engine supporting 22 business reports (23 identifiers including alias) in CSV, Excel (.xlsx), and PDF formats.",
    },
    {
        "name": "Sales Reports",
        "description": "Daily, monthly, and yearly sales analytics, turnover trends, and top selling products.",
    },
    {
        "name": "Inventory Reports",
        "description": "Live stock levels, low-stock reorder alerts, slow-moving items, and inventory valuation.",
    },
    {
        "name": "GST Reports",
        "description": "Tax compliance, GSTR sales registers, and tax liability breakdowns.",
    },
    {
        "name": "Customer Reports",
        "description": "Customer activity, retention cohorts, customer lifetime value (CLV), and RFM segmentation.",
    },
    {
        "name": "Payment Reports",
        "description": "Daily billing register, cashier reconciliation, and payment gateway/method distribution.",
    },
    {
        "name": "Profitability Reports",
        "description": "Product margin analysis and store-wide Profit & Loss financial statements.",
    },
    {
        "name": "Multi-Store Reports",
        "description": "Comparative cross-store analytics across revenue, profit, inventory, and customer growth.",
    },
    {
        "name": "Sales",
        "description": "General sales analytics.",
    },
    # --- End: Dashboards, AI, Integrations & Administration ---
    {
        "name": "Dashboard",
        "description": "Executive dashboard KPIs and summary metrics.",
    },
    {
        "name": "E-Commerce",
        "description": "E-Commerce storefront analytics, KPIs, online orders, and revenue metrics.",
    },
    {
        "name": "analytics",
        "description": "Advanced analytics and predictive retail business intelligence.",
    },
    {
        "name": "ai",
        "description": "Retail-OS AI assistant, inventory forecasts, and smart insights.",
    },
    {
        "name": "whatsapp",
        "description": "WhatsApp messaging notifications, billing receipts, and alerts.",
    },
    {
        "name": "Customer Support AI Bot",
        "description": "24/7 AI Customer Support, Live Order Tracking, Tax Invoice PDF downloads, Self-Service Returns, and Interactive Web Chat Widget.",
    },
    {
        "name": "reviews",
        "description": "Customer product and store feedback reviews.",
    },
    {
        "name": "Super Admins",
        "description": "Platform-wide super administrator controls.",
    },
    {
        "name": "SaaS Billing",
        "description": "Tenant SaaS subscription plans, billing cycle, and invoices.",
    },
    {
        "name": "SaaS Usage",
        "description": "Tenant plan quotas, resource usage limits, and metering.",
    },
    {
        "name": "Notifications",
        "description": "Unified notifications management, user/customer/SuperAdmin inbox, preferences, and delivery logs.",
    },
    {
        "name": "Notification Templates",
        "description": "Multi-locale notification message templates for tenant and platform defaults.",
    },
]


app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    openapi_url=f"{settings.API_V1_PREFIX}/openapi.json",
    docs_url=None,
    redoc_url="/redoc",
    lifespan=lifespan,
    openapi_tags=openapi_tags,
)

app.state.db_factory = SessionLocal




@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html():
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{app.title} - Swagger UI</title>

        <link
            rel="stylesheet"
            href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.15/swagger-ui.css"
        >

        <style>
            #token-expiry-modal {{
                display: none;
                position: fixed;
                z-index: 99999;
                inset: 0;
                background: rgba(0, 0, 0, 0.65);
                align-items: center;
                justify-content: center;
            }}

            #token-expiry-box {{
                background: white;
                color: #222;
                width: 90%;
                max-width: 440px;
                padding: 25px;
                border-radius: 10px;
                box-shadow: 0 8px 30px rgba(0, 0, 0, 0.3);
            }}

            #token-expiry-box h2 {{
                margin-top: 0;
            }}

            #token-expiry-box input,
            #token-expiry-box select {{
                width: 100%;
                box-sizing: border-box;
                padding: 11px;
                margin: 8px 0;
                border: 1px solid #aaa;
                border-radius: 5px;
            }}

            #authorize-new-token {{
                background: #2563eb;
                color: white;
                border: 0;
                padding: 11px 18px;
                border-radius: 5px;
                cursor: pointer;
            }}

            #close-token-modal {{
                margin-left: 8px;
                padding: 11px 18px;
                cursor: pointer;
            }}

            #token-modal-error {{
                color: #dc2626;
                white-space: pre-wrap;
            }}
        </style>
    </head>

    <body>
        <div id="swagger-ui"></div>

        <div id="token-expiry-modal">
            <div id="token-expiry-box">
                <h2>Session Expired</h2>

                <p>Your access token has expired. Please log in again.</p>

                <label for="login-account-type">Login as</label>
                <select id="login-account-type">
                    <option value="admin">Admin</option>
                    <option value="super_admin">Super Admin</option>
                </select>

                <label for="login-identifier" id="login-identifier-label">
                    Admin email
                </label>
                <input
                    id="login-identifier"
                    type="text"
                    placeholder="Enter your email"
                    autocomplete="username"
                >

                <label for="login-password">Password</label>
                <input
                    id="login-password"
                    type="password"
                    placeholder="Enter your password"
                    autocomplete="current-password"
                >

                <button id="authorize-new-token">
                    Login and Authorize
                </button>

                <button id="close-token-modal">
                    Close
                </button>

                <p id="token-modal-error"></p>
            </div>
        </div>

        <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.15/swagger-ui-bundle.js"></script>

        <script>
            let swaggerUI;
            let loginInProgress = false;

            function showTokenExpiryModal() {{
                const modal = document.getElementById("token-expiry-modal");
                modal.style.display = "flex";
                document.getElementById("login-identifier").focus();
            }}

            function hideTokenExpiryModal() {{
                document.getElementById("token-expiry-modal").style.display = "none";
            }}

            function updateLoginIdentifierLabel() {{
                const accountType = document.getElementById("login-account-type").value;
                const label = document.getElementById("login-identifier-label");
                const input = document.getElementById("login-identifier");

                if (accountType === "super_admin") {{
                    label.innerText = "Super Admin email or mobile";
                    input.placeholder = "Enter registered email or mobile";
                }} else {{
                    label.innerText = "Admin email";
                    input.placeholder = "Enter your email";
                }}
            }}

            document.getElementById("login-account-type").addEventListener(
                "change",
                updateLoginIdentifierLabel
            );

            window.onload = function() {{
                swaggerUI = SwaggerUIBundle({{
                    url: "{app.openapi_url}",
                    dom_id: "#swagger-ui",
                    deepLinking: true,
                    displayRequestDuration: true,
                    persistAuthorization: true,

                    responseInterceptor: function(response) {{
                        if (response.status === 401) {{
                            let responseText = "";

                            try {{
                                if (typeof response.body === "string") {{
                                    responseText = response.body.toLowerCase();
                                }} else if (response.body) {{
                                    responseText = JSON.stringify(response.body).toLowerCase();
                                }} else if (response.text) {{
                                    responseText = response.text.toLowerCase();
                                }}
                            }} catch (error) {{
                                responseText = "";
                            }}

                            const tokenExpired =
                                responseText.includes("access token expired") ||
                                responseText.includes("token has expired") ||
                                responseText.includes("token expired");

                            if (tokenExpired) {{
                                swaggerUI.authActions.logout(["RetailOSBearer"]);
                                showTokenExpiryModal();
                            }}
                        }}

                        return response;
                    }}
                }});
            }};

            document.getElementById("authorize-new-token").onclick = async function() {{
                if (loginInProgress) {{
                    return;
                }}

                const accountType = document.getElementById("login-account-type").value;
                const identifier = document.getElementById("login-identifier").value.trim();
                const password = document.getElementById("login-password").value;
                const errorElement = document.getElementById("token-modal-error");
                const loginButton = document.getElementById("authorize-new-token");

                errorElement.innerText = "";

                if (!identifier || !password) {{
                    errorElement.innerText = "Please enter your login details.";
                    return;
                }}

                let loginUrl;
                let requestBody;

                if (accountType === "super_admin") {{
                    loginUrl = "/api/v1/super-admins/login";
                    requestBody = {{
                        identifier: identifier,
                        password: password
                    }};
                }} else {{
                    loginUrl = "/api/v1/auth/login";
                    requestBody = {{
                        email: identifier,
                        password: password
                    }};
                }}

                loginInProgress = true;
                loginButton.disabled = true;
                loginButton.innerText = "Logging in...";

                try {{
                    const response = await fetch(loginUrl, {{
                        method: "POST",
                        headers: {{
                            "Content-Type": "application/json",
                            "Accept": "application/json"
                        }},
                        body: JSON.stringify(requestBody)
                    }});

                    let result = {{}};

                    try {{
                        result = await response.json();
                    }} catch (parseError) {{
                        result = {{}};
                    }}

                    if (!response.ok) {{
                        const message =
                            result.detail ||
                            result.message ||
                            result.error ||
                            "Login failed. Please check your credentials.";

                        throw new Error(
                            typeof message === "string"
                                ? message
                                : JSON.stringify(message)
                        );
                    }}

                    if (!result.access_token) {{
                        throw new Error(
                            "Login response did not contain an access token."
                        );
                    }}

                    swaggerUI.authActions.authorize({{
                        RetailOSBearer: {{
                            name: "RetailOSBearer",
                            schema: {{
                                type: "http",
                                scheme: "bearer"
                            }},
                            value: result.access_token
                        }}
                    }});

                    document.getElementById("login-password").value = "";
                    document.getElementById("login-identifier").value = "";

                    hideTokenExpiryModal();

                    alert(
                        "Login successful. Swagger is authorized. " +
                        "Please execute your API request again."
                    );

                }} catch (error) {{
                    errorElement.innerText = error.message || "Login failed.";
                }} finally {{
                    loginInProgress = false;
                    loginButton.disabled = false;
                    loginButton.innerText = "Login and Authorize";
                }}
            }};

            document.getElementById("close-token-modal").onclick = function() {{
                hideTokenExpiryModal();
            }};
        </script>
    </body>
    </html>
    """

    return HTMLResponse(content=html)


@app.get("/docs/oauth2-redirect", include_in_schema=False)
async def swagger_ui_redirect():
    return get_swagger_ui_oauth2_redirect_html()




from app.core.exceptions import register_exception_handlers

register_exception_handlers(app)




from fastapi.openapi.utils import get_openapi


def custom_openapi():
    if not app.openapi_schema:
        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            openapi_version=app.openapi_version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
            servers=app.servers,
            terms_of_service=app.terms_of_service,
            contact=app.contact,
            license_info=app.license_info,
        )

        app.openapi_schema = openapi_schema

    from app.utils.constants import RoleEnum

    allowed_roles = [r.value for r in RoleEnum]

    schemas = app.openapi_schema.get("components", {}).get("schemas", {})

    body_schema = schemas.get("Body_create_user_api_v1_users_post")

    if (
        body_schema
        and "properties" in body_schema
        and "role" in body_schema["properties"]
    ):
        body_schema["properties"]["role"]["enum"] = allowed_roles
        body_schema["properties"]["role"]["description"] = (
            f"Select user role: {', '.join(allowed_roles)}"
        )
        body_schema["properties"]["role"]["default"] = "cashier"

    for path in ["/api/v1/delivery/methods", "/api/v1/delivery/zones"]:
        for param in (
            app.openapi_schema
            .get("paths", {})
            .get(path, {})
            .get("get", {})
            .get("parameters", [])
        ):
            if param.get("name") == "is_active":
                param["required"] = True


    grn_reject_op = (
        app.openapi_schema
        .get("paths", {})
        .get("/api/v1/grn/{grn_id}/reject", {})
        .get("post", {})
    )

    if "requestBody" in grn_reject_op:
        del grn_reject_op["requestBody"]

    for param in grn_reject_op.get("parameters", []):
        if param.get("name") == "reason":
            param["required"] = True
            param["description"] = (
                "Rejection reason is required to reject a Goods Received Note (GRN)"
            )

    return app.openapi_schema


app.openapi = custom_openapi



from starlette.types import ASGIApp, Receive, Scope, Send


UPLOAD_DIR = Path("uploads")
PRODUCT_UPLOAD_DIR = UPLOAD_DIR / "products"
USER_UPLOAD_DIR = UPLOAD_DIR / "users"

PRODUCT_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
USER_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)



class UserJsonToFormMiddleware:
    """Seamlessly adapts JSON payloads on POST /api/v1/users to multipart form-data."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if (
            scope.get("type") == "http"
            and scope.get("path", "").rstrip("/") == "/api/v1/users"
            and scope.get("method") == "POST"
        ):
            headers_dict = dict(scope.get("headers", []))
            ct = headers_dict.get(b"content-type", b"").decode("latin1")

            if "application/json" in ct:
                body = bytearray()

                while True:
                    message = await receive()
                    body.extend(message.get("body", b""))

                    if not message.get("more_body", False):
                        break

                try:
                    data = json.loads(body.decode("utf-8")) if body else {}
                except Exception:
                    data = {}

                
                if "role_id" in data:
                    if not data.get("role"):
                        try:
                            from app.core.database import SessionLocal
                            from app.models.role import Role

                            with SessionLocal() as db_session:
                                r = (
                                    db_session.query(Role)
                                    .filter(Role.id == data["role_id"])
                                    .first()
                                )

                                if r:
                                    data["role"] = r.name

                        except Exception:
                            pass

                    data.pop("role_id", None)

                boundary = "----RetailOSFormBoundaryXyZ12345"
                body_parts = []

                for k, v in data.items():
                    if v is not None:
                        body_parts.append(
                            f'--{boundary}\r\n'
                            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                            f'{v}\r\n'
                        )

                body_parts.append(f'--{boundary}--\r\n')
                new_body = "".join(body_parts).encode("utf-8")

                new_headers = []

                for k, v in scope.get("headers", []):
                    if k.lower() == b"content-type":
                        new_headers.append(
                            (
                                b"content-type",
                                f"multipart/form-data; boundary={boundary}".encode("ascii"),
                            )
                        )
                    elif k.lower() == b"content-length":
                        new_headers.append(
                            (b"content-length", str(len(new_body)).encode("ascii"))
                        )
                    else:
                        new_headers.append((k, v))

                scope["headers"] = new_headers

                async def new_receive():
                    return {
                        "type": "http.request",
                        "body": new_body,
                        "more_body": False,
                    }

                return await self.app(scope, new_receive, send)

        return await self.app(scope, receive, send)



app.mount(
    "/uploads",
    StaticFiles(directory=str(UPLOAD_DIR)),
    name="uploads",
)



app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(TenantMiddleware)
app.add_middleware(UserJsonToFormMiddleware)


API_PREFIX = "/api/v1"



app.include_router(auth_router, prefix=API_PREFIX)
app.include_router(users_router, prefix=API_PREFIX)
app.include_router(roles_router, prefix=API_PREFIX)
app.include_router(stores_router, prefix=API_PREFIX)
app.include_router(store_target_router, prefix=API_PREFIX)
app.include_router(store_transfers_router, prefix=API_PREFIX)
app.include_router(store_expenses_router, prefix=API_PREFIX)
app.include_router(sales_router, prefix=API_PREFIX)
app.include_router(products_router, prefix=API_PREFIX)
app.include_router(categories_router, prefix=API_PREFIX)
app.include_router(inventory_router, prefix=API_PREFIX)
app.include_router(suppliers_router, prefix=API_PREFIX)
app.include_router(purchase_orders_router, prefix=API_PREFIX)
app.include_router(purchase_order_returns_router, prefix=API_PREFIX)
app.include_router(reviews_router, prefix=API_PREFIX)
app.include_router(delivery_router, prefix=API_PREFIX)
app.include_router(warehouses_router, prefix=API_PREFIX)
app.include_router(coupons_router, prefix=API_PREFIX)
app.include_router(orders_router, prefix=API_PREFIX)
app.include_router(order_returns_router, prefix=API_PREFIX)
app.include_router(billing_router, prefix=API_PREFIX)
app.include_router(invoices_router, prefix=API_PREFIX)
app.include_router(gst_rates_router, prefix=API_PREFIX)
app.include_router(refunds_router, prefix=API_PREFIX)
app.include_router(credit_notes_router, prefix=API_PREFIX)
app.include_router(upi_router, prefix=API_PREFIX)
app.include_router(realtime_router, prefix=API_PREFIX)
app.include_router(payments_router, prefix=API_PREFIX)
app.include_router(settlements_router, prefix=API_PREFIX)
app.include_router(store_operations_router, prefix=API_PREFIX)
app.include_router(printer_router, prefix=API_PREFIX)
app.include_router(customers_router, prefix=API_PREFIX)
app.include_router(whatsapp_router, prefix=API_PREFIX)
app.include_router(sms_router, prefix=API_PREFIX)
app.include_router(reports_router, prefix=API_PREFIX)
app.include_router(dashboard_router, prefix=API_PREFIX)
app.include_router(manager_router, prefix=API_PREFIX)
app.include_router(audit_logs_router, prefix=API_PREFIX)
app.include_router(staff_attendance_router, prefix=API_PREFIX)
app.include_router(ecommerce_router, prefix=API_PREFIX)
app.include_router(analytics_router, prefix=API_PREFIX)
app.include_router(ai_router, prefix=API_PREFIX)
app.include_router(multi_store_router, prefix=API_PREFIX)


app.include_router(grn_router, prefix=API_PREFIX)


app.include_router(super_admin_router, prefix=API_PREFIX)


app.include_router(saas_billing_router, prefix=API_PREFIX)
app.include_router(saas_router, prefix=API_PREFIX)


app.include_router(document_settings_router, prefix=API_PREFIX)


app.include_router(pos_router, prefix=API_PREFIX)


app.include_router(variants_router, prefix=API_PREFIX)


app.include_router(customer_support_router, prefix=API_PREFIX)
app.include_router(storefront_router, prefix=API_PREFIX)
app.include_router(public_storefront_router, prefix=API_PREFIX)

# Notifications Module APIs
app.include_router(notifications_router, prefix=API_PREFIX)



@app.get("/health")
def health_check():
    from sqlalchemy import text
    from app.core.database import engine

    db_status = "ok"

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        db_status = "error"

    return {
        "status": "ok" if db_status == "ok" else "degraded",
        "app": settings.APP_NAME,
        "database": db_status,
    }


@app.get("/voice-assistant", include_in_schema=False)
def voice_assistant_root():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/api/v1/ai/voice-assistant")


@app.get("/support-widget", include_in_schema=False)
def support_widget_root():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/api/v1/support/widget")

