# Retail SaaS Backend

Smart Retail POS & E-Commerce API built with FastAPI, SQLAlchemy 2.0, MySQL, JWT, Redis, Celery, and AWS S3.

## Stack

- **Backend:** FastAPI
- **Database:** MySQL (AWS RDS compatible)
- **ORM:** SQLAlchemy 2.0
- **Migrations:** Alembic
- **Auth:** JWT
- **Cache/Queue:** Redis + Celery
- **Storage:** AWS S3
- **Container:** Docker

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Configure environment
# Edit .env — DATABASE_URL example:
# DATABASE_URL=mysql+pymysql://root:root@localhost:3306/retel_os

# Initialize MySQL database and tables
python scripts/init_db.py

# Run API
uvicorn app.main:app --reload

# Or with Docker
docker-compose up --build
```

## Bootstrap

```bash
python scripts/create_admin.py "My Store" mystore admin@store.com "Admin User" secretpass
python scripts/seed_data.py
```

## API Docs

- Swagger UI: http://localhost:8000/docs
- Health: http://localhost:8000/health

## Modules

| Module | Prefix |
|--------|--------|
| Auth | `/api/v1/auth` |
| Users | `/api/v1/users` |
| Stores | `/api/v1/stores` |
| Products | `/api/v1/products` |
| Inventory | `/api/v1/inventory` |
| Suppliers | `/api/v1/suppliers` |
| Orders | `/api/v1/orders` |
| Billing | `/api/v1/billing` |
| Invoices | `/api/v1/invoices` |
| GST Rates | `/api/v1/gst-rates` |
| Refunds | `/api/v1/refunds` |
| Credit Notes | `/api/v1/credit-notes` |
| Payments | `/api/v1/payments` |
| Customers | `/api/v1/customers` |
| WhatsApp | `/api/v1/whatsapp` |
| SMS | `/api/v1/sms` |
| Reports | `/api/v1/reports` |
| Analytics | `/api/v1/analytics` |
| AI | `/api/v1/ai` |

## Billing & GST Module (Module 2)

Cart and returns live under `/api/v1/billing`. Invoices, GST, refunds, and reports use their own prefixes.

### Billing (`/api/v1/billing`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/cart/add-item` | Add product to cart |
| PUT | `/cart/update-item` | Update cart line |
| DELETE | `/cart/remove-item` | Remove cart line |
| GET | `/cart` | Get cart summary |
| POST | `/cart/apply-discount` | Apply cart discount |
| POST | `/returns` | Process item return |

### Invoices (`/api/v1/invoices`)

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `` | Checkout (cart → invoice + payments) |
| GET | `` | Search invoices |
| GET | `/{id}` | Invoice details |
| GET | `/{id}/pdf` | Download GST PDF |
| POST | `/{id}/reprint` | Reprint receipt |

### GST, Refunds, Credit Notes, Reports

| Prefix | Key endpoints |
|--------|----------------|
| `/api/v1/gst-rates` | GET, POST, PUT `/{id}` |
| `/api/v1/refunds` | POST, GET, GET `/{id}`, POST `/{id}/approve` |
| `/api/v1/credit-notes` | POST, GET, GET `/{id}` |
| `/api/v1/reports` | `/daily-billing`, `/payment-summary` |

Legacy routes removed from billing: `POST /billing/invoices/{order_id}`, `GET /billing/invoices/{id}/pdf`, `POST /billing/orders/{id}/return`. Use `/api/v1/invoices` and `POST /billing/returns` instead.

## Migrations

```bash
alembic revision --autogenerate -m "description"
alembic upgrade head
```

## WhatsApp Setup

Configure these values in `.env` or through the `/api/v1/whatsapp/settings` API:

- `WHATSAPP_API_TOKEN`: Meta system-user access token
- `WHATSAPP_PHONE_NUMBER_ID`: Meta WhatsApp phone number ID
- `WHATSAPP_BUSINESS_ACCOUNT_ID`: optional WABA ID
- `WHATSAPP_WEBHOOK_VERIFY_TOKEN`: token used during Meta webhook verification
- `WHATSAPP_APP_SECRET`: Meta app secret used to validate webhook signatures
- `APP_BASE_URL`: public HTTPS API URL used for signed invoice and ledger links
- `GEMINI_API_KEY`: required for Gemini text/vision AI features
- `SAAS_UPI_VPA` and `SAAS_UPI_PAYEE_NAME`: fallback payment details

In Meta Business Manager:

1. Configure the webhook callback URL as `https://<public-api-host>/api/v1/whatsapp/webhook`.
2. Subscribe to `messages` and `message_status`.
3. Create and approve the invoice and order-confirmation templates configured in WhatsApp settings.
4. Use a permanent/system-user access token and keep it server-side.

## SMS Notifications (Twilio, Exotel/DLT, Mock)

SMS notifications support per-tenant and per-store configuration (`mock`, `twilio`, or `exotel` with Indian DLT Entity/Template IDs) via `GET /api/v1/sms/settings` and `PUT /api/v1/sms/settings`, falling back to `.env` defaults when no database setting is saved.

For a no-cost local test, leave `INVOICE_SMS_PROVIDER=mock` and `SMS_PROVIDER=mock`. Mock messages are recorded locally and run inline without requiring Redis or a Celery worker. To send live SMS:
- **Twilio**: Set `INVOICE_SMS_PROVIDER=twilio` (or update via `/api/v1/sms/settings`) with `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM_NUMBER` or `TWILIO_MESSAGING_SERVICE_SID`. Delivery callbacks arrive at `POST /api/v1/sms/twilio/status` (authenticated with `SMS_STATUS_CALLBACK_TOKEN` and `X-Twilio-Signature`).
- **Exotel (India DLT)**: Set `INVOICE_SMS_PROVIDER=exotel` with `SMS_API_KEY`, `SMS_API_SECRET`, `SMS_ACCOUNT_SID`, `SMS_SENDER_ID`, `SMS_DLT_ENTITY_ID`, and `SMS_DLT_TEMPLATE_ID` / `SMS_OTP_DLT_TEMPLATE_ID` / `SMS_GENERAL_DLT_TEMPLATE_ID`. Delivery callbacks arrive at `POST /api/v1/sms/exotel/status`.

Available SMS endpoints under `/api/v1/sms`:
- `GET /api/v1/sms/settings` and `PUT /api/v1/sms/settings` — Manage provider credentials, DLT IDs, and automatic send toggles (`auto_send_invoice`, `auto_send_order_confirm`, `auto_send_payment_confirm`, `auto_send_khata_reminder`, `auto_send_delivery`, `auto_send_return`).
- `POST /api/v1/sms/test-connection` — Send a test SMS using active provider configuration.
- `POST /api/v1/sms/invoices/{invoice_id}` — Queue/send invoice SMS (with 60s duplicate cooldown unless `force=true`).
- `POST /api/v1/sms/send` — Send custom or promotional SMS to a customer or phone number.
- `POST /api/v1/sms/khata-reminders/{customer_id}` and `POST /api/v1/sms/khata-reminders/broadcast` — Send Khata due balance reminders.
- `GET /api/v1/sms/history`, `GET /api/v1/sms/messages/{message_id}`, and `POST /api/v1/sms/messages/{message_id}/retry` — Inspect logs and retry failed messages.

Customer communication endpoints (`POST /api/v1/customers/notifications/sms`, `POST /api/v1/customers/campaigns/send`, and `POST /api/v1/customers/{customer_id}/send-ledger-pdf?channel=SMS`) also dispatch through `SMSService`. SMS is skipped automatically for customers with `sms_opt_in=false`.

5. Start Redis, the Celery worker, and Celery beat when using Docker Compose.

Run these readiness checks before production testing:

```bash
python scripts/check_whatsapp_setup.py
python scripts/check_sms_setup.py
python scripts/check_payments_setup.py
```

## Live Payments & UPI Gateways

- Configure Razorpay fallback keys in `.env` (`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`), and/or add per-tenant / per-store gateways (`razorpay`, `phonepe`, `cashfree`) via `POST /api/v1/payments/payment-gateways` (secrets are encrypted at rest with `SECRET_KEY`).
- Signed provider callbacks (no user JWT required):
  - `POST /api/v1/payments/webhook` (`X-Webhook-Signature` / `X-Razorpay-Signature` / `X-Hub-Signature-256`)
  - `POST /api/v1/payments/upi/callback/razorpay` (`X-Razorpay-Signature`)
  - `POST /api/v1/payments/upi/callback/cashfree` (`x-webhook-signature` + `x-webhook-timestamp`)
  - `POST /api/v1/payments/upi/callback/phonepe/{merchant_order_id}` (`X-VERIFY` or body `checksum`)

## Tests

```bash
pytest tests/ -v
```
