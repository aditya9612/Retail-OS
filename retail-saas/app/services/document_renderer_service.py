import io
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, Any, Optional
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import qrcode
import html
from reportlab.pdfgen import canvas
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageTemplate,
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    HRFlowable,
    Table as PlatyTable,
    TableStyle as PlatyTableStyle,
    Image as PlatyImage,
    Flowable,
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.graphics.shapes import Drawing, Rect, Circle, Line, Polygon, String
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics import renderPDF
from PIL import Image as PILImage

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAS_MATPLOTLIB = True
except (ImportError, ModuleNotFoundError):
    matplotlib = None
    plt = None
    HAS_MATPLOTLIB = False

from app.core.exceptions import AppException
from app.schemas.document_setting import BrandingContext
from app.services.export_theme import THEMES, get_theme_for_report, ExportTheme
from app.utils.helpers import amount_to_indian_words

logger = logging.getLogger(__name__)


def _xml_escape(text: Any) -> str:
    """Escapes XML/HTML special characters for safe ReportLab Platypus Paragraph formatting."""
    if text is None:
        return ""
    return html.escape(str(text), quote=False)


def _pick_report_font(text: Any, bold: bool = False, unicode_font: str = "Helvetica") -> str:
    """Choose Helvetica for pure-ASCII text (fast & test-searchable) and Unicode/Devanagari font when needed."""
    s = str(text or "")
    if s and any("\u0900" <= ch <= "\u097F" for ch in s):
        from reportlab.pdfbase import pdfmetrics
        reg_names = pdfmetrics.getRegisteredFontNames()
        if bold and "Devanagari-Bold" in reg_names:
            return "Devanagari-Bold"
        if "Devanagari" in reg_names:
            return "Devanagari"
    if all(ord(ch) < 128 for ch in s):
        return "Helvetica-Bold" if bold else "Helvetica"
    if unicode_font and unicode_font != "Helvetica":
        return f"{unicode_font}-Bold" if bold else unicode_font
    return "Helvetica-Bold" if bold else "Helvetica"


def _draw_top_right_corner_accent(
    canv: canvas.Canvas,
    x_right: float,
    y_top: float,
    height: float = 64.0,
    accent_light: colors.Color = colors.HexColor("#F59E0B"),
    accent_dark: colors.Color = colors.HexColor("#B45309"),
) -> None:
    """Draw a 3-band diagonal amber/gold corner accent ribbon on the top-right header edge."""
    canv.saveState()
    p0 = canv.beginPath()
    p0.moveTo(x_right - 74.0, y_top)
    p0.lineTo(x_right, y_top)
    p0.lineTo(x_right, y_top - height)
    p0.lineTo(x_right - 102.0, y_top - height)
    p0.close()
    canv.setFillColor(colors.HexColor("#FEF3C7"))
    canv.drawPath(p0, fill=1, stroke=0)

    p1 = canv.beginPath()
    p1.moveTo(x_right - 52.0, y_top)
    p1.lineTo(x_right, y_top)
    p1.lineTo(x_right, y_top - height)
    p1.lineTo(x_right - 80.0, y_top - height)
    p1.close()
    canv.setFillColor(accent_light)
    canv.drawPath(p1, fill=1, stroke=0)

    p2 = canv.beginPath()
    p2.moveTo(x_right - 22.0, y_top)
    p2.lineTo(x_right, y_top)
    p2.lineTo(x_right, y_top - height)
    p2.lineTo(x_right - 50.0, y_top - height)
    p2.close()
    canv.setFillColor(accent_dark)
    canv.drawPath(p2, fill=1, stroke=0)
    canv.restoreState()


def _draw_contact_vector_icon(canv: canvas.Canvas, kind: str, x: float, y: float, col: colors.Color) -> None:
    """Draw crisp mini vector icons (pin, phone, mail, store, calendar, user, coin) at (x, y)."""
    canv.saveState()
    canv.setFillColor(col)
    canv.setStrokeColor(col)
    canv.setLineWidth(0.75)
    if kind == "pin":
        canv.circle(x + 3.5, y + 4.2, 2.5, stroke=0, fill=1)
        p = canv.beginPath()
        p.moveTo(x + 1.3, y + 3.4)
        p.lineTo(x + 5.7, y + 3.4)
        p.lineTo(x + 3.5, y + 0.2)
        p.close()
        canv.drawPath(p, fill=1, stroke=0)
        canv.setFillColor(colors.white)
        canv.circle(x + 3.5, y + 4.3, 0.9, stroke=0, fill=1)
    elif kind == "phone":
        canv.roundRect(x + 1.2, y + 0.5, 4.6, 6.4, 1.1, stroke=0, fill=1)
        canv.setFillColor(colors.white)
        canv.rect(x + 2.0, y + 1.8, 3.0, 3.8, stroke=0, fill=1)
    elif kind == "mail":
        canv.rect(x + 0.5, y + 0.8, 6.4, 4.8, stroke=1, fill=0)
        p = canv.beginPath()
        p.moveTo(x + 0.6, y + 5.5)
        p.lineTo(x + 3.7, y + 2.8)
        p.lineTo(x + 6.8, y + 5.5)
        canv.drawPath(p, fill=0, stroke=1)
    elif kind == "calendar":
        canv.roundRect(x + 0.5, y + 0.4, 6.4, 5.6, 0.9, stroke=1, fill=0)
        canv.rect(x + 0.5, y + 4.2, 6.4, 1.8, stroke=0, fill=1)
        canv.line(x + 2.0, y + 5.6, x + 2.0, y + 6.8)
        canv.line(x + 5.4, y + 5.6, x + 5.4, y + 6.8)
    elif kind == "user":
        canv.circle(x + 3.7, y + 4.8, 1.7, stroke=0, fill=1)
        canv.roundRect(x + 1.0, y + 0.4, 5.4, 2.7, 1.2, stroke=0, fill=1)
    elif kind == "coin":
        canv.circle(x + 3.7, y + 3.3, 3.1, stroke=1, fill=1)
        canv.setFillColor(colors.white)
        canv.setFont("Helvetica-Bold", 4.6)
        canv.drawCentredString(x + 3.7, y + 1.8, "Rs")
    elif kind == "store":
        canv.rect(x + 1.0, y + 0.5, 6.6, 4.2, stroke=1, fill=0)
        p = canv.beginPath()
        p.moveTo(x + 0.3, y + 4.7)
        p.lineTo(x + 8.3, y + 4.7)
        p.lineTo(x + 7.4, y + 6.8)
        p.lineTo(x + 1.2, y + 6.8)
        p.close()
        canv.drawPath(p, fill=1, stroke=0)
        canv.rect(x + 3.3, y + 0.5, 2.0, 2.3, stroke=0, fill=1)
    canv.restoreState()


def _nice_axis_max(raw_max: float) -> float:
    """Round bar chart Y-axis maximum cleanly to human-friendly multiples (e.g. 500, 1000, 3000)."""
    import math
    if raw_max <= 0:
        return 10.0
    target = raw_max * 1.12
    exp = math.floor(math.log10(target))
    base = 10.0 ** exp
    frac = target / base
    for step in (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if frac <= step:
            return step * base
    return 10.0 * base


def _resolve_status_pill_colors(status_text: Any) -> Optional[tuple[str, str, str]]:
    """Return (bg_hex, border_hex, text_hex) for known operational status strings."""
    s = str(status_text or "").strip().lower().replace("_", " ")
    if not s:
        return None
    if s in (
        "in stock", "active", "paid", "delivered", "completed", "approved",
        "matched", "good", "healthy", "success", "normal", "resolved",
    ):
        return ("#DCFCE7", "#86EFAC", "#166534")
    if s in (
        "low stock", "pending", "scheduled", "partial", "partially paid", "draft",
        "assigned", "in transit", "dispatched", "warning", "reorder", "open",
    ):
        return ("#FFEDD5", "#FDBA74", "#9A3412")
    if s in (
        "out of stock", "expired", "inactive", "unpaid", "cancelled", "rejected",
        "failed", "overdue", "shortage", "critical", "void", "blocked",
    ):
        return ("#FEE2E2", "#FCA5A5", "#991B1B")
    if s in ("out for delivery", "received", "closed", "refunded", "excess", "info"):
        return ("#DBEAFE", "#93C5FD", "#1E40AF")
    return None


def _draw_status_pill_canvas(
    canv: canvas.Canvas,
    x_right: float,
    y_center: float,
    status_text: Any,
    font_name: str = "Helvetica-Bold",
    font_size: float = 7.0,
) -> float:
    """Draw a right-aligned rounded status pill at canvas coordinates and return its width."""
    txt = str(status_text or "").strip().upper()
    if not txt:
        return 0.0
    palette = _resolve_status_pill_colors(txt) or ("#E2E8F0", "#CBD5E1", "#334155")
    bg_hex, bd_hex, fg_hex = palette
    txt_w = canv.stringWidth(txt, font_name, font_size)
    pill_w = max(48.0, txt_w + 14.0)
    pill_h = 14.0
    x0 = x_right - pill_w
    y0 = y_center - pill_h / 2.0
    canv.saveState()
    canv.setFillColor(colors.HexColor(bg_hex))
    canv.setStrokeColor(colors.HexColor(bd_hex))
    canv.setLineWidth(0.75)
    canv.roundRect(x0, y0, pill_w, pill_h, 6.0, stroke=1, fill=1)
    canv.setFillColor(colors.HexColor(fg_hex))
    canv.setFont(font_name, font_size)
    canv.drawCentredString(x0 + pill_w / 2.0, y0 + 4.2, txt)
    canv.restoreState()
    return pill_w


def _format_statutory_parts(branding: Any) -> list[str]:
    """Collect configured tax and statutory registration details (GSTIN, PAN, CIN, FSSAI)."""
    if branding is None:
        return []
    parts: list[str] = []
    gstin = getattr(branding, "gstin", None)
    if getattr(branding, "show_gstin", True) and gstin:
        parts.append(f"GSTIN: {gstin}")
    pan = getattr(branding, "pan_number", None)
    if pan:
        parts.append(f"PAN: {pan}")
    cin = getattr(branding, "cin_number", None)
    if cin:
        parts.append(f"CIN: {cin}")
    fssai = getattr(branding, "fssai_license", None)
    if fssai:
        parts.append(f"FSSAI: {fssai}")
    return parts


def format_document_number(raw_number: Any, prefix: Optional[str] = None, doc_type: str = "invoice") -> str:
    """
    Safely composes or adapts document numbers without duplicating prefixes
    such as INV-SSM-INV-20261223-000002 or BILL-SSM-INV-20261223-000002.
    """
    raw = str(raw_number or "").strip()
    if not raw:
        return ""
    if not prefix:
        return raw

    clean_prefix = prefix.rstrip("-_").strip()
    if not clean_prefix:
        return raw

    raw_upper = raw.upper()
    prefix_upper = clean_prefix.upper()

    # Already begins with configured prefix (e.g. INV-1001, DM-BILL-...)
    if raw_upper.startswith(f"{prefix_upper}-") or raw_upper.startswith(f"{prefix_upper}_") or raw_upper == prefix_upper:
        return raw

    # Handle org-scoped numbers like SSM-INV-20261223-000002 or ORG-BILL-0001
    m_org = re.match(
        r"^([A-Za-z0-9_]+)[-_]+(INV|BILL|RCPT|POS)[-_]+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_org:
        org_tok, kind_tok, rest = m_org.group(1), m_org.group(2), m_org.group(3)
        std_tokens = {"INV", "BILL", "RCPT", "POS"}
        if prefix_upper in std_tokens:
            if doc_type == "invoice" and kind_tok.upper() == "INV":
                return raw
            if kind_tok.upper() == prefix_upper:
                return raw
            return f"{org_tok}-{clean_prefix}-{rest}"
        if prefix_upper.startswith(f"{org_tok.upper()}-") or prefix_upper.startswith(f"{org_tok.upper()}_"):
            return f"{clean_prefix}-{rest}"
        return f"{clean_prefix}-{rest}"

    # If raw starts with a standard doc prefix (e.g. INV-2026-000004), replace leading token with clean_prefix
    m_doc = re.match(
        r"^(?:INV|BILL|RCPT|POS|ORD|CN|PO|GRN|TR)[-_]+([A-Za-z0-9]+.*)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_doc:
        return f"{clean_prefix}-{m_doc.group(1)}"

    # If raw already has a standard prefix structure like ABC-2026-000001, replace with clean_prefix
    m = re.match(r"^[A-Za-z0-9_]+[-_]+(\d{4}[-_]\d+)$", raw)
    if m:
        return f"{clean_prefix}-{m.group(1)}"

    # If raw has year-sequence like 2026-000001
    m2 = re.match(r"^(\d{4}[-_]\d+)$", raw)
    if m2:
        return f"{clean_prefix}-{m2.group(1)}"

    return f"{clean_prefix}-{raw}"


def _format_number_grouped(value: Any, currency_code: str = "INR", decimals: int = 2) -> str:
    """Format monetary values using Indian numbering (e.g. 1,15,000.00) for INR or standard grouping otherwise."""
    try:
        q = Decimal("1") if decimals <= 0 else Decimal("0." + "0" * (decimals - 1) + "1")
        dec = Decimal(str(value or 0)).quantize(q, rounding=ROUND_HALF_UP)
    except Exception:
        dec = Decimal("0.00")

    neg = dec < 0
    dec = abs(dec)
    s = f"{dec:.{decimals}f}"
    if "." in s:
        int_part, frac_part = s.split(".", 1)
    else:
        int_part, frac_part = s, ""

    is_inr = str(currency_code or "INR").strip().upper() == "INR"
    if is_inr and len(int_part) > 3:
        last3 = int_part[-3:]
        rest = int_part[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        groups.reverse()
        grouped_int = ",".join(groups) + "," + last3
    elif len(int_part) > 3:
        grouped_int = f"{int(int_part):,}"
    else:
        grouped_int = int_part

    sign = "-" if neg else ""
    return f"{sign}{grouped_int}.{frac_part}" if decimals > 0 else f"{sign}{grouped_int}"


def _build_full_address(
    base_address: Optional[str],
    city: Optional[str] = None,
    state: Optional[str] = None,
    pincode: Optional[str] = None,
    country: Optional[str] = None,
) -> str:
    """Assemble full address from available components without duplicating existing segments."""
    base = str(base_address or "").strip().strip(",")
    parts: list[str] = [base] if base else []
    base_low = base.lower()

    def _present(val: Optional[str]) -> bool:
        v = str(val or "").strip()
        if not v:
            return True
        if v.lower() in base_low:
            return True
        return any(v.lower() == p.lower() for p in parts)

    city_s = str(city or "").strip()
    if city_s and not _present(city_s):
        parts.append(city_s)

    state_s = str(state or "").strip()
    pin_s = str(pincode or "").strip()
    state_added = False
    if state_s and not _present(state_s):
        if pin_s and not _present(pin_s):
            parts.append(f"{state_s} - {pin_s}")
        else:
            parts.append(state_s)
        state_added = True
    if not state_added and pin_s and not _present(pin_s):
        parts.append(pin_s)

    country_s = str(country or "").strip()
    if country_s and not _present(country_s):
        parts.append(country_s)

    return ", ".join(p for p in parts if p)


def _format_doc_datetime(
    raw_val: Any,
    branding: Optional[BrandingContext],
    include_time: bool = True,
    include_tz: bool = False,
) -> str:
    """Format date/datetime respecting configured timezone, date_format, and time_format."""
    if raw_val is None or str(raw_val).strip() == "":
        return "N/A"

    date_fmt_cfg = str(getattr(branding, "date_format", None) or "DD/MM/YYYY").strip().upper()
    time_fmt_cfg = str(getattr(branding, "time_format", None) or "12h").strip().lower()
    tz_name = str(getattr(branding, "timezone", None) or "Asia/Kolkata").strip()

    fmt_map = {
        "DD/MM/YYYY": "%d/%m/%Y",
        "DD-MM-YYYY": "%d-%m-%Y",
        "MM/DD/YYYY": "%m/%d/%Y",
        "MM-DD-YYYY": "%m-%d-%Y",
        "YYYY-MM-DD": "%Y-%m-%d",
        "YYYY/MM/DD": "%Y/%m/%d",
    }
    py_date_fmt = fmt_map.get(date_fmt_cfg, "%d/%m/%Y")
    py_time_fmt = "%I:%M %p" if time_fmt_cfg == "12h" else "%H:%M"

    dt_obj: Optional[datetime] = None
    has_time = False
    if isinstance(raw_val, datetime):
        dt_obj = raw_val
        has_time = include_time
    elif hasattr(raw_val, "strftime"):
        return raw_val.strftime(py_date_fmt)
    else:
        raw_s = str(raw_val).strip()
        for iso_try in (raw_s, raw_s.replace("Z", "+00:00")):
            try:
                dt_obj = datetime.fromisoformat(iso_try)
                has_time = include_time and ("T" in raw_s or ":" in raw_s)
                break
            except ValueError:
                continue
        if dt_obj is None:
            for pat in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    dt_obj = datetime.strptime(raw_s, pat)
                    has_time = include_time and ("%H" in pat)
                    break
                except ValueError:
                    continue
        if dt_obj is None:
            return raw_s[:19]

    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=timezone.utc)
    try:
        dt_local = dt_obj.astimezone(ZoneInfo(tz_name))
    except Exception:
        dt_local = dt_obj

    out = dt_local.strftime(f"{py_date_fmt} {py_time_fmt}" if has_time else py_date_fmt)
    if include_tz and has_time:
        tz_abbr = dt_local.tzname() or tz_name
        if tz_abbr:
            out = f"{out} {tz_abbr}"
    return out


def _is_valid_gstin(gstin: Optional[str]) -> bool:
    s = str(gstin or "").strip().upper()
    return bool(re.match(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$", s))


def _evaluate_gst_compliance(
    data: Dict[str, Any],
    branding: Optional[BrandingContext],
    items: list[dict],
) -> dict[str, Any]:
    """Inspect seller GSTIN, HSN presence, and tax totals to determine compliance & tax regime state."""
    gstin_enabled = bool(getattr(branding, "show_gstin", True)) if branding else False
    seller_gstin = str(getattr(branding, "gstin", None) or "").strip()
    valid_gstin = gstin_enabled and _is_valid_gstin(seller_gstin)

    cgst = float(data.get("cgst_amount") or 0)
    sgst = float(data.get("sgst_amount") or 0)
    igst = float(data.get("igst_amount") or 0)
    cess = float(data.get("cess_amount") or 0)
    hdr_tax = cgst + sgst + igst + cess

    item_tax_sum = sum(float(it.get("gst_amount") or it.get("tax") or 0) for it in items)
    total_tax = max(hdr_tax, item_tax_sum)

    missing_hsn = any(not str(it.get("hsn_code") or "").strip() or str(it.get("hsn_code") or "").strip() == "-" for it in items) if items else False
    any_gst_rate = any(float(it.get("gst_rate") or 0) > 0 for it in items)

    is_zero_tax = total_tax <= 0.005 and not any_gst_rate
    is_compliant = bool(valid_gstin and not missing_hsn and (total_tax > 0 or bool(data.get("tax_exempt")) or bool(data.get("nil_rated"))))
    return {
        "valid_gstin": valid_gstin,
        "total_tax": total_tax,
        "missing_hsn": missing_hsn,
        "is_zero_tax": is_zero_tax,
        "is_compliant": is_compliant,
        "is_nil_or_exempt": bool(data.get("tax_exempt") or data.get("nil_rated")),
    }


def _is_valid_upi_id(upi_id: Optional[str]) -> bool:
    s = str(upi_id or "").strip()
    if not s or len(s) > 120:
        return False
    return bool(re.match(r"^[a-zA-Z0-9._-]{2,}@[a-zA-Z0-9.-]{2,}$", s))


def _is_valid_ifsc_code(ifsc: Optional[str]) -> bool:
    s = str(ifsc or "").strip().upper()
    if not re.match(r"^[A-Z]{4}0[A-Z0-9]{6}$", s):
        return False
    # Reject placeholder / dummy all-zero or X-filled branch codes (e.g. SBIN0000000, HDFC0XXXXXX)
    branch = s[5:]
    if branch == "000000" or "XXXX" in branch or branch in ("TEST01", "DUMMY1", "123456"):
        return False
    return True


def _is_valid_bank_account_number(acct: Optional[str]) -> bool:
    raw = str(acct or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low in ("na", "n/a", "none", "null", "tbd", "dummy", "test", "-", "--"):
        return False
    if any(tok in low for tok in ("dummy", "sample", "placeholder", "xxxx")):
        return False
    compact = re.sub(r"[\s-]+", "", raw)
    if not re.match(r"^[A-Za-z0-9]{8,20}$", compact):
        return False
    if len(set(compact)) <= 1:
        return False
    if compact in ("0123456789", "1234567890", "12345678", "9876543210", "012345678901"):
        return False
    return True


def _sanitize_bank_details_lines(bank_details: Optional[str]) -> list[str]:
    """
    Parse bank_account_details cleanly onto separate lines while filtering out
    empty, placeholder, or invalid bank account numbers and IFSC codes.
    """
    raw = str(bank_details or "").strip()
    if not raw:
        return []

    placeholder_vals = {"", "na", "n/a", "none", "null", "tbd", "dummy", "test", "-", "--"}
    clean_lines: list[str] = []
    for raw_seg in re.split(r"\s*\|\s*|\r?\n", raw):
        seg = raw_seg.strip()
        if not seg:
            continue
        if ":" in seg:
            key, val = seg.split(":", 1)
            k_low = key.strip().lower()
            v_clean = val.strip()
            if v_clean.lower() in placeholder_vals:
                continue
            if any(ak in k_low for ak in ("account no", "a/c no", "acc no", "ac no", "account number", "a/c number")):
                if not _is_valid_bank_account_number(v_clean):
                    continue
            elif "ifsc" in k_low:
                if not _is_valid_ifsc_code(v_clean):
                    continue
            elif "upi" in k_low:
                if not _is_valid_upi_id(v_clean):
                    continue
            clean_lines.append(f"{key.strip()}: {v_clean}")
        else:
            if seg.lower() not in placeholder_vals:
                clean_lines.append(seg)
    return clean_lines


def _validate_upi_qr_payload(qr_data: Optional[str], expected_currency: Optional[str] = None) -> bool:
    """
    Validate upi://pay QR URI for valid VPA (pa), non-empty payee name (pn),
    valid 3-letter currency (cu), and positive payable amount (am).
    """
    if not qr_data or not str(qr_data).strip().lower().startswith("upi://"):
        return False
    try:
        parsed = urlparse(str(qr_data).strip())
        if parsed.scheme.lower() != "upi" or parsed.netloc.lower() != "pay":
            return False
        qs = parse_qs(parsed.query)
        pa = (qs.get("pa") or [""])[0].strip()
        pn = (qs.get("pn") or [""])[0].strip()
        cu = (qs.get("cu") or ["INR"])[0].strip().upper()
        am_str = (qs.get("am") or [""])[0].strip()

        if not _is_valid_upi_id(pa):
            return False
        if not pn:
            return False
        if not re.match(r"^[A-Z]{3}$", cu):
            return False
        if expected_currency and cu != expected_currency.strip().upper():
            return False
        if am_str:
            try:
                if Decimal(am_str) <= Decimal("0.00"):
                    return False
            except Exception:
                return False
        return True
    except Exception:
        return False


class RendererError(AppException):
    """Exception raised for errors during document rendering."""
    def __init__(self, message: str):
        super().__init__(status_code=500, detail=message)


class NumberedReportCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        kwargs["pageCompression"] = 0
        super().__init__(*args, **kwargs)
        self._saved_page_states = []
        self._footer_left = "Generated by Retail-OS | Confidential"
        self._footer_center = ""
        self._show_footer = True
        self._show_page_number = True
        self._show_powered_by = True
        self._left_margin = 34.0
        self._right_margin = 34.0
        self.printed_at = ""

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        if not self._saved_page_states:
            self.showPage()
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_number(num_pages)
            super().showPage()
        super().save()

    def draw_page_number(self, page_count):
        if not getattr(self, "_show_footer", True):
            return
        lm = float(getattr(self, "_left_margin", 34.0))
        rm = float(getattr(self, "_right_margin", 34.0))
        content_w = A4[0] - lm - rm
        self.saveState()
        # Subtle divider rule above footer aligned strictly to shared left_margin & right_margin
        self.setStrokeColor(colors.HexColor("#CBD5E1"))
        self.setLineWidth(0.65)
        self.line(lm, 28, A4[0] - rm, 28)

        footer_sz = 8.2
        u_font = "ReportUnicode" if "ReportUnicode" in pdfmetrics.getRegisteredFontNames() else "Helvetica"
        left_txt = str(self._footer_left) if (getattr(self, "_show_powered_by", True) and self._footer_left) else ""
        right_txt = ""
        if getattr(self, "_show_page_number", True):
            right_txt = f"Page {self._pageNumber} of {page_count}"
            if getattr(self, "printed_at", None):
                right_txt += f" | Printed: {self.printed_at}"

        self.setFillColor(colors.HexColor("#475569"))
        left_w = self.stringWidth(left_txt, u_font, footer_sz) if left_txt else 0.0
        right_w = self.stringWidth(right_txt, u_font, footer_sz) if right_txt else 0.0

        if left_txt:
            self.setFont(u_font, footer_sz)
            self.drawString(lm, 16.5, left_txt)
        if right_txt:
            self.setFont(u_font, footer_sz)
            self.drawRightString(A4[0] - rm, 16.5, right_txt)

        if self._footer_center:
            center_txt = str(self._footer_center).strip()
            c_font = _pick_report_font(center_txt, bold=False, unicode_font=u_font)
            side_guard = max(left_w, right_w)
            max_center_w = max(80.0, content_w - (2.0 * side_guard) - 24.0)
            if self.stringWidth(center_txt, c_font, footer_sz) > max_center_w:
                ell = "..."
                while center_txt and self.stringWidth(center_txt + ell, c_font, footer_sz) > max_center_w:
                    center_txt = center_txt[:-1]
                center_txt = (center_txt.rstrip(" —-") + ell) if center_txt else ""
            if center_txt:
                self.setFont(c_font, footer_sz)
                self.drawCentredString(lm + content_w / 2.0, 16.5, center_txt)
        self.restoreState()


def make_numbered_canvas(
    footer_center: str = "",
    footer_left: str = "Generated by Retail-OS | Confidential",
    show_footer: bool = True,
    show_page_number: bool = True,
    show_powered_by: bool = True,
    left_margin: float = 34.0,
    right_margin: float = 34.0,
):
    class CustomNumberedCanvas(NumberedReportCanvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._footer_center = footer_center
            self._footer_left = footer_left
            self._show_footer = show_footer
            self._show_page_number = show_page_number
            self._show_powered_by = show_powered_by
            self._left_margin = left_margin
            self._right_margin = right_margin

    return CustomNumberedCanvas


class _TransactionalDocumentCanvas(canvas.Canvas):
    """Two-pass canvas for Tax Invoice and Retail Bill with dynamic 'Page X of Y' footer on every page."""

    def __init__(self, *args, **kwargs):
        kwargs["pageCompression"] = 0
        super().__init__(*args, **kwargs)
        self._saved_page_states: list[dict[str, Any]] = []
        self._tx_footer_cfg: dict[str, Any] = {}

    def set_footer_config(self, cfg: dict[str, Any]) -> None:
        self._tx_footer_cfg = dict(cfg)

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        states = list(self._saved_page_states)
        if not states:
            self.showPage()
            states = list(self._saved_page_states)
        num_pages = len(states)
        for state in states:
            self.__dict__.update(state)
            self._draw_transactional_footer(num_pages)
            super().showPage()
        super().save()

    def _draw_transactional_footer(self, page_count: int) -> None:
        cfg = self._tx_footer_cfg or {}
        if not cfg.get("show_footer", True):
            return

        width, _ = A4
        margin = float(cfg.get("margin", 40.0))
        theme_color = cfg.get("theme_color") or colors.HexColor("#1E3A8A")
        font_picker = cfg.get("font_picker")
        store_name = str(cfg.get("store_name") or "Retail Store").strip() or "Retail Store"
        custom_title = str(cfg.get("footer_title") or "").strip()
        custom_msg = str(cfg.get("footer_message") or "").strip()
        legacy_text = str(cfg.get("footer_text") or "").strip()

        footer_title = custom_title or f"Thank you for shopping with {store_name}!"

        # Resolve secondary footer message without duplicating thank-you greeting
        if custom_msg:
            footer_msg = "" if custom_msg.lower() == footer_title.lower() else custom_msg
        elif legacy_text:
            low_leg = legacy_text.lower()
            low_title = footer_title.lower().rstrip("!.")
            is_dup_thank_you = (
                low_leg.rstrip("!.") == low_title
                or (not custom_title and low_leg.startswith("thank you for shopping"))
                or (low_title and low_title in low_leg and len(low_leg) <= len(low_title) + 20)
            )
            footer_msg = "We look forward to serving you again." if is_dup_thank_you else legacy_text
        else:
            footer_msg = "We look forward to serving you again."

        show_page_number = bool(cfg.get("show_page_number", True))
        show_powered_by = bool(cfg.get("show_powered_by", True))

        def _pick_f(txt: str, bold: bool) -> str:
            if font_picker:
                return font_picker(txt, bold)
            return "Helvetica-Bold" if bold else "Helvetica"

        def _fit(txt: str, fnt: str, sz: float, max_w: float) -> str:
            if self.stringWidth(txt, fnt, sz) <= max_w:
                return txt
            ell = "..."
            t = txt
            while t and self.stringWidth(t + ell, fnt, sz) > max_w:
                t = t[:-1]
            return (t + ell) if t else ""

        printable_w = width - 2.0 * margin
        self.saveState()
        # Thin separator rule
        self.setStrokeColor(colors.HexColor("#CBD5E1"))
        self.setLineWidth(0.65)
        self.line(margin, 50.0, width - margin, 50.0)

        # Center-aligned primary greeting
        if footer_title:
            title_font = _pick_f(footer_title, True)
            self.setFont(title_font, 8.2)
            self.setFillColor(theme_color)
            self.drawCentredString(width / 2.0, 38.0, _fit(footer_title, title_font, 8.2, printable_w))

        # Center-aligned secondary message (skip if empty)
        if footer_msg:
            msg_font = _pick_f(footer_msg, False)
            self.setFont(msg_font, 7.6)
            self.setFillColor(colors.HexColor("#475569"))
            self.drawCentredString(width / 2.0, 27.5, _fit(footer_msg, msg_font, 7.6, printable_w))

        # Bottom left: Powered by RetailOS | Bottom right: Page X of Y
        self.setFont("Helvetica", 7.2)
        self.setFillColor(colors.HexColor("#64748B"))
        if show_powered_by:
            self.drawString(margin, 15.5, "Powered by RetailOS")
        if show_page_number:
            self.drawRightString(width - margin, 15.5, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def _load_clean_logo_image(
    logo_path: Optional[str],
    max_w: float,
    max_h: float,
) -> Optional[tuple[ImageReader, float, float]]:
    """
    Load a logo image cleanly:
    - Flatten RGBA/LA/P alpha transparency onto pure white (#FFFFFF)
    - Auto-crop excess transparent or white outer margins (keeping tiny 2px safety padding)
    - Scale proportionally to fit within (max_w, max_h) without distortion
    Returns (ImageReader, draw_w, draw_h) or None.
    """
    if not logo_path or not Path(logo_path).is_file():
        return None
    try:
        pil_img = PILImage.open(logo_path)
        if pil_img.mode in ("RGBA", "LA") or (pil_img.mode == "P" and "transparency" in pil_img.info):
            rgba = pil_img.convert("RGBA")
            bg = PILImage.new("RGBA", rgba.size, (255, 255, 255, 255))
            flat = PILImage.alpha_composite(bg, rgba).convert("RGB")
        elif pil_img.mode != "RGB":
            flat = pil_img.convert("RGB")
        else:
            flat = pil_img

        iw, ih = flat.size
        if iw <= 0 or ih <= 0:
            return None

        # Trim outer whitespace/padding on real logos so emblem renders large and crisp
        if iw >= 12 and ih >= 12:
            mask = flat.convert("L").point(lambda px: 255 if px < 245 else 0)
            bbox = mask.getbbox()
            if bbox:
                bx0, by0, bx1, by1 = bbox
                pad = max(2, int(min(iw, ih) * 0.015))
                cx0 = max(0, bx0 - pad)
                cy0 = max(0, by0 - pad)
                cx1 = min(iw, bx1 + pad)
                cy1 = min(ih, by1 + pad)
                if (cx1 - cx0) >= 8 and (cy1 - cy0) >= 8 and ((cx1 - cx0) < iw or (cy1 - cy0) < ih):
                    flat = flat.crop((cx0, cy0, cx1, cy1))
                    iw, ih = flat.size

        aspect = iw / float(ih) if ih else 1.0
        if (max_w / aspect) <= max_h:
            draw_w = max_w
            draw_h = max_w / aspect
        else:
            draw_h = max_h
            draw_w = max_h * aspect

        buf = io.BytesIO()
        flat.save(buf, format="PNG", quality=95)
        buf.seek(0)
        return ImageReader(buf), draw_w, draw_h
    except Exception as e:
        logger.warning(f"Failed to load clean logo image '{logo_path}': {e}")
        return None


def _compute_brand_name_lines(
    canv: canvas.Canvas,
    biz_name: str,
    font_name: str,
    max_width: float,
    preferred_size: float = 16.0,
    min_single_line_size: float = 11.5,
) -> tuple[list[str], float]:
    """Fit business name on one line if possible, otherwise wrap cleanly up to 2 lines."""
    sz = preferred_size
    while sz > min_single_line_size and canv.stringWidth(biz_name, font_name, sz) > max_width:
        sz -= 0.5
    if canv.stringWidth(biz_name, font_name, sz) <= max_width:
        return [biz_name], sz

    lines = simpleSplit(biz_name, font_name, sz, max_width) or [biz_name]
    if len(lines) > 2:
        sz = max(9.5, sz - 1.5)
        lines = simpleSplit(biz_name, font_name, sz, max_width) or [biz_name]
    return lines[:2], sz


class BrandedReportHeader(Flowable):
    """
    Reference-matched enterprise report header:
    - Left: Store logo + Business Name + statutory/tagline subtitle
    - Vertical divider rule
    - Right: Address, Phone, Email/Website with crisp icons + Top-right diagonal amber accent ribbon
    """

    def __init__(
        self,
        branding: Optional[BrandingContext],
        theme: ExportTheme,
        width: float = 527.28,
        height: float = 68.0,
        logo_path: Optional[str] = None,
        unicode_font: str = "Helvetica",
        right_margin: float = 34.0,
        top_margin: float = 20.0,
    ):
        super().__init__()
        self.branding = branding
        self.theme = theme
        self.width = width
        self.height = height
        self.logo_path = logo_path
        self.unicode_font = unicode_font
        self.right_margin = right_margin
        self.top_margin = top_margin

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        canv = self.canv
        w = self.width
        h = self.height

        # Top-right diagonal amber corner ribbon extending to physical top-right edge
        _draw_top_right_corner_accent(
            canv,
            x_right=w + self.right_margin,
            y_top=h + self.top_margin,
            height=h + self.top_margin,
            accent_light=colors.HexColor("#F59E0B"),
            accent_dark=colors.HexColor("#B45309"),
        )

        biz_name = str(getattr(self.branding, "business_name", None) or "Retail Store").strip() or "Retail Store"
        addr = _build_full_address(
            getattr(self.branding, "address", None),
            getattr(self.branding, "city", None),
            getattr(self.branding, "state", None),
            getattr(self.branding, "pincode", None),
            getattr(self.branding, "country", None),
        )
        phone = str(getattr(self.branding, "phone", None) or "").strip()
        email = str(getattr(self.branding, "email", None) or "").strip()
        website = str(getattr(self.branding, "website", None) or "").strip()
        brand_color = DocumentRenderer._resolve_contrast_theme_color(
            getattr(self.branding, "primary_color", None),
            "#1E3A8A",
        )

        # Left block (Logo or crisp Brand Icon + Business Name + Statutory/Subtitle)
        text_x = 0.0
        loaded = _load_clean_logo_image(self.logo_path, max_w=82.0, max_h=54.0)
        if loaded is not None:
            img_reader, lw, lh = loaded
            logo_y = (h - lh) / 2.0 + 1.0
            canv.drawImage(
                img_reader,
                0.0,
                logo_y,
                width=lw,
                height=lh,
                mask="auto",
            )
            text_x = lw + 12.0
        else:
            # Crisp vector shopping-cart emblem when no custom logo is set
            bx, by = 0.0, (h - 40.0) / 2.0 + 1.0
            canv.saveState()
            canv.setFillColor(colors.HexColor("#EFF6FF"))
            canv.setStrokeColor(colors.HexColor("#BFDBFE"))
            canv.setLineWidth(0.8)
            canv.roundRect(bx, by, 40.0, 40.0, 7.0, stroke=1, fill=1)
            canv.setStrokeColor(brand_color)
            canv.setFillColor(brand_color)
            canv.setLineWidth(1.6)
            cp = canv.beginPath()
            cp.moveTo(bx + 8.0, by + 27.5)
            cp.lineTo(bx + 12.5, by + 27.5)
            cp.lineTo(bx + 15.5, by + 14.5)
            cp.lineTo(bx + 30.5, by + 14.5)
            cp.lineTo(bx + 33.0, by + 24.0)
            cp.lineTo(bx + 13.5, by + 24.0)
            canv.drawPath(cp, fill=0, stroke=1)
            canv.setFillColor(colors.HexColor("#F59E0B"))
            canv.rect(bx + 17.0, by + 17.0, 5.5, 4.8, stroke=0, fill=1)
            canv.rect(bx + 24.0, by + 17.0, 5.5, 4.8, stroke=0, fill=1)
            canv.setFillColor(brand_color)
            canv.circle(bx + 18.0, by + 10.0, 2.3, stroke=0, fill=1)
            canv.circle(bx + 28.0, by + 10.0, 2.3, stroke=0, fill=1)
            canv.restoreState()
            text_x = 52.0

        div_x = w * 0.495
        left_max_w = max(85.0, div_x - text_x - 10.0)
        name_font = _pick_report_font(biz_name, bold=True, unicode_font=self.unicode_font)
        name_lines, name_size = _compute_brand_name_lines(
            canv, biz_name, name_font, left_max_w, preferred_size=16.0, min_single_line_size=11.0
        )

        stat_parts = _format_statutory_parts(self.branding)
        branch_nm = str(getattr(self.branding, "branch_name", None) or "").strip()
        if branch_nm and branch_nm.lower() != biz_name.lower():
            stat_parts = [f"Branch: {branch_nm}"] + stat_parts
        sub_text = " | ".join(stat_parts) if stat_parts else (website or "Retail & Store Operations")
        sub_font = _pick_report_font(sub_text, bold=False, unicode_font=self.unicode_font)
        sub_sz = 8.2
        sub_lines = (simpleSplit(sub_text, sub_font, sub_sz, left_max_w) or [sub_text])[:3]

        name_step = name_size + 2.5
        sub_gap = 4.0
        sub_step = 10.2
        block_h = len(name_lines) * name_step + sub_gap + len(sub_lines) * sub_step
        first_baseline_y = (h + block_h) / 2.0 - name_size * 0.85

        canv.setFont(name_font, name_size)
        canv.setFillColor(brand_color)
        curr_y = first_baseline_y
        for n_line in name_lines:
            canv.drawString(text_x, curr_y, n_line)
            curr_y -= name_step

        curr_y -= (sub_gap - 1.5)
        canv.setFont(sub_font, sub_sz)
        canv.setFillColor(colors.HexColor("#475569"))
        for s_line in sub_lines:
            canv.drawString(text_x, curr_y, s_line)
            curr_y -= sub_step

        # Vertical Divider Rule
        canv.setStrokeColor(colors.HexColor("#CBD5E1"))
        canv.setLineWidth(0.9)
        canv.line(div_x, 9.0, div_x, h - 6.0)

        # Right contact block with crisp vector icons (~8pt readable text, safe margin from ribbon)
        rx = div_x + 12.0
        right_max_w = max(95.0, w - rx - 82.0)
        cy = h - 13.0
        icon_col = brand_color
        contact_sz = 8.0

        def _fit_contact(val: str, fnt: str, sz: float, mw: float) -> str:
            if canv.stringWidth(val, fnt, sz) <= mw:
                return val
            ell = "..."
            t = val
            while t and canv.stringWidth(t + ell, fnt, sz) > mw:
                t = t[:-1]
            return (t + ell) if t else val[:20]

        if addr:
            addr_font = _pick_report_font(addr, bold=False, unicode_font=self.unicode_font)
            _draw_contact_vector_icon(canv, "pin", rx, cy - 1.5, icon_col)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.setFont(addr_font, contact_sz)
            addr_lines = simpleSplit(addr, addr_font, contact_sz, right_max_w) or [addr]
            for idx_a, aline in enumerate(addr_lines[:2]):
                canv.drawString(rx + 11.0, cy - (idx_a * 9.5), aline)
            cy -= (min(len(addr_lines), 2) * 9.5 + 3.0)

        if phone:
            p_font = _pick_report_font(phone, bold=False, unicode_font=self.unicode_font)
            _draw_contact_vector_icon(canv, "phone", rx, cy - 0.5, icon_col)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.setFont(p_font, contact_sz)
            canv.drawString(rx + 11.0, cy + 1.0, _fit_contact(phone, p_font, contact_sz, max(95.0, w - rx - 66.0)))
            cy -= 11.2

        if email:
            e_font = _pick_report_font(email, bold=False, unicode_font=self.unicode_font)
            _draw_contact_vector_icon(canv, "mail", rx, cy - 0.3, icon_col)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.setFont(e_font, contact_sz)
            canv.drawString(rx + 11.0, cy + 1.0, _fit_contact(email, e_font, contact_sz, max(95.0, w - rx - 60.0)))
            cy -= 11.0

        if website:
            w_font = _pick_report_font(website, bold=False, unicode_font=self.unicode_font)
            _draw_contact_vector_icon(canv, "store", rx, cy - 0.3, icon_col)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.setFont(w_font, contact_sz)
            canv.drawString(rx + 11.0, cy + 1.0, _fit_contact(website, w_font, contact_sz, max(95.0, w - rx - 54.0)))

        # Bottom dividing rule
        canv.setStrokeColor(colors.HexColor("#CBD5E1"))
        canv.setLineWidth(0.9)
        canv.line(0, 1.0, w, 1.0)


class _ReportHeroBanner(Flowable):
    """Dark navy/themed hero title banner on left + crisp white metadata card on right."""

    def __init__(
        self,
        title: str,
        subtitle: str,
        theme: ExportTheme,
        generated_on: str,
        generated_by: str,
        currency: str,
        width: float = 531.0,
        height: float = 46.0,
        unicode_font: str = "Helvetica",
    ):
        super().__init__()
        self.title = title or "REPORT"
        self.subtitle = subtitle or ""
        self.theme = theme
        self.generated_on = generated_on
        self.generated_by = generated_by
        self.currency = currency
        self.width = width
        self.height = height
        self.unicode_font = unicode_font

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        canv = self.canv
        w = self.width
        h = self.height
        banner_bg = colors.HexColor("#172554") if self.theme.name == "Cobalt Blue" else self.theme.secondary_color

        # Full white card container behind right metadata box
        canv.saveState()
        canv.setFillColor(colors.white)
        canv.setStrokeColor(colors.HexColor("#CBD5E1"))
        canv.setLineWidth(0.75)
        canv.roundRect(0, 0, w, h, 4.0, stroke=1, fill=1)

        # Left Dark Hero Polygon (with subtle angled right cut matching screenshot)
        cut_top = w * 0.68
        cut_bot = w * 0.645
        p = canv.beginPath()
        p.moveTo(0, 0)
        p.lineTo(cut_bot, 0)
        p.lineTo(cut_top, h)
        p.lineTo(0, h)
        p.close()
        canv.setFillColor(banner_bg)
        canv.drawPath(p, fill=1, stroke=0)

        # Vector Icon Badge inside dark banner
        bx, by = 12.0, (h - 26.0) / 2.0
        canv.setStrokeColor(colors.HexColor("#F59E0B"))
        canv.setFillColor(colors.HexColor("#1E3A8A"))
        canv.setLineWidth(1.1)
        canv.roundRect(bx, by, 26.0, 26.0, 4.0, stroke=1, fill=1)
        canv.setFillColor(colors.HexColor("#FBBF24"))
        canv.rect(bx + 5.5, by + 5.5, 6.0, 6.0, stroke=0, fill=1)
        canv.rect(bx + 13.5, by + 5.5, 6.0, 6.0, stroke=0, fill=1)
        canv.rect(bx + 9.5, by + 13.5, 6.0, 6.0, stroke=0, fill=1)

        # Title + Subtitle
        title_x = 46.0
        max_title_w = cut_bot - title_x - 8.0
        t_font = _pick_report_font(self.title, bold=True, unicode_font=self.unicode_font)
        t_size = 12.0
        while t_size > 8.5 and canv.stringWidth(self.title, t_font, t_size) > max_title_w:
            t_size -= 0.5
        canv.setFont(t_font, t_size)
        canv.setFillColor(colors.white)
        canv.drawString(title_x, h - 22.0 if self.subtitle else (h / 2.0 - 4.0), self.title[:52])

        if self.subtitle:
            s_font = _pick_report_font(self.subtitle, bold=False, unicode_font=self.unicode_font)
            canv.setFont(s_font, 7.6)
            canv.setFillColor(colors.HexColor("#CBD5E1"))
            sub_l = simpleSplit(self.subtitle, s_font, 7.6, max_title_w) or [self.subtitle]
            canv.drawString(title_x, h - 35.0, sub_l[0])

        # Right Metadata Panel (Generated On / Generated By / Currency) with vector icons
        mx = cut_top + 6.0
        meta_items = [
            ("Generated On :", self.generated_on, "calendar", "#1E40AF"),
            ("Generated By :", self.generated_by, "user", "#0F766E"),
            ("Currency :", self.currency, "coin", "#D97706"),
        ]
        row_ys = [h - 14.5, h - 27.5, h - 40.5]
        for (lbl, val, icon_kind, dot_hex), ry in zip(meta_items, row_ys):
            _draw_contact_vector_icon(canv, icon_kind, mx, ry - 0.5, colors.HexColor(dot_hex))
            canv.setFont("Helvetica-Bold", 7.3)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.drawString(mx + 10.0, ry, lbl)
            lbl_w = canv.stringWidth(lbl, "Helvetica-Bold", 7.3)
            v_str = str(val or "")
            v_font = _pick_report_font(v_str, bold=False, unicode_font=self.unicode_font)
            canv.setFont(v_font, 7.3)
            canv.setFillColor(colors.HexColor("#0F172A"))
            max_vw = w - (mx + 13.0 + lbl_w) - 6.0
            v_lines = simpleSplit(v_str, v_font, 7.3, max(40.0, max_vw)) or [v_str]
            canv.drawString(mx + 13.0 + lbl_w, ry, v_lines[0])
        canv.restoreState()


class _StorePeriodStrip(Flowable):
    """Soft tinted Store & Report Date/Period context strip matching the configured theme."""

    def __init__(
        self,
        store_info: str,
        period_str: str,
        theme: ExportTheme,
        width: float = 531.0,
        height: float = 22.0,
        unicode_font: str = "Helvetica",
        period_label: str = "Report Period :",
    ):
        super().__init__()
        self.store_info = store_info
        self.period_str = period_str
        self.theme = theme
        self.width = width
        self.height = height
        self.unicode_font = unicode_font
        self.period_label = period_label or "Report Period :"

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        canv = self.canv
        w, h = self.width, self.height
        canv.saveState()
        bg_hex = "#DBEAFE" if self.theme.name == "Cobalt Blue" else self.theme.bg_light_hex
        bd_hex = "#93C5FD" if self.theme.name == "Cobalt Blue" else self.theme.border_hex
        canv.setFillColor(colors.HexColor(bg_hex))
        canv.setStrokeColor(colors.HexColor(bd_hex))
        canv.setLineWidth(0.75)
        canv.roundRect(0, 0, w, h, 4.0, stroke=1, fill=1)

        y_txt = 7.5
        mid_x = w * 0.50

        def _fit_strip(txt: str, fnt: str, sz: float, mw: float) -> str:
            if canv.stringWidth(txt, fnt, sz) <= mw:
                return txt
            ell = "..."
            t = txt
            while t and canv.stringWidth(t + ell, fnt, sz) > mw:
                t = t[:-1]
            return (t.rstrip() + ell) if t else ""

        # Store icon & text
        _draw_contact_vector_icon(canv, "store", 9.0, 7.0, colors.HexColor("#1E3A8A"))
        canv.setFont("Helvetica-Bold", 7.8)
        canv.setFillColor(colors.HexColor("#0F172A"))
        canv.drawString(23.0, y_txt, "Store :")
        s_font = _pick_report_font(self.store_info, bold=False, unicode_font=self.unicode_font)
        canv.setFont(s_font, 7.8)
        canv.drawString(54.0, y_txt, _fit_strip(str(self.store_info), s_font, 7.8, max(60.0, mid_x - 62.0)))

        # Center pipe
        canv.setStrokeColor(colors.HexColor("#94A3B8"))
        canv.line(mid_x, 5.0, mid_x, h - 5.0)

        # Period icon & text
        _draw_contact_vector_icon(canv, "calendar", mid_x + 14.0, 7.0, colors.HexColor("#1E3A8A"))
        canv.setFont("Helvetica-Bold", 7.8)
        canv.setFillColor(colors.HexColor("#0F172A"))
        lbl_str = str(self.period_label or "Report Period :")
        canv.drawString(mid_x + 27.0, y_txt, lbl_str)
        lbl_w = canv.stringWidth(lbl_str, "Helvetica-Bold", 7.8)
        p_font = _pick_report_font(self.period_str, bold=False, unicode_font=self.unicode_font)
        canv.setFont(p_font, 7.8)
        px = mid_x + 27.0 + lbl_w + 5.0
        canv.drawString(px, y_txt, _fit_strip(str(self.period_str), p_font, 7.8, max(60.0, w - px - 8.0)))
        canv.restoreState()


class _StatusPillFlowable(Flowable):
    """Compact rounded status badge rendered inside report table cells."""

    def __init__(self, text: str, width: float = 60.0, height: float = 14.0, unicode_font: str = "Helvetica"):
        super().__init__()
        self.text = str(text or "")
        self.width = width
        self.height = height
        self.unicode_font = unicode_font

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        canv = self.canv
        palette = _resolve_status_pill_colors(self.text) or ("#F1F5F9", "#CBD5E1", "#334155")
        bg_hex, bd_hex, fg_hex = palette
        f_name = _pick_report_font(self.text, bold=True, unicode_font=self.unicode_font)
        canv.saveState()
        canv.setFillColor(colors.HexColor(bg_hex))
        canv.setStrokeColor(colors.HexColor(bd_hex))
        canv.setLineWidth(0.6)
        canv.roundRect(1.0, 0.5, self.width - 2.0, self.height - 1.0, 5.5, stroke=1, fill=1)
        canv.setFillColor(colors.HexColor(fg_hex))
        f_sz = 6.8
        while f_sz > 5.5 and canv.stringWidth(self.text, f_name, f_sz) > (self.width - 8.0):
            f_sz -= 0.4
        canv.setFont(f_name, f_sz)
        canv.drawCentredString(self.width / 2.0, 4.0, self.text[:22])
        canv.restoreState()


class _DonutChartCard(Flowable):
    """Vector Donut Chart with center metric & legend inside a crisp rounded card."""

    PALETTE = ["#22C55E", "#F59E0B", "#EF4444", "#8B5CF6", "#3B82F6", "#14B8A6"]

    def __init__(
        self,
        title: str,
        labels: list[str],
        values: list[float],
        center_label: str = "Total",
        width: float = 260.0,
        height: float = 138.0,
        unicode_font: str = "Helvetica",
    ):
        super().__init__()
        self.title = title or "Distribution"
        self.labels = list(labels or [])[:6]
        self.values = [max(0.0, float(v or 0)) for v in (values or [])[:6]]
        self.center_label = center_label or "Total"
        self.width = width
        self.height = height
        self.unicode_font = unicode_font

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        canv = self.canv
        w, h = self.width, self.height
        canv.saveState()

        # White bordered card
        canv.setFillColor(colors.white)
        canv.setStrokeColor(colors.HexColor("#E2E8F0"))
        canv.setLineWidth(0.8)
        canv.roundRect(0, 0, w, h, 5.0, stroke=1, fill=1)

        # Header Pie Icon + Title
        canv.setFillColor(colors.HexColor("#1E3A8A"))
        canv.circle(13.0, h - 13.5, 4.6, stroke=0, fill=1)
        p_slice = canv.beginPath()
        p_slice.moveTo(13.0, h - 13.5)
        p_slice.lineTo(13.0, h - 8.7)
        p_slice.lineTo(17.8, h - 8.7)
        p_slice.lineTo(17.8, h - 13.5)
        p_slice.close()
        canv.setFillColor(colors.white)
        canv.drawPath(p_slice, fill=1, stroke=0)
        canv.setFillColor(colors.HexColor("#3B82F6"))
        canv.wedge(8.4, h - 18.1, 17.6, h - 8.9, 0, 90, stroke=0, fill=1)
        t_font = _pick_report_font(self.title, bold=True, unicode_font=self.unicode_font)
        canv.setFont(t_font, 8.6)
        canv.setFillColor(colors.HexColor("#0F172A"))
        canv.drawString(22.0, h - 16.5, self.title[:40])

        total_val = sum(self.values)
        d_size = min(94.0, h - 32.0)
        d_x = 12.0
        d_y = (h - 24.0 - d_size) / 2.0 + 4.0

        if total_val > 0 and self.values:
            d = Drawing(d_size, d_size)
            pie = Pie()
            pie.x = 4
            pie.y = 4
            pie.width = d_size - 8
            pie.height = d_size - 8
            pie.data = [v if v > 0 else 0.0001 for v in self.values]
            pie.labels = None
            pie.innerRadiusFraction = 0.56
            pie.slices.strokeWidth = 1.2
            pie.slices.strokeColor = colors.white
            for idx in range(len(self.values)):
                pie.slices[idx].fillColor = colors.HexColor(self.PALETTE[idx % len(self.PALETTE)])
            d.add(pie)
            renderPDF.draw(d, canv, d_x, d_y)
        else:
            cx, cy = d_x + d_size / 2.0, d_y + d_size / 2.0
            canv.setStrokeColor(colors.HexColor("#CBD5E1"))
            canv.setLineWidth(9.0)
            canv.circle(cx, cy, (d_size - 16) / 2.0, stroke=1, fill=0)

        # Center hole text
        cx = d_x + d_size / 2.0
        cy = d_y + d_size / 2.0
        tot_str = f"{int(total_val):,}" if float(total_val).is_integer() else f"{total_val:,.0f}"
        if total_val >= 100000 and not float(total_val).is_integer():
            tot_str = f"{total_val / 100000.0:.1f}L"
        tot_font = _pick_report_font(tot_str, bold=True, unicode_font=self.unicode_font)
        canv.setFont(tot_font, 9.5 if len(tot_str) <= 7 else 8.0)
        canv.setFillColor(colors.HexColor("#0F172A"))
        canv.drawCentredString(cx, cy + 1.5, tot_str)
        canv.setFont("Helvetica", 6.2)
        canv.setFillColor(colors.HexColor("#64748B"))
        canv.drawCentredString(cx, cy - 7.5, self.center_label[:14])

        # Legend on right side
        leg_x = d_x + d_size + 10.0
        max_leg_w = max(55.0, w - leg_x - 8.0)
        n_rows = max(len(self.labels), 1)
        step_y = min(17.0, (h - 36.0) / n_rows)
        start_y = h - 38.0
        for idx, (lbl, val) in enumerate(zip(self.labels, self.values)):
            ry = start_y - (idx * step_y)
            col_hex = self.PALETTE[idx % len(self.PALETTE)]
            canv.setFillColor(colors.HexColor(col_hex))
            canv.roundRect(leg_x, ry - 1.0, 7.0, 7.0, 1.5, stroke=0, fill=1)
            pct = (val / total_val * 100.0) if total_val > 0 else 0.0
            val_fmt = f"{int(val):,}" if float(val).is_integer() else f"{val:,.0f}"
            txt = f"{str(lbl)[:16]} - {val_fmt} ({pct:.1f}%)"
            l_font = _pick_report_font(txt, bold=False, unicode_font=self.unicode_font)
            canv.setFont(l_font, 6.8)
            canv.setFillColor(colors.HexColor("#1E293B"))
            t_line = (simpleSplit(txt, l_font, 6.8, max_leg_w - 11.0) or [txt])[0]
            canv.drawString(leg_x + 10.0, ry, t_line)

        canv.restoreState()


class _BarChartCard(Flowable):
    """Vector Column/Bar Chart with gridlines and top value labels inside a rounded card."""

    BAR_COLORS = ["#2563EB", "#22C55E", "#F59E0B", "#EF4444", "#8B5CF6", "#0D9488"]

    @staticmethod
    def _semantic_bar_color(label: str, idx: int) -> str:
        low = str(label or "").strip().lower()
        if any(k in low for k in ("out of stock", "expired", "cancelled", "inactive", "blocked", "shortage", "cost", "expense")):
            return "#EF4444" if any(k in low for k in ("out", "expired", "cancel", "inactive", "blocked", "shortage")) else "#16A34A"
        if any(k in low for k in ("low stock", "pending", "scheduled", "warning", "reorder", "margin")):
            return "#F59E0B"
        if any(k in low for k in ("in stock", "active", "delivered", "paid", "sellable", "net")):
            return "#22C55E"
        if any(k in low for k in ("total", "gross")):
            return "#15803D"
        return _BarChartCard.BAR_COLORS[idx % len(_BarChartCard.BAR_COLORS)]

    def __init__(
        self,
        title: str,
        labels: list[str],
        values: list[float],
        is_currency: bool = False,
        width: float = 260.0,
        height: float = 138.0,
        unicode_font: str = "Helvetica",
    ):
        super().__init__()
        self.title = title or "Summary Chart"
        self.labels = list(labels or [])[:6]
        self.values = [float(v or 0) for v in (values or [])[:6]]
        self.is_currency = is_currency
        self.width = width
        self.height = height
        self.unicode_font = unicode_font

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def _fmt_short(self, val: float) -> str:
        sign = "-" if val < 0 else ""
        av = abs(val)
        prefix = "₹" if self.is_currency else ""
        if self.is_currency or not float(av).is_integer():
            if av >= 100000:
                return f"{sign}{prefix}{av / 100000.0:.1f}L"
            return f"{sign}{prefix}{av:,.0f}"
        return f"{sign}{int(av):,}"

    def draw(self):
        canv = self.canv
        w, h = self.width, self.height
        canv.saveState()

        canv.setFillColor(colors.white)
        canv.setStrokeColor(colors.HexColor("#E2E8F0"))
        canv.setLineWidth(0.8)
        canv.roundRect(0, 0, w, h, 5.0, stroke=1, fill=1)

        # Rounded Blue Badge Bar Icon + Title
        canv.setFillColor(colors.HexColor("#1E3A8A"))
        canv.roundRect(9.0, h - 18.5, 11.0, 10.0, 2.0, stroke=0, fill=1)
        canv.setFillColor(colors.white)
        canv.rect(10.8, h - 16.8, 1.8, 3.8, stroke=0, fill=1)
        canv.rect(13.6, h - 16.8, 1.8, 6.4, stroke=0, fill=1)
        canv.rect(16.4, h - 16.8, 1.8, 5.0, stroke=0, fill=1)
        t_font = _pick_report_font(self.title, bold=True, unicode_font=self.unicode_font)
        canv.setFont(t_font, 8.6)
        canv.setFillColor(colors.HexColor("#0F172A"))
        canv.drawString(24.0, h - 16.5, self.title[:40])

        plot_x0 = 42.0
        plot_x1 = w - 12.0
        plot_y0 = 24.0
        plot_y1 = h - 34.0
        plot_w = max(40.0, plot_x1 - plot_x0)
        plot_h = max(30.0, plot_y1 - plot_y0)

        pos_max = max(0.0, max(self.values)) if self.values else 0.0
        neg_min = min(0.0, min(self.values)) if self.values else 0.0
        y_max = _nice_axis_max(pos_max) if pos_max > 0 else (10.0 if neg_min == 0 else 0.0)
        y_min = -_nice_axis_max(abs(neg_min)) if neg_min < 0 else 0.0
        span = max(1e-6, y_max - y_min)
        zero_y = plot_y0 + ((0.0 - y_min) / span) * plot_h

        # Gridlines & Y-ticks
        steps = 4
        for i in range(steps + 1):
            tick_v = y_min + (span * i / steps)
            gy = plot_y0 + (plot_h * i / steps)
            is_zero_line = abs(tick_v) < 1e-6
            canv.setStrokeColor(colors.HexColor("#94A3B8") if is_zero_line else colors.HexColor("#E2E8F0"))
            canv.setLineWidth(0.75 if is_zero_line else 0.5)
            canv.line(plot_x0, gy, plot_x1, gy)
            t_str = self._fmt_short(tick_v)
            tf = _pick_report_font(t_str, bold=False, unicode_font=self.unicode_font)
            canv.setFont(tf, 6.0)
            canv.setFillColor(colors.HexColor("#64748B"))
            canv.drawRightString(plot_x0 - 4.0, gy - 2.0, t_str)

        if y_min < 0 < y_max:
            canv.setStrokeColor(colors.HexColor("#64748B"))
            canv.setLineWidth(0.8)
            canv.line(plot_x0, zero_y, plot_x1, zero_y)

        n_bars = max(len(self.values), 1)
        slot_w = plot_w / n_bars
        bar_w = min(38.0, slot_w * 0.56)

        for idx, (lbl, val) in enumerate(zip(self.labels, self.values)):
            bx = plot_x0 + (idx * slot_w) + (slot_w - bar_w) / 2.0
            bar_top_y = plot_y0 + ((val - y_min) / span) * plot_h
            bh = abs(bar_top_y - zero_y)
            if val != 0 and bh < 1.5:
                bh = 1.5
            if val < 0:
                bcol = colors.HexColor("#DC2626")
                rect_y = zero_y - bh
                val_y = rect_y - 8.5
            else:
                bcol = colors.HexColor(self._semantic_bar_color(lbl, idx))
                rect_y = zero_y
                val_y = zero_y + bh + 3.0

            if bh > 0:
                canv.setFillColor(bcol)
                canv.roundRect(bx, rect_y, bar_w, bh, 2.0, stroke=0, fill=1)

            val_str = self._fmt_short(val)
            vf = _pick_report_font(val_str, bold=True, unicode_font=self.unicode_font)
            canv.setFont(vf, 6.2)
            canv.setFillColor(colors.HexColor("#DC2626" if val < 0 else "#0F172A"))
            canv.drawCentredString(bx + bar_w / 2.0, val_y, val_str)

            xl = str(lbl)[:14]
            xf = _pick_report_font(xl, bold=False, unicode_font=self.unicode_font)
            canv.setFont(xf, 6.3)
            canv.setFillColor(colors.HexColor("#334155"))
            canv.drawCentredString(bx + bar_w / 2.0, plot_y0 - 10.0, xl)

        canv.restoreState()


class DocumentRenderer:
    def __init__(self):
        self.default_font = "Helvetica"
        self.bold_font = "Helvetica-Bold"
        self._register_fonts()
        self.unicode_font = self._ensure_report_unicode_font()

    def _register_fonts(self):
        """Register custom fonts for Unicode and Marathi/Devanagari support."""
        candidate_fonts = [
            Path("C:/Windows/Fonts/mangal.ttf"),
            Path("C:/Windows/Fonts/aparaj.ttf"),
            Path("C:/Windows/Fonts/kokila.ttf"),
            Path("C:/Windows/Fonts/Nirmala.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
            Path(__file__).parents[2] / "fonts" / "NotoSansDevanagari-Regular.ttf",
        ]
        candidate_bold_fonts = [
            Path("C:/Windows/Fonts/mangalb.ttf"),
            Path("C:/Windows/Fonts/aparajb.ttf"),
            Path("C:/Windows/Fonts/kokilab.ttf"),
            Path("/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
            Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
            Path(__file__).parents[2] / "fonts" / "NotoSansDevanagari-Bold.ttf",
        ]

        self.has_devanagari_font = False
        self.has_devanagari_bold = False

        for font_path in candidate_fonts:
            if font_path.is_file():
                try:
                    pdfmetrics.registerFont(TTFont("Devanagari", str(font_path)))
                    self.has_devanagari_font = True
                    break
                except Exception as e:
                    logger.debug(f"Could not register Devanagari font {font_path}: {e}")

        for bold_path in candidate_bold_fonts:
            if bold_path.is_file():
                try:
                    pdfmetrics.registerFont(TTFont("Devanagari-Bold", str(bold_path)))
                    self.has_devanagari_bold = True
                    break
                except Exception as e:
                    logger.debug(f"Could not register Devanagari-Bold font {bold_path}: {e}")

    def _get_font(self, text: Optional[str], bold: bool = False) -> str:
        """Returns the appropriate font name based on text content (Devanagari / Unicode vs ASCII)."""
        s = str(text or "")
        if s and any('\u0900' <= ch <= '\u097F' for ch in s):
            if self.has_devanagari_font:
                return "Devanagari-Bold" if (bold and self.has_devanagari_bold) else "Devanagari"
        if s and not all(ord(ch) < 128 for ch in s):
            uf = getattr(self, "unicode_font", "Helvetica")
            if uf and uf != "Helvetica":
                return f"{uf}-Bold" if bold else uf
        return self.bold_font if bold else self.default_font

    def _draw_currency_right(
        self,
        c: canvas.Canvas,
        x_right: float,
        y: float,
        amount: Any,
        font_name: str,
        font_size: float,
        currency_code: str = "INR",
        currency_symbol: str = "₹",
        sign_prefix: str = "",
        show_symbol: bool = True,
    ) -> None:
        """
        Draws right-aligned formatted monetary values with proper Unicode currency symbol rendering (e.g. ₹1,15,000.00)
        while preserving crisp ASCII Helvetica digits for testability and high legibility.
        """
        try:
            dec_amt = Decimal(str(amount or 0))
        except Exception:
            dec_amt = Decimal("0.00")

        effective_sign = sign_prefix
        if not effective_sign and dec_amt < 0:
            effective_sign = "-"
        num_str = _format_number_grouped(abs(dec_amt), currency_code=currency_code, decimals=2)

        c.setFont(font_name, font_size)
        c.drawRightString(x_right, y, num_str)

        sym = str(currency_symbol or "").strip() if show_symbol else ""
        if not sym and not effective_sign:
            return

        num_w = c.stringWidth(num_str, font_name, font_size)
        cursor_x = x_right - num_w
        if sym:
            sym_font = self._get_font(sym, bold="Bold" in font_name)
            sym_w = c.stringWidth(sym, sym_font, font_size)
            cursor_x -= (sym_w + 0.6)
            c.setFont(sym_font, font_size)
            c.drawString(cursor_x, y, sym)
        if effective_sign:
            sign_w = c.stringWidth(effective_sign, font_name, font_size)
            c.setFont(font_name, font_size)
            c.drawString(cursor_x - sign_w - 0.3, y, effective_sign)

    def _validate_logo_path(self, logo_url: Optional[str]) -> Optional[str]:
        """Validates and securely resolves logo file paths.
        Enforces security:
        - Must reside inside the project's configured uploads directory
        - Must be PNG, JPG, or JPEG
        - Rejects path traversal and external URLs
        """
        if not logo_url:
            return None

        clean_url = str(logo_url).strip()
        if not clean_url or clean_url.startswith("http://") or clean_url.startswith("https://"):
            return None

        rel_str = clean_url
        if rel_str.startswith("/uploads/"):
            rel_str = rel_str[len("/uploads/"):]
        elif rel_str.startswith("uploads/"):
            rel_str = rel_str[len("uploads/"):]
        elif rel_str.startswith("/"):
            rel_str = rel_str.lstrip("/")

        possible_roots = [
            (Path("uploads")).resolve(),
            (Path("retail-saas/uploads")).resolve(),
            (Path(__file__).resolve().parents[2] / "uploads").resolve(),
            (Path(__file__).resolve().parents[3] / "uploads").resolve(),
        ]

        resolved_path = None
        for root in possible_roots:
            try:
                candidate = (root / rel_str).resolve()
                is_safe = False
                try:
                    is_safe = candidate.is_relative_to(root)
                except AttributeError:
                    is_safe = str(candidate).startswith(str(root))
                if is_safe and candidate.is_file():
                    resolved_path = candidate
                    break
            except Exception:
                continue

        if not resolved_path:
            logger.warning(f"Logo file does not exist at path: {clean_url}")
            return None

        if resolved_path.suffix.lower() not in [".png", ".jpg", ".jpeg", ".webp"]:
            logger.warning(f"Logo file has invalid extension: {resolved_path.suffix}")
            return None

        return str(resolved_path)

    def _prepare_and_draw_logo(
        self,
        c: canvas.Canvas,
        logo_url: Optional[str],
        right_x: float,
        top_y: float,
        max_w: float = 140.0,
        max_h: float = 52.0,
    ) -> float:
        """
        Renders a brand logo cleanly with:
        - RGBA alpha transparency flattened onto pure white (#FFFFFF), eliminating solid black boxes.
        - Strict aspect ratio preservation (no distortion, stretching, or blur).
        - High-resolution rendering with anti-aliasing via ReportLab mask='auto'.
        Returns the rendered width (draw_w) or 0.0 if not rendered.
        """
        logo_path = self._validate_logo_path(logo_url)
        loaded = _load_clean_logo_image(logo_path, max_w=max_w, max_h=max_h)
        if loaded is None:
            return 0.0
        img_reader, draw_w, draw_h = loaded
        draw_x = right_x - draw_w
        draw_y = top_y - draw_h
        c.drawImage(img_reader, draw_x, draw_y, width=draw_w, height=draw_h, mask="auto")
        return draw_w

    def _make_qr_reader(self, qr_data: Any, box_size: int = 3) -> Optional[ImageReader]:
        if not qr_data:
            return None
        try:
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=box_size, border=4)
            qr.add_data(str(qr_data))
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            qr_buf = io.BytesIO()
            img.save(qr_buf, format="PNG")
            qr_buf.seek(0)
            return ImageReader(qr_buf)
        except Exception as e:
            logger.warning(f"Failed to generate QR image: {e}")
            return None

    def render(self, template_type: str, data: Dict[str, Any], branding: BrandingContext) -> bytes:
        """
        Main entry point for document rendering.
        Dispatches to specific renderers based on template_type.
        Supports both 'invoice' and 'invoice.html', 'bill' and 'bill.html'.
        """
        clean_type = (template_type or "").lower().replace(".html", "").strip()
        try:
            if clean_type == "invoice":
                return self._render_invoice(data, branding)
            elif clean_type in ("bill", "receipt"):
                return self._render_bill(data, branding)
            elif clean_type in ("credit_note", "credit-note"):
                return self._render_credit_note(data, branding)
            elif clean_type in ("purchase_order", "purchase-order", "po"):
                return self._render_purchase_order(data, branding)
            elif clean_type in ("purchase_order_return", "purchase-order-return", "debit_note", "debit-note"):
                return self._render_debit_note(data, branding)
            elif clean_type in ("grn", "goods_received_note", "goods-received-note"):
                return self._render_grn(data, branding)
            else:
                raise RendererError(f"Unsupported template type: {template_type}")
        except RendererError:
            raise
        except Exception as e:
            logger.error(f"Error rendering PDF: {str(e)}", exc_info=True)
            raise RendererError("Failed to generate PDF document due to an internal error.")

    @staticmethod
    def _fit_text_width(
        c: canvas.Canvas,
        text: str,
        font_name: str,
        font_size: float,
        max_width: float,
    ) -> str:
        """Truncate text with an ellipsis so its rendered width stays within max_width."""
        if not text:
            return ""
        if c.stringWidth(text, font_name, font_size) <= max_width:
            return text
        ellipsis = "..."
        trimmed = text
        while trimmed and c.stringWidth(trimmed + ellipsis, font_name, font_size) > max_width:
            trimmed = trimmed[:-1]
        return (trimmed + ellipsis) if trimmed else ""

    def _build_transactional_footer_config(
        self,
        branding: Optional[BrandingContext],
        theme_color: colors.Color,
        margin: float = 40.0,
    ) -> dict[str, Any]:
        store_name = (
            str(getattr(branding, "business_name", None) or getattr(branding, "branch_name", None) or "Retail Store").strip()
            or "Retail Store"
        )
        return {
            "margin": margin,
            "theme_color": theme_color,
            "font_picker": self._get_font,
            "store_name": store_name,
            "show_footer": bool(getattr(branding, "show_footer", True)) if branding else True,
            "footer_title": str(getattr(branding, "footer_title", None) or "").strip(),
            "footer_message": str(getattr(branding, "footer_message", None) or "").strip(),
            "footer_text": str(getattr(branding, "footer_text", None) or "").strip(),
            "show_page_number": bool(getattr(branding, "show_page_number", True)) if branding else True,
            "show_powered_by": bool(getattr(branding, "show_powered_by", True)) if branding else True,
        }

    def _draw_signature_and_terms_section(
        self,
        c: canvas.Canvas,
        y: float,
        width: float,
        height: float,
        margin: float,
        branding: BrandingContext,
        theme_color: colors.Color,
        border_color: colors.Color,
        text_dark: colors.Color,
        text_muted: colors.Color,
        data: Dict[str, Any],
        is_bill: bool = False,
    ) -> float:
        """
        Shared two-column Terms (~60%) & Centered Authorized Signature/Stamp (~40%) section
        rendered on the final page. Never splits across pages and always respects bottom footer margin.
        """
        min_content_y = 68.0 if getattr(branding, "show_footer", True) else 38.0
        printable_w = width - 2.0 * margin
        col_gap = 18.0
        left_w = printable_w * 0.58
        right_col_x0 = margin + left_w + col_gap
        right_end_x = width - margin
        right_col_w = max(120.0, right_end_x - right_col_x0)
        right_cx = right_col_x0 + right_col_w / 2.0

        # Prepare Left Side content (Terms & Return Policy) - hide empty & avoid duplicate policy text
        terms_text = str(getattr(branding, "terms_and_conditions", None) or "").strip()
        return_policy_text = str(getattr(branding, "return_policy", None) or "").strip()
        if return_policy_text and terms_text and return_policy_text.lower() == terms_text.lower():
            return_policy_text = ""

        terms_lines: list[str] = []
        if terms_text:
            t_font = self._get_font(terms_text, False)
            for para in terms_text.splitlines():
                p_clean = para.strip()
                if p_clean:
                    terms_lines.extend(simpleSplit(p_clean, t_font, 7.8, left_w) or [p_clean])

        return_lines: list[str] = []
        ret_font = self._get_font(return_policy_text or "Return", False)
        if return_policy_text:
            for para in return_policy_text.splitlines():
                p_clean = para.strip()
                if p_clean:
                    return_lines.extend(simpleSplit(p_clean, ret_font, 7.8, left_w) or [p_clean])

        left_h = 0.0
        if terms_lines:
            left_h += 12.0 + len(terms_lines) * 10.0 + 6.0
        if return_lines:
            left_h += 12.0 + len(return_lines) * 10.0

        # Prepare Right Side content (Signature, Stamp, Signatory, Cashier)
        show_sig = bool(getattr(branding, "show_signature", False))
        stamp_url = getattr(branding, "company_stamp_url", None)
        show_stamp = bool(getattr(branding, "show_company_stamp", False) and stamp_url)
        sig_url = getattr(branding, "signature_url", None) or getattr(branding, "signature_image_url", None)
        sig_label = str(getattr(branding, "signature_label", None) or "Authorized Signatory").strip() or "Authorized Signatory"
        signatory_name = str(getattr(branding, "signatory_name", None) or "").strip()
        cashier_name = str(data.get("cashier") or "").strip()
        show_cashier = bool(is_bill and getattr(branding, "show_cashier_name", True) and cashier_name)

        # Recommended stamp size: 18-22 mm (~54-58 pt); signature width: 30-40 mm (~96 pt)
        sig_loaded = _load_clean_logo_image(self._validate_logo_path(sig_url), max_w=96.0, max_h=38.0) if (show_sig and sig_url) else None
        stamp_loaded = _load_clean_logo_image(self._validate_logo_path(stamp_url), max_w=56.0, max_h=54.0) if show_stamp else None

        company_name = str(getattr(branding, "business_name", None) or getattr(branding, "branch_name", None) or "Retail Store").strip()
        for_text = f"For {company_name}"

        media_box_h = 54.0 if stamp_loaded is not None else 40.0
        right_h = 0.0
        if show_sig or stamp_loaded is not None:
            right_h += 13.0          # "For [Company]"
            right_h += media_box_h   # Stamp + Signature side-by-side or manual space
            if show_sig:
                right_h += 14.0      # Rule + signature_label
                if signatory_name:
                    right_h += 11.0
        if show_cashier:
            right_h += 11.0

        # Skip entire section cleanly if neither terms, signature, stamp, nor cashier is present
        if left_h == 0.0 and right_h == 0.0:
            return y

        block_h = max(left_h, right_h) + 14.0
        if y - block_h < min_content_y:
            c.showPage()
            doc_no_cont = str(data.get("_cont_doc_no") or data.get("invoice_number") or "")
            date_cont = str(data.get("_cont_date_str") or "")
            cust_cont = str((data.get("customer") or {}).get("name") or "Walk-in Customer")
            if doc_no_cont:
                y = self._draw_continuation_banner(
                    c,
                    width,
                    height,
                    margin,
                    theme_color,
                    "RETAIL BILL / RECEIPT" if is_bill else "TAX INVOICE",
                    doc_no_cont,
                    date_cont,
                    cust_cont,
                )
            else:
                y = height - margin - 10.0

        # Top subtle separator above Signature & Terms section
        c.setStrokeColor(border_color)
        c.setLineWidth(0.6)
        c.line(margin, y, right_end_x, y)
        y -= 12.0

        # Draw Left Column (Terms & Policies with #475569 high-readability text contrast)
        terms_body_color = colors.HexColor("#475569")
        ly = y
        if terms_lines:
            c.setFont(self.bold_font, 8.2)
            c.setFillColor(theme_color)
            c.drawString(margin, ly, "Terms & Conditions")
            ly -= 11.0
            t_font = self._get_font(terms_text, False)
            c.setFont(t_font, 7.8)
            c.setFillColor(terms_body_color)
            for ln in terms_lines:
                c.drawString(margin, ly, ln)
                ly -= 10.0
            ly -= 5.0

        if return_lines:
            c.setFont(self.bold_font, 8.2)
            c.setFillColor(theme_color)
            c.drawString(margin, ly, "Return & Exchange Policy")
            ly -= 11.0
            c.setFont(ret_font, 7.8)
            c.setFillColor(terms_body_color)
            for ln in return_lines:
                c.drawString(margin, ly, ln)
                ly -= 10.0

        # Draw Right Column (Centered Signature & Stamp block inside 40% column)
        ry = y
        if show_sig or stamp_loaded is not None:
            for_font = self._get_font(for_text, True)
            c.setFont(for_font, 8.6)
            c.setFillColor(text_dark)
            c.drawCentredString(right_cx, ry, self._fit_text_width(c, for_text, for_font, 8.6, right_col_w - 6.0))
            ry -= 8.0

            media_bottom_y = ry - media_box_h
            if stamp_loaded is not None and (show_sig and sig_loaded is not None):
                st_reader, st_w, st_h = stamp_loaded
                sg_reader, sg_w, sg_h = sig_loaded
                img_gap = 10.0
                avail_pair = right_col_w - 8.0
                pair_w = st_w + img_gap + sg_w
                if pair_w > avail_pair and pair_w > 0:
                    scale = (avail_pair - img_gap) / (st_w + sg_w)
                    st_w, st_h = st_w * scale, st_h * scale
                    sg_w, sg_h = sg_w * scale, sg_h * scale
                    pair_w = st_w + img_gap + sg_w
                pair_x0 = right_cx - pair_w / 2.0
                st_y = media_bottom_y + (media_box_h - st_h) / 2.0
                sg_y = media_bottom_y + (media_box_h - sg_h) / 2.0
                c.drawImage(st_reader, pair_x0, st_y, width=st_w, height=st_h, mask="auto")
                c.drawImage(sg_reader, pair_x0 + st_w + img_gap, sg_y, width=sg_w, height=sg_h, mask="auto")
            elif stamp_loaded is not None:
                st_reader, st_w, st_h = stamp_loaded
                st_x = right_cx - st_w / 2.0
                st_y = media_bottom_y + (media_box_h - st_h) / 2.0
                c.drawImage(st_reader, st_x, st_y, width=st_w, height=st_h, mask="auto")
            elif show_sig and sig_loaded is not None:
                sg_reader, sg_w, sg_h = sig_loaded
                sg_x = right_cx - sg_w / 2.0
                sg_y = media_bottom_y + (media_box_h - sg_h) / 2.0
                c.drawImage(sg_reader, sg_x, sg_y, width=sg_w, height=sg_h, mask="auto")

            ry = media_bottom_y - 3.0

            if show_sig:
                sig_line_w = min(138.0, right_col_w - 16.0)
                c.setStrokeColor(theme_color)
                c.setLineWidth(0.8)
                c.line(right_cx - sig_line_w / 2.0, ry, right_cx + sig_line_w / 2.0, ry)
                ry -= 11.0
                lbl_font = self._get_font(sig_label, True)
                c.setFont(lbl_font, 8.2)
                c.setFillColor(theme_color)
                c.drawCentredString(right_cx, ry, self._fit_text_width(c, sig_label, lbl_font, 8.2, right_col_w - 6.0))
                ry -= 10.5
                if signatory_name:
                    sn_font = self._get_font(signatory_name, False)
                    c.setFont(sn_font, 7.8)
                    c.setFillColor(text_dark)
                    c.drawCentredString(right_cx, ry, self._fit_text_width(c, signatory_name, sn_font, 7.8, right_col_w - 6.0))
                    ry -= 10.5

        if show_cashier:
            c_txt = f"Cashier: {cashier_name}"
            cf = self._get_font(c_txt, False)
            c.setFont(cf, 7.8)
            c.setFillColor(text_muted)
            c.drawCentredString(right_cx, ry, self._fit_text_width(c, c_txt, cf, 7.8, right_col_w - 6.0))
            ry -= 10.5

        return min(ly, ry)

    @staticmethod
    def _resolve_contrast_theme_color(hex_color: Optional[str], fallback_hex: str) -> colors.Color:
        """Ensure theme color is dark enough for crisp contrast on white/pastel cards and behind white banner text."""
        try:
            col = colors.HexColor(hex_color) if hex_color else colors.HexColor(fallback_hex)
        except Exception:
            return colors.HexColor(fallback_hex)

        def _lin(c_val: float) -> float:
            return c_val / 12.92 if c_val <= 0.03928 else ((c_val + 0.055) / 1.055) ** 2.4

        lum = 0.2126 * _lin(col.red) + 0.7152 * _lin(col.green) + 0.0722 * _lin(col.blue)
        if lum <= 0.20:
            return col
        if lum > 0.60:
            return colors.HexColor(fallback_hex)

        # Darken medium-bright colors proportionally while preserving hue
        scale = (0.16 / lum) ** 0.5
        return colors.Color(
            max(0.0, min(1.0, col.red * scale)),
            max(0.0, min(1.0, col.green * scale)),
            max(0.0, min(1.0, col.blue * scale)),
        )

    def _render_invoice(self, data: Dict[str, Any], branding: BrandingContext) -> bytes:
        """Renders a formal A4 Tax Invoice PDF using ReportLab with corporate blue/configured theme."""
        buffer = io.BytesIO()
        c = _TransactionalDocumentCanvas(buffer, pagesize=A4)
        primary_color = self._resolve_contrast_theme_color(getattr(branding, "primary_color", None), "#1F497D")
        c.set_footer_config(self._build_transactional_footer_config(branding, primary_color, margin=36.0))
        self._draw_tax_invoice(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _render_bill(self, data: Dict[str, Any], branding: BrandingContext) -> bytes:
        """Renders a retail POS-style A4 Bill / Receipt PDF with emerald green/configured theme."""
        buffer = io.BytesIO()
        c = _TransactionalDocumentCanvas(buffer, pagesize=A4)
        primary_green = self._resolve_contrast_theme_color(getattr(branding, "secondary_color", None), "#1B5E20")
        c.set_footer_config(self._build_transactional_footer_config(branding, primary_green, margin=36.0))
        self._draw_bill_receipt(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _draw_continuation_banner(
        self,
        c: canvas.Canvas,
        width: float,
        height: float,
        margin: float,
        primary_color: colors.Color,
        doc_title: str,
        doc_no: str,
        date_str: str,
        customer_name: str,
    ) -> float:
        """Draw a compact identification bar on continuation pages (Page 2+)."""
        y = height - margin
        printable_w = width - 2.0 * margin
        c.saveState()
        c.setFillColor(colors.HexColor("#F8FAFC"))
        c.setStrokeColor(primary_color)
        c.setLineWidth(0.75)
        c.roundRect(margin, y - 22.0, printable_w, 22.0, 3.0, fill=1, stroke=1)
        c.setFont(self.bold_font, 8.2)
        c.setFillColor(primary_color)
        left_txt = f"{doc_title}  |  No: {doc_no}"
        c.drawString(margin + 8.0, y - 14.0, left_txt)
        right_txt = f"Date: {date_str}  |  {customer_name}"
        rf = self._get_font(right_txt, False)
        c.setFont(rf, 7.8)
        c.setFillColor(colors.HexColor("#334155"))
        c.drawRightString(width - margin - 8.0, y - 14.0, self._fit_text_width(c, right_txt, rf, 7.8, printable_w * 0.50))
        c.restoreState()
        return y - 30.0

    def _draw_transactional_header_and_banner(
        self,
        c: canvas.Canvas,
        width: float,
        height: float,
        margin: float,
        branding: Optional[BrandingContext],
        primary_color: colors.Color,
        doc_title: str,
        doc_subtitle: str,
        meta_rows: list[tuple[str, str]],
        status_text: Optional[str] = None,
        qr_data: Optional[str] = None,
        fallback_biz_name: str = "Retail Store",
    ) -> float:
        """
        Draws the unified top header and hero banner for transactional A4 PDFs:
        - Left logo + Business Name (16-18pt) + wrapped statutory details (GSTIN/PAN/CIN/FSSAI)
        - Vertical divider + Right full deduplicated address/contact + Top-right diagonal amber accent ribbon
        - Hero banner (theme color with angled cut + icon + title + subtitle) + Right metadata card & QR
        Returns the Y coordinate immediately below the banner/metadata block.
        """
        printable_w = width - 2 * margin
        top_y = height - margin + 12.0

        biz_name = str(getattr(branding, "business_name", None) or fallback_biz_name or "Retail Store").strip() or "Retail Store"
        addr = _build_full_address(
            getattr(branding, "address", None),
            getattr(branding, "city", None),
            getattr(branding, "state", None),
            getattr(branding, "pincode", None),
            getattr(branding, "country", None),
        )
        phone = str(getattr(branding, "phone", None) or "").strip()
        email = str(getattr(branding, "email", None) or "").strip()
        website = str(getattr(branding, "website", None) or "").strip()
        logo_url = getattr(branding, "logo_url", None) if branding else None

        # Pre-calculate left & right header text height so header grows dynamically without clipping
        div_x = margin + printable_w * 0.50
        text_x = margin
        logo_path = self._validate_logo_path(logo_url)
        loaded_logo = _load_clean_logo_image(logo_path, max_w=82.0, max_h=54.0)
        if loaded_logo is not None:
            text_x = margin + loaded_logo[1] + 12.0
        left_max_w = max(85.0, div_x - text_x - 10.0)

        name_font = self._get_font(biz_name, True)
        name_lines, name_sz = _compute_brand_name_lines(
            c, biz_name, name_font, left_max_w, preferred_size=17.5, min_single_line_size=11.5
        )
        stat_parts = _format_statutory_parts(branding)
        sub_line = " | ".join(stat_parts) if stat_parts else (website or "")
        sub_font = self._get_font(sub_line, False)
        split_sub = (simpleSplit(sub_line, sub_font, 7.8, left_max_w) or [sub_line])[:3] if sub_line else []

        name_step = name_sz + 2.5
        sub_gap = 4.0 if split_sub else 0.0
        sub_step = 9.8
        left_block_h = len(name_lines) * name_step + sub_gap + len(split_sub) * sub_step

        rx = div_x + 12.0
        right_max_w = max(95.0, (width - margin) - rx - 70.0)
        right_items: list[tuple[str, list[str], str, float]] = []
        if addr:
            af = self._get_font(addr, False)
            addr_lines = (simpleSplit(addr, af, 7.6, right_max_w) or [addr])[:3]
            right_items.append(("pin", addr_lines, af, 7.6))
        if phone:
            right_items.append(("phone", [phone[:34]], self.default_font, 7.6))
        if email or website:
            tail = email or website
            ef = self._get_font(tail, False)
            tail_lines = (simpleSplit(tail, ef, 7.5, right_max_w) or [tail])[:2]
            right_items.append(("mail", tail_lines, ef, 7.5))

        total_right_h = sum(len(lines) * 9.5 + 2.5 for _, lines, _, _ in right_items)
        header_h = max(68.0, left_block_h + 14.0, total_right_h + 14.0, (loaded_logo[2] + 14.0 if loaded_logo else 68.0))
        rule_y = top_y - header_h

        # 1. Top-right diagonal corner accent ribbon (full-bleed to physical page edge)
        _draw_top_right_corner_accent(
            c,
            x_right=width,
            y_top=height,
            height=header_h + (height - top_y),
            accent_light=colors.HexColor("#F59E0B"),
            accent_dark=colors.HexColor("#B45309"),
        )

        # Draw Logo vertically centered
        if loaded_logo is not None:
            img_reader, lw, lh = loaded_logo
            logo_y = rule_y + (header_h - lh) / 2.0
            c.drawImage(img_reader, margin, logo_y, width=lw, height=lh, mask="auto")

        # Vertically center Business Name + Statutory line
        curr_y = (rule_y + top_y + left_block_h) / 2.0 - name_sz * 0.85
        c.setFont(name_font, name_sz)
        c.setFillColor(colors.HexColor("#0F172A"))
        for n_line in name_lines:
            c.drawString(text_x, curr_y, n_line)
            curr_y -= name_step

        if split_sub:
            curr_y -= (sub_gap - 1.5)
            c.setFont(sub_font, 7.8)
            c.setFillColor(colors.HexColor("#475569"))
            for s_line in split_sub:
                c.drawString(text_x, curr_y, s_line)
                curr_y -= sub_step

        # Vertical Divider
        c.setStrokeColor(colors.HexColor("#CBD5E1"))
        c.setLineWidth(0.85)
        c.line(div_x, rule_y + 8.0, div_x, top_y - 4.0)

        # Right Contact Details (vertically centered, strictly clear of corner ribbon)
        cy = (rule_y + top_y + total_right_h) / 2.0 - 7.5 if right_items else (top_y - 16.0)
        for kind, lines_list, fnt, fsz in right_items:
            _draw_contact_vector_icon(c, kind, rx, cy - 1.0, primary_color)
            c.setFillColor(colors.HexColor("#334155"))
            c.setFont(fnt, fsz)
            for idx_l, txt_l in enumerate(lines_list):
                c.drawString(rx + 10.5, cy - (idx_l * 9.2), txt_l)
            cy -= len(lines_list) * 9.5 + 2.5

        # Bottom Header Rule
        c.setStrokeColor(primary_color)
        c.setLineWidth(1.0)
        c.line(margin, rule_y, width - margin, rule_y)

        # 2. Hero Title Banner + Right Metadata Card
        banner_top = rule_y - 7.0
        banner_h = 48.0
        banner_bot = banner_top - banner_h

        c.saveState()
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#CBD5E1"))
        c.setLineWidth(0.75)
        c.roundRect(margin, banner_bot, printable_w, banner_h, 4.0, stroke=1, fill=1)

        # Left Dark/Themed Hero Polygon
        cut_top = margin + printable_w * 0.54
        cut_bot = margin + printable_w * 0.505
        p = c.beginPath()
        p.moveTo(margin, banner_bot)
        p.lineTo(cut_bot, banner_bot)
        p.lineTo(cut_top, banner_top)
        p.lineTo(margin, banner_top)
        p.close()
        c.setFillColor(primary_color)
        c.drawPath(p, fill=1, stroke=0)

        # Icon Badge
        bx, by = margin + 10.0, banner_bot + (banner_h - 24.0) / 2.0
        c.setStrokeColor(colors.HexColor("#F59E0B"))
        c.setFillColor(colors.HexColor("#0F172A"))
        c.setLineWidth(1.0)
        c.roundRect(bx, by, 24.0, 24.0, 4.0, stroke=1, fill=1)
        c.setFillColor(colors.HexColor("#FBBF24"))
        c.rect(bx + 5.0, by + 13.0, 14.0, 3.0, stroke=0, fill=1)
        c.rect(bx + 5.0, by + 8.5, 14.0, 2.5, stroke=0, fill=1)
        c.rect(bx + 5.0, by + 4.5, 9.5, 2.5, stroke=0, fill=1)

        # Document Title & Subtitle (12-14pt title)
        tx = margin + 42.0
        max_tw = cut_bot - tx - 8.0
        t_sz = 13.0
        while t_sz > 9.0 and c.stringWidth(doc_title, self.bold_font, t_sz) > max_tw:
            t_sz -= 0.5
        c.setFont(self.bold_font, t_sz)
        c.setFillColor(colors.white)
        c.drawString(tx, banner_top - 20.5, doc_title)

        if doc_subtitle:
            sf = self._get_font(doc_subtitle, False)
            c.setFont(sf, 7.6)
            c.setFillColor(colors.HexColor("#E2E8F0"))
            sub_l = (simpleSplit(doc_subtitle, sf, 7.6, max_tw) or [doc_subtitle])[:2]
            for s_idx, s_txt in enumerate(sub_l):
                c.drawString(tx, banner_top - 33.0 - (s_idx * 8.5), s_txt)

        # Optional QR tucked on right of metadata card with quiet zone
        has_qr = bool(branding and getattr(branding, "show_qr", True) and qr_data)
        qr_reserve = 46.0 if has_qr else 6.0
        if has_qr:
            qr_reader = self._make_qr_reader(qr_data, box_size=4)
            if qr_reader is not None:
                c.drawImage(qr_reader, width - margin - 42.0, banner_bot + 5.5, width=37.0, height=37.0)

        # Status Pill drawn first so row 3 text strictly stops before pill_x0
        pill_w = 0.0
        pill_x_right = width - margin - qr_reserve - 2.0
        if status_text:
            pill_w = _draw_status_pill_canvas(
                c,
                x_right=pill_x_right,
                y_center=banner_bot + 10.5,
                status_text=status_text,
                font_size=6.4,
            )

        # Right Metadata Rows (never overlapping status pill or QR)
        mx = cut_top + 6.0
        full_mw = (width - margin - qr_reserve) - mx - 4.0
        row_ys = [banner_top - 13.5, banner_top - 26.0, banner_top - 38.5]
        for idx_r, ((lbl, val), ry) in enumerate(zip(meta_rows[:3], row_ys)):
            c.setFont(self.bold_font, 7.3)
            c.setFillColor(colors.HexColor("#475569"))
            lbl_txt = f"{lbl}: "
            c.drawString(mx, ry, lbl_txt)
            lw = c.stringWidth(lbl_txt, self.bold_font, 7.3)
            vf = self._get_font(str(val), True)
            c.setFont(vf, 7.5)
            c.setFillColor(colors.HexColor("#0F172A"))
            v_str = str(val or "")
            row_max_w = full_mw - (pill_w + 6.0 if (idx_r == 2 and pill_w > 0) else 0.0)
            v_lines = simpleSplit(v_str, vf, 7.5, max(28.0, row_max_w - lw)) or [v_str]
            c.drawString(mx + lw, ry, v_lines[0])

        c.restoreState()
        return banner_bot - 11.0

    def _draw_tax_invoice(self, c: canvas.Canvas, data: Dict[str, Any], branding: BrandingContext):
        """Draws a formal Tax Invoice with dynamic layout, GST compliance check, Indian currency formatting, and multi-page support."""
        width, height = A4
        margin = 36.0
        printable_w = width - 2.0 * margin

        primary_color = self._resolve_contrast_theme_color(getattr(branding, "primary_color", None), "#1F497D")
        box_bg = colors.HexColor("#F0F4F8")
        border_color = colors.HexColor("#CBD5E1")
        text_dark = colors.HexColor("#1E293B")
        text_muted = colors.HexColor("#64748B")

        curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"

        invoice_num = data.get("invoice_number", "")
        doc_no = format_document_number(invoice_num, branding.invoice_prefix, "invoice")
        created_at_val = data.get("created_at")
        date_str = _format_doc_datetime(created_at_val, branding, include_time=False)
        data["_cont_doc_no"] = doc_no
        data["_cont_date_str"] = date_str
        order_no = data.get("order_number")
        inv_type = "B2B Tax Invoice" if data.get("is_b2b") else "B2C Retail Invoice"
        payment_status = str(data.get("payment_status", "PAID")).upper()
        place_of_supply = str(data.get("place_of_supply") or getattr(branding, "state", "") or "").strip()

        items = data.get("items", [])
        compliance = _evaluate_gst_compliance(data, branding, items)
        if compliance["is_compliant"]:
            doc_subtitle = f"Original for Recipient  |  {inv_type}  |  GST Compliant"
        elif compliance["is_nil_or_exempt"]:
            doc_subtitle = f"Original for Recipient  |  {inv_type}  |  Nil-Rated / Exempt"
        elif not (getattr(branding, "show_gstin", True) and getattr(branding, "gstin", "")):
            doc_subtitle = f"Original for Recipient  |  {inv_type}  |  Non-GST / Bill of Supply"
        else:
            doc_subtitle = f"Original for Recipient  |  {inv_type}"

        meta_rows = [("Invoice No", doc_no), ("Date", date_str)]
        if place_of_supply:
            meta_rows.append(("Place of Supply", place_of_supply[:24]))
        elif order_no:
            meta_rows.append(("Order Ref", str(order_no)))
        else:
            meta_rows.append(("Category", inv_type))

        # Never display a payment-request QR on already PAID documents
        raw_qr = str(data.get("qr_data") or "").strip()
        is_paid_doc = payment_status in ("PAID", "SETTLED", "COMPLETED")
        is_upi_qr = raw_qr.lower().startswith("upi://")
        valid_upi_qr = is_upi_qr and _validate_upi_qr_payload(raw_qr, expected_currency=curr_code)
        grand_total = float(data.get("total_amount") if data.get("total_amount") is not None else (data.get("total") or 0))
        if is_upi_qr and (is_paid_doc or not valid_upi_qr):
            display_qr = f"INVOICE:{doc_no}|STATUS:{payment_status}|TOTAL:{grand_total:.2f}" if is_paid_doc else None
            qr_is_payment = False
        else:
            display_qr = raw_qr or None
            qr_is_payment = bool(valid_upi_qr and not is_paid_doc)

        y = self._draw_transactional_header_and_banner(
            c=c,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            primary_color=primary_color,
            doc_title="TAX INVOICE",
            doc_subtitle=doc_subtitle,
            meta_rows=meta_rows,
            status_text=payment_status,
            qr_data=display_qr,
        )

        # 4. Structured Equal-Width Dynamic Seller & Buyer Cards
        card_gap = 14.0
        card_w = (printable_w - card_gap) / 2.0
        card_inner_w = card_w - 16.0

        seller_rows: list[tuple[str, str, float, colors.Color]] = []
        biz_nm = str(getattr(branding, "business_name", None) or "").strip()
        if biz_nm:
            for ln in (simpleSplit(biz_nm, self._get_font(biz_nm, True), 8.8, card_inner_w) or [biz_nm])[:2]:
                seller_rows.append((ln, self._get_font(ln, True), 8.8, text_dark))
        branch_lbl = str(getattr(branding, "branch_name", None) or "").strip()
        if branch_lbl and branch_lbl.lower() != biz_nm.lower():
            b_txt = f"Branch: {branch_lbl}"
            for ln in (simpleSplit(b_txt, self._get_font(b_txt, False), 7.8, card_inner_w) or [b_txt])[:2]:
                seller_rows.append((ln, self._get_font(ln, False), 7.8, text_muted))
        seller_full_addr = _build_full_address(
            getattr(branding, "address", None),
            getattr(branding, "city", None),
            getattr(branding, "state", None),
            getattr(branding, "pincode", None),
            getattr(branding, "country", None),
        )
        if seller_full_addr:
            af = self._get_font(seller_full_addr, False)
            for ln in (simpleSplit(seller_full_addr, af, 7.8, card_inner_w) or [seller_full_addr])[:3]:
                seller_rows.append((ln, af, 7.8, text_dark))
        if getattr(branding, "phone", None):
            ph_txt = f"Phone: {branding.phone}"
            seller_rows.append((ph_txt, self.default_font, 7.8, text_dark))
        gst_pan_parts = []
        if getattr(branding, "show_gstin", True) and getattr(branding, "gstin", None):
            gst_pan_parts.append(f"GSTIN: {branding.gstin}")
        if getattr(branding, "pan_number", None):
            gst_pan_parts.append(f"PAN: {branding.pan_number}")
        if gst_pan_parts:
            gp_txt = " | ".join(gst_pan_parts)
            for ln in (simpleSplit(gp_txt, self.default_font, 7.6, card_inner_w) or [gp_txt])[:2]:
                seller_rows.append((ln, self.default_font, 7.6, text_dark))

        customer = data.get("customer") or {}
        cust_name = str(customer.get("name") or "Walk-in Customer").strip() or "Walk-in Customer"
        buyer_rows: list[tuple[str, str, float, colors.Color]] = []
        for ln in (simpleSplit(cust_name, self._get_font(cust_name, True), 8.8, card_inner_w) or [cust_name])[:2]:
            buyer_rows.append((ln, self._get_font(ln, True), 8.8, text_dark))
        cust_phone = str(customer.get("phone") or "").strip()
        if cust_phone:
            buyer_rows.append((f"Mobile: {cust_phone}", self.default_font, 7.8, text_dark))
        cust_bill_addr = _build_full_address(
            customer.get("address"),
            customer.get("city"),
            customer.get("state"),
            customer.get("pincode"),
            customer.get("country"),
        )
        if cust_bill_addr:
            bf = self._get_font(cust_bill_addr, False)
            for ln in (simpleSplit(f"Address: {cust_bill_addr}", bf, 7.8, card_inner_w) or [cust_bill_addr])[:3]:
                buyer_rows.append((ln, bf, 7.8, text_dark))
        ship_addr = str(customer.get("shipping_address") or "").strip()
        if ship_addr and ship_addr.lower() != cust_bill_addr.lower():
            sf = self._get_font(ship_addr, False)
            for ln in (simpleSplit(f"Ship To: {ship_addr}", sf, 7.6, card_inner_w) or [ship_addr])[:2]:
                buyer_rows.append((ln, sf, 7.6, text_muted))
        cust_gstin = str(customer.get("gstin") or "").strip()
        if cust_gstin:
            buyer_rows.append((f"Buyer GSTIN: {cust_gstin}", self.default_font, 7.7, text_dark))
        if order_no:
            buyer_rows.append((f"Order Ref: {order_no}", self.default_font, 7.6, text_muted))

        row_step = 10.2
        seller_h = 22.0 + len(seller_rows) * row_step
        buyer_h = 22.0 + len(buyer_rows) * row_step
        card_h = max(seller_h, buyer_h, 66.0)

        for cx, title_lbl, rows_list in [
            (margin, "BILLED FROM (SELLER)", seller_rows),
            (margin + card_w + card_gap, "BILLED TO (BUYER)", buyer_rows),
        ]:
            c.setFillColor(colors.HexColor("#FAFAFA"))
            c.setStrokeColor(border_color)
            c.setLineWidth(0.75)
            c.roundRect(cx, y - card_h, card_w, card_h, 3.0, fill=1, stroke=1)
            c.setFillColor(primary_color)
            c.setFont(self.bold_font, 8.6)
            c.drawString(cx + 8.0, y - 13.0, title_lbl)
            cur_cy = y - 25.0
            for txt_l, fnt_l, sz_l, col_l in rows_list:
                c.setFillColor(col_l)
                c.setFont(fnt_l, sz_l)
                c.drawString(cx + 8.0, cur_cy, txt_l)
                cur_cy -= row_step

        y -= (card_h + 12.0)

        # 5. Items Table Header (aligned headers over centered/right-aligned columns)
        # Total width = 523.27: S.No.(26) + Desc(146) + HSN(46) + Qty(30) + Rate(56) + Disc(44) + Taxable(58) + GST(54) + Total(63.27)
        c_sno = margin + 13.0
        c_desc = margin + 28.0
        desc_w = 140.0
        c_hsn = margin + 195.0
        c_qty = margin + 233.0
        c_rate_r = margin + 301.0
        c_disc_r = margin + 345.0
        c_taxable_r = margin + 403.0
        c_gst_r = margin + 457.0
        c_total_r = width - margin - 5.0

        def _draw_inv_table_header(curr_y: float) -> float:
            c.setFillColor(primary_color)
            c.rect(margin, curr_y - 18.0, printable_w, 18.0, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(self.bold_font, 7.8)
            c.drawCentredString(c_sno, curr_y - 12.2, "S.No.")
            c.drawString(c_desc, curr_y - 12.2, "Item Description")
            c.drawCentredString(c_hsn, curr_y - 12.2, "HSN/SAC")
            c.drawCentredString(c_qty, curr_y - 12.2, "Qty")
            c.drawRightString(c_rate_r, curr_y - 12.2, "Rate")
            c.drawRightString(c_disc_r, curr_y - 12.2, "Disc")
            c.drawRightString(c_taxable_r, curr_y - 12.2, "Taxable")
            c.drawRightString(c_gst_r, curr_y - 12.2, "GST")
            c.drawRightString(c_total_r, curr_y - 12.2, f"Total ({curr_code})")
            return curr_y - 20.0

        y = _draw_inv_table_header(y)

        # 6. Items Table Rows (wrapped product descriptions + HSN Tax Aggregation)
        min_table_y = 76.0 if getattr(branding, "show_footer", True) else 44.0
        hsn_summary: Dict[str, Dict[str, float]] = {}
        for idx, item in enumerate(items, start=1):
            p_name = str(item.get("product_name") or item.get("description") or "Item").strip()
            item_font = self._get_font(p_name, False)
            name_lines = (simpleSplit(p_name, item_font, 8.2, desc_w) or [p_name])[:4]
            gst_rate_val = float(item.get("gst_rate") or 0)
            row_h = max(16.0, len(name_lines) * 10.5 + 6.0)

            if y - row_h < min_table_y:
                c.showPage()
                y = self._draw_continuation_banner(
                    c, width, height, margin, primary_color, "TAX INVOICE", doc_no, date_str, cust_name
                )
                y = _draw_inv_table_header(y)

            if idx % 2 == 0:
                c.setFillColor(colors.HexColor("#F8FAFC"))
                c.rect(margin, y - row_h, printable_w, row_h, fill=1, stroke=0)

            text_y = y - 11.0
            c.setFillColor(text_dark)
            c.setFont(self.default_font, 8.0)
            c.drawCentredString(c_sno, text_y, str(idx))

            c.setFont(item_font, 8.2)
            for l_i, n_ln in enumerate(name_lines):
                c.drawString(c_desc, text_y - (l_i * 10.2), n_ln)

            hsn_str = str(item.get("hsn_code") or "").strip() or "-"
            qty_val = float(item.get("quantity") or 1)
            unit_price = float(item.get("unit_price") or item.get("rate") or item.get("amount") or 0)
            disc = float(item.get("discount_amount") or item.get("discount") or 0)
            gst = float(item.get("gst_amount") or item.get("tax") or 0)
            line_total = float(item.get("total_amount") or item.get("total") or 0)
            taxable_val = max(0.0, (unit_price * qty_val) - disc)

            c.setFont(self.default_font, 8.0)
            c.drawCentredString(c_hsn, text_y, hsn_str[:8])
            c.drawCentredString(c_qty, text_y, f"{qty_val:g}")
            c.drawRightString(c_rate_r, text_y, _format_number_grouped(unit_price, curr_code))
            c.drawRightString(c_disc_r, text_y, _format_number_grouped(disc, curr_code))
            c.drawRightString(c_taxable_r, text_y, _format_number_grouped(taxable_val, curr_code))
            gst_disp = _format_number_grouped(gst, curr_code)
            if gst_rate_val > 0 and len(name_lines) == 1:
                c.drawRightString(c_gst_r, text_y, f"{gst_disp}")
            else:
                c.drawRightString(c_gst_r, text_y, gst_disp)
            c.drawRightString(c_total_r, text_y, _format_number_grouped(line_total, curr_code))

            h_key = f"{hsn_str} ({gst_rate_val:g}%)" if (hsn_str != "-" and gst_rate_val > 0) else (hsn_str if hsn_str != "-" else "N/A")
            bucket = hsn_summary.setdefault(h_key, {"taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "tax": 0.0})
            bucket["taxable"] += taxable_val
            bucket["tax"] += gst
            i_igst = float(item.get("igst_amount") or 0)
            i_cgst = float(item.get("cgst_amount") or 0)
            i_sgst = float(item.get("sgst_amount") or 0)
            if i_cgst == 0 and i_sgst == 0 and i_igst == 0 and gst > 0:
                if float(data.get("igst_amount") or 0) > 0:
                    i_igst = gst
                else:
                    i_cgst = gst / 2.0
                    i_sgst = gst - i_cgst
            bucket["cgst"] += i_cgst
            bucket["sgst"] += i_sgst
            bucket["igst"] += i_igst

            y -= row_h

        c.setStrokeColor(border_color)
        c.line(margin, y, width - margin, y)
        y -= 12.0

        # Ensure sufficient room for HSN summary + Bank/QR + Totals block without overlapping footer
        min_content_y = 68.0 if getattr(branding, "show_footer", True) else 38.0
        if y - 155.0 < min_content_y:
            c.showPage()
            y = self._draw_continuation_banner(
                c, width, height, margin, primary_color, "TAX INVOICE", doc_no, date_str, cust_name
            )

        section_top_y = y

        # 7A. Left Column: HSN-wise Tax Summary + Wrapped Bank Details & Scannable QR Box
        left_w = printable_w * 0.54
        left_y = section_top_y
        total_tax_sum = float(data.get("cgst_amount") or 0) + float(data.get("sgst_amount") or 0) + float(data.get("igst_amount") or 0)
        if hsn_summary and (total_tax_sum > 0 or any(k != "N/A" for k in hsn_summary)):
            c.setFont(self.bold_font, 8.2)
            c.setFillColor(primary_color)
            c.drawString(margin, left_y, "Tax Summary / HSN Breakdown")
            left_y -= 10.0
            c.setFillColor(box_bg)
            c.setStrokeColor(border_color)
            c.rect(margin, left_y - 14.0, left_w, 14.0, fill=1, stroke=1)
            c.setFillColor(text_dark)
            c.setFont(self.bold_font, 7.2)
            c.drawString(margin + 5.0, left_y - 10.0, "HSN/SAC")
            c.drawRightString(margin + left_w * 0.42, left_y - 10.0, "Taxable")
            c.drawRightString(margin + left_w * 0.61, left_y - 10.0, "CGST")
            c.drawRightString(margin + left_w * 0.81, left_y - 10.0, "SGST/IGST")
            c.drawRightString(margin + left_w - 5.0, left_y - 10.0, "Tax")
            left_y -= 14.0
            c.setFont(self.default_font, 7.2)
            for h_code, vals in list(hsn_summary.items())[:5]:
                c.setStrokeColor(border_color)
                c.rect(margin, left_y - 12.5, left_w, 12.5, fill=0, stroke=1)
                c.setFillColor(text_dark)
                c.drawString(margin + 5.0, left_y - 9.2, str(h_code)[:14])
                c.drawRightString(margin + left_w * 0.42, left_y - 9.2, _format_number_grouped(vals["taxable"], curr_code))
                c.drawRightString(margin + left_w * 0.61, left_y - 9.2, _format_number_grouped(vals["cgst"], curr_code))
                c.drawRightString(margin + left_w * 0.81, left_y - 9.2, _format_number_grouped(vals["sgst"] + vals["igst"], curr_code))
                c.drawRightString(margin + left_w - 5.0, left_y - 9.2, _format_number_grouped(vals["tax"], curr_code))
                left_y -= 12.5
            left_y -= 10.0

        # Bank Details & QR Card (dynamic height, sanitized against dummy/empty account/IFSC values)
        raw_bank_details = str(getattr(branding, "bank_account_details", None) or "").strip()
        raw_upi_val = str(getattr(branding, "upi_id", None) or "").strip()
        sanitized_bank_segs = _sanitize_bank_details_lines(raw_bank_details)
        valid_upi_val = raw_upi_val if _is_valid_upi_id(raw_upi_val) else ""
        qr_enabled = bool(branding and getattr(branding, "show_qr", True) and display_qr)
        if sanitized_bank_segs or valid_upi_val or qr_enabled:
            text_avail_w = left_w - (68.0 if qr_enabled else 16.0)
            bank_lines: list[str] = []
            for seg in sanitized_bank_segs:
                bank_lines.extend(simpleSplit(seg, self.default_font, 7.4, text_avail_w) or [seg])
            if valid_upi_val:
                upi_line = f"UPI ID: {valid_upi_val}"
                bank_lines.extend(simpleSplit(upi_line, self.default_font, 7.4, text_avail_w) or [upi_line])
            has_bank_info = bool(bank_lines)
            if not bank_lines:
                bank_lines = ["Scan QR for verified digital invoice" if not qr_is_payment else "Scan QR to complete UPI payment"]

            card_bh = max(66.0, 24.0 + len(bank_lines) * 9.8 + 8.0)
            c.setFillColor(colors.HexColor("#F8FAFC"))
            c.setStrokeColor(border_color)
            c.roundRect(margin, left_y - card_bh, left_w, card_bh, 3.0, fill=1, stroke=1)
            c.setFillColor(primary_color)
            c.setFont(self.bold_font, 8.0)
            if has_bank_info:
                card_heading = "BANK DETAILS & PAYMENT QR" if qr_is_payment else "BANK DETAILS & VERIFICATION QR"
            else:
                card_heading = "PAYMENT QR" if qr_is_payment else "VERIFICATION QR"
            c.drawString(margin + 8.0, left_y - 12.5, card_heading)
            c.setFillColor(text_dark if has_bank_info else text_muted)
            c.setFont(self.default_font, 7.4)
            by_line = left_y - 24.0
            for bline in bank_lines:
                c.drawString(margin + 8.0, by_line, bline)
                by_line -= 9.8
            if qr_enabled:
                qr_reader = self._make_qr_reader(display_qr, box_size=4)
                if qr_reader is not None:
                    qr_x = margin + left_w - 54.0
                    c.setFillColor(colors.white)
                    c.rect(qr_x - 2.0, left_y - 53.0, 48.0, 48.0, fill=1, stroke=0)
                    c.drawImage(qr_reader, qr_x, left_y - 51.0, width=44.0, height=44.0)
                    c.setFont(self.bold_font, 6.2)
                    c.setFillColor(primary_color)
                    qr_lbl = "Scan to Pay UPI" if qr_is_payment else ("Paid / Verified" if is_paid_doc else "Digital Invoice")
                    c.drawCentredString(qr_x + 22.0, left_y - 60.0, qr_lbl)
            left_y -= (card_bh + 10.0)

        # 7B. Financial Summary Box (Right Aligned, Indian Currency Formatting)
        totals_x = margin + left_w + 16.0
        totals_w = (width - margin) - totals_x
        ry = section_top_y
        val_x_r = width - margin - 6.0

        def _draw_summary_row(label: str, val_amt: float, bold: bool = False, col: colors.Color = text_dark, sign_prefix: str = "") -> None:
            nonlocal ry
            fnt = self.bold_font if bold else self.default_font
            c.setFont(fnt, 8.6)
            c.setFillColor(col)
            c.drawString(totals_x, ry, label)
            self._draw_currency_right(c, val_x_r, ry, val_amt, fnt, 8.6, curr_code, curr_sym, sign_prefix=sign_prefix)
            ry -= 13.5

        subtotal_val = float(data.get("subtotal") if data.get("subtotal") is not None else (data.get("total") or 0))
        _draw_summary_row("Subtotal (Taxable):", subtotal_val, bold=True)

        if data.get("discount_amount"):
            _draw_summary_row("Total Discount:", abs(float(data["discount_amount"])), sign_prefix="-")
        if data.get("cgst_amount"):
            _draw_summary_row("CGST:", float(data["cgst_amount"]))
        if data.get("sgst_amount"):
            _draw_summary_row("SGST:", float(data["sgst_amount"]))
        if data.get("igst_amount"):
            _draw_summary_row("IGST:", float(data["igst_amount"]))
        if data.get("cess_amount"):
            _draw_summary_row("Cess:", float(data["cess_amount"]))
        if data.get("round_off"):
            ro_val = float(data["round_off"])
            _draw_summary_row("Round Off:", abs(ro_val), sign_prefix=("+" if ro_val > 0 else "-"))

        # Grand Total Highlight Box (vertically centered label & right-aligned formatted ₹ amount)
        box_h = 20.0
        c.setFillColor(primary_color)
        c.roundRect(totals_x - 5.0, ry - 15.0, totals_w + 5.0, box_h, 2.5, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont(self.bold_font, 9.6)
        c.drawString(totals_x, ry - 8.5, "Grand Total:")
        self._draw_currency_right(c, val_x_r, ry - 8.5, grand_total, self.bold_font, 9.6, curr_code, curr_sym)
        ry -= 26.0

        paid_amt = data.get("paid_amount")
        balance_due = data.get("balance_due")
        if paid_amt is not None and (not is_paid_doc or (balance_due is not None and float(balance_due) > 0.005)):
            _draw_summary_row("Paid Amount:", float(paid_amt))
        if balance_due is not None and float(balance_due) > 0.005:
            _draw_summary_row("Balance Due:", float(balance_due), bold=True, col=colors.HexColor("#991B1B"))

        y = min(left_y, ry) - 2.0

        # 8. Amount in Words (wrapped dynamically without truncation)
        c.setFillColor(text_dark)
        words = amount_to_indian_words(Decimal(str(grand_total)))
        c.setFont(self.bold_font, 8.3)
        c.drawString(margin, y, "Amount in Words:")
        w_font = self._get_font(words, False)
        words_max_w = (width - margin) - (margin + 88.0)
        words_lines = simpleSplit(words, w_font, 8.3, max(120.0, words_max_w)) or [words]
        c.setFont(w_font, 8.3)
        for wl in words_lines:
            c.drawString(margin + 88.0, y, wl)
            y -= 11.5
        y -= 3.0

        # 9. Payment Details (wrapped cleanly, preserving readable amount tokens)
        if branding.show_payment_details:
            payments = data.get("payments", [])
            if payments:
                c.setFont(self.bold_font, 8.3)
                c.setFillColor(text_dark)
                c.drawString(margin, y, "Payment Details:")
                pay_strs = []
                for p in payments:
                    method = str(p.get("method") or p.get("payment_mode") or "Payment").upper()
                    amt = float(p.get("amount", 0))
                    amt_fmt = _format_number_grouped(amt, curr_code)
                    ref = f" (Ref: {p['transaction_id']})" if p.get("transaction_id") else ""
                    pay_strs.append(f"{method}: {amt_fmt}{ref}")
                pay_joined = " | ".join(pay_strs)
                pay_max_w = (width - margin) - (margin + 82.0)
                pay_lines = simpleSplit(pay_joined, self.default_font, 8.2, max(120.0, pay_max_w)) or [pay_joined]
                c.setFont(self.default_font, 8.2)
                for pl in pay_lines:
                    c.drawString(margin + 82.0, y, pl)
                    y -= 11.5
                y -= 3.0

        # 10. Two-Column Terms & Centered Authorized Signature Section (final page only)
        self._draw_signature_and_terms_section(
            c=c,
            y=y,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            theme_color=primary_color,
            border_color=border_color,
            text_dark=text_dark,
            text_muted=text_muted,
            data=data,
            is_bill=False,
        )

    def _draw_bill_receipt(self, c: canvas.Canvas, data: Dict[str, Any], branding: BrandingContext):
        """Draws a compact retail POS Bill / Receipt with unified header, Indian formatting, and multi-page support."""
        width, height = A4
        margin = 36.0
        printable_w = width - 2.0 * margin

        primary_green = self._resolve_contrast_theme_color(getattr(branding, "secondary_color", None), "#1B5E20")
        accent_green = colors.HexColor("#2E7D32")
        fill_light_green = colors.HexColor("#E8F5E9")
        border_green = colors.HexColor("#A5D6A7")
        text_dark = colors.HexColor("#1E293B")
        text_muted = colors.HexColor("#64748B")

        curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"

        invoice_num = data.get("invoice_number", "")
        doc_no = format_document_number(invoice_num, branding.bill_prefix, "bill")
        created_at_val = data.get("created_at")
        date_str = _format_doc_datetime(created_at_val, branding, include_time=True)
        data["_cont_doc_no"] = doc_no
        data["_cont_date_str"] = date_str
        customer = data.get("customer") or {}
        cust_name = str(customer.get("name") or "Walk-in Customer").strip() or "Walk-in Customer"
        cust_phone = str(customer.get("phone") or "").strip()
        cashier_name = str(data.get("cashier") or "").strip()
        show_cashier = bool(getattr(branding, "show_cashier_name", True))
        payment_status = str(data.get("payment_status", "PAID")).upper()
        tax_total_check = float(data.get("cgst_amount", 0) or 0) + float(data.get("sgst_amount", 0) or 0) + float(data.get("igst_amount", 0) or 0)
        is_non_gst = not (getattr(branding, "show_gstin", True) and getattr(branding, "gstin", "")) and tax_total_check == 0.0
        bill_subtitle = "Bill of Supply / Retail Copy" if is_non_gst else "Point of Sale Retail Receipt"

        meta_rows = [("Bill No", doc_no), ("Date", date_str)]
        if show_cashier and cashier_name:
            meta_rows.append(("Cashier", cashier_name[:22]))
        elif getattr(branding, "branch_name", ""):
            meta_rows.append(("Branch", str(branding.branch_name)[:22]))
        else:
            meta_rows.append(("Customer", cust_name[:22]))

        raw_qr = str(data.get("qr_data") or "").strip()
        is_paid_doc = payment_status in ("PAID", "SETTLED", "COMPLETED")
        is_upi_qr = raw_qr.lower().startswith("upi://")
        valid_upi_qr = is_upi_qr and _validate_upi_qr_payload(raw_qr, expected_currency=curr_code)
        grand_total = float(data.get("total_amount") if data.get("total_amount") is not None else (data.get("total") or 0))
        if is_upi_qr and (is_paid_doc or not valid_upi_qr):
            display_qr = f"BILL:{doc_no}|STATUS:{payment_status}|TOTAL:{grand_total:.2f}" if is_paid_doc else None
            qr_is_payment = False
        else:
            display_qr = raw_qr or None
            qr_is_payment = bool(valid_upi_qr and not is_paid_doc)

        y = self._draw_transactional_header_and_banner(
            c=c,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            primary_color=primary_green,
            doc_title="RETAIL BILL / RECEIPT",
            doc_subtitle=bill_subtitle,
            meta_rows=meta_rows,
            status_text=payment_status,
            qr_data=display_qr,
        )

        # 3B. Compact Customer & Payment Bar (dynamic wrapping if long)
        payments = data.get("payments", [])
        pm_summary = ", ".join(
            sorted({str(p.get("method") or p.get("payment_mode") or "CASH").upper() for p in payments})
        ) if payments else payment_status
        bar_parts = [f"Customer: {cust_name}"]
        if cust_phone:
            bar_parts.append(f"Mobile: {cust_phone}")
        bar_parts.append(f"Payment: {pm_summary}")
        bar_text = "   |   ".join(bar_parts)
        bar_font = self._get_font(bar_text, False)
        bar_lines = (simpleSplit(bar_text, bar_font, 8.2, printable_w - 16.0) or [bar_text])[:2]
        bar_h = max(20.0, len(bar_lines) * 10.5 + 8.0)

        c.setFillColor(fill_light_green)
        c.setStrokeColor(border_green)
        c.setLineWidth(0.75)
        c.roundRect(margin, y - bar_h, printable_w, bar_h, 3.0, fill=1, stroke=1)
        c.setFillColor(text_dark)
        c.setFont(bar_font, 8.2)
        for bi, bln in enumerate(bar_lines):
            c.drawString(margin + 8.0, y - 13.0 - (bi * 10.5), bln)
        y -= (bar_h + 9.0)

        # 4. Compact Item Table Header
        # Total width = 523.27: S.No.(28) + Item Name(215) + Qty(40) + MRP(58) + Rate(58) + Disc(54) + Total(70.27)
        b_sno = margin + 14.0
        b_name = margin + 30.0
        b_name_w = 208.0
        b_qty = margin + 263.0
        b_mrp_r = margin + 338.0
        b_rate_r = margin + 396.0
        b_disc_r = margin + 450.0
        b_total_r = width - margin - 5.0

        def _draw_bill_table_header(curr_y: float) -> float:
            c.setFillColor(accent_green)
            c.rect(margin, curr_y - 18.0, printable_w, 18.0, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(self.bold_font, 8.1)
            c.drawCentredString(b_sno, curr_y - 12.2, "S.No.")
            c.drawString(b_name, curr_y - 12.2, "Item Name")
            c.drawCentredString(b_qty, curr_y - 12.2, "Qty")
            c.drawRightString(b_mrp_r, curr_y - 12.2, "MRP")
            c.drawRightString(b_rate_r, curr_y - 12.2, "Rate")
            c.drawRightString(b_disc_r, curr_y - 12.2, "Disc")
            c.drawRightString(b_total_r, curr_y - 12.2, f"Total ({curr_code})")
            return curr_y - 20.0

        y = _draw_bill_table_header(y)

        # 5. Items Table Rows (wrapped long item names, consistent numeric alignment)
        min_table_y = 76.0 if getattr(branding, "show_footer", True) else 44.0
        items = data.get("items", [])
        item_savings_sum = 0.0
        for idx, item in enumerate(items, start=1):
            p_name = str(item.get("product_name") or item.get("description") or "Item").strip()
            bill_item_font = self._get_font(p_name, False)
            name_lines = (simpleSplit(p_name, bill_item_font, 8.3, b_name_w) or [p_name])[:4]
            row_h = max(16.0, len(name_lines) * 10.5 + 6.0)

            if y - row_h < min_table_y:
                c.showPage()
                y = self._draw_continuation_banner(
                    c, width, height, margin, primary_green, "RETAIL BILL / RECEIPT", doc_no, date_str, cust_name
                )
                y = _draw_bill_table_header(y)

            if idx % 2 == 0:
                c.setFillColor(colors.HexColor("#F9FBF9"))
                c.rect(margin, y - row_h, printable_w, row_h, fill=1, stroke=0)

            text_y = y - 11.0
            c.setFillColor(text_dark)
            c.setFont(self.default_font, 8.1)
            c.drawCentredString(b_sno, text_y, str(idx))

            c.setFont(bill_item_font, 8.3)
            for l_i, n_ln in enumerate(name_lines):
                c.drawString(b_name, text_y - (l_i * 10.3), n_ln)

            qty_val = float(item.get("quantity") or 1)
            unit_price = float(item.get("unit_price") or item.get("rate") or item.get("amount") or 0)
            mrp_val = float(item.get("mrp") or unit_price)
            if mrp_val < unit_price:
                mrp_val = unit_price
            disc = float(item.get("discount_amount") or item.get("discount") or 0)
            line_total = float(item.get("total_amount") or item.get("total") or 0)
            item_savings_sum += max(0.0, (mrp_val - unit_price) * qty_val)

            c.setFont(self.default_font, 8.2)
            c.drawCentredString(b_qty, text_y, f"{qty_val:g}")
            c.drawRightString(b_mrp_r, text_y, _format_number_grouped(mrp_val, curr_code))
            c.drawRightString(b_rate_r, text_y, _format_number_grouped(unit_price, curr_code))
            c.drawRightString(b_disc_r, text_y, _format_number_grouped(disc, curr_code))
            c.drawRightString(b_total_r, text_y, _format_number_grouped(line_total, curr_code))

            y -= row_h

        c.setStrokeColor(border_green)
        c.line(margin, y, width - margin, y)
        y -= 14.0

        min_content_y = 68.0 if getattr(branding, "show_footer", True) else 38.0
        if y - 105.0 < min_content_y:
            c.showPage()
            y = self._draw_continuation_banner(
                c, width, height, margin, primary_green, "RETAIL BILL / RECEIPT", doc_no, date_str, cust_name
            )

        bottom_y = y

        # 6A. Bottom Left: Scannable QR Code with distinct Payment vs Verification messaging
        left_cur_y = bottom_y
        qr_enabled = bool(branding and getattr(branding, "show_qr", True) and display_qr)
        if qr_enabled:
            qr_reader = self._make_qr_reader(display_qr, box_size=4)
            if qr_reader is not None:
                c.setFillColor(colors.white)
                c.rect(margin - 2.0, left_cur_y - 56.0, 58.0, 58.0, fill=1, stroke=0)
                c.drawImage(qr_reader, margin, left_cur_y - 54.0, width=54.0, height=54.0)
                c.setFont(self.bold_font, 7.6)
                c.setFillColor(primary_green)
                if qr_is_payment:
                    qr_cap = "Scan to Pay via UPI"
                    qr_sub = "Quick UPI checkout"
                elif is_paid_doc:
                    qr_cap = "Paid Receipt / Verified"
                    qr_sub = "Digital bill & verification"
                else:
                    qr_cap = "Scan for Digital Bill"
                    qr_sub = "Instant verification & digital copy"
                c.drawString(margin + 64.0, left_cur_y - 22.0, qr_cap)
                c.setFont(self.default_font, 7.1)
                c.setFillColor(text_muted)
                c.drawString(margin + 64.0, left_cur_y - 34.0, qr_sub)
                left_cur_y -= 62.0

        # 6B. Bottom Right: Prominent Totals Summary Card with Indian Currency Formatting
        totals_x = margin + printable_w * 0.56
        totals_w = (width - margin) - totals_x
        ry = bottom_y
        val_x_r = width - margin - 6.0

        def _draw_bill_sum_row(label: str, val_amt: float, bold: bool = False, col: colors.Color = text_dark, sign_prefix: str = "") -> None:
            nonlocal ry
            fnt = self.bold_font if bold else self.default_font
            c.setFont(fnt, 8.6)
            c.setFillColor(col)
            c.drawString(totals_x, ry, label)
            self._draw_currency_right(c, val_x_r, ry, val_amt, fnt, 8.6, curr_code, curr_sym, sign_prefix=sign_prefix)
            ry -= 13.5

        subtotal_val = float(data.get("subtotal") if data.get("subtotal") is not None else (data.get("total") or 0))
        _draw_bill_sum_row("Subtotal:", subtotal_val, bold=True)

        bill_disc = float(data.get("discount_amount") or 0)
        if bill_disc > 0:
            _draw_bill_sum_row("Discount:", bill_disc, bold=False, col=accent_green, sign_prefix="-")
        if item_savings_sum > 0:
            _draw_bill_sum_row("You Saved (MRP):", item_savings_sum, bold=True, col=accent_green)

        tax_sum = tax_total_check
        if tax_sum > 0:
            _draw_bill_sum_row("Taxes (GST):", tax_sum)
        elif is_non_gst:
            c.setFillColor(text_muted)
            c.setFont(self.default_font, 8.0)
            c.drawString(totals_x, ry, "Tax:")
            c.drawRightString(val_x_r, ry, "Composition / Non-GST")
            ry -= 13.5

        # Total Amount Highlight Box (vertically centered)
        c.setFillColor(fill_light_green)
        c.setStrokeColor(accent_green)
        c.setLineWidth(1.0)
        c.roundRect(totals_x - 5.0, ry - 16.0, totals_w + 5.0, 21.0, 2.5, fill=1, stroke=1)
        c.setFillColor(primary_green)
        c.setFont(self.bold_font, 10.2)
        c.drawString(totals_x, ry - 9.0, "TOTAL AMOUNT:")
        self._draw_currency_right(c, val_x_r, ry - 9.0, grand_total, self.bold_font, 10.2, curr_code, curr_sym)
        ry -= 26.0

        paid_amt = data.get("paid_amount")
        balance_due = data.get("balance_due")
        if paid_amt is not None and (not is_paid_doc or (balance_due is not None and float(balance_due) > 0.005)):
            _draw_bill_sum_row("Paid Amount:", float(paid_amt))
        if balance_due is not None and float(balance_due) > 0.005:
            _draw_bill_sum_row("Balance Due:", float(balance_due), bold=True, col=colors.HexColor("#991B1B"))

        if branding.show_payment_details and payments:
            pay_strs = []
            for p in payments:
                method = str(p.get("method") or p.get("payment_mode") or "Payment").upper()
                amt = float(p.get("amount", 0))
                pay_strs.append(f"{method}: {_format_number_grouped(amt, curr_code)}")
            c.setFont(self.default_font, 7.8)
            c.setFillColor(text_dark)
            c.drawString(totals_x, ry, "Payment Split:")
            split_max_w = val_x_r - (totals_x + 62.0)
            c.drawRightString(val_x_r, ry, self._fit_text_width(c, " | ".join(pay_strs), self.default_font, 7.8, max(60.0, split_max_w)))
            ry -= 14.0

        summary_bottom_y = min(left_cur_y, ry) - 6.0

        # 7. Two-Column Terms & Centered Authorized Signature Section (final page only)
        self._draw_signature_and_terms_section(
            c=c,
            y=summary_bottom_y,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            theme_color=primary_green,
            border_color=border_green,
            text_dark=text_dark,
            text_muted=text_muted,
            data=data,
            is_bill=True,
        )

    def _build_chart_flowable(
        self,
        chart_cfg: Optional[Dict[str, Any]],
        width: float,
        unicode_font: str,
        is_currency: bool = False,
    ) -> Optional[Flowable]:
        if not chart_cfg:
            return None
        labels = list(chart_cfg.get("labels") or [])
        values = [float(v or 0) for v in (chart_cfg.get("values") or [])]
        if not labels or not values:
            return None
        ctype = str(chart_cfg.get("type") or "bar").lower()
        title = str(chart_cfg.get("title") or "Summary")
        if ctype == "donut":
            return _DonutChartCard(
                title=title,
                labels=labels,
                values=values,
                center_label=str(chart_cfg.get("center_label") or "Total"),
                width=width,
                height=114.0,
                unicode_font=unicode_font,
            )
        curr_hint = is_currency or any(
            kw in title.lower()
            for kw in ("value", "sales", "revenue", "profit", "cost", "tax", "amount", "spend", "cash", "credit", "debit", "balance")
        )
        return _BarChartCard(
            title=title,
            labels=labels,
            values=values,
            is_currency=curr_hint,
            width=width,
            height=114.0,
            unicode_font=unicode_font,
        )

    @staticmethod
    def _compute_col_widths(headers: list[str], printable_width: float, is_indexed: bool) -> list[float]:
        """Compute proportional, overflow-safe column widths summing exactly to printable_width."""
        num_cols = len(headers)
        if num_cols <= 0:
            return []
        if num_cols == 1:
            return [printable_width]
        if num_cols == 2:
            w0 = round(printable_width * 0.58, 2)
            return [w0, round(printable_width - w0, 2)]
        if is_indexed:
            idx_w = 24.0
            rem = printable_width - idx_w
            weights = []
            for h in headers[1:]:
                hl = str(h).lower()
                if any(k in hl for k in ("name", "product", "item", "customer", "description", "store", "notes")):
                    weights.append(2.1)
                elif any(k in hl for k in ("email", "address", "category")):
                    weights.append(1.5)
                elif any(k in hl for k in ("status",)):
                    weights.append(1.15)
                else:
                    weights.append(1.0)
            tot_w = sum(weights) or 1.0
            cols = [idx_w] + [round(rem * (w / tot_w), 2) for w in weights]
            cols[-1] = round(cols[-1] + (printable_width - sum(cols)), 2)
            return cols
        weights = []
        for hi, h in enumerate(headers):
            hl = str(h).lower()
            if hi == 0 and num_cols >= 3 and any(k in hl for k in ("id", "#")):
                weights.append(0.55)
            elif any(k in hl for k in ("name", "product", "item", "customer", "description", "metric", "component", "notes")):
                weights.append(1.85)
            elif any(k in hl for k in ("email", "address", "date", "reference")):
                weights.append(1.35)
            elif "status" in hl:
                weights.append(1.15)
            else:
                weights.append(1.0)
        tot_w = sum(weights) or 1.0
        cols = [round(printable_width * (w / tot_w), 2) for w in weights]
        cols[-1] = round(cols[-1] + (printable_width - sum(cols)), 2)
        return cols

    def _build_navy_data_table(
        self,
        title: str,
        headers: list[str],
        rows: list[list[Any]],
        theme: ExportTheme,
        normal: ParagraphStyle,
        unicode_font: str,
        printable_width: float,
        total_row: Optional[list[Any]] = None,
        empty_message: str = "No records found for this period.",
        highlight_last_row: bool = False,
        accent_color: Optional[colors.Color] = None,
    ) -> list[Flowable]:
        """Build a section heading + themed data table with automatic Status pills and clean empty-state span."""
        out: list[Flowable] = []
        if not headers:
            return out

        hdr_accent = accent_color or theme.primary_color
        # Clean section title bar with icon accent
        sec_icon = Drawing(14, 14)
        sec_icon.add(Rect(1, 2, 12, 3, rx=1, ry=1, fillColor=hdr_accent, strokeColor=None))
        sec_icon.add(Rect(1, 6.5, 12, 3, rx=1, ry=1, fillColor=theme.secondary_color, strokeColor=None))
        sec_icon.add(Rect(1, 11, 12, 2.5, rx=1, ry=1, fillColor=colors.HexColor("#F59E0B"), strokeColor=None))
        t_font = _pick_report_font(title, bold=True, unicode_font=unicode_font)
        sec_p = Paragraph(
            f"<font size='9.5' color='#0F172A' name='{t_font}'><b>{_xml_escape(title)}</b></font>",
            normal,
        )
        sec_hdr = PlatyTable([[sec_icon, sec_p]], colWidths=[18.0, printable_width - 18.0])
        sec_hdr.setStyle(PlatyTableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]))
        sec_hdr.keepWithNext = True
        out.append(sec_hdr)

        if not rows and empty_message and "exception" in title.lower():
            is_missing_records = "no inventory records" in empty_message.lower() or "no records" in empty_message.lower()
            empty_draw = Drawing(16, 16)
            if is_missing_records:
                empty_draw.add(Circle(8, 8, 7, fillColor=colors.HexColor("#E2E8F0"), strokeColor=colors.HexColor("#94A3B8"), strokeWidth=0.75))
                empty_draw.add(Rect(7.3, 4.2, 1.4, 5.2, fillColor=colors.HexColor("#475569"), strokeColor=None))
                empty_draw.add(Circle(8, 11.4, 0.9, fillColor=colors.HexColor("#475569"), strokeColor=None))
                txt_hex, bg_hex, box_hex = "#475569", "#F8FAFC", "#CBD5E1"
            else:
                empty_draw.add(Circle(8, 8, 7, fillColor=colors.HexColor("#16A34A"), strokeColor=None))
                empty_draw.add(Line(5, 8, 7.5, 5.5, strokeColor=colors.white, strokeWidth=1.5))
                empty_draw.add(Line(7.5, 5.5, 11.5, 11, strokeColor=colors.white, strokeWidth=1.5))
                txt_hex, bg_hex, box_hex = "#166534", "#F0FDF4", "#BBF7D0"
            empty_inner = PlatyTable(
                [[empty_draw, Paragraph(f"<font size='8' color='{txt_hex}'><b>{_xml_escape(empty_message)}</b></font>", normal)]],
                colWidths=[24, printable_width - 36],
            )
            empty_box = PlatyTable([[empty_inner]], colWidths=[printable_width])
            empty_box.setStyle(PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(bg_hex)),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor(box_hex)),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            out.append(empty_box)
            return out

        first_h = str(headers[0]).strip().lower()
        is_indexed = first_h in ("#", "no", "no.", "sr", "sr.", "sr no", "sr. no.", "index", "sl", "sl.")
        col_ws = self._compute_col_widths(headers, printable_width, is_indexed)
        num_cols = len(headers)

        status_col_indices = {
            hi for hi, h in enumerate(headers)
            if any(k in str(h).lower() for k in ("status", "state", "tier"))
        }
        center_count_indices = {
            hi for hi, h in enumerate(headers)
            if str(h).strip().lower() in ("transaction count", "transactions", "orders", "invoice count", "invoices", "#")
        }

        h_cells = []
        for hi, h in enumerate(headers):
            hl = str(h).lower()
            is_num_h = any(k in hl for k in ("amount", "value", "tax", "price", "total", "sales", "spend", "revenue", "cost", "profit", "margin", "qty", "quantity", "stock", "deficit", "level", "points", "share", "rate", "slab", "collected", "percentage", "aov", "units", "ltv", "avg"))
            align = "center" if (hi in status_col_indices or hi in center_count_indices or (hi == 0 and is_indexed)) else ("right" if (num_cols == 2 and hi == 1) or (is_num_h and hi > 0) else "left")
            hf = _pick_report_font(h, bold=True, unicode_font=unicode_font)
            h_cells.append(Paragraph(f"<para align='{align}'><font size='8.0' color='#FFFFFF' name='{hf}'><b>{_xml_escape(h)}</b></font></para>", normal))
        t_data: list[list[Any]] = [h_cells]

        if rows:
            n_rows = len(rows)
            for r_idx, r in enumerate(rows):
                is_hi_row = bool(highlight_last_row and r_idx == n_rows - 1 and not total_row)
                row_cells: list[Any] = []
                for ci in range(num_cols):
                    val = r[ci] if ci < len(r) else ""
                    val_s = str(val if val is not None else "")
                    if ci in status_col_indices and _resolve_status_pill_colors(val_s):
                        pill_w = max(44.0, min(col_ws[ci] - 8.0, 74.0))
                        row_cells.append(_StatusPillFlowable(val_s, width=pill_w, height=13.5, unicode_font=unicode_font))
                    else:
                        if isinstance(val, (int, float, Decimal)):
                            disp = f"{float(val):,.2f}" if isinstance(val, (float, Decimal)) else f"{val:,}"
                            is_num = True
                        else:
                            disp = val_s
                            clean_num = disp.replace("₹", "").replace("$", "").replace("€", "").replace("£", "").replace("%", "").replace(",", "").replace("-", "").replace(".", "", 1).strip()
                            is_num = any(sym in disp for sym in ("₹", "$", "€", "£", "%")) or (clean_num.isdigit() and ci > 0)
                        align = "center" if (ci in status_col_indices or ci in center_count_indices or (ci == 0 and is_indexed)) else ("right" if (num_cols == 2 and ci == 1) or (is_num and ci > 0) else "left")
                        vf = _pick_report_font(disp, bold=is_hi_row, unicode_font=unicode_font)
                        txt_col = "#FFFFFF" if is_hi_row else "#1E293B"
                        disp_xml = f"<b>{_xml_escape(disp)}</b>" if is_hi_row else _xml_escape(disp)
                        row_cells.append(Paragraph(f"<para align='{align}'><font size='8.1' color='{txt_col}' name='{vf}'>{disp_xml}</font></para>", normal))
                t_data.append(row_cells)

            if total_row:
                t_row = list(total_row)
                if col_ws[0] < 35 and len(t_row) > 1 and t_row[0] == "Total" and t_row[1] == "":
                    t_row[0], t_row[1] = "", "Total"
                tot_cells: list[Any] = []
                for ci in range(num_cols):
                    val = t_row[ci] if ci < len(t_row) else ""
                    val_s = str(val if val is not None else "")
                    align = "center" if (ci in center_count_indices or (ci == 0 and is_indexed)) else ("right" if (num_cols == 2 and ci == 1) or ci >= 2 else "left")
                    tf = _pick_report_font(val_s, bold=True, unicode_font=unicode_font)
                    tot_cells.append(Paragraph(f"<para align='{align}'><font size='8.0' color='#0F172A' name='{tf}'><b>{_xml_escape(val_s)}</b></font></para>", normal))
                t_data.append(tot_cells)
        else:
            ef = _pick_report_font(empty_message, bold=False, unicode_font=unicode_font)
            empty_cells = [Paragraph(f"<para align='center'><font size='7.6' color='#64748B' name='{ef}'>{_xml_escape(empty_message)}</font></para>", normal)]
            for _ in range(1, num_cols):
                empty_cells.append(Paragraph("", normal))
            t_data.append(empty_cells)

        navy_bg = accent_color or (colors.HexColor("#172554") if theme.name == "Cobalt Blue" else theme.secondary_color)
        tbl = PlatyTable(t_data, colWidths=col_ws, repeatRows=1)
        t_styles = [
            ("BACKGROUND", (0, 0), (-1, 0), navy_bg),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, 0), 3.6),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 3.6),
            ("TOPPADDING", (0, 1), (-1, -1), 2.4),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 2.4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ]
        if not rows:
            if num_cols > 1:
                t_styles.append(("SPAN", (0, 1), (-1, 1)))
            t_styles.append(("BACKGROUND", (0, 1), (-1, 1), colors.HexColor("#F8FAFC")))
            t_styles.append(("TOPPADDING", (0, 1), (-1, 1), 8.0))
            t_styles.append(("BOTTOMPADDING", (0, 1), (-1, 1), 8.0))
        else:
            last_zebra_row = -2 if (total_row or highlight_last_row) else -1
            t_styles.append(("ROWBACKGROUNDS", (0, 1), (-1, last_zebra_row), [colors.white, colors.HexColor("#F8FAFC")]))
            if total_row:
                t_styles.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EFF6FF") if theme.name == "Cobalt Blue" else theme.bg_light_color))
            elif highlight_last_row:
                t_styles.append(("BACKGROUND", (0, -1), (-1, -1), navy_bg))
        tbl.setStyle(PlatyTableStyle(t_styles))
        out.append(tbl)
        return out

    def _render_reference_matched_pdf(self, p: Any) -> bytes:
        """
        Renders the unified reference-matched PDF report layout:
        1. Left-aligned logo + branding | Vertical divider | Contact details + Top-right diagonal accent
        2. Dark navy hero banner (title + subtitle) + Right white metadata card
        3. Soft blue Store & Report Period strip
        4. Pastel KPI summary cards row (up to 4 cards)
        5. Side-by-side Vector Donut & Bar charts row (when chart data is available)
        6. Amber NOTES & METHODOLOGY card
        7. Navy-headered Summary, Detail, and Exception tables with rounded status pills
        8. Optional Valuation Summary + Sky-blue Key Takeaways card + Running footer
        """
        buffer = io.BytesIO()
        page_w, page_h = A4
        left_margin = 34.0
        right_margin = 34.0
        top_margin = 20.0
        bottom_margin = 34.0
        content_width = round(page_w - left_margin - right_margin, 2)
        printable_width = content_width

        frame = Frame(
            left_margin,
            bottom_margin,
            content_width,
            page_h - top_margin - bottom_margin,
            id="report_frame",
            leftPadding=0,
            rightPadding=0,
            topPadding=0,
            bottomPadding=0,
        )
        doc = BaseDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=left_margin,
            rightMargin=right_margin,
            topMargin=top_margin,
            bottomMargin=bottom_margin,
        )
        doc.addPageTemplates([PageTemplate(id="report_page", frames=[frame])])

        unicode_font = self._ensure_report_unicode_font()
        styles = getSampleStyleSheet()
        normal = styles["Normal"]
        normal.fontName = unicode_font

        elements: list[Flowable] = []
        theme = get_theme_for_report(getattr(p, "report_type", None) or getattr(p, "title", None))
        brand_accent = self._resolve_contrast_theme_color(
            getattr(p.branding, "primary_color", None),
            theme.primary_hex,
        )

        # 1. BRANDED HEADER WITH TOP-RIGHT DIAGONAL ACCENT
        logo_url = getattr(p.branding, "logo_url", None)
        logo_path = self._validate_logo_path(logo_url)
        elements.append(
            BrandedReportHeader(
                branding=p.branding,
                theme=theme,
                width=content_width,
                logo_path=logo_path,
                unicode_font=unicode_font,
                right_margin=right_margin,
                top_margin=top_margin,
            )
        )
        elements.append(Spacer(1, 4))

        # 2. HERO BANNER + RIGHT METADATA CARD
        elements.append(
            _ReportHeroBanner(
                title=str(getattr(p, "title", "REPORT")),
                subtitle=str(getattr(p, "subtitle", "") or ""),
                theme=theme,
                generated_on=str(getattr(p, "generated_on", "")),
                generated_by=str(getattr(p, "generated_by", "")),
                currency=str(getattr(p, "currency", "INR (₹)")),
                width=content_width,
                unicode_font=unicode_font,
            )
        )
        elements.append(Spacer(1, 4))

        # 3. STORE & PERIOD STRIP
        elements.append(
            _StorePeriodStrip(
                store_info=str(getattr(p, "store_info", "All Stores")),
                period_str=str(getattr(p, "period_str", "All Time")),
                theme=theme,
                width=content_width,
                unicode_font=unicode_font,
                period_label=str(getattr(p, "period_label", "Report Period :") or "Report Period :"),
            )
        )
        elements.append(Spacer(1, 6))

        # 4. UNIFIED-THEME EQUAL-HEIGHT KPI CARDS ROW
        kpi_cards = list(getattr(p, "kpi_cards", None) or [])[:4]
        if kpi_cards:
            n_cards = len(kpi_cards)
            gap = 8.0
            card_w = round((content_width - gap * (n_cards - 1)) / n_cards, 2)
            last_card_w = round(content_width - (card_w * (n_cards - 1)) - gap * (n_cards - 1), 2)
            default_shapes = ["box", "currency", "chart", "layers"]

            card_boxes = []
            for idx, card in enumerate(kpi_cards):
                this_card_w = last_card_w if idx == (n_cards - 1) else card_w
                lbl = str(card.get("label", "METRIC"))
                val = str(card.get("value", ""))

                d = Drawing(22, 22)
                icon_col = brand_accent
                shape = card.get("icon") or default_shapes[idx % 4]
                if shape == "alert":
                    d.add(Polygon([11, 20, 2, 3, 20, 3], fillColor=icon_col, strokeColor=None))
                    d.add(Rect(10.1, 8.0, 1.8, 6.5, fillColor=colors.white, strokeColor=None))
                    d.add(Circle(11, 5.4, 1.0, fillColor=colors.white, strokeColor=None))
                elif shape in ("cart", "reorder"):
                    d.add(Polygon([3, 17, 6, 17, 8, 8, 18, 8, 20, 15, 7, 15], fillColor=None, strokeColor=icon_col, strokeWidth=1.6))
                    d.add(Circle(9.5, 5.2, 1.6, fillColor=icon_col, strokeColor=None))
                    d.add(Circle(16.5, 5.2, 1.6, fillColor=icon_col, strokeColor=None))
                elif shape in ("box", "orders"):
                    d.add(Rect(2.5, 2.5, 17, 17, rx=3, ry=3, fillColor=icon_col, strokeColor=None))
                    d.add(Line(2.5, 11, 19.5, 11, strokeColor=colors.white, strokeWidth=1.0))
                    d.add(Line(11, 2.5, 11, 19.5, strokeColor=colors.white, strokeWidth=1.0))
                elif shape in ("stack", "units", "layers"):
                    d.add(Polygon([11, 19.5, 3.5, 15.5, 11, 11.5, 18.5, 15.5], fillColor=icon_col, strokeColor=colors.white, strokeWidth=0.6))
                    d.add(Polygon([3.5, 15.5, 3.5, 7.0, 11, 3, 11, 11.5], fillColor=icon_col, strokeColor=colors.white, strokeWidth=0.6))
                    d.add(Polygon([18.5, 15.5, 18.5, 7.0, 11, 3, 11, 11.5], fillColor=icon_col, strokeColor=colors.white, strokeWidth=0.6))
                elif shape in ("coin", "currency", "cost"):
                    d.add(Circle(11, 11, 8.5, fillColor=icon_col, strokeColor=None))
                    d.add(Circle(11, 11, 5.5, fillColor=None, strokeColor=colors.white, strokeWidth=0.9))
                else:
                    d.add(Rect(3.5, 3.5, 3.8, 7.5, rx=0.8, ry=0.8, fillColor=icon_col, strokeColor=None))
                    d.add(Rect(9.2, 3.5, 3.8, 11.0, rx=0.8, ry=0.8, fillColor=icon_col, strokeColor=None))
                    d.add(Rect(14.8, 3.5, 3.8, 14.5, rx=0.8, ry=0.8, fillColor=icon_col, strokeColor=None))

                lbl_font = _pick_report_font(lbl, bold=True, unicode_font=unicode_font)
                val_font = _pick_report_font(val, bold=True, unicode_font=unicode_font)
                max_val_w = max(40.0, this_card_w - 38.0)
                val_sz = 11.8
                bold_val_font = val_font if val_font != "Helvetica" else "Helvetica-Bold"
                while val_sz > 7.0 and pdfmetrics.stringWidth(val, bold_val_font, val_sz) > max_val_w:
                    val_sz -= 0.4
                text_content = (
                    f"<para align='left'>"
                    f"<font size='6.4' color='#475569' name='{lbl_font}'><b>{_xml_escape(lbl)}</b></font><br/>"
                    f"<font size='{val_sz:.1f}' color='#0F172A' name='{val_font}'><b>{_xml_escape(val)}</b></font>"
                    f"</para>"
                )
                inner_t = PlatyTable([[d, Paragraph(text_content, normal)]], colWidths=[24, max(40.0, this_card_w - 36)])
                inner_t.setStyle(PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]))

                card_box = PlatyTable([[inner_t]], colWidths=[this_card_w], rowHeights=[38.0])
                card_box.setStyle(PlatyTableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                    ("LINEABOVE", (0, 0), (-1, 0), 2.0, brand_accent),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 7),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]))
                card_boxes.append((card_box, this_card_w))

            kpi_row, kpi_widths = [], []
            for i, (cbox, cw) in enumerate(card_boxes):
                kpi_row.append(cbox)
                kpi_widths.append(cw)
                if i < len(card_boxes) - 1:
                    kpi_row.append("")
                    kpi_widths.append(gap)

            kpi_table = PlatyTable([kpi_row], colWidths=kpi_widths)
            kpi_table.setStyle(PlatyTableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]))
            elements.append(kpi_table)
            elements.append(Spacer(1, 5))

        # 5. REVENUE OVERVIEW / CHARTS OR COMPACT EMPTY STATE (hide empty zero charts completely)
        primary_chart_cfg = getattr(p, "chart_data", None)
        secondary_chart_cfg = getattr(p, "secondary_chart_data", None)

        def _chart_has_data(cfg: Optional[Dict[str, Any]]) -> bool:
            if not cfg or not cfg.get("labels") or not cfg.get("values"):
                return False
            ctype = str(cfg.get("type") or "bar").lower()
            vals_list = [float(v or 0) for v in cfg["values"]]
            if ctype == "donut":
                return any(v > 0 for v in vals_list)
            return any(v != 0 for v in vals_list)

        has_c1 = _chart_has_data(primary_chart_cfg)
        has_c2 = _chart_has_data(secondary_chart_cfg)

        if has_c1 and has_c2:
            chart_gap = 10.0
            chart_w = round((content_width - chart_gap) / 2.0, 2)
            actual_gap = round(content_width - (2.0 * chart_w), 2)
            c1 = self._build_chart_flowable(primary_chart_cfg, width=chart_w, unicode_font=unicode_font)
            c2 = self._build_chart_flowable(secondary_chart_cfg, width=chart_w, unicode_font=unicode_font)
            if c1 and c2:
                charts_row = PlatyTable([[c1, "", c2]], colWidths=[chart_w, actual_gap, chart_w])
                charts_row.setStyle(PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]))
                elements.append(charts_row)
                elements.append(Spacer(1, 5))
        elif has_c1 or has_c2:
            single_cfg = primary_chart_cfg if has_c1 else secondary_chart_cfg
            c_single = self._build_chart_flowable(single_cfg, width=printable_width, unicode_font=unicode_font)
            if c_single:
                elements.append(c_single)
                elements.append(Spacer(1, 5))
        else:
            empty_msg = getattr(p, "empty_chart_message", None)
            if not empty_msg and (primary_chart_cfg or secondary_chart_cfg):
                empty_msg = "No data available for the selected reporting period."
            if empty_msg:
                ef = _pick_report_font(empty_msg, bold=False, unicode_font=unicode_font)
                info_ic = Drawing(16, 16)
                info_ic.add(Circle(8, 8, 7, fillColor=colors.HexColor("#E2E8F0"), strokeColor=colors.HexColor("#94A3B8"), strokeWidth=0.75))
                info_ic.add(Rect(7.3, 4.2, 1.4, 5.2, fillColor=colors.HexColor("#475569"), strokeColor=None))
                info_ic.add(Circle(8, 11.4, 0.9, fillColor=colors.HexColor("#475569"), strokeColor=None))
                empty_inner = PlatyTable(
                    [[info_ic, Paragraph(f"<font size='8.0' color='#475569' name='{ef}'>{_xml_escape(empty_msg)}</font>", normal)]],
                    colWidths=[22.0, printable_width - 38.0],
                )
                empty_inner.setStyle(PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]))
                empty_box = PlatyTable([[empty_inner]], colWidths=[printable_width])
                empty_box.setStyle(PlatyTableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ]))
                elements.append(empty_box)
                elements.append(Spacer(1, 6))

        def _append_summary_table():
            if getattr(p, "summary_table", None):
                s_tab = p.summary_table
                elements.extend(
                    self._build_navy_data_table(
                        title=s_tab.get("title", "Summary Breakdown"),
                        headers=s_tab.get("headers") or [],
                        rows=s_tab.get("rows") or [],
                        theme=theme,
                        normal=normal,
                        unicode_font=unicode_font,
                        printable_width=printable_width,
                        total_row=s_tab.get("total_row"),
                        empty_message=s_tab.get("empty_message", "No transactions recorded for this period."),
                        highlight_last_row=bool(s_tab.get("highlight_last_row", False)),
                        accent_color=brand_accent,
                    )
                )
                elements.append(Spacer(1, 4.5))

        def _append_detail_table():
            d_tab = getattr(p, "detail_table", None) or {}
            if d_tab.get("headers") and (d_tab.get("rows") is not None):
                elements.extend(
                    self._build_navy_data_table(
                        title=d_tab.get("title", "Detail Records"),
                        headers=d_tab.get("headers") or [],
                        rows=d_tab.get("rows") or [],
                        theme=theme,
                        normal=normal,
                        unicode_font=unicode_font,
                        printable_width=printable_width,
                        total_row=d_tab.get("total_row"),
                        empty_message=d_tab.get("empty_message", "No records found for this filter."),
                        highlight_last_row=bool(d_tab.get("highlight_last_row", False)),
                        accent_color=brand_accent,
                    )
                )
                elements.append(Spacer(1, 4.5))

        # 6 & 7. FINANCIAL SUMMARY -> PAYMENT BREAKDOWN (or ordered summary -> detail)
        if getattr(p, "detail_first", False):
            _append_detail_table()
            _append_summary_table()
        else:
            _append_summary_table()
            _append_detail_table()

        # 8. EXCEPTION / LOW STOCK SECTION
        if getattr(p, "exception_section", None):
            ex_sec = p.exception_section
            elements.extend(
                self._build_navy_data_table(
                    title=ex_sec.get("title", "Highlighted Exceptions"),
                    headers=ex_sec.get("headers") or [],
                    rows=ex_sec.get("rows") or [],
                    theme=theme,
                    normal=normal,
                    unicode_font=unicode_font,
                    printable_width=printable_width,
                    empty_message=ex_sec.get("empty_message", "No exception items found."),
                    accent_color=brand_accent,
                )
            )
            elements.append(Spacer(1, 8))

        # 9. VALUATION SUMMARY (if present)
        if getattr(p, "valuation_summary", None):
            v_rows = [[item["metric"], item["amount"]] for item in p.valuation_summary]
            elements.extend(
                self._build_navy_data_table(
                    title="Valuation Summary",
                    headers=["Metric", "Amount / Count"],
                    rows=v_rows,
                    theme=theme,
                    normal=normal,
                    unicode_font=unicode_font,
                    printable_width=printable_width,
                    accent_color=brand_accent,
                )
            )
            elements.append(Spacer(1, 8))

        # 10. KEY INSIGHTS (when meaningful)
        takeaways = list(getattr(p, "key_takeaways", None) or [])
        if takeaways:
            tk_icon = Drawing(16, 16)
            tk_icon.add(Rect(2, 2, 3, 6, rx=0.6, ry=0.6, fillColor=brand_accent, strokeColor=None))
            tk_icon.add(Rect(6.5, 2, 3, 9.5, rx=0.6, ry=0.6, fillColor=brand_accent, strokeColor=None))
            tk_icon.add(Rect(11, 2, 3, 13, rx=0.6, ry=0.6, fillColor=brand_accent, strokeColor=None))

            tk_lines = [f"<font size='8.5' color='#0F172A' name='Helvetica-Bold'><b>Key Insights</b></font>"]
            for item in takeaways[:5]:
                tf = _pick_report_font(item, bold=False, unicode_font=unicode_font)
                bullet = f"<font name='{unicode_font}' color='#1E293B'>&#8226;</font>" if unicode_font != "Helvetica" else "-"
                tk_lines.append(f"<font size='7.5' color='#1E293B' name='{tf}'>{bullet} &nbsp;{_xml_escape(item)}</font>")
            tk_inner = PlatyTable([[tk_icon, Paragraph("<br/>".join(tk_lines), normal)]], colWidths=[22.0, printable_width - 38.0])
            tk_inner.setStyle(PlatyTableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]))
            tk_box = PlatyTable([[tk_inner]], colWidths=[printable_width])
            tk_box.setStyle(PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]))
            elements.append(tk_box)
            elements.append(Spacer(1, 5))

        # 11. NOTES & METHODOLOGY AT END (above report footer)
        notes_list = list(getattr(p, "notes", None) or [])
        if notes_list:
            note_icon = Drawing(18, 18)
            note_icon.add(Rect(3, 1, 12, 15, rx=2, ry=2, fillColor=colors.HexColor("#FEF3C7"), strokeColor=colors.HexColor("#B45309"), strokeWidth=1.1))
            note_icon.add(Line(6, 11, 12, 11, strokeColor=colors.HexColor("#B45309"), strokeWidth=1.0))
            note_icon.add(Line(6, 7.5, 12, 7.5, strokeColor=colors.HexColor("#B45309"), strokeWidth=1.0))
            note_icon.add(Line(6, 4.5, 10, 4.5, strokeColor=colors.HexColor("#B45309"), strokeWidth=1.0))

            n_lines = [f"<font size='8.2' color='#92400E' name='Helvetica-Bold'><b>NOTES &amp; METHODOLOGY</b></font>"]
            for note in notes_list[:5]:
                nf = _pick_report_font(note, bold=False, unicode_font=unicode_font)
                bullet = f"<font name='{unicode_font}' color='#B45309'>&#8226;</font>" if unicode_font != "Helvetica" else "-"
                n_lines.append(f"<font size='7.4' color='#475569' name='{nf}'>{bullet} &nbsp;{_xml_escape(note)}</font>")
            notes_inner = PlatyTable([[note_icon, Paragraph("<br/>".join(n_lines), normal)]], colWidths=[24.0, printable_width - 40.0])
            notes_inner.setStyle(PlatyTableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]))
            notes_card = PlatyTable([[notes_inner]], colWidths=[printable_width])
            notes_card.setStyle(PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FFFBEB")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#FDE68A")),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ]))
            elements.append(notes_card)

        # 12. REPORT-SPECIFIC FOOTER (Never reuses invoice thank-you messages; preserves acronyms)
        biz_name = str(getattr(p.branding, "business_name", None) or "Retail Store").strip() or "Retail Store"
        raw_rep_title = str(getattr(p, "title", None) or "Report").strip()
        acronyms = {"GST", "HSN", "SAC", "SKU", "SKUS", "UPI", "CGST", "SGST", "IGST", "AOV", "CLV", "LTV", "POS", "COGS", "INR", "RFM", "ITC", "ID"}
        small_words = {"and", "or", "of", "for", "by", "with", "in", "to", "on", "vs", "vs."}
        if raw_rep_title.isupper():
            words = raw_rep_title.split()
            fmt_words = []
            for wi, w_tok in enumerate(words):
                clean_tok = w_tok.strip("()[]{}:,-")
                if clean_tok in acronyms:
                    fmt_words.append(w_tok)
                elif wi > 0 and clean_tok.lower() in small_words:
                    fmt_words.append(w_tok.lower())
                else:
                    fmt_words.append(w_tok.capitalize())
            pretty_rep_title = " ".join(fmt_words)
        else:
            pretty_rep_title = raw_rep_title
        footer_center = f"{biz_name} \u2014 {pretty_rep_title}"
        show_footer = bool(getattr(p.branding, "show_footer", True))
        show_page_number = bool(getattr(p.branding, "show_page_number", True))
        show_powered_by = bool(getattr(p.branding, "show_powered_by", True))
        canvas_maker = make_numbered_canvas(
            footer_center=footer_center,
            footer_left="Powered by RetailOS | Confidential",
            show_footer=show_footer,
            show_page_number=show_page_number,
            show_powered_by=show_powered_by,
            left_margin=left_margin,
            right_margin=right_margin,
        )
        doc.build(elements, canvasmaker=canvas_maker)
        buffer.seek(0)
        return buffer.getvalue()

    def _ensure_report_unicode_font(self) -> str:
        """Register and return a TrueType Unicode font supporting ₹ and international symbols."""
        unicode_font = "Helvetica"
        try:
            import pathlib
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont

            if "ReportUnicode" in pdfmetrics.getRegisteredFontNames():
                return "ReportUnicode"

            font_reg, font_bold = None, None
            system_candidates = [
                (pathlib.Path("C:/Windows/Fonts/segoeui.ttf"), pathlib.Path("C:/Windows/Fonts/segoeuib.ttf")),
                (pathlib.Path("C:/Windows/Fonts/calibri.ttf"), pathlib.Path("C:/Windows/Fonts/calibrib.ttf")),
                (pathlib.Path("C:/Windows/Fonts/arial.ttf"), pathlib.Path("C:/Windows/Fonts/arialbd.ttf")),
                (pathlib.Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), pathlib.Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
            ]
            for reg_p, bold_p in system_candidates:
                if reg_p.is_file() and bold_p.is_file():
                    font_reg, font_bold = reg_p, bold_p
                    break

            if not font_reg and HAS_MATPLOTLIB and matplotlib is not None:
                try:
                    mpl_font_dir = pathlib.Path(matplotlib.get_data_path()) / "fonts" / "ttf"
                    dejavu_reg = mpl_font_dir / "DejaVuSans.ttf"
                    dejavu_bold = mpl_font_dir / "DejaVuSans-Bold.ttf"
                    if dejavu_reg.is_file() and dejavu_bold.is_file():
                        font_reg, font_bold = dejavu_reg, dejavu_bold
                except Exception:
                    pass

            if font_reg and font_bold:
                pdfmetrics.registerFont(TTFont("ReportUnicode", str(font_reg)))
                pdfmetrics.registerFont(TTFont("ReportUnicode-Bold", str(font_bold)))
                pdfmetrics.registerFontFamily("ReportUnicode", normal="ReportUnicode", bold="ReportUnicode-Bold")
                unicode_font = "ReportUnicode"
        except Exception as e:
            logger.debug(f"Could not register unicode font: {e}")
        return unicode_font

    def render_report_pdf(
        self,
        report_title: str = "",
        metadata: Optional[Dict[str, Any]] = None,
        kpis: Optional[list[Dict[str, Any]]] = None,
        headers: Optional[list[str]] = None,
        rows: Optional[list[list[Any]]] = None,
        branding: Optional[BrandingContext] = None,
        notes: Optional[Any] = None,
        report_type: Optional[str] = None,
        **kwargs: Any,
    ) -> bytes:
        """
        Unified reference-matched Report PDF renderer.
        Routes both ReportPresentationData objects and direct report calls through
        the standardized dashboard report layout (header, hero banner, store/period strip,
        KPI cards, vector charts, amber notes, navy-header tables with status pills,
        key takeaways, and running Page X of Y footer).
        """
        presentation = kwargs.get("presentation")
        if presentation is not None:
            return self._render_reference_matched_pdf(presentation)

        from types import SimpleNamespace

        resolved_title = (kwargs.get("title", report_title) or report_title or "Report").strip()
        resolved_kpis = list(kwargs.get("kpi_summary", kpis) or kpis or [])
        resolved_headers = list(headers or [])
        resolved_rows = list(rows or [])
        resolved_metadata = dict(metadata or {})
        resolved_report_type = kwargs.get("report_type") or report_type or resolved_title

        # Normalize KPI cards
        tints = ["blue", "green", "orange", "purple"]
        icons = ["box", "layers", "currency", "chart"]
        norm_kpis = []
        for idx, item in enumerate(resolved_kpis[:4]):
            raw_lbl = str(item.get("label") or item.get("metric") or "METRIC")
            lbl = raw_lbl if any(ch.isupper() for ch in raw_lbl) else raw_lbl.upper()
            val = item.get("value")
            if isinstance(val, (float, Decimal)):
                val_str = f"{float(val):,.2f}"
            elif isinstance(val, int):
                val_str = f"{val:,}"
            else:
                val_str = str(val if val is not None else "-")
            norm_kpis.append({
                "label": lbl,
                "value": val_str,
                "icon": item.get("icon") or icons[idx % 4],
                "tint": item.get("tint") or tints[idx % 4],
            })

        if branding is None:
            branding = BrandingContext(business_name="Retail Store")

        curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"

        # Extract store_info & period_str from metadata cleanly (without exposing internal DB IDs)
        store_val = (
            resolved_metadata.get("Store")
            or resolved_metadata.get("Store Name")
            or (
                (getattr(branding, "branch_name", None) or getattr(branding, "business_name", None) or "Selected Store")
                if resolved_metadata.get("Store ID") not in (None, "All Stores", "ALL STORES")
                else "All Stores"
            )
        )
        extra_meta = []
        for mk, mv in resolved_metadata.items():
            if mk in ("Store", "Store Name", "Store ID", "Period", "Report Period", "Exported At", "Tenant ID"):
                continue
            if mv not in (None, ""):
                extra_meta.append(f"{mk}: {mv}")
        store_info = str(store_val)
        if extra_meta and len(store_info) < 28:
            store_info = f"{store_info} | {extra_meta[0]}"

        period_str = str(
            resolved_metadata.get("Period")
            or resolved_metadata.get("Report Period")
            or resolved_metadata.get("Opened At")
            or resolved_metadata.get("Exported At")
            or f"As of {_format_doc_datetime(datetime.now(timezone.utc), branding, include_time=False)}"
        )

        if isinstance(notes, list):
            notes_list = [str(n) for n in notes if n]
        elif notes:
            notes_list = [str(notes)]
        else:
            notes_list = [f"{resolved_title} generated with live store-scoped data."]

        detail_table = None
        if resolved_headers:
            detail_table = {
                "title": kwargs.get("detail_title") or f"{resolved_title} Details",
                "headers": resolved_headers,
                "rows": resolved_rows,
                "total_row": kwargs.get("total_row"),
                "empty_message": kwargs.get("empty_message") or "No records found matching the selected filters.",
            }

        pres = SimpleNamespace(
            title=resolved_title.upper(),
            subtitle=kwargs.get("subtitle") or "Real-time Store Operations & Audit Summary",
            report_type=resolved_report_type,
            store_info=store_info,
            period_str=period_str,
            generated_on=_format_doc_datetime(datetime.now(timezone.utc), branding, include_time=True, include_tz=True),
            generated_by=str(kwargs.get("generated_by") or resolved_metadata.get("Cashier") or "Administrator"),
            currency=str(kwargs.get("currency") or f"{curr_code} ({curr_sym})"),
            branding=branding,
            kpi_cards=norm_kpis,
            chart_data=kwargs.get("chart_data"),
            secondary_chart_data=kwargs.get("secondary_chart_data"),
            summary_table=kwargs.get("summary_table"),
            detail_table=detail_table,
            exception_section=kwargs.get("exception_section"),
            valuation_summary=kwargs.get("valuation_summary"),
            notes=notes_list,
            key_takeaways=list(kwargs.get("key_takeaways") or []),
        )
        return self._render_reference_matched_pdf(pres)

    def _draw_footer(self, c: canvas.Canvas, branding: BrandingContext):
        """Draws a consistent footer: rule, thank-you/branding text, and page number."""
        width, height = A4
        footer_y = 30.0
        # Divider rule above the footer
        c.setStrokeColor(colors.HexColor("#CBD5E1"))
        c.setLineWidth(0.6)
        c.line(40, footer_y + 14.0, width - 40, footer_y + 14.0)

        footer_text = str(getattr(branding, "footer_text", None) or "").strip()
        if not footer_text:
            footer_text = "Thank you for shopping with us! Please visit again."

        font = self._get_font(footer_text, False)
        c.setFont(font, 8)
        c.setFillColor(colors.HexColor("#475569"))
        c.drawCentredString(width / 2.0, footer_y, footer_text[:180])

        c.setFont(self.default_font, 7)
        c.setFillColor(colors.HexColor("#64748B"))
        c.drawString(40, footer_y, "Generated by Retail-OS")
        c.drawRightString(width - 40, footer_y, f"Page {c.getPageNumber()}")

    def _draw_document(self, c: canvas.Canvas, data: Dict[str, Any], branding: BrandingContext, title: str, prefix: str):
        """Backward-compatible helper that delegates to dedicated invoice/bill renderer based on title."""
        if "BILL" in (title or "").upper():
            self._draw_bill_receipt(c, data, branding)
        else:
            self._draw_tax_invoice(c, data, branding)


    def _render_credit_note(self, data: Dict[str, Any], branding: BrandingContext) -> bytes:
        """Renders an A4 credit note PDF using ReportLab with numbered pages and clean footer."""
        buffer = io.BytesIO()
        c = NumberedReportCanvas(buffer, pagesize=A4, pageCompression=0)
        biz_name = (
            (branding.business_name if branding and getattr(branding, "business_name", None) else None)
            or str(data.get("branch_name") or "").strip()
        )
        c._footer_left = f"{biz_name[:34]} | Credit Note" if biz_name else "Credit Note"
        if branding and getattr(branding, "footer_text", None):
            c._footer_center = str(branding.footer_text)[:42]
        c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")
        self._draw_credit_note(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _draw_credit_note(self, c: canvas.Canvas, data: Dict[str, Any], branding: BrandingContext):
        """Draws a clean, modern A4 GST Credit Note with actual tax base math, branch details, and pagination."""
        width, height = A4
        margin = 40

        theme_primary = getattr(branding, "primary_color", None)
        primary_color = colors.HexColor(theme_primary or "#0F172A")
        border_color = colors.HexColor("#E2E8F0")
        box_bg = colors.HexColor("#F8FAFC")
        text_dark = colors.HexColor("#0F172A")
        text_muted = colors.HexColor("#475569")
        text_subtle = colors.HexColor("#64748B")

        cn_raw = data.get("credit_note_no") or data.get("credit_note_number", "")
        cn_number = format_document_number(cn_raw, "CN", "credit_note")
        orig_inv = str(data.get("original_invoice_number") or data.get("invoice_number") or "N/A")
        created_at_val = data.get("created_at")
        date_str = created_at_val.strftime("%d-%m-%Y") if hasattr(created_at_val, "strftime") else (str(created_at_val)[:10] if created_at_val else "N/A")
        reason = str(data.get("reason") or "").strip()
        refund_no = str(data.get("refund_number") or "").strip()
        doc_type = str(data.get("document_type") or "gst_credit_note").strip().lower()
        is_redeemable = bool(data.get("is_redeemable", False))
        if is_redeemable:
            doc_title = "CREDIT NOTE VOUCHER"
        elif doc_type == "non_gst_credit_note":
            doc_title = "CREDIT NOTE (NON-GST)"
        else:
            doc_title = "GST CREDIT NOTE"
        subtitle_txt = (
            f"Against {orig_inv}"
            + (f" | {refund_no}" if refund_no else "")
            + (" | Non-Redeemable Tax Document" if (not is_redeemable and doc_type != "non_gst_credit_note") else (" | Non-Redeemable Refund Memo" if doc_type == "non_gst_credit_note" else ""))
        )

        def _draw_cn_header() -> float:
            return self._draw_transactional_header_and_banner(
                c=c,
                width=width,
                height=height,
                margin=margin,
                branding=branding,
                primary_color=primary_color,
                doc_title=doc_title,
                doc_subtitle=subtitle_txt,
                meta_rows=[("Credit Note", cn_number), ("Against Inv", orig_inv), ("Date", date_str)],
                status_text=str(data.get("status") or "ISSUED").upper(),
                qr_data=data.get("qr_data"),
                fallback_biz_name=str(data.get("branch_name") or "Business"),
            )

        y = _draw_cn_header()

        # 4. Structured Seller & Buyer Cards (dynamically sized for wrapped text)
        card_w = (width - 2 * margin - 15) / 2.0
        card_inner_w = card_w - 20.0

        biz_name = str(getattr(branding, "business_name", None) or data.get("branch_name") or "").strip()
        branch_name = str(data.get("branch_name") or getattr(branding, "branch_name", "") or "").strip()
        seller_addr = str(data.get("store_address") or getattr(branding, "address", None) or "").strip()

        seller_lines: list[tuple[str, str, float, colors.Color]] = []
        if biz_name:
            for ln in (simpleSplit(biz_name, self._get_font(biz_name, True), 9.0, card_inner_w) or [biz_name]):
                seller_lines.append((ln, self._get_font(ln, True), 9.0, text_dark))
        if branch_name and branch_name.lower() != biz_name.lower():
            b_txt = f"Branch: {branch_name}"
            for ln in (simpleSplit(b_txt, self._get_font(b_txt, False), 8.0, card_inner_w) or [b_txt]):
                seller_lines.append((ln, self._get_font(ln, False), 8.0, text_muted))
        if seller_addr:
            for ln in (simpleSplit(seller_addr, self._get_font(seller_addr, False), 7.8, card_inner_w) or [seller_addr]):
                seller_lines.append((ln, self._get_font(ln, False), 7.8, text_subtle))
        if branding and branding.phone:
            seller_lines.append((f"Phone: {branding.phone}", self.default_font, 7.8, text_subtle))
        if branding and branding.show_gstin and branding.gstin:
            seller_lines.append((f"GSTIN: {branding.gstin}", self.default_font, 7.8, text_subtle))

        customer = data.get("customer") or {}
        cust_name = str(customer.get("name") or "Walk-in Customer").strip()
        buyer_lines: list[tuple[str, str, float, colors.Color]] = []
        for ln in (simpleSplit(cust_name, self._get_font(cust_name, True), 9.0, card_inner_w) or [cust_name]):
            buyer_lines.append((ln, self._get_font(ln, True), 9.0, text_dark))
        if customer.get("phone"):
            buyer_lines.append((f"Mobile: {customer['phone']}", self.default_font, 7.8, text_subtle))
        if customer.get("gstin"):
            buyer_lines.append((f"GSTIN: {customer['gstin']}", self.default_font, 7.8, text_subtle))
        if customer.get("address"):
            c_addr = str(customer["address"]).strip()
            for ln in (simpleSplit(c_addr, self._get_font(c_addr, False), 7.8, card_inner_w) or [c_addr]):
                buyer_lines.append((ln, self._get_font(ln, False), 7.8, text_subtle))

        card_h = max(58.0, 24.0 + max(len(seller_lines), len(buyer_lines)) * 10.5)

        c.setFillColor(colors.white)
        c.setStrokeColor(border_color)
        c.rect(margin, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(text_muted)
        c.setFont(self.bold_font, 8.5)
        c.drawString(margin + 10, y - 14, "ISSUED BY (SELLER)")
        sy = y - 26
        for txt, fnt, sz, col in seller_lines:
            c.setFont(fnt, sz)
            c.setFillColor(col)
            c.drawString(margin + 10, sy, txt)
            sy -= 10.5

        bx = margin + card_w + 15
        c.setFillColor(colors.white)
        c.setStrokeColor(border_color)
        c.rect(bx, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(text_muted)
        c.setFont(self.bold_font, 8.5)
        c.drawString(bx + 10, y - 14, "CREDIT ISSUED TO (BUYER)")
        by = y - 26
        for txt, fnt, sz, col in buyer_lines:
            c.setFont(fnt, sz)
            c.setFillColor(col)
            c.drawString(bx + 10, by, txt)
            by -= 10.5

        y -= (card_h + 14)

        # 5. Items Table Header & Financials
        items = data.get("items", [])
        refund_dec = Decimal(str(data.get("refund_amount", 0) or 0)).quantize(Decimal("0.01"))
        tax_allocation_available = bool(data.get("tax_allocation_available", True))
        raw_cgst = data.get("cgst_amount")
        raw_sgst = data.get("sgst_amount")
        raw_igst = data.get("igst_amount")
        if raw_cgst is None and raw_sgst is None and raw_igst is None:
            tax_allocation_available = False

        if tax_allocation_available:
            cgst_dec = Decimal(str(raw_cgst or 0)).quantize(Decimal("0.01"))
            sgst_dec = Decimal(str(raw_sgst or 0)).quantize(Decimal("0.01"))
            igst_dec = Decimal(str(raw_igst or 0)).quantize(Decimal("0.01"))
            total_tax_dec = cgst_dec + sgst_dec + igst_dec
            taxable_base_dec = refund_dec - total_tax_dec
            if taxable_base_dec < Decimal("0.00"):
                tax_allocation_available = False
                cgst_dec = sgst_dec = igst_dec = total_tax_dec = taxable_base_dec = Decimal("0.00")
        else:
            cgst_dec = sgst_dec = igst_dec = total_tax_dec = taxable_base_dec = Decimal("0.00")
        tax_note = str(data.get("tax_allocation_note") or "Item-level tax allocation unavailable").strip()

        def _draw_cn_table_header(curr_y: float) -> float:
            c.setFillColor(primary_color)
            c.rect(margin, curr_y - 16, width - 2 * margin, 16, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(self.bold_font, 8.5)
            c.drawString(margin + 8, curr_y - 12, "#")
            c.drawString(margin + 28, curr_y - 12, "Description / Component")
            c.drawString(margin + 225, curr_y - 12, "HSN / SAC")
            c.drawString(margin + 290, curr_y - 12, "Qty / Rate")
            c.drawRightString(margin + 420, curr_y - 12, "Tax Adj")
            c.drawRightString(width - margin - 10, curr_y - 12, "Credit (INR)")
            return curr_y - 22

        def _next_cn_page(with_table_header: bool = False) -> float:
            c.showPage()
            ny = _draw_cn_header()
            if with_table_header:
                ny = _draw_cn_table_header(ny)
            return ny

        y = _draw_cn_table_header(y)

        # 6. Returned Items or Clean Monetary Credit Row (no synthetic SAC 9983)
        desc_max_w = 188.0
        if items:
            for idx, item in enumerate(items, start=1):
                p_name = str(item.get("product_name") or item.get("description") or "Item")
                p_font = self._get_font(p_name, False)
                name_lines = simpleSplit(p_name, p_font, 8.5, desc_max_w) or [p_name]
                row_h = max(14.0, len(name_lines) * 11.0 + 3.0)

                if y - row_h < 90:
                    y = _next_cn_page(with_table_header=True)

                if idx % 2 == 0:
                    c.setFillColor(box_bg)
                    c.rect(margin, y - row_h + 3, width - 2 * margin, row_h, fill=1, stroke=0)

                c.setFillColor(text_dark)
                c.setFont(self.default_font, 8.5)
                c.drawString(margin + 8, y - 8, str(idx))

                c.setFont(p_font, 8.5)
                for n_idx, n_ln in enumerate(name_lines):
                    c.drawString(margin + 28, y - 8 - (n_idx * 11.0), n_ln)

                c.setFont(self.default_font, 8.5)
                c.drawString(margin + 225, y - 8, str(item.get("hsn_code") or "-"))
                qty_dec = Decimal(str(item.get("quantity") or 1))
                qty_str = f"{qty_dec:.2f}".rstrip("0").rstrip(".") or "1"
                price = Decimal(str(item.get("unit_price") or 0))
                c.drawString(margin + 290, y - 8, f"{qty_str} x {price:.2f}")

                tax_adj = Decimal(str(item.get("gst_amount") or item.get("tax") or 0))
                line_total = Decimal(str(item.get("total_amount") or item.get("total") or 0))
                c.drawRightString(margin + 420, y - 8, f"{tax_adj:.2f}" if tax_allocation_available else "N/A")
                c.drawRightString(width - margin - 10, y - 8, f"{line_total:.2f}")
                y -= row_h
        else:
            adj_desc = f"Refund / Credit Adjustment ({reason})" if reason else f"Refund / Credit Adjustment against {orig_inv}"
            desc_font = self._get_font(adj_desc, False)
            desc_lines = simpleSplit(adj_desc, desc_font, 8.5, desc_max_w) or [adj_desc]
            row_h = max(14.0, len(desc_lines) * 11.0 + 3.0)
            if y - row_h < 90:
                y = _next_cn_page(with_table_header=True)
            c.setFillColor(text_dark)
            c.setFont(self.default_font, 8.5)
            c.drawString(margin + 8, y - 8, "1")
            c.setFont(desc_font, 8.5)
            for n_idx, n_ln in enumerate(desc_lines):
                c.drawString(margin + 28, y - 8 - (n_idx * 11.0), n_ln)
            c.setFont(self.default_font, 8.5)
            c.drawString(margin + 225, y - 8, "-")
            if tax_allocation_available:
                c.drawString(margin + 290, y - 8, f"1 x {taxable_base_dec:.2f}")
                c.drawRightString(margin + 420, y - 8, f"{total_tax_dec:.2f}")
            else:
                c.drawString(margin + 290, y - 8, "-")
                c.drawRightString(margin + 420, y - 8, "N/A")
            c.drawRightString(width - margin - 10, y - 8, f"{refund_dec:.2f}")
            y -= row_h

        c.setStrokeColor(border_color)
        c.line(margin, y, width - margin, y)
        y -= 14

        # 7. Prepare Left Settlement / Authorization Details & reserve full summary height
        totals_x = width - margin - 220
        left_meta: list[tuple[str, str]] = []
        if refund_no:
            left_meta.append(("Refund Ref", refund_no))
        if data.get("refund_method"):
            left_meta.append(("Payment Mode", str(data["refund_method"]).upper()))
        if data.get("refund_status"):
            left_meta.append(("Settlement", str(data["refund_status"]).replace("_", " ").upper()))
        if data.get("refund_reference"):
            left_meta.append(("UTR / Ref", str(data["refund_reference"])))
        if not is_redeemable:
            left_meta.append(
                (
                    "Document Type",
                    "Commercial Credit Memo (Non-GST, Non-Redeemable)"
                    if doc_type == "non_gst_credit_note"
                    else "GST Credit Note (Non-Redeemable Tax Document)",
                )
            )
        if data.get("authorized_by"):
            left_meta.append(("Authorized By", str(data["authorized_by"])))
        approved_at_val = data.get("approved_at")
        if approved_at_val is not None:
            approved_at_str = (
                approved_at_val.strftime("%d-%m-%Y %H:%M")
                if hasattr(approved_at_val, "strftime")
                else str(approved_at_val)[:16]
            )
            if approved_at_str.strip():
                left_meta.append(("Approved At", approved_at_str.strip()))
        valid_until_val = data.get("valid_until")
        if valid_until_val is not None:
            vu_str = (
                valid_until_val.strftime("%d-%m-%Y")
                if hasattr(valid_until_val, "strftime")
                else str(valid_until_val)[:10]
            )
            if vu_str.strip():
                left_meta.append(("Valid Until", vu_str.strip()))
        raw_bal = data.get("balance_amount")
        status_upper = str(data.get("status") or "ISSUED").upper()
        if is_redeemable and raw_bal is not None:
            bal_dec = Decimal(str(raw_bal)).quantize(Decimal("0.01"))
            if bal_dec != refund_dec or status_upper in ("PARTIALLY_REDEEMED", "REDEEMED"):
                left_meta.append(("Remaining Bal.", f"INR {bal_dec:.2f}"))
        if reason:
            left_meta.append(("Reason", reason))
        cn_user_notes = str(data.get("notes") or "").strip()
        if cn_user_notes and cn_user_notes != reason:
            left_meta.append(("Notes", cn_user_notes))
        if not tax_allocation_available:
            left_meta.append(("Tax Breakup", tax_note))

        left_meta_wrapped: list[tuple[str, str, list[str]]] = []
        for m_lbl, m_val in left_meta:
            m_font = self._get_font(m_val, False)
            m_lines = simpleSplit(m_val, m_font, 8.2, totals_x - margin - 88.0) or [m_val]
            left_meta_wrapped.append((m_lbl, m_font, m_lines))

        left_block_h = sum(max(13.0, len(m_lines) * 10.5 + 3.0) for _, _, m_lines in left_meta_wrapped)
        right_block_h = (57.0 if tax_allocation_available else 30.0) + 28.0
        summary_needed = max(130.0, left_block_h, right_block_h) + 12.0
        if y - summary_needed < 44.0:
            y = _next_cn_page(with_table_header=False)

        left_y = y
        for m_lbl, m_font, m_lines in left_meta_wrapped:
            c.setFont(self.bold_font, 8.2)
            c.setFillColor(text_muted)
            c.drawString(margin, left_y, f"{m_lbl}:")
            c.setFont(m_font, 8.2)
            c.setFillColor(text_dark)
            for idx_m, m_ln in enumerate(m_lines):
                c.drawString(margin + 78.0, left_y - (idx_m * 10.5), m_ln)
            left_y -= max(13.0, len(m_lines) * 10.5 + 3.0)

        right_y = y
        if tax_allocation_available:
            c.setFont(self.bold_font, 8.5)
            c.setFillColor(text_muted)
            c.drawString(totals_x, right_y, "Taxable Base Value:")
            c.setFont(self.bold_font, 9)
            c.setFillColor(text_dark)
            c.drawRightString(width - margin - 10, right_y, f"{taxable_base_dec:.2f}")
            right_y -= 15

            if cgst_dec > 0:
                c.setFont(self.bold_font, 8.5)
                c.setFillColor(text_muted)
                c.drawString(totals_x, right_y, "CGST Credit:")
                c.setFont(self.bold_font, 9)
                c.setFillColor(text_dark)
                c.drawRightString(width - margin - 10, right_y, f"{cgst_dec:.2f}")
                right_y -= 14

            if sgst_dec > 0:
                c.setFont(self.bold_font, 8.5)
                c.setFillColor(text_muted)
                c.drawString(totals_x, right_y, "SGST Credit:")
                c.setFont(self.bold_font, 9)
                c.setFillColor(text_dark)
                c.drawRightString(width - margin - 10, right_y, f"{sgst_dec:.2f}")
                right_y -= 14

            if igst_dec > 0:
                c.setFont(self.bold_font, 8.5)
                c.setFillColor(text_muted)
                c.drawString(totals_x, right_y, "IGST Credit:")
                c.setFont(self.bold_font, 9)
                c.setFillColor(text_dark)
                c.drawRightString(width - margin - 10, right_y, f"{igst_dec:.2f}")
                right_y -= 14
        else:
            c.setFont(self.bold_font, 8.5)
            c.setFillColor(text_muted)
            c.drawString(totals_x, right_y, "Taxable Base Value:")
            c.setFont(self.default_font, 8.5)
            c.setFillColor(text_subtle)
            c.drawRightString(width - margin - 10, right_y, "Not allocated")
            right_y -= 15

            c.setFont(self.bold_font, 8.5)
            c.setFillColor(text_muted)
            c.drawString(totals_x, right_y, "GST / Tax Breakup:")
            c.setFont(self.default_font, 8.5)
            c.setFillColor(text_subtle)
            c.drawRightString(width - margin - 10, right_y, "Unavailable")
            right_y -= 15

        # Total Credited Amount Highlight Banner
        c.setFillColor(primary_color)
        c.rect(totals_x - 8, right_y - 16, (width - margin) - (totals_x - 8), 20, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont(self.bold_font, 9.5)
        c.drawString(totals_x, right_y - 12, "Total Credited Amount:")
        c.drawRightString(width - margin - 10, right_y - 12, f"{refund_dec:.2f}")
        right_y -= 28

        y = min(left_y, right_y) - 6.0

        # 8. Amount in Words (wrapped safely)
        if y < 95:
            y = _next_cn_page(with_table_header=False)
        words = amount_to_indian_words(refund_dec)
        c.setFont(self.bold_font, 8.5)
        c.setFillColor(text_muted)
        c.drawString(margin, y, "Amount in Words:")
        w_font = self._get_font(words, False)
        w_lines = simpleSplit(words, w_font, 8.5, width - 2 * margin - 92.0) or [words]
        c.setFont(w_font, 8.5)
        c.setFillColor(text_dark)
        for idx_w, w_ln in enumerate(w_lines):
            c.drawString(margin + 90, y - (idx_w * 11.0), w_ln)
        y -= max(16.0, len(w_lines) * 11.0 + 6.0)

        # 9. Terms and Signatory (non-overlapping, footer-safe pagination)
        cn_terms = getattr(branding, "terms_and_conditions", None)
        has_sig = bool(branding and branding.show_signature)
        min_bottom_y = 44.0
        sig_needed = 20.0 if has_sig else 0.0
        term_min_needed = 14.0 if cn_terms else 0.0

        if (has_sig or cn_terms) and y < (min_bottom_y + max(sig_needed, term_min_needed)):
            y = _next_cn_page(with_table_header=False)

        if has_sig:
            c.setFont(self.bold_font, 8.5)
            c.setFillColor(text_dark)
            c.drawRightString(width - margin, y - 10, "Authorized Signatory")
            c.setStrokeColor(border_color)
            c.line(width - margin - 120, y - 13, width - margin, y - 13)

        if cn_terms:
            t_str = f"Remarks / Terms: {str(cn_terms).strip()}"
            t_font = self._get_font(t_str, False)
            sig_reserve = 140.0 if has_sig else 0.0
            first_page_w = width - 2 * margin - sig_reserve
            full_w = width - 2 * margin
            t_lines = simpleSplit(t_str, t_font, 8.0, first_page_w) or [t_str]
            c.setFont(t_font, 8.0)
            c.setFillColor(text_subtle)
            term_y = y
            for idx_t, t_ln in enumerate(t_lines):
                if term_y - 10.5 < min_bottom_y:
                    term_y = _next_cn_page(with_table_header=False)
                    remaining_text = " ".join(t_lines[idx_t:])
                    cont_lines = simpleSplit(remaining_text, t_font, 8.0, full_w) or [remaining_text]
                    c.setFont(t_font, 8.0)
                    c.setFillColor(text_subtle)
                    for cont_ln in cont_lines:
                        if term_y - 10.5 < min_bottom_y:
                            term_y = _next_cn_page(with_table_header=False)
                            c.setFont(t_font, 8.0)
                            c.setFillColor(text_subtle)
                        c.drawString(margin, term_y, cont_ln)
                        term_y -= 10.5
                    break
                c.drawString(margin, term_y, t_ln)
                term_y -= 10.5

    def _render_purchase_order(self, data: Dict[str, Any], branding: BrandingContext) -> bytes:
        """Renders an A4 purchase order PDF using ReportLab with purple indigo theme and two-pass running header/footer."""
        buffer = io.BytesIO()
        c = NumberedReportCanvas(buffer, pagesize=A4, pageCompression=0)
        biz_name = (
            (branding.business_name if branding and getattr(branding, "business_name", None) else None)
            or str(data.get("store_name") or data.get("warehouse_name") or "").strip()
        )
        c._footer_left = f"{biz_name} | Purchase Order" if biz_name else "Purchase Order"
        if branding and getattr(branding, "footer_text", None):
            c._footer_center = str(branding.footer_text)[:75]
        else:
            c._footer_center = "Subject to commercial procurement terms"
        c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")
        self._draw_purchase_order(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _draw_purchase_order(self, c: canvas.Canvas, data: Dict[str, Any], branding: BrandingContext):
        """Draws a branded Purchase Order using unified reference header/banner styling."""
        width, height = A4
        margin = 36

        theme = THEMES["purchase_order"]
        custom_primary = getattr(branding, "primary_color", None) if branding else None
        primary_color = colors.HexColor(custom_primary) if custom_primary else theme.primary_color
        box_bg = theme.bg_light_color             # #FAF5FF Soft Purple Tint
        border_color = theme.border_color         # #E9D5FF
        text_dark = colors.HexColor("#1E293B")
        text_muted = colors.HexColor("#64748B")

        biz_name = (
            (getattr(branding, "business_name", None) if branding else None)
            or str(data.get("store_name") or data.get("warehouse_name") or "N/A")
        ).strip() or "N/A"
        po_raw = data.get("order_number") or data.get("po_number", "")
        po_number = format_document_number(po_raw, "PO", "purchase_order")
        order_date_val = data.get("order_date") or data.get("created_at")
        date_str = order_date_val.strftime("%d-%m-%Y") if hasattr(order_date_val, "strftime") else (str(order_date_val)[:10] if order_date_val else "N/A")
        po_status = str(data.get("status") or "DRAFT").upper()
        exp_val = data.get("expected_delivery_date")
        exp_str = exp_val.strftime("%d-%m-%Y") if hasattr(exp_val, "strftime") else (str(exp_val)[:10] if exp_val else None)
        inv_str = str(data.get("invoice_number") or "").strip()
        po_meta_rows = [("PO Number", po_number), ("Order Date", date_str)]
        if exp_str:
            po_meta_rows.append(("Expected", exp_str))
        elif inv_str:
            po_meta_rows.append(("Invoice No", inv_str[:22]))
        else:
            po_meta_rows.append(("Expected", "N/A"))

        y = self._draw_transactional_header_and_banner(
            c=c,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            primary_color=primary_color,
            doc_title="PURCHASE ORDER",
            doc_subtitle="Official Supplier Procurement Order",
            meta_rows=po_meta_rows,
            status_text=po_status,
            fallback_biz_name=biz_name,
        )

        # 4. Structured Buyer/Destination & Vendor Cards (dynamically sized & wrapped)
        card_w = (width - 2 * margin - 12) / 2.0
        card_inner_w = card_w - 16.0

        buyer_lines: list[tuple[str, str, float, colors.Color]] = []
        buyer_lines.append((biz_name, self._get_font(biz_name, True), 8.5, text_dark))
        b_addr = str(getattr(branding, "address", None) or "").strip() if branding else ""
        if b_addr:
            af = self._get_font(b_addr, False)
            for a_ln in (simpleSplit(b_addr, af, 7.5, card_inner_w) or [b_addr]):
                buyer_lines.append((a_ln, af, 7.5, colors.HexColor("#334155")))
        if branding and getattr(branding, "show_gstin", False) and getattr(branding, "gstin", None):
            buyer_lines.append((f"GSTIN: {branding.gstin}", self.default_font, 7.5, colors.HexColor("#334155")))
        store_nm = str(data.get("store_name") or "").strip()
        wh_nm = str(data.get("warehouse_name") or "").strip()
        if store_nm:
            sf = self._get_font(f"Store: {store_nm}", False)
            for s_ln in (simpleSplit(f"Store: {store_nm}", sf, 7.5, card_inner_w) or []):
                buyer_lines.append((s_ln, sf, 7.5, text_dark))
        if wh_nm:
            wf = self._get_font(f"Warehouse: {wh_nm}", False)
            for w_ln in (simpleSplit(f"Warehouse: {wh_nm}", wf, 7.5, card_inner_w) or []):
                buyer_lines.append((w_ln, wf, 7.5, text_dark))
        if not store_nm and not wh_nm:
            buyer_lines.append(("Destination: N/A", self.default_font, 7.5, text_muted))

        supplier = data.get("supplier") or {}
        supp_name = str(supplier.get("name") or "").strip() or "N/A"
        supp_lines: list[tuple[str, str, float, colors.Color]] = []
        supp_lines.append((supp_name, self._get_font(supp_name, True), 8.5, text_dark))
        s_contact = " | ".join(filter(None, [supplier.get("phone"), supplier.get("email")]))
        if s_contact:
            cf = self._get_font(s_contact, False)
            for c_ln in (simpleSplit(s_contact, cf, 7.5, card_inner_w) or []):
                supp_lines.append((c_ln, cf, 7.5, colors.HexColor("#334155")))
        if supplier.get("gstin"):
            supp_lines.append((f"GSTIN: {supplier.get('gstin')}", self.default_font, 7.5, colors.HexColor("#334155")))
        s_addr = str(supplier.get("address") or "").strip()
        if s_addr:
            saf = self._get_font(s_addr, False)
            for sa_ln in (simpleSplit(s_addr, saf, 7.5, card_inner_w) or [s_addr]):
                supp_lines.append((sa_ln, saf, 7.5, colors.HexColor("#334155")))
        if inv_str:
            supp_lines.append((f"Invoice / DC: {inv_str}", self.default_font, 7.5, text_muted))

        card_line_step = 10.2
        card_h = max(62.0, 20.0 + max(len(buyer_lines), len(supp_lines)) * card_line_step)

        # Buyer Card (Left)
        c.setFillColor(colors.HexColor("#FAFAFA"))
        c.setStrokeColor(border_color)
        c.setLineWidth(0.75)
        c.rect(margin, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(primary_color)
        c.setFont(self.bold_font, 8.2)
        c.drawString(margin + 8, y - 12, "BUYER (DELIVER TO)")
        cy_left = y - 24
        for txt_l, fnt_l, fsz_l, col_l in buyer_lines:
            c.setFont(fnt_l, fsz_l)
            c.setFillColor(col_l)
            c.drawString(margin + 8, cy_left, txt_l)
            cy_left -= card_line_step

        # Supplier Card (Right)
        supp_x = margin + card_w + 12
        c.setFillColor(colors.HexColor("#FAFAFA"))
        c.setStrokeColor(border_color)
        c.setLineWidth(0.75)
        c.rect(supp_x, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(primary_color)
        c.setFont(self.bold_font, 8.2)
        c.drawString(supp_x + 8, y - 12, "VENDOR / SUPPLIER")
        cy_right = y - 24
        for txt_r, fnt_r, fsz_r, col_r in supp_lines:
            c.setFont(fnt_r, fsz_r)
            c.setFillColor(col_r)
            c.drawString(supp_x + 8, cy_right, txt_r)
            cy_right -= card_line_step

        y -= (card_h + 10)

        # 5. Items Table Header & Running Header
        def _draw_po_table_header(curr_y: float) -> float:
            c.setFillColor(primary_color)
            c.rect(margin, curr_y - 16, width - 2 * margin, 16, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(self.bold_font, 8.0)
            c.drawString(margin + 4, curr_y - 11.5, "#")
            c.drawString(margin + 20, curr_y - 11.5, "Item / SKU")
            c.drawRightString(margin + 305, curr_y - 11.5, "Qty / UOM")
            c.drawRightString(margin + 372, curr_y - 11.5, "Unit Cost")
            c.drawRightString(margin + 448, curr_y - 11.5, "Tax (Amt / %)")
            c.drawRightString(width - margin - 5, curr_y - 11.5, "Total (INR)")
            return curr_y - 20

        def _draw_running_header(curr_y: float) -> float:
            c.setFont(self.bold_font, 8)
            c.setFillColor(primary_color)
            hdr_left = f"{biz_name} — Purchase Order" if biz_name != "N/A" else "Purchase Order"
            c.drawString(margin, curr_y, hdr_left[:48])
            c.drawRightString(width - margin, curr_y, f"PO: {po_number} | Date: {date_str}")
            c.setStrokeColor(colors.HexColor("#E2E8F0"))
            c.setLineWidth(0.5)
            c.line(margin, curr_y - 4, width - margin, curr_y - 4)
            return curr_y - 14

        if y < 140:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        y = _draw_po_table_header(y)

        # 6. Items Rows
        items = data.get("items", [])
        desc_max_w = 210.0
        for idx, it in enumerate(items, start=1):
            it_name = str(it.get("product_name") or it.get("name") or f"Product #{idx}")
            sku_val = str(it.get("sku") or "").strip()
            desc_full = f"{it_name} ({sku_val})" if sku_val else it_name
            desc_font = self._get_font(desc_full, False)
            desc_lines = (simpleSplit(desc_full, desc_font, 8.0, desc_max_w) or [desc_full])[:2]
            row_h = max(15.0, 6.0 + len(desc_lines) * 9.5)

            if y - row_h < 60.0:
                c.showPage()
                y = height - margin
                y = _draw_running_header(y)
                y = _draw_po_table_header(y)

            if idx % 2 == 0:
                c.setFillColor(colors.HexColor("#FAF5FF"))
                c.rect(margin, y - row_h + 3, width - 2 * margin, row_h, fill=1, stroke=0)

            c.setFillColor(text_dark)
            c.setFont(self.default_font, 8.0)
            c.drawString(margin + 4, y - 8, str(idx))

            c.setFont(desc_font, 8.0)
            for dl_i, d_ln in enumerate(desc_lines):
                c.drawString(margin + 20, y - 8 - (dl_i * 9.5), d_ln)

            c.setFont(self.default_font, 8.0)
            qty = it.get("quantity") or 0
            uom_val = str(it.get("unit_of_measure") or "pcs").strip() or "pcs"
            c.drawRightString(margin + 305, y - 8, f"{qty} {uom_val}")

            uc = float(it.get("unit_cost") or 0)
            c.drawRightString(margin + 372, y - 8, f"{uc:.2f}")

            t_rate = float(it.get("tax_rate") or 0)
            t_amt = float(it.get("tax_amount") or 0)
            t_rate_s = f"{t_rate:g}" if t_rate else "0"
            c.drawRightString(margin + 448, y - 8, f"{t_amt:.2f} ({t_rate_s}%)")

            line_tot = float(it.get("total_cost") or (float(qty) * uc))
            c.drawRightString(width - margin - 5, y - 8, f"{line_tot:.2f}")

            y -= row_h

        c.setStrokeColor(border_color)
        c.line(margin, y, width - margin, y)
        y -= 14

        # Check space for totals + Amount in Words safely above footer (y >= 48)
        total_amount = float(data.get("total_amount") or 0)
        subtotal = float(data.get("subtotal") or 0)
        tax_amount = float(data.get("tax_amount") or 0)
        discount_amount = float(data.get("discount_amount") or 0)
        shipping_charges = float(data.get("shipping_charges") or 0)

        words = amount_to_indian_words(Decimal(str(total_amount)))
        words_lines = simpleSplit(words, self.default_font, 8.0, (width - 2 * margin) - 88) or [words]
        summary_lines_cnt = 3 + (1 if discount_amount > 0 else 0) + (1 if shipping_charges > 0 else 0)
        summary_needed_h = summary_lines_cnt * 13.0 + 24.0 + len(words_lines) * 10.5 + 16.0
        if y - summary_needed_h < 50.0:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        # 7. Total Summary Box
        totals_x = margin + 295
        c.setFont(self.default_font, 8.5)
        c.setFillColor(text_dark)
        c.drawString(totals_x, y, "Total Items:")
        c.drawRightString(width - margin - 5, y, str(len(items)))
        y -= 13

        c.drawString(totals_x, y, "Subtotal:")
        c.drawRightString(width - margin - 5, y, f"{subtotal:.2f}")
        y -= 13

        c.drawString(totals_x, y, "Tax (GST):")
        c.drawRightString(width - margin - 5, y, f"{tax_amount:.2f}")
        y -= 13

        if discount_amount > 0:
            c.drawString(totals_x, y, "Discount:")
            c.drawRightString(width - margin - 5, y, f"-{discount_amount:.2f}")
            y -= 13
        if shipping_charges > 0:
            c.drawString(totals_x, y, "Shipping / Freight:")
            c.drawRightString(width - margin - 5, y, f"{shipping_charges:.2f}")
            y -= 13

        c.setFillColor(primary_color)
        c.rect(totals_x - 5, y - 16, (width - margin) - (totals_x - 5), 18, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont(self.bold_font, 9.5)
        c.drawString(totals_x, y - 12, "Total Order Value:")
        c.drawRightString(width - margin - 5, y - 12, f"{total_amount:.2f}")
        y -= 24

        # 8. Amount in Words
        c.setFillColor(text_dark)
        c.setFont(self.bold_font, 8)
        c.drawString(margin, y, "Amount in Words:")
        c.setFont(self.default_font, 8)
        for wl_i, w_ln in enumerate(words_lines):
            c.drawString(margin + 86, y - (wl_i * 10.5), w_ln)
        y -= (len(words_lines) * 10.5 + 10.0)

        # 9. Terms / Notes (Left) and Signature (Right) with non-overlapping columns & footer guard
        notes_val = str(data.get("notes") or "").strip()
        terms_val = (
            str(getattr(branding, "terms_and_conditions", None) or getattr(branding, "footer_text", None) or "").strip()
            if branding
            else ""
        )
        sig_w = 160.0
        sig_x = width - margin - sig_w
        left_col_w = (sig_x - margin) - 16.0

        left_blocks: list[tuple[str, str, float, colors.Color]] = []
        if notes_val:
            nf = self._get_font(notes_val, False)
            left_blocks.append(("Notes:", self.bold_font, 8.0, primary_color))
            for n_ln in (simpleSplit(notes_val, nf, 7.6, left_col_w) or [notes_val]):
                left_blocks.append((n_ln, nf, 7.6, text_muted))
        if terms_val:
            tf = self._get_font(terms_val, False)
            left_blocks.append(("Terms & Instructions:", self.bold_font, 8.0, primary_color))
            for t_ln in (simpleSplit(terms_val, tf, 7.6, left_col_w) or [terms_val]):
                left_blocks.append((t_ln, tf, 7.6, text_muted))
        if not left_blocks:
            left_blocks.append(("Notes / Terms: N/A", self.default_font, 7.6, text_muted))

        has_sig_img = bool(
            branding
            and getattr(branding, "show_signature", False)
            and getattr(branding, "signature_image_url", None)
        )
        approved_by = str(data.get("approved_by_name") or "").strip()
        left_h = len(left_blocks) * 10.5
        sig_block_h = 56.0 + (24.0 if has_sig_img else 0.0) + (10.0 if approved_by else 0.0)
        bottom_block_h = max(left_h, sig_block_h)

        if y - bottom_block_h < 46.0:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        # Left column: Notes & Terms
        ly = y
        for b_txt, b_fnt, b_sz, b_col in left_blocks:
            c.setFont(b_fnt, b_sz)
            c.setFillColor(b_col)
            c.drawString(margin, ly, b_txt)
            ly -= 10.5

        # Right column: Authorized Signatory Block
        sig_top_y = y
        c.setFont(self.bold_font, 8)
        c.setFillColor(text_dark)
        sig_for_label = f"For {biz_name[:26]}" if biz_name != "N/A" else "Authorized Approval"
        c.drawCentredString(sig_x + sig_w / 2.0, sig_top_y, sig_for_label)

        sig_line_y = sig_top_y - (44.0 if has_sig_img else 28.0)
        if has_sig_img:
            self._prepare_and_draw_logo(
                c,
                branding.signature_image_url,
                sig_x + (sig_w + 90.0) / 2.0,
                sig_top_y - 8.0,
                max_w=90.0,
                max_h=26.0,
            )

        c.setStrokeColor(colors.HexColor("#94A3B8"))
        c.setLineWidth(0.6)
        c.line(sig_x, sig_line_y, sig_x + sig_w, sig_line_y)

        c.setFont(self.bold_font, 7.5)
        c.setFillColor(primary_color)
        c.drawCentredString(sig_x + sig_w / 2.0, sig_line_y - 10.0, "Authorized Signatory")
        if approved_by:
            c.setFont(self.default_font, 7.2)
            c.setFillColor(text_dark)
            c.drawCentredString(sig_x + sig_w / 2.0, sig_line_y - 20.0, f"Approved by: {approved_by}"[:34])

    def _render_debit_note(self, data: Dict[str, Any], branding: Optional[BrandingContext]) -> bytes:
        """Renders an A4 Debit Note / Purchase Order Return PDF using ReportLab with Amber Orange styling."""
        buffer = io.BytesIO()
        c = NumberedReportCanvas(buffer, pagesize=A4, pageCompression=0)
        biz_name = (
            (branding.business_name if branding and getattr(branding, "business_name", None) else None)
            or str(data.get("store_name") or data.get("warehouse_name") or "").strip()
        )
        c._footer_left = f"{biz_name[:34]} | Debit Note / PO Return" if biz_name else "Debit Note / PO Return"
        if branding and getattr(branding, "footer_text", None):
            c._footer_center = str(branding.footer_text)[:75]
        else:
            c._footer_center = "Subject to commercial vendor return terms"
        c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")
        self._draw_debit_note(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _draw_debit_note(self, c: canvas.Canvas, data: Dict[str, Any], branding: Optional[BrandingContext]):
        """Draws a branded Debit Note / Return to Vendor slip with full wrapping, Store/Warehouse visibility, and multi-page guards."""
        width, height = A4
        margin = 36

        theme = THEMES.get("amber") or THEMES["credit_note"]
        custom_primary = getattr(branding, "primary_color", None) if branding else None
        primary_color = colors.HexColor(custom_primary) if custom_primary else theme.primary_color
        box_bg = theme.bg_light_color             # Soft Cream Amber #FFFBEB
        border_color = theme.border_color         # #FDE68A
        text_dark = colors.HexColor("#1E293B")
        text_muted = colors.HexColor("#64748B")

        biz_name = (
            (getattr(branding, "business_name", None) if branding else None)
            or str(data.get("store_name") or data.get("warehouse_name") or "N/A")
        ).strip() or "N/A"
        biz_addr = str(getattr(branding, "address", None) or "").strip() if branding else ""
        biz_gstin = str(getattr(branding, "gstin", None) or "").strip() if branding else ""
        show_gstin = bool(getattr(branding, "show_gstin", False)) if branding else False

        def _fmt_dt(val: Any) -> Optional[str]:
            if not val:
                return None
            if hasattr(val, "strftime"):
                return val.strftime("%d-%m-%Y %H:%M")
            return str(val)[:16]

        ret_num = str(data.get("return_number") or f"POR-{data.get('id', 'N/A')}")
        dn_num = str(data.get("debit_note_number") or ret_num)
        po_num = str(data.get("purchase_order_number") or f"PO #{data.get('purchase_order_id', 'N/A')}")
        created_val = data.get("created_at")
        date_str = created_val.strftime("%d-%m-%Y") if hasattr(created_val, "strftime") else (str(created_val)[:10] if created_val else "N/A")
        ret_status = str(data.get("status") or "REQUESTED").upper()
        reason_meta = str(data.get("reason") or "N/A").strip() or "N/A"

        y = self._draw_transactional_header_and_banner(
            c=c,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            primary_color=primary_color,
            doc_title="DEBIT NOTE / VENDOR RETURN SLIP",
            doc_subtitle=f"Debit Note Ref: {dn_num}",
            meta_rows=[("Return No", ret_num[:24]), ("Original PO", po_num[:24]), ("Date", date_str)],
            status_text=ret_status,
            fallback_biz_name=biz_name,
        )

        # 4. Dynamically Wrapped Origin Facility & Vendor Cards
        card_w = (width - 2 * margin - 12) / 2.0
        card_inner_w = card_w - 16.0

        def _wrap_card_text(text_val: str, font_name: str, font_size: float, max_w: float) -> list[str]:
            lines_out: list[str] = []
            for raw_ln in (simpleSplit(text_val, font_name, font_size, max_w) or [text_val]):
                if c.stringWidth(raw_ln, font_name, font_size) <= max_w:
                    lines_out.append(raw_ln)
                else:
                    chunk = ""
                    for ch in raw_ln:
                        if chunk and c.stringWidth(chunk + ch, font_name, font_size) > max_w:
                            lines_out.append(chunk)
                            chunk = ch
                        else:
                            chunk += ch
                    if chunk:
                        lines_out.append(chunk)
            return lines_out or [text_val]

        left_lines: list[tuple[str, str, float, colors.Color]] = []
        bf = self._get_font(biz_name, True)
        for b_ln in _wrap_card_text(biz_name, bf, 8.5, card_inner_w):
            left_lines.append((b_ln, bf, 8.5, text_dark))
        if biz_addr:
            af = self._get_font(biz_addr, False)
            for a_ln in _wrap_card_text(biz_addr, af, 7.5, card_inner_w):
                left_lines.append((a_ln, af, 7.5, colors.HexColor("#334155")))
        if show_gstin and biz_gstin:
            bgst_txt = f"GSTIN: {biz_gstin}"
            bgf = self._get_font(bgst_txt, False)
            for g_ln in _wrap_card_text(bgst_txt, bgf, 7.5, card_inner_w):
                left_lines.append((g_ln, bgf, 7.5, colors.HexColor("#334155")))
        store_nm = str(data.get("store_name") or "").strip()
        wh_nm = str(data.get("warehouse_name") or "").strip()
        if store_nm:
            sf = self._get_font(f"Store: {store_nm}", False)
            for s_ln in _wrap_card_text(f"Store: {store_nm}", sf, 7.5, card_inner_w):
                left_lines.append((s_ln, sf, 7.5, text_dark))
        if wh_nm:
            wf = self._get_font(f"Warehouse: {wh_nm}", False)
            for w_ln in _wrap_card_text(f"Warehouse: {wh_nm}", wf, 7.5, card_inner_w):
                left_lines.append((w_ln, wf, 7.5, text_dark))
        if not store_nm and not wh_nm:
            left_lines.append(("Origin: N/A", self.default_font, 7.5, text_muted))

        created_by = str(data.get("created_by_name") or "").strip()
        if created_by:
            prep_txt = f"Prepared by: {created_by}"
            pf = self._get_font(prep_txt, False)
            for p_ln in _wrap_card_text(prep_txt, pf, 7.3, card_inner_w):
                left_lines.append((p_ln, pf, 7.3, text_muted))
        approved_by = str(data.get("approved_by_name") or "").strip()
        approved_at_s = _fmt_dt(data.get("approved_at"))
        if approved_by or approved_at_s:
            app_parts = [p for p in (approved_by, approved_at_s) if p]
            app_txt = f"Approved: {' | '.join(app_parts)}"
            apf = self._get_font(app_txt, False)
            for ap_ln in _wrap_card_text(app_txt, apf, 7.3, card_inner_w):
                left_lines.append((ap_ln, apf, 7.3, text_muted))
        completed_at_s = _fmt_dt(data.get("completed_at"))
        if completed_at_s:
            comp_txt = f"Completed: {completed_at_s}"
            cmf = self._get_font(comp_txt, False)
            for cm_ln in _wrap_card_text(comp_txt, cmf, 7.3, card_inner_w):
                left_lines.append((cm_ln, cmf, 7.3, text_muted))

        supplier = data.get("supplier") or {}
        supp_name = str(data.get("supplier_name") or supplier.get("name") or "").strip() or "N/A"
        right_lines: list[tuple[str, str, float, colors.Color]] = []
        snf = self._get_font(supp_name, True)
        for sn_ln in _wrap_card_text(supp_name, snf, 8.5, card_inner_w):
            right_lines.append((sn_ln, snf, 8.5, text_dark))
        s_contact = " | ".join(filter(None, [supplier.get("phone"), supplier.get("email")]))
        if s_contact:
            cf = self._get_font(s_contact, False)
            for c_ln in _wrap_card_text(s_contact, cf, 7.5, card_inner_w):
                right_lines.append((c_ln, cf, 7.5, colors.HexColor("#334155")))
        if supplier.get("gstin"):
            sgst_txt = f"GSTIN: {supplier.get('gstin')}"
            sgf = self._get_font(sgst_txt, False)
            for sg_ln in _wrap_card_text(sgst_txt, sgf, 7.5, card_inner_w):
                right_lines.append((sg_ln, sgf, 7.5, colors.HexColor("#334155")))
        s_addr = str(supplier.get("address") or "").strip()
        if s_addr:
            saf = self._get_font(s_addr, False)
            for sa_ln in _wrap_card_text(s_addr, saf, 7.5, card_inner_w):
                right_lines.append((sa_ln, saf, 7.5, colors.HexColor("#334155")))
        reason_line = f"Return Reason: {reason_meta}"
        rf = self._get_font(reason_line, False)
        for r_ln in _wrap_card_text(reason_line, rf, 7.4, card_inner_w):
            right_lines.append((r_ln, rf, 7.4, text_dark))

        card_line_step = 10.2
        max_card_lines = max(len(left_lines), len(right_lines))
        card_h = max(68.0, 20.0 + max_card_lines * card_line_step)
        supp_x = margin + card_w + 12

        def _draw_running_header(curr_y: float) -> float:
            c.setFont(self._get_font(biz_name, True), 8)
            c.setFillColor(primary_color)
            hdr_left = f"{biz_name[:38]} — Debit Note / PO Return" if biz_name != "N/A" else "Debit Note / PO Return"
            c.drawString(margin, curr_y, hdr_left)
            c.drawRightString(width - margin, curr_y, f"Ref: {dn_num} | Date: {date_str}")
            c.setStrokeColor(colors.HexColor("#E2E8F0"))
            c.setLineWidth(0.5)
            c.line(margin, curr_y - 4, width - margin, curr_y - 4)
            return curr_y - 14

        if y - card_h >= 52.0:
            # Origin Card (Left)
            c.setFillColor(colors.HexColor("#FAFAFA"))
            c.setStrokeColor(border_color)
            c.setLineWidth(0.75)
            c.rect(margin, y - card_h, card_w, card_h, fill=1, stroke=1)
            c.setFillColor(primary_color)
            c.setFont(self.bold_font, 8.2)
            c.drawString(margin + 8, y - 12, "DISPATCHED FROM (ORIGIN)")
            cy_left = y - 24
            for txt_l, fnt_l, fsz_l, col_l in left_lines:
                c.setFont(fnt_l, fsz_l)
                c.setFillColor(col_l)
                c.drawString(margin + 8, cy_left, txt_l)
                cy_left -= card_line_step

            # Vendor Card (Right)
            c.setFillColor(colors.HexColor("#FAFAFA"))
            c.setStrokeColor(border_color)
            c.setLineWidth(0.75)
            c.rect(supp_x, y - card_h, card_w, card_h, fill=1, stroke=1)
            c.setFillColor(primary_color)
            c.setFont(self.bold_font, 8.2)
            c.drawString(supp_x + 8, y - 12, "RETURN TO VENDOR")
            cy_right = y - 24
            for txt_r, fnt_r, fsz_r, col_r in right_lines:
                c.setFont(fnt_r, fsz_r)
                c.setFillColor(col_r)
                c.drawString(supp_x + 8, cy_right, txt_r)
                cy_right -= card_line_step

            y -= (card_h + 10)
        else:
            idx_c = 0
            cont_card = False
            while idx_c < max_card_lines:
                avail_c = y - 52.0
                fit_c = max(1, int((avail_c - 28.0) / card_line_step))
                if avail_c < 40.0:
                    c.showPage()
                    y = height - margin
                    y = _draw_running_header(y)
                    cont_card = True
                    avail_c = y - 52.0
                    fit_c = max(1, int((avail_c - 28.0) / card_line_step))
                end_c = min(max_card_lines, idx_c + fit_c)
                slice_count = end_c - idx_c
                chunk_card_h = max(44.0, 26.0 + slice_count * card_line_step)

                c.setFillColor(colors.HexColor("#FAFAFA"))
                c.setStrokeColor(border_color)
                c.setLineWidth(0.75)
                c.rect(margin, y - chunk_card_h, card_w, chunk_card_h, fill=1, stroke=1)
                c.rect(supp_x, y - chunk_card_h, card_w, chunk_card_h, fill=1, stroke=1)

                c.setFillColor(primary_color)
                c.setFont(self.bold_font, 8.2)
                c.drawString(margin + 8, y - 12, "DISPATCHED FROM (ORIGIN) (Cont.)" if cont_card else "DISPATCHED FROM (ORIGIN)")
                c.drawString(supp_x + 8, y - 12, "RETURN TO VENDOR (Cont.)" if cont_card else "RETURN TO VENDOR")

                cy_chunk = y - 24
                for li in range(idx_c, end_c):
                    if li < len(left_lines):
                        txt_l, fnt_l, fsz_l, col_l = left_lines[li]
                        c.setFont(fnt_l, fsz_l)
                        c.setFillColor(col_l)
                        c.drawString(margin + 8, cy_chunk, txt_l)
                    if li < len(right_lines):
                        txt_r, fnt_r, fsz_r, col_r = right_lines[li]
                        c.setFont(fnt_r, fsz_r)
                        c.setFillColor(col_r)
                        c.drawString(supp_x + 8, cy_chunk, txt_r)
                    cy_chunk -= card_line_step

                y -= (chunk_card_h + 8.0)
                idx_c = end_c
                cont_card = True

        # 5. Table Header & Running Header Helpers
        th_h = 18

        def _draw_dn_table_header(curr_y: float) -> float:
            c.setFillColor(primary_color)
            c.rect(margin, curr_y - th_h, width - 2 * margin, th_h, fill=1, stroke=0)
            c.setFont(self.bold_font, 7.8)
            c.setFillColor(colors.white)
            c.drawString(margin + 4, curr_y - 12.5, "#")
            c.drawString(margin + 18, curr_y - 12.5, "Item / SKU")
            c.drawString(margin + 172, curr_y - 12.5, "Batch No")
            c.drawString(margin + 246, curr_y - 12.5, "Reason")
            c.drawRightString(margin + 416, curr_y - 12.5, "Qty / UOM")
            c.drawRightString(margin + 468, curr_y - 12.5, "Rate (INR)")
            c.drawRightString(width - margin - 5, curr_y - 12.5, "Total (INR)")
            return curr_y - (th_h + 2)

        # Rejection Reason Banner (rendered cleanly when status == rejected)
        rej_reason = str(data.get("rejection_reason") or "").strip()
        if ret_status == "REJECTED" and rej_reason:
            rej_font = self._get_font(rej_reason, False)
            rej_lines = simpleSplit(rej_reason, rej_font, 8.0, (width - 2 * margin) - 16.0) or [rej_reason]
            idx_r = 0
            cont_hdr = False
            while idx_r < len(rej_lines):
                avail = y - 52.0
                max_fit = max(1, int((avail - 20.0) / 10.5))
                if avail < 34.0:
                    c.showPage()
                    y = height - margin
                    y = _draw_running_header(y)
                    cont_hdr = True
                    avail = y - 52.0
                    max_fit = max(1, int((avail - 20.0) / 10.5))
                chunk = rej_lines[idx_r: idx_r + max_fit]
                chunk_h = 20.0 + len(chunk) * 10.5
                c.setFillColor(colors.HexColor("#FEF2F2"))
                c.setStrokeColor(colors.HexColor("#FCA5A5"))
                c.setLineWidth(0.75)
                c.rect(margin, y - chunk_h, width - 2 * margin, chunk_h, fill=1, stroke=1)
                c.setFont(self.bold_font, 8.0)
                c.setFillColor(colors.HexColor("#991B1B"))
                c.drawString(margin + 8, y - 12, "REJECTION REASON (Continued):" if cont_hdr else "REJECTION REASON:")
                c.setFont(rej_font, 8.0)
                c.setFillColor(text_dark)
                for cl_i, cl_txt in enumerate(chunk):
                    c.drawString(margin + 8, y - 23 - cl_i * 10.5, cl_txt)
                y -= (chunk_h + 8.0)
                idx_r += len(chunk)
                cont_hdr = True

        if y < 140:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        y = _draw_dn_table_header(y)

        # 6. Items Rows (wrapped text, real UOM, dynamic row heights)
        items = data.get("items") or []
        for idx, item in enumerate(items, 1):
            p_name = str(item.get("product_name") or f"Product #{item.get('product_id')}")
            sku = str(item.get("product_sku") or "").strip()
            desc = f"{p_name} ({sku})" if sku else p_name
            desc_font = self._get_font(desc, False)
            desc_lines = simpleSplit(desc, desc_font, 7.8, 148.0) or [desc]

            batch = str(item.get("batch_number") or "-").strip() or "-"
            batch_font = self._get_font(batch, False)
            batch_lines = simpleSplit(batch, batch_font, 7.8, 68.0) or [batch]

            reason_str = str(item.get("item_reason") or data.get("reason") or "Return").strip() or "Return"
            r_font = self._get_font(reason_str, False)
            reason_lines = simpleSplit(reason_str, r_font, 7.8, 78.0) or [reason_str]

            max_row_lines = max(len(desc_lines), len(batch_lines), len(reason_lines))
            row_h = max(16.0, 6.0 + max_row_lines * 9.5)

            if y - row_h < 56.0:
                c.showPage()
                y = height - margin
                y = _draw_running_header(y)
                y = _draw_dn_table_header(y)

            if idx % 2 == 0:
                c.setFillColor(box_bg)
                c.rect(margin, y - row_h + 2.0, width - 2 * margin, row_h, fill=1, stroke=0)

            c.setFillColor(text_dark)
            c.setFont(self.default_font, 7.8)
            c.drawString(margin + 4, y - 9.0, str(idx))

            c.setFont(desc_font, 7.8)
            for dl_i, d_ln in enumerate(desc_lines):
                c.drawString(margin + 18, y - 9.0 - (dl_i * 9.5), d_ln)

            c.setFont(batch_font, 7.8)
            for bl_i, b_ln in enumerate(batch_lines):
                c.drawString(margin + 172, y - 9.0 - (bl_i * 9.5), b_ln)

            c.setFont(r_font, 7.8)
            for rl_i, r_ln in enumerate(reason_lines):
                c.drawString(margin + 246, y - 9.0 - (rl_i * 9.5), r_ln)

            qty = item.get("quantity") or 0
            uom_val = str(item.get("unit_of_measure") or "pcs").strip() or "pcs"
            unit_price = float(item.get("unit_price") or 0)
            total = float(item.get("total") or (float(qty) * unit_price))

            c.setFont(self.default_font, 7.8)
            c.drawRightString(margin + 416, y - 9.0, f"{qty} {uom_val}")
            c.drawRightString(margin + 468, y - 9.0, f"{unit_price:.2f}")
            c.drawRightString(width - margin - 5, y - 9.0, f"{total:.2f}")

            y -= row_h

        c.setStrokeColor(border_color)
        c.line(margin, y, width - margin, y)
        y -= 14

        # 7. Total Summary, Wrapped Words, Real Remarks, & Signatory Block (guarded against footer overlap)
        total_amount = float(data.get("total_amount") or 0)
        words = amount_to_indian_words(Decimal(str(total_amount)))
        words_lines = simpleSplit(words, self.default_font, 8.2, (width - 2 * margin) - 122.0) or [words]

        remarks_raw = (
            str(data.get("remarks") or "").strip()
            or (str(getattr(branding, "terms_and_conditions", None) or "").strip() if branding else "")
            or "N/A"
        )
        rem_font = self._get_font(remarks_raw, False)
        rem_lines = _wrap_card_text(f"Remarks: {remarks_raw}", rem_font, 8.0, width - 2 * margin)

        totals_words_needed_h = 14.0 + 26.0 + len(words_lines) * 10.5 + 8.0
        if y - totals_words_needed_h < 46.0:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        totals_x = margin + 300
        c.setFont(self.bold_font, 9)
        c.setFillColor(text_dark)
        c.drawString(totals_x, y, "Total Return Lines:")
        c.drawRightString(width - margin - 5, y, str(len(items)))
        y -= 14

        c.setFillColor(primary_color)
        c.rect(totals_x - 5, y - 16, (width - margin) - (totals_x - 5), 18, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont(self.bold_font, 10)
        c.drawString(totals_x, y - 12, "Total Debit Value:")
        c.drawRightString(width - margin - 5, y - 12, f"INR {total_amount:.2f}")
        y -= 26

        # 8. Amount in Words (fully wrapped)
        c.setFillColor(text_dark)
        c.setFont(self.bold_font, 8.2)
        c.drawString(margin, y, "Debit Amount in Words:")
        c.setFont(self.default_font, 8.2)
        for wl_i, w_ln in enumerate(words_lines):
            c.drawString(margin + 118, y - (wl_i * 10.5), w_ln)
        y -= (len(words_lines) * 10.5 + 8.0)

        # 9. Remarks (real DB / branding data only; no fabricated default claim)
        c.setFont(rem_font, 8.0)
        c.setFillColor(text_muted)
        for rm_i, rm_ln in enumerate(rem_lines):
            if y - 10.5 < 46.0:
                c.showPage()
                y = height - margin
                y = _draw_running_header(y)
                c.setFont(rem_font, 8.0)
                c.setFillColor(text_muted)
            c.drawString(margin, y, rm_ln)
            y -= 10.5
        y -= 10.0

        # 10. Multi-Signatory Handover Block
        if y - 44.0 < 46.0:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        sig_w = (width - 2 * margin - 30) / 3.0
        sig_y = y - 8

        c.setFont(self.bold_font, 8)
        c.setFillColor(text_dark)
        c.drawString(margin, sig_y, "Prepared By")
        c.drawString(margin + sig_w + 15, sig_y, "Carrier / Transporter Sign")
        c.drawString(margin + (sig_w + 15) * 2, sig_y, "Authorized Signatory")

        c.setStrokeColor(border_color)
        c.line(margin, sig_y - 20, margin + sig_w, sig_y - 20)
        c.line(margin + sig_w + 15, sig_y - 20, margin + sig_w * 2 + 15, sig_y - 20)
        c.line(margin + (sig_w + 15) * 2, sig_y - 20, width - margin, sig_y - 20)

        if created_by:
            c.setFont(self.default_font, 7.2)
            c.setFillColor(text_muted)
            c.drawString(margin, sig_y - 30, created_by[:26])
        if approved_by:
            c.setFont(self.default_font, 7.2)
            c.setFillColor(text_muted)
            c.drawString(margin + (sig_w + 15) * 2, sig_y - 30, f"Approved: {approved_by}"[:28])

    def _render_grn(self, data: Dict[str, Any], branding: Optional[BrandingContext]) -> bytes:
        """Renders an A4 Goods Received Note (GRN) PDF using unified NumberedReportCanvas."""
        buffer = io.BytesIO()
        c = NumberedReportCanvas(buffer, pagesize=A4, pageCompression=0)
        biz_name = branding.business_name if branding and branding.business_name else "Retail Store"
        c._footer_left = f"{biz_name} | Goods Received Note (GRN)"
        if branding and branding.footer_text:
            c._footer_center = str(branding.footer_text)[:75]
        else:
            c._footer_center = "Retail-OS INWARD LOGISTICS & INVENTORY"
        c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")
        self._draw_grn(c, data, branding)
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def _draw_grn(self, c: canvas.Canvas, data: Dict[str, Any], branding: Optional[BrandingContext]):
        """Draws a branded Goods Received Note (GRN) matching the unified reference header/banner design."""
        width, height = A4
        margin = 36

        theme = get_theme_for_report("grn")
        custom_primary = getattr(branding, "primary_color", None) if branding else None
        primary_color = colors.HexColor(custom_primary) if custom_primary else theme.primary_color
        box_bg = theme.bg_light_color
        border_color = theme.border_color
        text_dark = colors.HexColor("#1E293B")
        text_muted = colors.HexColor("#64748B")

        biz_name = (
            (getattr(branding, "business_name", None) if branding else None)
            or str(data.get("store_name") or "Retail Store")
        ).strip() or "Retail Store"
        grn_number = str(data.get("grn_number") or "GRN")
        status_text = str(data.get("status") or "PENDING").upper()
        created_val = data.get("created_at")
        date_str = created_val.strftime("%d-%m-%Y %H:%M") if hasattr(created_val, "strftime") else str(created_val or "")[:16]
        po_info = str(data.get("purchase_order_number") or "Direct")
        if data.get("invoice_number"):
            po_info += f" | {data.get('invoice_number')}"

        y = self._draw_transactional_header_and_banner(
            c=c,
            width=width,
            height=height,
            margin=margin,
            branding=branding,
            primary_color=primary_color,
            doc_title="GOODS RECEIVED NOTE (GRN)",
            doc_subtitle="INWARD LOGISTICS & QUALITY VERIFICATION",
            meta_rows=[("GRN Number", grn_number), ("PO / Inv", po_info[:22]), ("Date", date_str)],
            status_text=status_text,
            fallback_biz_name=biz_name,
        )

        # 4. Supplier/Invoice & Destination/Transport Cards
        card_w = (width - 2 * margin - 15) / 2.0
        card_h = 72
        # Supplier Card (Left)
        c.setFillColor(colors.white)
        c.setStrokeColor(border_color)
        c.rect(margin, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(primary_color)
        c.setFont(self.bold_font, 8.2)
        c.drawString(margin + 8, y - 12, "SUPPLIER & INVOICE DETAILS")
        c.setFillColor(text_dark)
        c.setFont(self.bold_font, 8.2)
        c.drawString(margin + 8, y - 24, str(data.get("supplier_name") or "Direct Inward")[:42])
        c.setFont(self.default_font, 7.6)
        c.setFillColor(text_muted)
        c.drawString(margin + 8, y - 36, f"Received By: {data.get('received_by_name') or 'Pending Verification'}"[:48])
        inv_num_str = str(data.get("invoice_number") or "N/A")
        inv_dt_raw = data.get("invoice_date")
        inv_dt_str = (
            inv_dt_raw.strftime("%d-%m-%Y")
            if hasattr(inv_dt_raw, "strftime")
            else (str(inv_dt_raw) if inv_dt_raw else "N/A")
        )
        c.drawString(margin + 8, y - 48, f"Invoice No: {inv_num_str}"[:48])
        c.drawString(margin + 8, y - 60, f"Invoice Date: {inv_dt_str}"[:48])

        # Destination Card (Right)
        dest_x = margin + card_w + 15
        c.setFillColor(colors.white)
        c.setStrokeColor(border_color)
        c.rect(dest_x, y - card_h, card_w, card_h, fill=1, stroke=1)
        c.setFillColor(primary_color)
        c.setFont(self.bold_font, 8.2)
        c.drawString(dest_x + 8, y - 12, "DESTINATION, RECEIPT & TRANSPORT")
        c.setFillColor(text_dark)
        c.setFont(self.bold_font, 8.2)
        c.drawString(dest_x + 8, y - 24, str(data.get("destination") or "Main Storage")[:42])
        rcv_val = data.get("received_at")
        rcv_str = rcv_val.strftime("%d-%m-%Y %H:%M") if hasattr(rcv_val, "strftime") else (date_str or "Pending")
        c.setFont(self.default_font, 7.6)
        c.setFillColor(text_muted)
        c.drawString(dest_x + 8, y - 36, f"Receipt Time: {rcv_str}"[:48])
        t_name = str(data.get("transporter_name") or "").strip() or "N/A"
        v_num = str(data.get("vehicle_number") or "").strip() or "N/A"
        c.drawString(dest_x + 8, y - 48, f"Transporter: {t_name}"[:48])
        c.drawString(dest_x + 8, y - 60, f"Vehicle No: {v_num}"[:48])
        y -= (card_h + 10)

        def _draw_running_header(curr_y: float) -> float:
            c.setFont(self.bold_font, 9)
            c.setFillColor(primary_color)
            c.drawString(margin, curr_y, f"{biz_name[:40]} - GRN {grn_number} (Continued)")
            curr_y -= 6
            c.setStrokeColor(border_color)
            c.line(margin, curr_y, width - margin, curr_y)
            return curr_y - 12

        def _draw_grn_table_header(curr_y: float) -> float:
            c.setFillColor(primary_color)
            c.rect(margin, curr_y - 15, width - 2 * margin, 16, fill=1, stroke=0)
            c.setFillColor(colors.white)
            c.setFont(self.bold_font, 7.6)
            c.drawString(margin + 4, curr_y - 11, "#")
            c.drawString(margin + 20, curr_y - 11, "Product / SKU")
            c.drawString(margin + 172, curr_y - 11, "Batch")
            c.drawString(margin + 239, curr_y - 11, "Expiry")
            c.drawRightString(margin + 324, curr_y - 11, "Ord")
            c.drawRightString(margin + 362, curr_y - 11, "Recv")
            c.drawRightString(margin + 400, curr_y - 11, "Acc")
            c.drawRightString(margin + 438, curr_y - 11, "Rej")
            c.drawRightString(width - margin - 4, curr_y - 11, "Cost (INR)")
            return curr_y - 21

        # Rejection Reason Callout (full multi-line rendering with safe page breaks, only when rejected)
        rej_reason = str(data.get("rejection_reason") or "").strip()
        if status_text == "REJECTED" and rej_reason:
            rej_font = self._get_font(rej_reason, False)
            rej_lines = simpleSplit(rej_reason, rej_font, 8.0, width - 2 * margin - 18) or [rej_reason]
            line_step = 10.5
            footer_safe_y = 58.0
            idx_pos = 0
            is_cont = False
            while idx_pos < len(rej_lines):
                if y - 36.0 < footer_safe_y:
                    c.showPage()
                    y = height - margin
                    y = _draw_running_header(y)

                avail_h = y - footer_safe_y
                max_fit = max(1, int((avail_h - 22.0) // line_step))
                chunk = rej_lines[idx_pos : idx_pos + max_fit]
                rej_box_h = 22.0 + len(chunk) * line_step

                c.setFillColor(colors.HexColor("#FEF2F2"))
                c.setStrokeColor(colors.HexColor("#FCA5A5"))
                c.rect(margin, y - rej_box_h, width - 2 * margin, rej_box_h, fill=1, stroke=1)
                c.setFillColor(colors.HexColor("#B91C1C"))
                c.setFont(self.bold_font, 8.0)
                heading_lbl = "REJECTION REASON (Continued)" if is_cont else "REJECTION REASON"
                c.drawString(margin + 8, y - 12, heading_lbl)
                c.setFillColor(colors.HexColor("#7F1D1D"))
                c.setFont(rej_font, 8.0)
                for r_idx, r_line in enumerate(chunk):
                    c.drawString(margin + 8, y - 24 - (r_idx * line_step), r_line)

                y -= (rej_box_h + 10)
                idx_pos += len(chunk)
                is_cont = True

        if y < 140:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        y = _draw_grn_table_header(y)

        items = data.get("items") or []
        row_h = 17
        for idx, item in enumerate(items, 1):
            if y < 140:
                c.showPage()
                y = height - margin
                y = _draw_running_header(y)
                y = _draw_grn_table_header(y)

            if idx % 2 == 0:
                c.setFillColor(box_bg)
                c.rect(margin, y - row_h, width - 2 * margin, row_h, fill=1, stroke=0)

            c.setFillColor(text_dark)
            c.setFont(self.default_font, 7.6)
            c.drawString(margin + 4, y - 12, str(idx))

            p_name = item.get("product_name") or "Product"
            sku = item.get("product_sku") or ""
            desc = f"{p_name} ({sku})" if sku else str(p_name)
            c.setFont(self._get_font(desc, False), 7.6)
            c.drawString(margin + 20, y - 12, desc[:26])

            c.setFont(self.default_font, 7.6)
            c.drawString(margin + 172, y - 12, str(item.get("batch_number") or "-")[:11])
            c.drawString(margin + 239, y - 12, str(item.get("expiry_date") or "-"))
            c.drawRightString(margin + 324, y - 12, str(item.get("ordered_quantity") or 0))
            c.drawRightString(margin + 362, y - 12, str(item.get("received_quantity") or 0))
            c.drawRightString(margin + 400, y - 12, str(item.get("accepted_quantity") or 0))
            c.drawRightString(margin + 438, y - 12, str(item.get("rejected_quantity") or 0))
            unit_cost = item.get("unit_cost")
            c.drawRightString(width - margin - 4, y - 12, f"{float(unit_cost):.2f}" if unit_cost is not None else "-")
            y -= row_h

        c.setStrokeColor(border_color)
        c.line(margin, y, width - margin, y)
        y -= 12

        if y < 160:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)

        # 5. Summary Box
        totals_x = margin + 245
        total_cost = float(data.get("total_cost_value") or 0)
        c.setFont(self.bold_font, 8.2)
        c.setFillColor(text_dark)
        c.drawString(totals_x, y, "Ord / Recv / Acc / Rej:")
        c.drawRightString(
            width - margin - 4,
            y,
            (
                f"{data.get('total_ordered_quantity', 0)} / "
                f"{data.get('total_received_quantity', 0)} / "
                f"{data.get('total_accepted_quantity', 0)} / "
                f"{data.get('total_rejected_quantity', 0)}"
            ),
        )
        y -= 14

        c.setFillColor(primary_color)
        c.rect(totals_x - 5, y - 16, (width - margin) - (totals_x - 5), 18, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont(self.bold_font, 9.5)
        c.drawString(totals_x, y - 12, "Total Inward Value:")
        c.drawRightString(width - margin - 5, y - 12, f"INR {total_cost:.2f}")
        y -= 26

        # 6. Amount in Words & Terms
        c.setFillColor(text_dark)
        words = amount_to_indian_words(Decimal(str(total_cost)))
        c.setFont(self.bold_font, 8.5)
        c.drawString(margin, y, "Amount in Words:")
        c.setFont(self.default_font, 8.5)
        c.drawString(margin + 90, y, words[:75])
        y -= 14

        terms_text = (getattr(branding, "terms_and_conditions", None) or getattr(branding, "footer_text", None)) if branding else None
        if terms_text:
            t_font = self._get_font(str(terms_text), False)
            c.setFont(t_font, 7.5)
            c.setFillColor(text_muted)
            for t_line in (simpleSplit(f"Terms: {terms_text}", t_font, 7.5, width - 2 * margin) or [])[:2]:
                c.drawString(margin, y, t_line)
                y -= 10

        # 7. Signatory Handover Block
        y -= 8
        if y < 78:
            c.showPage()
            y = height - margin
            y = _draw_running_header(y)
        sig_w = (width - 2 * margin - 30) / 3.0
        sig_y = y - 10
        if branding and getattr(branding, "show_signature", False) and getattr(branding, "signature_image_url", None):
            self._prepare_and_draw_logo(c, branding.signature_image_url, width - margin, sig_y + 16, max_w=90.0, max_h=20.0)

        c.setFont(self.bold_font, 8)
        c.setFillColor(text_dark)
        c.drawString(margin, sig_y, "Driver / Carrier Signature")
        c.drawString(margin + sig_w + 15, sig_y, "QC Inspector Signature")
        c.drawString(margin + (sig_w + 15) * 2, sig_y, "Warehouse Incharge Sign")

        c.setStrokeColor(border_color)
        c.line(margin, sig_y - 20, margin + sig_w, sig_y - 20)
        c.line(margin + sig_w + 15, sig_y - 20, margin + sig_w * 2 + 15, sig_y - 20)
        c.line(margin + (sig_w + 15) * 2, sig_y - 20, width - margin, sig_y - 20)

    def render_coupons_report_pdf(
        self,
        *,
        report_title: str,
        subtitle: str,
        headers: list[str],
        rows: list[list[Any]],
        kpis: list[dict[str, Any]],
        status_filter: str,
        store_name: str,
        total_coupons: int,
        exported_at: str,
        branding: Optional[BrandingContext] = None,
        notes: Optional[list[str]] = None,
        key_takeaways: Optional[list[str]] = None,
        generated_by: str = "Administrator",
    ) -> bytes:
        """Render an isolated A4 Landscape PDF tailored for the 12-column coupons export."""
        page_size = landscape(A4)
        page_w, _ = page_size
        margin_x = 32.0
        printable_width = page_w - (2.0 * margin_x)

        resolved_branding = branding if branding is not None else BrandingContext(business_name="Retail Store")
        biz_name = str(getattr(resolved_branding, "business_name", None) or "Retail Store").strip() or "Retail Store"
        footer_center_text = str(
            getattr(resolved_branding, "footer_text", None)
            or f"{biz_name} - {report_title}"
        )

        class _CouponsLandscapeCanvas(canvas.Canvas):
            def __init__(self, *args, **kwargs):
                kwargs["pageCompression"] = 0
                super().__init__(*args, **kwargs)
                self._saved_page_states: list[dict[str, Any]] = []

            def showPage(self):
                self._saved_page_states.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                if not self._saved_page_states:
                    self.showPage()
                num_pages = len(self._saved_page_states)
                for state in self._saved_page_states:
                    self.__dict__.update(state)
                    self._draw_landscape_footer(num_pages)
                    super().showPage()
                super().save()

            def _draw_landscape_footer(self, page_count: int) -> None:
                self.saveState()
                self.setStrokeColor(colors.HexColor("#CBD5E1"))
                self.setLineWidth(0.6)
                self.line(margin_x, 28, page_w - margin_x, 28)

                self.setFont("Helvetica", 7.5)
                self.setFillColor(colors.HexColor("#64748B"))
                left_txt = "Generated by: RetailOS | Confidential"
                right_txt = f"Page {self._pageNumber} of {page_count} | Printed: {exported_at}"
                self.drawString(margin_x, 15, left_txt)
                self.drawRightString(page_w - margin_x, 15, right_txt)

                left_end = margin_x + self.stringWidth(left_txt, "Helvetica", 7.5) + 14.0
                right_start = (page_w - margin_x) - self.stringWidth(right_txt, "Helvetica", 7.5) - 14.0
                max_center_w = max(60.0, right_start - left_end)
                center_lines = simpleSplit(footer_center_text, "Helvetica", 7.5, max_center_w) or [footer_center_text]
                self.drawCentredString(page_w / 2.0, 15, center_lines[0])
                self.restoreState()

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=page_size,
            leftMargin=margin_x,
            rightMargin=margin_x,
            topMargin=24,
            bottomMargin=40,
        )

        unicode_font = self._ensure_report_unicode_font()
        styles = getSampleStyleSheet()
        normal = styles["Normal"]
        normal.fontName = unicode_font
        cell_style_base = ParagraphStyle(
            "CouponsTableCell",
            parent=normal,
            fontName=unicode_font,
            fontSize=7.4,
            leading=9.2,
            splitLongWords=1,
        )
        hdr_style_base = ParagraphStyle(
            "CouponsTableHeader",
            parent=normal,
            fontName=unicode_font,
            fontSize=7.5,
            leading=9.4,
            splitLongWords=0,
        )

        theme = get_theme_for_report("coupons_export")
        elements: list[Flowable] = []

        logo_url = getattr(resolved_branding, "logo_url", None)
        logo_path = self._validate_logo_path(logo_url)
        elements.append(
            BrandedReportHeader(
                branding=resolved_branding,
                theme=theme,
                width=printable_width,
                logo_path=logo_path,
                unicode_font=unicode_font,
            )
        )
        elements.append(Spacer(1, 6))

        elements.append(
            _ReportHeroBanner(
                title=report_title.upper(),
                subtitle=subtitle,
                theme=theme,
                generated_on=exported_at,
                generated_by=generated_by,
                currency="INR",
                width=printable_width,
                unicode_font=unicode_font,
            )
        )
        elements.append(Spacer(1, 6))

        # Dedicated coupon metadata bar: guarantees Store, Status Filter, Total Coupons, and Exported At stay visible
        meta_cells = [
            Paragraph(
                f"<font size='7.6' color='#0F172A' name='{_pick_report_font(store_name, unicode_font=unicode_font)}'><b>Store:</b> {_xml_escape(store_name)}</font>",
                normal,
            ),
            Paragraph(
                f"<font size='7.6' color='#0F172A' name='Helvetica'><b>Status Filter:</b> {_xml_escape(status_filter)}</font>",
                normal,
            ),
            Paragraph(
                f"<font size='7.6' color='#0F172A' name='Helvetica'><b>Total Coupons:</b> {total_coupons:,}</font>",
                normal,
            ),
            Paragraph(
                f"<font size='7.6' color='#0F172A' name='Helvetica'><b>Exported At:</b> {_xml_escape(exported_at)}</font>",
                normal,
            ),
        ]
        meta_widths = [
            round(printable_width * 0.28, 2),
            round(printable_width * 0.21, 2),
            round(printable_width * 0.19, 2),
            round(printable_width * 0.32, 2),
        ]
        meta_widths[-1] += round(printable_width - sum(meta_widths), 2)
        bg_hex = "#DBEAFE" if theme.name == "Cobalt Blue" else theme.bg_light_hex
        bd_hex = "#93C5FD" if theme.name == "Cobalt Blue" else theme.border_hex
        meta_strip = PlatyTable([meta_cells], colWidths=meta_widths)
        meta_strip.setStyle(
            PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(bg_hex)),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor(bd_hex)),
                ("LINEAFTER", (0, 0), (-2, 0), 0.5, colors.HexColor("#94A3B8")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ])
        )
        elements.append(meta_strip)
        elements.append(Spacer(1, 7))

        # KPI Cards Row
        if kpis:
            tint_configs = {
                "blue": {"bg": "#EFF6FF", "border": "#BFDBFE", "icon_col": "#2563EB", "val_col": "#0F172A"},
                "green": {"bg": "#ECFDF5", "border": "#A7F3D0", "icon_col": "#16A34A", "val_col": "#0F172A"},
                "orange": {"bg": "#FFF7ED", "border": "#FED7AA", "icon_col": "#EA580C", "val_col": "#C2410C"},
                "purple": {"bg": "#F5F3FF", "border": "#DDD6FE", "icon_col": "#7C3AED", "val_col": "#0F172A"},
            }
            gap = 8.0
            n_cards = min(len(kpis), 4)
            card_w = (printable_width - gap * (n_cards - 1)) / n_cards
            kpi_row: list[Any] = []
            kpi_widths: list[float] = []
            for idx, card in enumerate(kpis[:4]):
                cfg = tint_configs.get(card.get("tint") or "blue", tint_configs["blue"])
                lbl = str(card.get("label") or "METRIC").upper()
                raw_v = card.get("value")
                val_str = f"{raw_v:,}" if isinstance(raw_v, int) else str(raw_v if raw_v is not None else "-")
                lbl_f = _pick_report_font(lbl, bold=True, unicode_font=unicode_font)
                val_f = _pick_report_font(val_str, bold=True, unicode_font=unicode_font)
                card_box = PlatyTable(
                    [[
                        Paragraph(
                            f"<para align='left'>"
                            f"<font size='6.8' color='#334155' name='{lbl_f}'><b>{_xml_escape(lbl)}</b></font><br/>"
                            f"<font size='12.5' color='{cfg['val_col']}' name='{val_f}'><b>{_xml_escape(val_str)}</b></font>"
                            f"</para>",
                            normal,
                        )
                    ]],
                    colWidths=[card_w],
                )
                card_box.setStyle(
                    PlatyTableStyle([
                        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(cfg["bg"])),
                        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor(cfg["border"])),
                        ("LEFTPADDING", (0, 0), (-1, -1), 8),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                        ("TOPPADDING", (0, 0), (-1, -1), 5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ])
                )
                kpi_row.append(card_box)
                kpi_widths.append(card_w)
                if idx < n_cards - 1:
                    kpi_row.append("")
                    kpi_widths.append(gap)
            kpi_tbl = PlatyTable([kpi_row], colWidths=kpi_widths)
            kpi_tbl.setStyle(
                PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ])
            )
            elements.append(kpi_tbl)
            elements.append(Spacer(1, 7))

        # Section heading
        sec_icon = Drawing(14, 14)
        sec_icon.add(Rect(1, 2, 12, 3, rx=1, ry=1, fillColor=theme.primary_color, strokeColor=None))
        sec_icon.add(Rect(1, 6.5, 12, 3, rx=1, ry=1, fillColor=theme.secondary_color, strokeColor=None))
        sec_icon.add(Rect(1, 11, 12, 2.5, rx=1, ry=1, fillColor=colors.HexColor("#F59E0B"), strokeColor=None))
        sec_hdr = PlatyTable(
            [[sec_icon, Paragraph(f"<font size='9.5' color='#0F172A' name='Helvetica-Bold'><b>{_xml_escape(report_title)} Details</b></font>", normal)]],
            colWidths=[18.0, printable_width - 18.0],
        )
        sec_hdr.setStyle(
            PlatyTableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ])
        )
        elements.append(sec_hdr)

        # 12-column landscape widths proportioned to fill printable_width cleanly without clipping
        base_widths = [72.0, 143.89, 56.0, 56.0, 58.0, 62.0, 46.0, 44.0, 56.0, 58.0, 58.0, 68.0]
        if len(headers) == len(base_widths):
            scale = printable_width / sum(base_widths)
            col_ws = [round(w * scale, 2) for w in base_widths]
            col_ws[1] += round(printable_width - sum(col_ws), 2)
        else:
            col_ws = self._compute_col_widths(headers, printable_width, is_indexed=False)

        col_alignments = {
            0: "left",
            1: "left",
            2: "left",
            3: "right",
            4: "right",
            5: "right",
            6: "right",
            7: "right",
            8: "right",
            9: "center",
            10: "center",
            11: "center",
        }
        status_col_idx = len(headers) - 1

        h_cells = []
        for hi, h in enumerate(headers):
            align = col_alignments.get(hi, "left")
            hf = _pick_report_font(h, bold=True, unicode_font=unicode_font)
            h_cells.append(
                Paragraph(
                    f"<para align='{align}'><font size='7.5' color='#FFFFFF' name='{hf}'><b>{_xml_escape(h)}</b></font></para>",
                    hdr_style_base,
                )
            )
        t_data: list[list[Any]] = [h_cells]

        num_cols = len(headers)
        if rows:
            for r in rows:
                row_cells: list[Any] = []
                for ci in range(num_cols):
                    val = r[ci] if ci < len(r) else ""
                    val_s = str(val if val is not None else "")
                    if ci == status_col_idx and _resolve_status_pill_colors(val_s):
                        pill_w = min(col_ws[ci] - 8.0, 60.0)
                        row_cells.append(
                            _StatusPillFlowable(
                                val_s,
                                width=pill_w,
                                height=13.5,
                                unicode_font=unicode_font,
                            )
                        )
                    else:
                        if isinstance(val, int) and not isinstance(val, bool):
                            disp = f"{val:,}"
                        elif isinstance(val, (float, Decimal)):
                            disp = f"{float(val):,.2f}"
                        else:
                            disp = val_s
                        align = col_alignments.get(ci, "left")
                        vf = _pick_report_font(disp, bold=False, unicode_font=unicode_font)
                        row_cells.append(
                            Paragraph(
                                f"<para align='{align}'><font size='7.4' color='#1E293B' name='{vf}'>{_xml_escape(disp)}</font></para>",
                                cell_style_base,
                            )
                        )
                t_data.append(row_cells)
        else:
            empty_msg = "No coupon records found matching the selected filters."
            empty_row: list[Any] = [
                Paragraph(
                    f"<para align='center'><font size='8.0' color='#64748B'>{_xml_escape(empty_msg)}</font></para>",
                    normal,
                )
            ] + ["" for _ in range(num_cols - 1)]
            t_data.append(empty_row)

        navy_bg = colors.HexColor("#172554") if theme.name == "Cobalt Blue" else theme.secondary_color
        tbl = PlatyTable(t_data, colWidths=col_ws, repeatRows=1)
        t_styles: list[Any] = [
            ("BACKGROUND", (0, 0), (-1, 0), navy_bg),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("TOPPADDING", (0, 0), (-1, 0), 3.6),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 3.6),
            ("TOPPADDING", (0, 1), (-1, -1), 2.4),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 2.4),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ]
        if not rows:
            t_styles.append(("SPAN", (0, 1), (-1, 1)))
            t_styles.append(("TOPPADDING", (0, 1), (-1, 1), 12.0))
            t_styles.append(("BOTTOMPADDING", (0, 1), (-1, 1), 12.0))
        tbl.setStyle(PlatyTableStyle(t_styles))
        elements.append(tbl)

        if notes or key_takeaways:
            elements.append(Spacer(1, 7))
            footer_notes = [n for n in (list(notes or []) + list(key_takeaways or [])) if n]
            note_lines = [f"<font size='7.4' color='#334155' name='Helvetica'>- &nbsp;{_xml_escape(n)}</font>" for n in footer_notes[:4]]
            summary_box = PlatyTable(
                [[Paragraph("<br/>".join(note_lines), normal)]],
                colWidths=[printable_width],
            )
            summary_box.setStyle(
                PlatyTableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EFF6FF")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#BFDBFE")),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ])
            )
            elements.append(summary_box)

        doc.build(elements, canvasmaker=_CouponsLandscapeCanvas)
        buffer.seek(0)
        return buffer.getvalue()

    def render_delivery_report_pdf(self, payload: dict[str, Any]) -> bytes:
        """Render a DB-backed A4 Landscape Delivery Management PDF with real Store/Business details and no mock fallbacks."""
        page_size = landscape(A4)
        page_w, _page_h = page_size
        margin_x = 28.0
        printable_width = page_w - 2.0 * margin_x

        report_title = str(payload.get("report_title") or "Delivery Management Report").strip()
        subtitle = str(payload.get("subtitle") or "Order Fulfillment, Dispatch & Delivery Tracking Summary").strip()
        generated_at = str(payload.get("generated_at") or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"))
        status_filter = str(payload.get("status_filter") or "All")
        date_filter = str(payload.get("date_filter") or "All Dates")
        total_records = int(payload.get("total_records") or 0)
        store_ctx = dict(payload.get("store_context") or {})
        store_breakdown = list(payload.get("store_breakdown") or [])
        kpis = list(payload.get("kpis") or [])
        records = list(payload.get("records") or [])

        business_name = str(store_ctx.get("business_name") or "").strip()
        store_label = str(store_ctx.get("store_label") or "All Stores").strip()
        is_multi_store = bool(store_ctx.get("is_multi_store"))
        address = str(store_ctx.get("address") or "").strip()
        phone = str(store_ctx.get("phone") or "").strip()
        email = str(store_ctx.get("email") or "").strip()
        gstin = str(store_ctx.get("gstin") or "").strip()
        show_gstin = bool(store_ctx.get("show_gstin", True))
        footer_text = str(store_ctx.get("footer_text") or "").strip()
        logo_url = store_ctx.get("logo_path")

        footer_left_text = business_name or (store_label if not is_multi_store else "") or "Delivery Management Report"
        footer_center_text = footer_text or report_title.upper()

        class _DeliveryLandscapeCanvas(canvas.Canvas):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._saved_page_states: list[dict[str, Any]] = []

            def showPage(self):
                self._saved_page_states.append(dict(self.__dict__))
                self._startPage()

            def save(self):
                if not self._saved_page_states:
                    self.showPage()
                num_pages = len(self._saved_page_states)
                for state in self._saved_page_states:
                    self.__dict__.update(state)
                    self._draw_delivery_footer(num_pages)
                    super().showPage()
                super().save()

            def _draw_delivery_footer(self, page_count: int) -> None:
                self.saveState()
                self.setStrokeColor(colors.HexColor("#CBD5E1"))
                self.setLineWidth(0.6)
                self.line(margin_x, 28, page_w - margin_x, 28)

                self.setFont("Helvetica", 7.5)
                self.setFillColor(colors.HexColor("#64748B"))
                right_txt = f"Page {self._pageNumber} of {page_count} | {generated_at}"
                right_w = self.stringWidth(right_txt, "Helvetica", 7.5)
                max_left_w = max(80.0, (page_w - 2.0 * margin_x) * 0.36)
                left_lines = simpleSplit(footer_left_text, "Helvetica", 7.5, max_left_w) or [footer_left_text]
                left_txt = left_lines[0]

                self.drawString(margin_x, 15, left_txt)
                self.drawRightString(page_w - margin_x, 15, right_txt)

                left_end = margin_x + self.stringWidth(left_txt, "Helvetica", 7.5) + 12.0
                right_start = (page_w - margin_x) - right_w - 12.0
                max_center_w = max(60.0, right_start - left_end)
                center_lines = simpleSplit(footer_center_text, "Helvetica", 7.5, max_center_w) or [footer_center_text]
                self.drawCentredString(page_w / 2.0, 15, center_lines[0])
                self.restoreState()

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=page_size,
            leftMargin=margin_x,
            rightMargin=margin_x,
            topMargin=24,
            bottomMargin=40,
        )

        unicode_font = self._ensure_report_unicode_font()
        styles = getSampleStyleSheet()
        normal = styles["Normal"]
        normal.fontName = unicode_font
        cell_style_base = ParagraphStyle(
            "DeliveryTableCell",
            parent=normal,
            fontName=unicode_font,
            fontSize=7.2,
            leading=9.0,
            splitLongWords=1,
        )
        hdr_style_base = ParagraphStyle(
            "DeliveryTableHeader",
            parent=normal,
            fontName=unicode_font,
            fontSize=7.4,
            leading=9.2,
            splitLongWords=0,
        )

        theme = get_theme_for_report("deliveries_export")
        elements: list[Flowable] = []

        # 1. Real Store / Business Header (no mock defaults)
        left_w = round(printable_width * 0.56, 2)
        right_w = round(printable_width - left_w, 2)

        display_org = business_name or (store_label if not is_multi_store else "Tenant Summary")
        org_lines = [
            f"<font size='11.5' color='#0F172A' name='{_pick_report_font(display_org, bold=True, unicode_font=unicode_font)}'><b>{_xml_escape(display_org)}</b></font>"
        ]
        if not is_multi_store:
            org_lines.append(
                f"<font size='8.0' color='#1E3A8A' name='{_pick_report_font(store_label, bold=True, unicode_font=unicode_font)}'><b>Store:</b> {_xml_escape(store_label)}</font>"
            )
            org_lines.append(
                f"<font size='7.4' color='#334155' name='{_pick_report_font(address or 'N/A', unicode_font=unicode_font)}'><b>Address:</b> {_xml_escape(address or 'N/A')}</font>"
            )
            contact_parts = [
                f"<b>Phone:</b> {_xml_escape(phone or 'N/A')}",
                f"<b>Email:</b> {_xml_escape(email or 'N/A')}",
            ]
            contact_line = " &nbsp;|&nbsp; ".join(contact_parts)
            org_lines.append(
                f"<font size='7.4' color='#334155' name='{_pick_report_font(contact_line, unicode_font=unicode_font)}'>{contact_line}</font>"
            )
            if show_gstin:
                org_lines.append(
                    f"<font size='7.4' color='#334155' name='Helvetica'><b>GSTIN:</b> {_xml_escape(gstin or 'N/A')}</font>"
                )
        else:
            org_lines.append(
                f"<font size='8.0' color='#1E3A8A' name='Helvetica-Bold'><b>Scope:</b> All Stores ({len(store_breakdown)} Active in Export)</font>"
            )
            if address:
                org_lines.append(
                    f"<font size='7.4' color='#334155' name='{_pick_report_font(address, unicode_font=unicode_font)}'><b>Registered Office:</b> {_xml_escape(address)}</font>"
                )
            tenant_contacts = []
            if phone:
                tenant_contacts.append(f"<b>Phone:</b> {_xml_escape(phone)}")
            if email:
                tenant_contacts.append(f"<b>Email:</b> {_xml_escape(email)}")
            if show_gstin and gstin:
                tenant_contacts.append(f"<b>GSTIN:</b> {_xml_escape(gstin)}")
            if tenant_contacts:
                joined_tc = " &nbsp;|&nbsp; ".join(tenant_contacts)
                org_lines.append(
                    f"<font size='7.4' color='#334155' name='{_pick_report_font(joined_tc, unicode_font=unicode_font)}'>{joined_tc}</font>"
                )

        org_para = Paragraph("<br/>".join(org_lines), cell_style_base)
        logo_path = self._validate_logo_path(logo_url)
        loaded_logo = _load_clean_logo_image(logo_path, max_w=72.0, max_h=46.0) if logo_path else None
        if loaded_logo is not None:
            img_reader, lw, lh = loaded_logo
            logo_flow = PlatyImage(logo_path, width=lw, height=lh)
            left_cell: Any = PlatyTable(
                [[logo_flow, org_para]],
                colWidths=[lw + 8.0, max(120.0, left_w - lw - 20.0)],
            )
            left_cell.setStyle(
                PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ])
            )
        else:
            left_cell = org_para

        right_lines = [
            f"<font size='12.5' color='#1E3A8A' name='Helvetica-Bold'><b>{_xml_escape(report_title.upper())}</b></font>",
            f"<font size='7.8' color='#475569' name='Helvetica'>{_xml_escape(subtitle)}</font>",
            f"<font size='7.4' color='#334155' name='Helvetica'><b>Generated:</b> {_xml_escape(generated_at)}</font>",
            f"<font size='7.4' color='#334155' name='Helvetica'><b>Status:</b> {_xml_escape(status_filter)} &nbsp;|&nbsp; <b>Total Records:</b> {total_records:,}</font>",
        ]
        right_cell = Paragraph(f"<para align='right'>{'<br/>'.join(right_lines)}</para>", cell_style_base)

        header_card = PlatyTable([[left_cell, right_cell]], colWidths=[left_w, right_w])
        header_card.setStyle(
            PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#CBD5E1")),
                ("LINEABOVE", (0, 0), (-1, 0), 3.0, colors.HexColor("#1E3A8A")),
                ("LINEBEFORE", (1, 0), (1, 0), 0.5, colors.HexColor("#CBD5E1")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
            ])
        )
        elements.append(header_card)
        elements.append(Spacer(1, 5))

        # 2. Applied Filter Metadata Strip
        meta_cells = [
            Paragraph(
                f"<font size='7.4' color='#0F172A' name='{_pick_report_font(store_label, unicode_font=unicode_font)}'><b>Store Filter:</b> {_xml_escape(store_label)}</font>",
                cell_style_base,
            ),
            Paragraph(
                f"<font size='7.4' color='#0F172A' name='Helvetica'><b>Status Filter:</b> {_xml_escape(status_filter)}</font>",
                cell_style_base,
            ),
            Paragraph(
                f"<font size='7.4' color='#0F172A' name='Helvetica'><b>Date Filter:</b> {_xml_escape(date_filter)}</font>",
                cell_style_base,
            ),
            Paragraph(
                f"<font size='7.4' color='#0F172A' name='Helvetica'><b>Total Records:</b> {total_records:,}</font>",
                cell_style_base,
            ),
        ]
        meta_widths = [
            round(printable_width * 0.28, 2),
            round(printable_width * 0.19, 2),
            round(printable_width * 0.35, 2),
        ]
        meta_widths.append(round(printable_width - sum(meta_widths), 2))
        meta_strip = PlatyTable([meta_cells], colWidths=meta_widths)
        meta_strip.setStyle(
            PlatyTableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EFF6FF")),
                ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#93C5FD")),
                ("LINEAFTER", (0, 0), (-2, 0), 0.5, colors.HexColor("#BFDBFE")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4.0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4.0),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ])
        )
        elements.append(meta_strip)
        elements.append(Spacer(1, 6))

        # 3. KPI Summary Strip
        if kpis:
            tint_configs = {
                "blue": {"bg": "#EFF6FF", "border": "#BFDBFE", "val_col": "#0F172A"},
                "green": {"bg": "#ECFDF5", "border": "#A7F3D0", "val_col": "#0F172A"},
                "orange": {"bg": "#FFF7ED", "border": "#FED7AA", "val_col": "#C2410C"},
                "purple": {"bg": "#F5F3FF", "border": "#DDD6FE", "val_col": "#0F172A"},
            }
            gap = 8.0
            n_cards = min(len(kpis), 4)
            card_w = (printable_width - gap * (n_cards - 1)) / n_cards
            kpi_row: list[Any] = []
            kpi_widths: list[float] = []
            for idx, card in enumerate(kpis[:4]):
                cfg = tint_configs.get(card.get("tint") or "blue", tint_configs["blue"])
                lbl = str(card.get("label") or "METRIC").upper()
                raw_v = card.get("value")
                val_str = f"{raw_v:,}" if isinstance(raw_v, int) else str(raw_v if raw_v is not None else "-")
                card_box = PlatyTable(
                    [[
                        Paragraph(
                            f"<para align='left'>"
                            f"<font size='6.8' color='#334155' name='Helvetica-Bold'><b>{_xml_escape(lbl)}</b></font><br/>"
                            f"<font size='12.0' color='{cfg['val_col']}' name='Helvetica-Bold'><b>{_xml_escape(val_str)}</b></font>"
                            f"</para>",
                            normal,
                        )
                    ]],
                    colWidths=[card_w],
                )
                card_box.setStyle(
                    PlatyTableStyle([
                        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(cfg["bg"])),
                        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor(cfg["border"])),
                        ("LEFTPADDING", (0, 0), (-1, -1), 8),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
                    ])
                )
                kpi_row.append(card_box)
                kpi_widths.append(card_w)
                if idx < n_cards - 1:
                    kpi_row.append("")
                    kpi_widths.append(gap)
            kpi_tbl = PlatyTable([kpi_row], colWidths=kpi_widths)
            kpi_tbl.setStyle(
                PlatyTableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ])
            )
            elements.append(kpi_tbl)
            elements.append(Spacer(1, 6))

        # 4. Participating Stores Breakdown (only for multi-store exports when stores exist)
        if is_multi_store and store_breakdown:
            elements.append(
                Paragraph(
                    "<font size='8.5' color='#0F172A' name='Helvetica-Bold'><b>Participating Store Details</b></font>",
                    normal,
                )
            )
            elements.append(Spacer(1, 3))
            sb_widths = [
                135.0,
                255.0,
                165.0,
                110.0,
                round(printable_width - (135.0 + 255.0 + 165.0 + 110.0), 2),
            ]
            sb_headers = ["Store Name", "Store Address", "Phone / Email", "GSTIN", "Deliveries"]
            sb_rows: list[list[Any]] = [
                [
                    Paragraph(
                        f"<para align='{'right' if hi == 4 else 'left'}'><font size='7.2' color='#FFFFFF' name='Helvetica-Bold'><b>{_xml_escape(h)}</b></font></para>",
                        hdr_style_base,
                    )
                    for hi, h in enumerate(sb_headers)
                ]
            ]
            for st_item in store_breakdown:
                st_title = st_item["store_name"]
                if st_item.get("store_code"):
                    st_title = f"{st_title} ({st_item['store_code']})"
                st_addr = st_item.get("address") or "N/A"
                contact_items = [x for x in (st_item.get("phone"), st_item.get("email")) if x]
                st_contact = " | ".join(contact_items) if contact_items else "N/A"
                st_gstin = (st_item.get("gstin") or "N/A") if show_gstin else "N/A"
                st_cnt = f"{st_item.get('delivery_count', 0)} ({st_item.get('delivered_count', 0)} delivered)"
                sb_rows.append([
                    Paragraph(f"<font size='7.1' color='#0F172A' name='{_pick_report_font(st_title, bold=True, unicode_font=unicode_font)}'><b>{_xml_escape(st_title)}</b></font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#334155' name='{_pick_report_font(st_addr, unicode_font=unicode_font)}'>{_xml_escape(st_addr)}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#334155' name='{_pick_report_font(st_contact, unicode_font=unicode_font)}'>{_xml_escape(st_contact)}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#334155' name='Helvetica'>{_xml_escape(st_gstin)}</font>", cell_style_base),
                    Paragraph(f"<para align='right'><font size='7.1' color='#0F172A' name='Helvetica'>{_xml_escape(st_cnt)}</font></para>", cell_style_base),
                ])
            sb_tbl = PlatyTable(sb_rows, colWidths=sb_widths, repeatRows=1, splitByRow=1)
            sb_tbl.setStyle(
                PlatyTableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
                ])
            )
            elements.append(sb_tbl)
            elements.append(Spacer(1, 7))

        # 5. Main Delivery Records Table
        elements.append(
            Paragraph(
                "<font size='9.0' color='#0F172A' name='Helvetica-Bold'><b>Delivery Dispatch Records</b></font>",
                normal,
            )
        )
        elements.append(Spacer(1, 4))

        col_headers = [
            "Del ID",
            "Order / Store",
            "Customer",
            "Delivery Address",
            "Agent / Courier",
            "Tracking No.",
            "Status",
            "Timeline",
            "Charges",
            "Payment",
            "Remarks",
        ]
        col_widths = [36.0, 82.0, 80.0, 112.0, 76.0, 64.0, 60.0, 86.0, 44.0, 60.0]
        col_widths.append(round(printable_width - sum(col_widths), 2))

        header_row = [
            Paragraph(
                f"<para align='{'center' if hi in (0, 6) else ('right' if hi == 8 else 'left')}'><font size='7.3' color='#FFFFFF' name='Helvetica-Bold'><b>{_xml_escape(h)}</b></font></para>",
                hdr_style_base,
            )
            for hi, h in enumerate(col_headers)
        ]
        t_data: list[list[Any]] = [header_row]

        def _fmt_dt(dt_val: Any) -> str:
            if not dt_val:
                return ""
            return dt_val.strftime("%Y-%m-%d %H:%M")

        if records:
            for rec in records:
                del_id_txt = str(rec.get("delivery_id") or "-")
                order_parts = []
                if rec.get("order_number"):
                    order_parts.append(f"<b>{_xml_escape(rec['order_number'])}</b>")
                if rec.get("order_id") is not None:
                    order_parts.append(f"Order #{rec['order_id']}")
                if rec.get("store_name"):
                    order_parts.append(_xml_escape(rec["store_name"]))
                order_html = "<br/>".join(order_parts) or "-"

                cust_parts = []
                if rec.get("customer_name"):
                    cust_parts.append(f"<b>{_xml_escape(rec['customer_name'])}</b>")
                if rec.get("customer_phone"):
                    cust_parts.append(_xml_escape(rec["customer_phone"]))
                cust_html = "<br/>".join(cust_parts) or "-"

                addr_txt = rec.get("delivery_address") or "-"

                agent_parts = []
                if rec.get("delivery_person"):
                    agent_parts.append(f"<b>{_xml_escape(rec['delivery_person'])}</b>")
                if rec.get("partner_name") and rec["partner_name"] != rec.get("delivery_person"):
                    agent_parts.append(_xml_escape(rec["partner_name"]))
                if rec.get("delivery_method"):
                    agent_parts.append(_xml_escape(rec["delivery_method"]))
                if rec.get("zone_name"):
                    agent_parts.append(f"Zone: {_xml_escape(rec['zone_name'])}")
                agent_html = "<br/>".join(agent_parts) or "-"

                tracking_txt = rec.get("tracking_number") or "-"

                raw_status = str(rec.get("status") or "").strip()
                disp_status = raw_status.replace("_", " ").title() if raw_status else "-"
                if raw_status and _resolve_status_pill_colors(raw_status):
                    status_cell: Any = _StatusPillFlowable(
                        disp_status,
                        width=col_widths[6] - 8.0,
                        height=13.5,
                        unicode_font=unicode_font,
                    )
                else:
                    status_cell = Paragraph(
                        f"<para align='center'><font size='7.1' color='#1E293B' name='Helvetica'>{_xml_escape(disp_status)}</font></para>",
                        cell_style_base,
                    )

                date_parts = []
                if rec.get("created_at"):
                    date_parts.append(f"Crd: {_fmt_dt(rec['created_at'])}")
                if rec.get("assigned_at"):
                    date_parts.append(f"Asg: {_fmt_dt(rec['assigned_at'])}")
                if rec.get("pickup_at"):
                    date_parts.append(f"Pkp: {_fmt_dt(rec['pickup_at'])}")
                if rec.get("delivered_at"):
                    date_parts.append(f"Del: {_fmt_dt(rec['delivered_at'])}")
                timeline_html = "<br/>".join(date_parts) or "-"

                charges_val = rec.get("delivery_charges")
                charges_txt = f"INR {charges_val:.2f}" if charges_val is not None else "-"

                pay_parts = []
                if rec.get("payment_status"):
                    pay_parts.append(_xml_escape(rec["payment_status"]))
                if rec.get("cod_amount") is not None:
                    pay_parts.append(f"INR {rec['cod_amount']:.2f}")
                pay_html = "<br/>".join(pay_parts) or "-"

                remarks_txt = rec.get("remarks") or "-"

                t_data.append([
                    Paragraph(f"<para align='center'><font size='7.2' color='#0F172A' name='Helvetica-Bold'><b>{_xml_escape(del_id_txt)}</b></font></para>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='{_pick_report_font(order_html, unicode_font=unicode_font)}'>{order_html}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='{_pick_report_font(cust_html, unicode_font=unicode_font)}'>{cust_html}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='{_pick_report_font(addr_txt, unicode_font=unicode_font)}'>{_xml_escape(addr_txt)}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='{_pick_report_font(agent_html, unicode_font=unicode_font)}'>{agent_html}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='{_pick_report_font(tracking_txt, unicode_font=unicode_font)}'>{_xml_escape(tracking_txt)}</font>", cell_style_base),
                    status_cell,
                    Paragraph(f"<font size='6.9' color='#334155' name='Helvetica'>{timeline_html}</font>", cell_style_base),
                    Paragraph(f"<para align='right'><font size='7.1' color='#1E293B' name='Helvetica'>{_xml_escape(charges_txt)}</font></para>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#1E293B' name='Helvetica'>{pay_html}</font>", cell_style_base),
                    Paragraph(f"<font size='7.1' color='#334155' name='{_pick_report_font(remarks_txt, unicode_font=unicode_font)}'>{_xml_escape(remarks_txt)}</font>", cell_style_base),
                ])
        else:
            empty_msg = "No delivery records found matching the selected filters."
            empty_font = _pick_report_font(empty_msg, unicode_font=unicode_font)
            empty_row: list[Any] = [
                Paragraph(
                    f"<para align='center'><font size='8.0' color='#64748B' name='{empty_font}'>{_xml_escape(empty_msg)}</font></para>",
                    normal,
                )
            ] + ["" for _ in range(len(col_headers) - 1)]
            t_data.append(empty_row)

        navy_bg = colors.HexColor("#172554") if theme.name == "Cobalt Blue" else theme.secondary_color
        tbl = PlatyTable(t_data, colWidths=col_widths, repeatRows=1, splitByRow=1)
        t_styles: list[Any] = [
            ("BACKGROUND", (0, 0), (-1, 0), navy_bg),
            ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
            ("VALIGN", (0, 1), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, 0), 3.6),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 3.6),
            ("TOPPADDING", (0, 1), (-1, -1), 2.4),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 2.4),
            ("LEFTPADDING", (0, 0), (-1, -1), 3.5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3.5),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ]
        if not records:
            t_styles.append(("SPAN", (0, 1), (-1, 1)))
            t_styles.append(("TOPPADDING", (0, 1), (-1, 1), 12.0))
            t_styles.append(("BOTTOMPADDING", (0, 1), (-1, 1), 12.0))
        tbl.setStyle(PlatyTableStyle(t_styles))
        elements.append(tbl)

        doc.build(elements, canvasmaker=_DeliveryLandscapeCanvas)
        buffer.seek(0)
        return buffer.getvalue()

