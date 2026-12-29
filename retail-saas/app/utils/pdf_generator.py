import io
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import qrcode
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.models.customer import Customer
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.payment import Payment
from app.models.store import Store
from app.models.tenant import Tenant


def _fmt(value: Decimal | float | int | str) -> str:
    return f"{Decimal(str(value)):.2f}"


def _build_qr_payload(
    invoice: Invoice,
    store: Store | None,
    customer: Customer | None,
    seller_gstin: str | None = None,
    *,
    upi_id: str | None = None,
    upi_payee_name: str | None = None,
    payment_status: str | None = None,
    public_pdf_url: str | None = None,
    payable_amount: Decimal | float | int | str | None = None,
    currency: str | None = "INR",
) -> str:
    """
    Build a functional scannable QR payload:
    1. For unpaid/partial invoices with a valid store UPI ID and positive outstanding payable amount -> standard UPI URI.
    2. For paid/other invoices when public_pdf_url is available -> signed public invoice PDF URL.
    3. Fallback -> compact verifiable GST/invoice JSON payload.
    """
    status_norm = str(payment_status or getattr(invoice, "status", "") or "").strip().upper()
    total_dec = Decimal(str(getattr(invoice, "total_amount", 0) or 0))
    outstanding_dec = (
        Decimal(str(payable_amount))
        if payable_amount is not None
        else total_dec
    )
    clean_upi = str(upi_id).strip() if upi_id and str(upi_id).strip() else None
    upi_valid = bool(clean_upi and re.match(r"^[a-zA-Z0-9._-]{2,}@[a-zA-Z0-9.-]{2,}$", clean_upi))
    clean_curr = str(currency or "INR").strip().upper() or "INR"
    if not re.match(r"^[A-Z]{3}$", clean_curr):
        clean_curr = "INR"

    if (
        upi_valid
        and outstanding_dec > Decimal("0.00")
        and status_norm in ("UNPAID", "PARTIAL", "PENDING", "ISSUED", "")
    ):
        payee = str(upi_payee_name or (store.name if store and store.name else "Retail Store")).strip() or "Retail Store"
        params = urlencode(
            {
                "pa": clean_upi,
                "pn": payee[:50],
                "am": _fmt(outstanding_dec),
                "cu": clean_curr,
                "tn": f"Inv {invoice.invoice_number}"[:40],
            }
        )
        return f"upi://pay?{params}"

    if public_pdf_url:
        return str(public_pdf_url)

    resolved_seller_gstin = seller_gstin if seller_gstin is not None else (store.gstin if store and store.gstin else "")
    payload = {
        "invoice_no": invoice.invoice_number,
        "date": invoice.created_at.strftime("%Y-%m-%d") if invoice.created_at else "",
        "seller_gstin": resolved_seller_gstin or "",
        "buyer_gstin": customer.gstin if customer and customer.gstin else "",
        "total": _fmt(invoice.total_amount),
        "cgst": _fmt(invoice.cgst_amount),
        "sgst": _fmt(invoice.sgst_amount),
        "igst": _fmt(invoice.igst_amount),
    }
    return json.dumps(payload, separators=(",", ":"))


def _qr_image(qr_text: str) -> ImageReader:
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=4, border=4)
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


def generate_invoice_pdf(
    order: Order,
    invoice: Invoice,
    tenant: Tenant,
    store: Store | None = None,
    customer: Customer | None = None,
    items: list[dict[str, Any]] | None = None,
    payments: list[Payment] | None = None,
) -> bytes:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    y = height - 25 * mm

    store_name = store.name if store else tenant.name
    c.setFont("Helvetica-Bold", 16)
    c.drawString(25 * mm, y, "TAX INVOICE")
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 11)
    c.drawString(25 * mm, y, store_name)
    y -= 5 * mm
    c.setFont("Helvetica", 9)
    if store and store.address:
        c.drawString(25 * mm, y, store.address[:70])
        y -= 4 * mm
    if store and store.gstin:
        c.drawString(25 * mm, y, f"GSTIN: {store.gstin}")
        y -= 4 * mm
    elif tenant.gstin:
        c.drawString(25 * mm, y, f"GSTIN: {tenant.gstin}")
        y -= 4 * mm

    qr_text = _build_qr_payload(invoice, store, customer)
    c.drawImage(_qr_image(qr_text), width - 45 * mm, height - 45 * mm, 35 * mm, 35 * mm)

    y -= 6 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(25 * mm, y, f"Invoice: {invoice.invoice_number}")
    c.drawString(120 * mm, y, f"Date: {invoice.created_at.strftime('%d-%m-%Y') if invoice.created_at else ''}")
    y -= 8 * mm

    c.setFont("Helvetica-Bold", 9)
    c.drawString(25 * mm, y, "Bill To:")
    y -= 5 * mm
    c.setFont("Helvetica", 9)
    if customer:
        c.drawString(25 * mm, y, customer.name)
        y -= 4 * mm
        c.drawString(25 * mm, y, f"Mobile: {customer.phone}")
        y -= 4 * mm
        if customer.gstin:
            c.drawString(25 * mm, y, f"GSTIN: {customer.gstin}")
            y -= 4 * mm
        if customer.address:
            c.drawString(25 * mm, y, customer.address[:70])
            y -= 4 * mm
    else:
        c.drawString(25 * mm, y, "Walk-in Customer")
        y -= 4 * mm

    y -= 6 * mm
    c.setFont("Helvetica-Bold", 8)
    c.drawString(25 * mm, y, "Item")
    c.drawString(75 * mm, y, "HSN")
    c.drawString(95 * mm, y, "Qty")
    c.drawString(108 * mm, y, "Rate")
    c.drawString(125 * mm, y, "Disc")
    c.drawString(140 * mm, y, "GST%")
    c.drawString(155 * mm, y, "Tax")
    c.drawString(175 * mm, y, "Total")
    y -= 5 * mm
    c.setFont("Helvetica", 8)

    line_items = items or []
    if not line_items and order:
        line_items = [
            {
                "product_name": i.product_name,
                "hsn_code": "",
                "quantity": i.quantity,
                "unit_price": i.unit_price,
                "discount_amount": i.discount,
                "gst_rate": i.tax_rate,
                "gst_amount": i.tax_amount,
                "total_amount": i.total,
            }
            for i in order.items
        ]

    for item in line_items:
        if y < 40 * mm:
            c.showPage()
            y = height - 25 * mm
        c.drawString(25 * mm, y, str(item.get("product_name", "Item"))[:28])
        c.drawString(75 * mm, y, str(item.get("hsn_code") or ""))
        c.drawString(95 * mm, y, str(item.get("quantity")))
        c.drawString(108 * mm, y, _fmt(item.get("unit_price", 0)))
        c.drawString(125 * mm, y, _fmt(item.get("discount_amount", 0)))
        c.drawString(140 * mm, y, _fmt(item.get("gst_rate", 0)))
        c.drawString(155 * mm, y, _fmt(item.get("gst_amount", 0)))
        c.drawString(175 * mm, y, _fmt(item.get("total_amount", 0)))
        y -= 4.5 * mm

    y -= 8 * mm
    c.setFont("Helvetica", 9)
    c.drawString(130 * mm, y, f"Subtotal: {_fmt(invoice.subtotal)}")
    y -= 5 * mm
    if invoice.discount_amount > 0:
        c.drawString(130 * mm, y, f"Discount: -{_fmt(invoice.discount_amount)}")
        y -= 5 * mm
    c.drawString(130 * mm, y, f"CGST: {_fmt(invoice.cgst_amount)}")
    y -= 5 * mm
    c.drawString(130 * mm, y, f"SGST: {_fmt(invoice.sgst_amount)}")
    y -= 5 * mm
    c.drawString(130 * mm, y, f"IGST: {_fmt(invoice.igst_amount)}")
    y -= 5 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(130 * mm, y, f"Grand Total: {_fmt(invoice.total_amount)}")
    y -= 8 * mm

    if payments:
        c.setFont("Helvetica-Bold", 9)
        c.drawString(25 * mm, y, "Payment Details:")
        y -= 5 * mm
        c.setFont("Helvetica", 9)
        for payment in payments:
            ref = f" (Ref: {payment.transaction_id})" if payment.transaction_id else ""
            c.drawString(
                25 * mm,
                y,
                f"{payment.payment_method.upper()}: {_fmt(payment.amount)}{ref}",
            )
            y -= 4 * mm

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer.read()


def generate_saas_invoice_pdf(
    invoice: Any,
    tenant: Tenant,
    plan: Any = None,
) -> bytes:
    """Renders the SaaS Subscription Tax Invoice using the unified RetailOS A4 theme."""
    from reportlab.lib import colors
    from app.schemas.document_setting import BrandingContext
    from app.services.document_renderer_service import DocumentRenderer, NumberedReportCanvas

    buffer = io.BytesIO()
    c = NumberedReportCanvas(buffer, pagesize=A4)
    c._footer_left = "Generated by: RetailOS | Confidential"
    c._footer_center = "RetailOS Technologies Private Limited - B2B SaaS Tax Invoice"
    c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")

    width, height = A4
    margin = 36.0
    primary_color = colors.HexColor("#172554")
    border_color = colors.HexColor("#CBD5E1")
    text_dark = colors.HexColor("#0F172A")
    text_muted = colors.HexColor("#475569")

    provider_branding = BrandingContext(
        business_name="RetailOS Technologies Private Limited",
        address="Cloud Retail & POS Solutions, Pune, Maharashtra",
        email="support@retailos.in",
        gstin="27AABCR1234F1Z5",
        pan_number="AABCR1234F",
        show_gstin=True,
        show_qr=True,
    )

    tenant_title = tenant.name if tenant else "RetailOS Subscriber"
    inv_num = str(getattr(invoice, "invoice_number", "") or "SAAS-INV")
    created_at = getattr(invoice, "created_at", None)
    date_str = created_at.strftime("%d-%m-%Y") if created_at else "N/A"
    due_str = invoice.due_date.strftime("%d-%m-%Y") if getattr(invoice, "due_date", None) else "On Receipt"
    status_str = str(getattr(invoice, "status", "PAID") or "PAID").upper()
    qr_data = f"INV:{inv_num}|TENANT:{tenant_title}|AMT:{_fmt(invoice.total_amount)}|SAC:998313"

    renderer = DocumentRenderer()
    y = renderer._draw_transactional_header_and_banner(
        c=c,
        width=width,
        height=height,
        margin=margin,
        branding=provider_branding,
        primary_color=primary_color,
        doc_title="TAX INVOICE - SAAS SUBSCRIPTION",
        doc_subtitle="SAC: 998313 (IT Software Services)",
        meta_rows=[("Invoice No", inv_num), ("Date", date_str), ("Due Date", due_str)],
        status_text=status_str,
        qr_data=qr_data,
    )

    # Bill To (Subscriber / Tenant) & Subscription Summary Cards
    printable_w = width - 2 * margin
    card_w = (printable_w - 12.0) / 2.0
    card_h = 62.0

    # Left Card: Subscriber
    c.setFillColor(colors.HexColor("#F8FAFC"))
    c.setStrokeColor(border_color)
    c.setLineWidth(0.75)
    c.roundRect(margin, y - card_h, card_w, card_h, 3.0, stroke=1, fill=1)
    c.setFillColor(primary_color)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(margin + 10, y - 14, "BILLED TO (SUBSCRIBER)")
    c.setFillColor(text_dark)
    c.setFont("Helvetica-Bold", 9.0)
    c.drawString(margin + 10, y - 27, tenant_title[:38])
    c.setFont("Helvetica", 8.0)
    c.setFillColor(text_muted)
    gst_line = f"GSTIN: {tenant.gstin}" if (tenant and getattr(tenant, "gstin", None)) else "GSTIN: Unregistered / Consumer"
    c.drawString(margin + 10, y - 39, gst_line)
    if tenant and getattr(tenant, "email", None):
        c.drawString(margin + 10, y - 51, f"Email: {tenant.email}"[:42])

    # Right Card: Billing Cycle
    rx = margin + card_w + 12.0
    c.setFillColor(colors.HexColor("#F8FAFC"))
    c.setStrokeColor(border_color)
    c.roundRect(rx, y - card_h, card_w, card_h, 3.0, stroke=1, fill=1)
    c.setFillColor(primary_color)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(rx + 10, y - 14, "SUBSCRIPTION DETAILS")
    reason_label = getattr(invoice, "billing_reason", "subscription_cycle").replace("_", " ").title()
    currency = (getattr(invoice, "currency", None) or "INR").upper()
    c.setFillColor(text_dark)
    c.setFont("Helvetica", 8.2)
    c.drawString(rx + 10, y - 27, f"Billing Reason: {reason_label}"[:38])
    c.drawString(rx + 10, y - 39, f"Currency: {currency}")
    c.drawString(rx + 10, y - 51, "SAC Code: 998313 (Software Services)")

    y -= (card_h + 14.0)

    # Navy Table Header
    hdr_h = 20.0
    c.setFillColor(primary_color)
    c.rect(margin, y - hdr_h, printable_w, hdr_h, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(margin + 8, y - 13.5, "Description / Plan")
    c.drawString(margin + 225, y - 13.5, "SAC")
    c.drawString(margin + 280, y - 13.5, "Interval")
    c.drawRightString(margin + 415, y - 13.5, f"Rate ({currency})")
    c.drawRightString(width - margin - 8, y - 13.5, f"Total ({currency})")
    y -= hdr_h

    # Single Plan Row
    row_h = 22.0
    c.setFillColor(colors.white)
    c.setStrokeColor(border_color)
    c.rect(margin, y - row_h, printable_w, row_h, fill=1, stroke=1)
    c.setFillColor(text_dark)
    c.setFont("Helvetica", 8.5)
    plan_name = getattr(plan, "name", "Subscription Plan") if plan else "Subscription Plan"
    billing_int = getattr(plan, "billing_interval", "Monthly") if plan else "Monthly"
    c.drawString(margin + 8, y - 14, f"RetailOS SaaS - {plan_name}"[:44])
    c.drawString(margin + 225, y - 14, "998313")
    c.drawString(margin + 280, y - 14, str(billing_int).capitalize())
    c.drawRightString(margin + 415, y - 14, _fmt(invoice.subtotal))
    c.drawRightString(width - margin - 8, y - 14, _fmt(invoice.subtotal))
    y -= (row_h + 16.0)

    # Totals & Tax Breakdown Box (Right-aligned)
    tot_x = width - margin - 210.0
    c.setFont("Helvetica", 8.5)
    c.setFillColor(text_dark)
    c.drawString(tot_x, y, "Subtotal (Taxable):")
    c.drawRightString(width - margin - 6, y, f"{currency} {_fmt(invoice.subtotal)}")
    y -= 14.0
    if getattr(invoice, "tax_amount", 0) and invoice.tax_amount > 0:
        half_tax = (invoice.tax_amount / 2).quantize(Decimal("0.01"))
        c.drawString(tot_x, y, "CGST (9.0%):")
        c.drawRightString(width - margin - 6, y, f"{currency} {_fmt(half_tax)}")
        y -= 14.0
        c.drawString(tot_x, y, "SGST (9.0%):")
        c.drawRightString(width - margin - 6, y, f"{currency} {_fmt(half_tax)}")
        y -= 14.0
    else:
        c.drawString(tot_x, y, "GST (18%):")
        c.drawRightString(width - margin - 6, y, f"{currency} 0.00 (Inclusive/Nil)")
        y -= 14.0

    c.setFillColor(primary_color)
    c.roundRect(tot_x - 6, y - 16, (width - margin) - (tot_x - 6), 20.0, 3.0, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(tot_x, y - 11.5, "Grand Total:")
    c.drawRightString(width - margin - 6, y - 11.5, f"{currency} {_fmt(invoice.total_amount)}")
    y -= 32.0

    # Amber Notes Box
    notes_h = 34.0 if getattr(invoice, "paid_at", None) else 24.0
    c.setFillColor(colors.HexColor("#FFFBEB"))
    c.setStrokeColor(colors.HexColor("#FDE68A"))
    c.roundRect(margin, y - notes_h, printable_w, notes_h, 3.0, stroke=1, fill=1)
    c.setFillColor(colors.HexColor("#92400E"))
    c.setFont("Helvetica-Bold", 7.8)
    c.drawString(margin + 8, y - 11, "NOTES:")
    c.setFillColor(text_muted)
    c.setFont("Helvetica", 7.8)
    c.drawString(margin + 46, y - 11, "This is a computer-generated tax invoice for B2B SaaS software services. No signature required.")
    if getattr(invoice, "paid_at", None):
        c.drawString(margin + 8, y - 23, f"Payment Confirmed: Paid at {invoice.paid_at.strftime('%d-%m-%Y %H:%M:%S UTC')}")

    c.showPage()
    c.save()
    buffer.seek(0)
    return buffer.read()
