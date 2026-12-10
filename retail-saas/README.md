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

## Invoice SMS via Exotel

Invoice SMS is separate from WhatsApp. It uses the Exotel SMS API and has its
own provider setting; changing `INVOICE_SMS_PROVIDER` does not change the SMS
provider used by authentication OTPs.

For a no-cost local test, leave `INVOICE_SMS_PROVIDER=mock`. Mock messages are
recorded locally and are not delivered to a phone; mock sends run inline and
do not require Redis or a Celery worker. To use an Exotel trial,
configure `INVOICE_SMS_PROVIDER=exotel` and set `SMS_API_KEY`,
`SMS_API_SECRET`, `SMS_ACCOUNT_SID`, `SMS_SENDER_ID`, `SMS_DLT_ENTITY_ID`,
`SMS_DLT_TEMPLATE_ID`, and `SMS_BASE_URL` in `.env`. Use
`https://api.in.exotel.com` for the Mumbai region.

Indian SMS delivery requires an Exotel account with available credit and
registered DLT entity, sender header, and matching message template. Set
`SMS_STATUS_CALLBACK_TOKEN` to a random value of at least 16 characters to
receive Exotel delivery updates at
`https://<public-api-host>/api/v1/sms/exotel/status`. `APP_BASE_URL` must be
reachable by customers because invoice SMS includes a signed PDF link.
Set `SMS_PUBLIC_API_URL` to the public API origin if it differs from
`APP_BASE_URL`; use `http://127.0.0.1:8000` for local API testing.

Use `POST /api/v1/sms/invoices/{invoice_id}` to manually send an invoice SMS
and `GET /api/v1/sms/history` to view SMS status. Sending automatically after
invoice creation is disabled by default; enable it with
`SMS_AUTO_SEND_INVOICES=true` after verifying manual delivery. SMS is skipped
for customers who have opted out.

See the [Exotel SMS API overview](https://developer.exotel.com/docs/sms-api/overview)
and [send SMS reference](https://developer.exotel.com/docs/sms-api/api-reference/send-sms)
for account, DLT, and regional endpoint requirements.
5. Start Redis, the Celery worker, and Celery beat when using Docker Compose.

Run this readiness check before production testing:

```bash
python scripts/check_whatsapp_setup.py
```

## Tests

```bash
pytest tests/ -v
```
