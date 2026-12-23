from datetime import datetime
from decimal import Decimal
import base64
import html as _html
import io
from pathlib import Path as _Path
from typing import Any, Callable, Literal, Optional

PrinterType = Literal["epson", "tvs", "generic"]
PaperWidth = Literal["80mm", "58mm"]


def resolve_paper_width(paper_width: Optional[str] = None, document_template: Optional[str] = None) -> PaperWidth:
    pw = str(paper_width or "").strip().lower()
    if pw in ("58", "58mm"):
        return "58mm"
    if pw in ("80", "80mm"):
        return "80mm"
    if str(document_template or "").strip().lower() == "thermal_58mm":
        return "58mm"
    return "80mm"


def resolve_thermal_columns(printer_type: PrinterType = "epson", paper_width: PaperWidth = "80mm") -> int:
    """Standard Font A printable columns: 32 (58mm), 42 (TVS 80mm), 48 (Epson TM-T82X / generic 80mm)."""
    if paper_width == "58mm":
        return 32
    if printer_type == "tvs":
        return 42
    return 48


def _sanitize_escpos_text(text: str, encoding: str = "cp437") -> str:
    """Replace currency/Unicode punctuation unsupported by thermal hardware codepages (e.g. Epson CP437)."""
    cleaned = (
        str(text or "")
        .replace("₹", "Rs.")
        .replace("–", "-")
        .replace("—", "-")
        .replace("•", "*")
        .replace("’", "'")
        .replace("‘", "'")
        .replace("“", '"')
        .replace("”", '"')
    )
    if encoding.lower() == "cp437":
        return cleaned.encode("cp437", errors="replace").decode("cp437")
    return cleaned


def _esc_init() -> str:
    return "\x1b\x40"


def _esc_cut() -> str:
    # Feed paper slightly past cutter and perform standard partial cut (GS V 66 0 — works on Epson TM-T82X, TVS, Star, Generic)
    return "\n\n\n\x1d\x56\x42\x00"


def _esc_bold(on: bool) -> str:
    return "\x1b\x45\x01" if on else "\x1b\x45\x00"


def _esc_double_height(on: bool) -> str:
    return "\x1d\x21\x11" if on else "\x1d\x21\x00"


def _esc_align(mode: int) -> str:
    return f"\x1b\x61{chr(mode)}"


def _esc_drawer_kick() -> bytes:
    """Standard Epson/ESC-POS RJ11 Pin-2 cash drawer pulse."""
    return b"\x1b\x70\x00\x19\xfa"


def _escpos_qr_bytes(data: str, module_size: int = 5) -> bytes:
    """Native ESC/POS Model 2 QR Code (GS ( k) supported on Epson TM-T82X & modern 80mm/58mm printers."""
    payload = str(data or "").strip().encode("utf-8", errors="ignore")
    if not payload or len(payload) > 700:
        return b""
    size_byte = max(3, min(8, int(module_size)))
    p_len = len(payload) + 3
    pL = p_len & 0xFF
    pH = (p_len >> 8) & 0xFF
    return b"".join([
        b"\x1b\x61\x01",                                  # Center align
        b"\x1d\x28\x6b\x04\x00\x31\x41\x32\x00",          # Model 2
        b"\x1d\x28\x6b\x03\x00\x31\x43" + bytes([size_byte]),  # Module size
        b"\x1d\x28\x6b\x03\x00\x31\x45\x31",              # Error correction level M
        b"\x1d\x28\x6b" + bytes([pL, pH]) + b"\x31\x50\x30" + payload,  # Store data
        b"\x1d\x28\x6b\x03\x00\x31\x51\x30",              # Print QR
        b"\n",
    ])


def _escpos_code128_bytes(value: str, height: int = 56) -> bytes:
    """Native ESC/POS Code128 Barcode (GS k 73) with HRI text below, supported by Epson TM-T82X."""
    clean = "".join(ch for ch in str(value or "").strip() if 32 <= ord(ch) <= 126)[:32]
    if not clean:
        return b""
    data_bytes = b"{B" + clean.encode("ascii")
    return b"".join([
        b"\x1b\x61\x01",                      # Center align
        b"\x1d\x48\x02",                      # HRI below barcode
        b"\x1d\x68" + bytes([max(24, min(160, int(height)))]),
        b"\x1d\x77\x02",                      # Bar width = 2 dots
        b"\x1d\x6b\x49" + bytes([len(data_bytes)]) + data_bytes,
        b"\n",
    ])


def render_escpos_raster_bytes(
    png_bytes: bytes,
    *,
    cut: bool = True,
    open_cash_drawer: bool = False,
    chunk_rows: int = 128,
) -> bytes:
    """
    Convert thermal PNG receipt into universal ESC/POS GS v 0 monochrome raster commands.
    Chunked into 128-row strips so it prints reliably across ALL thermal printers (Epson TM-T82X,
    TVS, Star, Xprinter, Rongta, Rugtek, Bluetooth & low-RAM 58mm/80mm printers), preserving
    logos, rupee symbols, tables, QR codes, and Code128 barcodes identically.
    """
    from PIL import Image, ImageOps

    img = Image.open(io.BytesIO(png_bytes)).convert("L")
    w, h = img.size
    if w % 8 != 0:
        padded_w = ((w + 7) // 8) * 8
        img = ImageOps.expand(img, border=(0, 0, padded_w - w, 0), fill=255)
        w = padded_w
    row_bytes = w // 8
    xL = row_bytes & 0xFF
    xH = (row_bytes >> 8) & 0xFF

    # Threshold grayscale to 1-bit packed bytes (175 keeps downscaled 58mm text/barcodes sharp)
    bw = img.point(lambda p: 0 if p < 175 else 255, mode="1")
    # Convert to '1' and invert because PIL mode '1' uses 0 for black and 255 for white, whereas GS v 0 uses 1 for black
    inverted = bw.point(lambda p: 1 if p == 0 else 0, mode="L").convert("1")
    raw_bits = inverted.tobytes()

    chunks: list[bytes] = [b"\x1b\x40"]
    if open_cash_drawer:
        chunks.append(_esc_drawer_kick())

    for y0 in range(0, h, chunk_rows):
        rows = min(chunk_rows, h - y0)
        yL = rows & 0xFF
        yH = (rows >> 8) & 0xFF
        start = y0 * row_bytes
        end = start + rows * row_bytes
        chunks.append(b"\x1d\x76\x30\x00" + bytes([xL, xH, yL, yH]) + raw_bits[start:end])

    if cut:
        chunks.append(b"\n\n\n\n\x1d\x56\x42\x00")
    return b"".join(chunks)


def _line(text: str, width: int = 32) -> str:
    return text[:width] + "\n"


def build_scannable_qr_pil(qr_data: str, target_px: int = 180):
    """
    Build an ISO-18004 compliant QR image using an exact integer module size (box_size)
    and standard 4-module white quiet zone (border=4) with zero fractional resampling.
    """
    import qrcode as _qr_mod

    probe = _qr_mod.QRCode(
        error_correction=_qr_mod.constants.ERROR_CORRECT_M,
        box_size=1,
        border=4,
    )
    probe.add_data(str(qr_data))
    probe.make(fit=True)
    total_modules = len(probe.modules) + 8
    box_size = max(2, min(6, int(target_px // max(total_modules, 1))))

    qr_obj = _qr_mod.QRCode(
        error_correction=_qr_mod.constants.ERROR_CORRECT_M,
        box_size=box_size,
        border=4,
    )
    qr_obj.add_data(str(qr_data))
    qr_obj.make(fit=True)
    return qr_obj.make_image(fill_color="black", back_color="white").convert("RGB")


def format_store_address_line(
    address: Optional[str],
    city: Optional[str] = None,
    state: Optional[str] = None,
    pincode: Optional[str] = None,
) -> str:
    """Format full thermal header address including city & pincode when not already in address."""
    base = str(address or "").strip().rstrip(",")
    parts: list[str] = [base] if base else []
    low = base.lower()
    if city and str(city).strip() and str(city).strip().lower() not in low:
        parts.append(str(city).strip())
    elif not base and state and str(state).strip():
        parts.append(str(state).strip())
    joined = ", ".join(parts)
    pin_str = str(pincode or "").strip()
    if pin_str and pin_str not in joined:
        joined = f"{joined} - {pin_str}" if joined else pin_str
    return joined


def _fmt_indian_number(value: Any, decimals: int = 2) -> str:
    """Format decimal with Indian numbering commas (e.g., 1,24,500.00)."""
    dec = Decimal(str(value or 0)).quantize(Decimal("0.01") if decimals == 2 else Decimal("1"))
    sign = "-" if dec < 0 else ""
    dec = abs(dec)
    s = f"{dec:.{decimals}f}"
    if "." in s:
        int_part, frac_part = s.split(".")
        frac_str = f".{frac_part}"
    else:
        int_part = s
        frac_str = ""
    if len(int_part) <= 3:
        return f"{sign}{int_part}{frac_str}"
    last3 = int_part[-3:]
    rest = int_part[:-3]
    groups = []
    while rest:
        groups.append(rest[-2:])
        rest = rest[:-2]
    groups.reverse()
    return f"{sign}{','.join(groups)},{last3}{frac_str}"


def _fmt_curr(value: Any, curr: str = "₹", signed: bool = False) -> str:
    dec = Decimal(str(value or 0)).quantize(Decimal("0.01"))
    if dec < 0:
        return f"-{curr}{_fmt_indian_number(abs(dec))}"
    prefix = "+" if (signed and dec > 0) else ""
    return f"{prefix}{curr}{_fmt_indian_number(dec)}"


def _fmt_qty(value: Any) -> str:
    dec = Decimal(str(value or 0))
    if dec == dec.to_integral_value():
        return str(int(dec))
    return f"{dec.normalize():f}"


def _fmt_pct_label(tax_amt: Decimal, taxable_amt: Decimal) -> str:
    if taxable_amt <= Decimal("0.00") or tax_amt <= Decimal("0.00"):
        return ""
    pct = (tax_amt / taxable_amt * Decimal("100")).quantize(Decimal("0.01"))
    if pct == pct.to_integral_value():
        return f" ({int(pct)}%)"
    s = f"{pct:.2f}".rstrip("0").rstrip(".")
    return f" ({s}%)"


def _fmt_item_gst_pct(rate: Decimal) -> str:
    r = Decimal(str(rate or 0)).quantize(Decimal("0.01"))
    if r <= Decimal("0.00"):
        return "0%"
    if r == r.to_integral_value():
        return f"{int(r)}%"
    return f"{f'{r:.2f}'.rstrip('0').rstrip('.')}%"


def _format_thermal_datetime(
    dt_val: Any,
    date_format: str = "DD/MM/YYYY",
    time_format: str = "12h",
) -> str:
    if not isinstance(dt_val, datetime):
        return str(dt_val or "")
    df = (date_format or "DD-MM-YYYY").upper()
    if "YYYY-MM-DD" in df:
        d_fmt = "%Y-%m-%d"
    elif "MM/DD/YYYY" in df:
        d_fmt = "%m/%d/%Y"
    elif "DD/MM/YYYY" in df:
        d_fmt = "%d-%m-%Y"
    else:
        d_fmt = "%d-%m-%Y"
    t_fmt = "%H:%M" if str(time_format or "").lower() == "24h" else "%I:%M %p"
    return dt_val.strftime(f"{d_fmt} {t_fmt}")


def _wrap_text_lines(text: str, max_chars: int) -> list[str]:
    words = str(text or "").split()
    if not words:
        return []
    limit = max(1, int(max_chars))
    lines: list[str] = []
    cur = ""
    for w in words:
        if len(w) > limit:
            if cur:
                lines.append(cur)
                cur = ""
            for i in range(0, len(w), limit):
                chunk = w[i:i + limit]
                if len(chunk) == limit and i + limit < len(w):
                    lines.append(chunk)
                else:
                    cur = chunk
        elif not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= limit:
            cur = f"{cur} {w}"
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _wrap_measured_lines(
    text: str,
    max_width: float,
    measure_width: Callable[[str], float],
) -> list[str]:
    """Wrap text to fit strictly within `max_width`, splitting long unbroken tokens cleanly."""
    words = str(text or "").split()
    if not words:
        return []
    limit = max(10.0, float(max_width))
    lines: list[str] = []
    cur = ""

    def _push_long_token(tok: str) -> str:
        buf = ""
        for ch in tok:
            cand = buf + ch
            if buf and measure_width(cand) > limit:
                lines.append(buf)
                buf = ch
            else:
                buf = cand
        return buf

    for w in words:
        if not cur:
            if measure_width(w) <= limit:
                cur = w
            else:
                cur = _push_long_token(w)
        else:
            cand = f"{cur} {w}"
            if measure_width(cand) <= limit:
                cur = cand
            else:
                lines.append(cur)
                if measure_width(w) <= limit:
                    cur = w
                else:
                    cur = _push_long_token(w)
    if cur:
        lines.append(cur)
    return lines


def _compute_thermal_table_layout(
    items: list[dict[str, Any]],
    content_w: float,
    left_x: float,
    base_sz: float,
    min_sz: float,
    min_item_w: float,
    base_gap: float,
    measure_fn: Callable[[str, bool, float], float],
) -> dict[str, Any]:
    """
    Compute guaranteed non-overlapping column positions for the 6-column thermal item table.
    - Dynamically sizes Qty, GST, MRP, Rate, Amount from actual formatted values + headers.
    - Uses single-row layout whenever Item retains >= `min_item_w` (gently scaling font if needed).
    - Automatically switches to a 2-line stacked layout when amounts/qty are too wide so neither
      numbers nor product names ever overlap or get truncated.
    """
    formatted_rows = [
        {
            "qty": _fmt_qty(it["qty"]),
            "gst": it["gst_label"],
            "mrp": _fmt_indian_number(it["mrp"]),
            "rate": _fmt_indian_number(it["rate"]),
            "amt": _fmt_indian_number(it["amt"]),
        }
        for it in items
    ]
    cols = [("qty", "Qty"), ("gst", "GST"), ("mrp", "MRP"), ("rate", "Rate"), ("amt", "Amount")]

    def _measure_cols(font_sz: float) -> dict[str, float]:
        widths: dict[str, float] = {}
        for key, hdr in cols:
            max_w = measure_fn(hdr, True, font_sz)
            for row in formatted_rows:
                cw = measure_fn(row[key], False, font_sz)
                if cw > max_w:
                    max_w = cw
            widths[key] = max_w
        return widths

    # 1. Try single-row 6-column layout at decreasing candidate font sizes
    candidates: list[float] = []
    for factor in (1.0, 0.93, 0.86):
        cand = base_sz * factor
        if cand >= min_sz - 1e-6:
            candidates.append(cand)
    if not candidates or abs(candidates[-1] - min_sz) > 1e-4:
        candidates.append(min_sz)

    for font_sz in candidates:
        gap = max(base_gap * 0.72, base_gap * (font_sz / max(base_sz, 1e-6)))
        widths = _measure_cols(font_sz)
        num_block_w = sum(widths.values()) + 5.0 * gap
        item_w = content_w - num_block_w
        if item_w >= min_item_w:
            amt_r = left_x + content_w
            rate_r = amt_r - widths["amt"] - gap
            mrp_r = rate_r - widths["rate"] - gap
            gst_r = mrp_r - widths["mrp"] - gap
            qty_r = gst_r - widths["gst"] - gap
            return {
                "mode": "single",
                "font_sz": font_sz,
                "gap": gap,
                "widths": widths,
                "rows": formatted_rows,
                "item_max_w": item_w,
                "qty_r": qty_r,
                "gst_r": gst_r,
                "mrp_r": mrp_r,
                "rate_r": rate_r,
                "amt_r": amt_r,
            }

    # 2. Fallback: 2-line stacked layout (full-width product name + full-width 5 numeric columns)
    stacked_candidates = list(candidates) + [min_sz * 0.88, min_sz * 0.78]
    chosen_sz = stacked_candidates[-1]
    chosen_widths = _measure_cols(chosen_sz)
    chosen_gap = base_gap * 0.65

    for font_sz in stacked_candidates:
        min_gap = max(base_gap * 0.65, base_gap * (font_sz / max(base_sz, 1e-6)))
        widths = _measure_cols(font_sz)
        if sum(widths.values()) + 4.0 * min_gap <= content_w:
            chosen_sz = font_sz
            chosen_widths = widths
            chosen_gap = (content_w - sum(widths.values())) / 4.0
            break
    else:
        # Extreme multi-crore safety net: scale proportionally to fit within content_w
        needed = sum(chosen_widths.values()) + 4.0 * chosen_gap
        if needed > content_w and needed > 0:
            ratio = (content_w * 0.98) / needed
            chosen_sz = max(2.0, chosen_sz * ratio)
            chosen_widths = _measure_cols(chosen_sz)
            chosen_gap = max(1.0, (content_w - sum(chosen_widths.values())) / 4.0)

    amt_r = left_x + content_w
    rate_r = amt_r - chosen_widths["amt"] - chosen_gap
    mrp_r = rate_r - chosen_widths["rate"] - chosen_gap
    gst_r = mrp_r - chosen_widths["mrp"] - chosen_gap
    qty_r = gst_r - chosen_widths["gst"] - chosen_gap

    return {
        "mode": "stacked",
        "font_sz": chosen_sz,
        "gap": chosen_gap,
        "widths": chosen_widths,
        "rows": formatted_rows,
        "item_max_w": content_w,
        "qty_r": qty_r,
        "gst_r": gst_r,
        "mrp_r": mrp_r,
        "rate_r": rate_r,
        "amt_r": amt_r,
    }


def render_code128_png_bytes(value: str, width: int = 400, height: int = 50) -> bytes:
    """Render a crisp 1D Code128 barcode PNG for receipt numbers using ReportLab Code128."""
    from PIL import Image, ImageDraw
    from reportlab.graphics.barcode import code128

    clean_val = str(value or "").strip() or "0"
    b = code128.Code128(clean_val)
    b.validate()
    b.encode()
    decomposed = b.decompose()

    # Calculate total bar modules: lowercase a..d = space 1..4, uppercase A..D = bar 1..4
    width_map = {"a": 1, "b": 2, "c": 3, "d": 4, "A": 1, "B": 2, "C": 3, "D": 4}
    total_units = sum(width_map.get(ch, 0) for ch in decomposed)
    if total_units <= 0:
        raise ValueError("Invalid Code128 sequence")

    quiet_units = 8
    unit_px = max(1.0, (width - 16) / float(total_units + 2 * quiet_units))
    actual_w = max(width, int((total_units + 2 * quiet_units) * unit_px) + 4)

    img = Image.new("RGB", (actual_w, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    cursor_x = float(quiet_units) * unit_px
    for ch in decomposed:
        units = width_map.get(ch, 0)
        if units <= 0:
            continue
        w_px = float(units) * unit_px
        if ch.isupper():
            x0 = int(round(cursor_x))
            x1 = max(x0 + 1, int(round(cursor_x + w_px)))
            draw.rectangle([(x0, 2), (x1 - 1, height - 3)], fill=(15, 15, 15))
        cursor_x += w_px

    if img.width > width:
        img = img.resize((width, height), Image.NEAREST)

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out.read()


def resolve_logo_file(logo_url: Optional[str]) -> Optional[_Path]:
    """Locate an uploaded logo file across relative/repo upload roots."""
    if not logo_url:
        return None
    raw = str(logo_url).strip()
    if not raw or raw.startswith("http://") or raw.startswith("https://") or raw.startswith("data:"):
        return None
    if raw.startswith("uploads/"):
        sub = raw[len("uploads/"):]
    elif raw.startswith("/uploads/"):
        sub = raw[len("/uploads/"):]
    else:
        sub = raw
    candidates = [
        _Path(raw).resolve(),
        (_Path("retail-saas") / raw).resolve(),
        (_Path(__file__).resolve().parents[2] / "uploads" / sub).resolve(),
        (_Path(__file__).resolve().parents[3] / "uploads" / sub).resolve(),
        (_Path(__file__).resolve().parents[1] / "uploads" / sub).resolve(),
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _draw_cart_icon_pil(draw: Any, cx: int, y: int) -> int:
    """Draw a minimal black-outline shopping cart icon at centered top (matching thermal template)."""
    # Handle & top frame
    draw.line([(cx - 26, y + 6), (cx - 18, y + 6), (cx - 12, y + 26), (cx + 16, y + 26), (cx + 22, y + 12), (cx - 16, y + 12)], fill=(20, 20, 20), width=2)
    # Bag arch inside basket
    draw.arc([(cx - 6, y + 4), (cx + 10, y + 16)], start=180, end=360, fill=(20, 20, 20), width=2)
    # Bottom axle & wheels
    draw.line([(cx - 12, y + 26), (cx - 14, y + 32), (cx + 16, y + 32)], fill=(20, 20, 20), width=2)
    draw.ellipse([(cx - 12, y + 34), (cx - 4, y + 42)], outline=(20, 20, 20), width=2)
    draw.ellipse([(cx + 8, y + 34), (cx + 16, y + 42)], outline=(20, 20, 20), width=2)
    return 48


def _cart_icon_svg() -> str:
    return (
        '<svg width="42" height="36" viewBox="0 0 48 42" fill="none" '
        'xmlns="http://www.w3.org/2000/svg" style="display:inline-block;margin-bottom:4px;">'
        '<path d="M4 6H12L17 26H38L43 13H14" stroke="#111" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M21 13C21 8.5 31 8.5 31 13" stroke="#111" stroke-width="2.2" stroke-linecap="round"/>'
        '<path d="M17 26L15 31H38" stroke="#111" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>'
        '<circle cx="19" cy="36" r="3" stroke="#111" stroke-width="2.2"/>'
        '<circle cx="34" cy="36" r="3" stroke="#111" stroke-width="2.2"/>'
        '</svg>'
    )


def _compute_thermal_breakdown(ctx: dict[str, Any]) -> dict[str, Any]:
    """Compute consistent dynamic MRP, GST%, item discount, taxable value, tax rates, and payment figures."""
    items_norm: list[dict[str, Any]] = []
    gross_mrp_total = Decimal("0.00")
    selling_total = Decimal("0.00")
    mrp_savings_items = Decimal("0.00")

    for raw in ctx.get("items", []):
        name = str(raw.get("product_name") or raw.get("name") or "Item").strip()
        qty = Decimal(str(raw.get("quantity") or 1))
        rate = Decimal(str(raw.get("unit_price") or 0))
        mrp = Decimal(str(raw.get("mrp") if raw.get("mrp") is not None else rate))
        if mrp < rate:
            mrp = rate
        item_disc = Decimal(str(raw.get("discount_amount") or 0)).quantize(Decimal("0.01"))
        line_amt = raw.get("line_amount")
        if line_amt is not None:
            amt = Decimal(str(line_amt)).quantize(Decimal("0.01"))
        else:
            amt = max(Decimal("0.00"), (qty * rate - item_disc)).quantize(Decimal("0.01"))

        raw_gst_rate = raw.get("gst_rate")
        if raw_gst_rate is None:
            raw_gst_rate = raw.get("tax_rate")
        if raw_gst_rate is not None:
            gst_rate = Decimal(str(raw_gst_rate)).quantize(Decimal("0.01"))
        else:
            item_tax_amt = Decimal(str(raw.get("gst_amount") or raw.get("tax_amount") or 0))
            if item_tax_amt > Decimal("0.00") and amt > Decimal("0.00"):
                gst_rate = ((item_tax_amt / amt) * Decimal("100")).quantize(Decimal("0.01"))
            else:
                gst_rate = Decimal("0.00")

        gross_mrp_total += (qty * mrp).quantize(Decimal("0.01"))
        selling_total += amt
        mrp_savings_items += max(Decimal("0.00"), ((mrp - rate) * qty).quantize(Decimal("0.01")))
        items_norm.append({
            "name": name,
            "qty": qty,
            "gst_rate": gst_rate,
            "gst_label": _fmt_item_gst_pct(gst_rate),
            "mrp": mrp,
            "rate": rate,
            "amt": amt,
        })

    inv_discount = Decimal(str(ctx.get("discount_amount") or 0)).quantize(Decimal("0.01"))
    subtotal_ctx = Decimal(str(ctx.get("subtotal") or selling_total)).quantize(Decimal("0.01"))
    cgst = Decimal(str(ctx.get("cgst_amount") or 0)).quantize(Decimal("0.01"))
    sgst = Decimal(str(ctx.get("sgst_amount") or 0)).quantize(Decimal("0.01"))
    igst = Decimal(str(ctx.get("igst_amount") or 0)).quantize(Decimal("0.01"))
    # Split combined GST/tax_amount automatically if cgst/sgst/igst weren't stored individually
    raw_tax_total = Decimal(str(ctx.get("gst_amount") or ctx.get("tax_amount") or 0)).quantize(Decimal("0.01"))
    if (cgst + sgst + igst) == Decimal("0.00") and raw_tax_total > Decimal("0.00"):
        if ctx.get("same_state") is False:
            igst = raw_tax_total
        else:
            cgst = (raw_tax_total / Decimal("2")).quantize(Decimal("0.01"))
            sgst = (raw_tax_total - cgst).quantize(Decimal("0.01"))
    total_gst = (cgst + sgst + igst).quantize(Decimal("0.01"))
    round_off = Decimal(str(ctx.get("round_off") or 0)).quantize(Decimal("0.01"))
    grand_total = Decimal(str(ctx.get("total_amount") or 0)).quantize(Decimal("0.01"))

    has_mrp_savings = mrp_savings_items > Decimal("0.00")
    display_subtotal = gross_mrp_total if has_mrp_savings else subtotal_ctx
    display_discount = (mrp_savings_items + inv_discount).quantize(Decimal("0.01"))
    taxable_value = max(Decimal("0.00"), (subtotal_ctx - inv_discount)).quantize(Decimal("0.01"))

    total_mrp_savings = ctx.get("total_mrp_savings")
    if total_mrp_savings is None:
        total_mrp_savings_dec = display_discount
    else:
        total_mrp_savings_dec = Decimal(str(total_mrp_savings)).quantize(Decimal("0.01"))

    has_gst = bool(ctx.get("gstin")) or total_gst > Decimal("0.00")
    doc_title = str(ctx.get("doc_title") or ("TAX INVOICE / CASH RECEIPT" if has_gst else "CASH RECEIPT / RETAIL BILL"))

    # Payment modes & tendered/change
    raw_modes = [str(m).strip() for m in (ctx.get("payment_modes") or []) if str(m).strip()]
    uniq_modes: list[str] = []
    for m in raw_modes:
        label = m.upper() if m.lower() in {"upi", "emi", "cod", "unpaid"} else m.replace("_", " ").title()
        if label not in uniq_modes:
            uniq_modes.append(label)
    mode_str = " / ".join(uniq_modes) if uniq_modes else "UNPAID"

    if ctx.get("amount_tendered") is not None:
        paid_val = Decimal(str(ctx.get("amount_tendered"))).quantize(Decimal("0.01"))
    elif ctx.get("paid_amount") is not None:
        paid_val = Decimal(str(ctx.get("paid_amount"))).quantize(Decimal("0.01"))
    else:
        paid_val = Decimal("0.00") if mode_str == "UNPAID" else grand_total
    change_val = Decimal(str(ctx.get("change_due") or 0)).quantize(Decimal("0.01"))

    phone_s = str(ctx.get("store_phone") or "").strip()
    gstin_s = str(ctx.get("gstin") or "").strip()
    header_parts = []
    if phone_s:
        header_parts.append(f"Ph: {phone_s}")
    if gstin_s:
        header_parts.append(f"GSTIN: {gstin_s}")
    contact_gstin_line = " | ".join(header_parts)

    store_name_s = str(ctx.get("store_name") or "Retail Store").strip()
    raw_footer = str(ctx.get("footer_text") or "").strip()
    footer_note = raw_footer if raw_footer else f"Thank you for shopping with {store_name_s}."

    return {
        "items": items_norm,
        "has_mrp_savings": has_mrp_savings,
        "display_subtotal": display_subtotal,
        "display_discount": display_discount,
        "taxable_value": taxable_value,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_gst": total_gst,
        "round_off": round_off,
        "grand_total": grand_total,
        "total_mrp_savings": total_mrp_savings_dec,
        "has_gst": has_gst,
        "doc_title": doc_title,
        "mode_str": mode_str,
        "paid_val": paid_val,
        "change_val": change_val,
        "contact_gstin_line": contact_gstin_line,
        "footer_note": footer_note,
        "store_address_line": format_store_address_line(
            ctx.get("store_address"),
            ctx.get("store_city"),
            ctx.get("store_state"),
            ctx.get("store_pincode"),
        ),
    }


def _ttf_supports_char(font_path: _Path, ch: str) -> bool:
    """Verify via TTF cmap or Pillow mask comparison (against .notdef) that a font contains `ch`."""
    if not ch:
        return True
    try:
        from fontTools.ttLib import TTFont as _FTFont
        tt = _FTFont(str(font_path), fontNumber=0)
        cmap = tt.getBestCmap() or {}
        tt.close()
        return ord(ch) in cmap
    except Exception:
        pass
    try:
        from PIL import ImageFont
        f = ImageFont.truetype(str(font_path), 16)
        return pil_font_supports_char(f, ch)
    except Exception:
        return False


def pil_font_supports_char(font_obj: Any, ch: str) -> bool:
    """Detect whether a Pillow font actually has a glyph for `ch` (rejecting .notdef tofu boxes)."""
    if not ch:
        return True
    try:
        # Compare rendered mask against an unassigned sentinel codepoint (\uffff) which always renders .notdef
        m_ch = bytes(font_obj.getmask(ch))
        m_missing = bytes(font_obj.getmask("\uffff"))
        if not m_ch:
            return False
        if m_ch == m_missing:
            return False
        return True
    except Exception:
        return False


def _candidate_font_pairs() -> list[tuple[_Path, _Path]]:
    """Ordered list of (bold_ttf_path, regular_ttf_path) candidates across repo, Linux, matplotlib, and Windows."""
    app_dir = _Path(__file__).resolve().parents[1]
    repo_dir = app_dir.parent
    pairs: list[tuple[_Path, _Path]] = [
        # 1. Repo-bundled DejaVuSans (100% consistent across Linux/Docker & Windows, includes U+20B9 Rupee)
        (app_dir / "fonts" / "DejaVuSans-Bold.ttf", app_dir / "fonts" / "DejaVuSans.ttf"),
        (repo_dir / "fonts" / "DejaVuSans-Bold.ttf", repo_dir / "fonts" / "DejaVuSans.ttf"),
        # 2. Linux system fonts installed in Docker (fonts-dejavu-core / fonts-noto-core)
        (_Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), _Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")),
        (_Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"), _Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf")),
        (_Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"), _Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf")),
        (_Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"), _Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf")),
    ]
    try:
        import matplotlib as _mpl
        mpl_ttf = _Path(_mpl.get_data_path()) / "fonts" / "ttf"
        pairs.append((mpl_ttf / "DejaVuSans-Bold.ttf", mpl_ttf / "DejaVuSans.ttf"))
    except Exception:
        pass
    pairs.extend([
        (_Path("C:/Windows/Fonts/arialbd.ttf"), _Path("C:/Windows/Fonts/arial.ttf")),
        (_Path("C:/Windows/Fonts/segoeuib.ttf"), _Path("C:/Windows/Fonts/segoeui.ttf")),
        (_Path("arialbd.ttf"), _Path("arial.ttf")),
    ])
    return pairs


def resolve_thermal_font_paths(require_char: str = "₹") -> tuple[Optional[_Path], Optional[_Path]]:
    """Return (bold_path, regular_path) prioritizing fonts that genuinely contain `require_char`."""
    fallback_pair: tuple[Optional[_Path], Optional[_Path]] = (None, None)
    for bold_p, reg_p in _candidate_font_pairs():
        if not (bold_p.is_file() and reg_p.is_file()):
            continue
        if fallback_pair == (None, None):
            fallback_pair = (bold_p, reg_p)
        if not require_char or (_ttf_supports_char(reg_p, require_char) and _ttf_supports_char(bold_p, require_char)):
            return bold_p, reg_p
    return fallback_pair


def load_thermal_pil_fonts(
    sizes: dict[str, tuple[int, bool]],
    require_char: str = "₹",
) -> tuple[dict[str, Any], bool]:
    """
    Load Pillow TrueType fonts cleanly across Windows & Linux servers.
    Returns (fonts_dict, supports_require_char).
    """
    from PIL import ImageFont

    bold_p, reg_p = resolve_thermal_font_paths(require_char=require_char)
    loaded: dict[str, Any] = {}
    if bold_p and reg_p:
        try:
            for key, (sz, is_bold) in sizes.items():
                loaded[key] = ImageFont.truetype(str(bold_p if is_bold else reg_p), sz)
            sample = next(iter(loaded.values()))
            return loaded, (pil_font_supports_char(sample, require_char) if require_char else True)
        except Exception:
            loaded.clear()

    # Fallback: Pillow >= 10 supports sized load_default(size=...), Pillow < 10 does not
    for key, (sz, _is_bold) in sizes.items():
        try:
            loaded[key] = ImageFont.load_default(size=sz)
        except TypeError:
            loaded[key] = ImageFont.load_default()
    sample = next(iter(loaded.values()))
    return loaded, (pil_font_supports_char(sample, require_char) if require_char else True)


def register_reportlab_thermal_fonts(require_char: str = "₹") -> tuple[str, str, bool]:
    """Register a verified Unicode TTFont pair with ReportLab for crisp vector PDF output."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    bold_p, reg_p = resolve_thermal_font_paths(require_char=require_char)
    if bold_p and reg_p:
        reg_name = "RetailThermalSans"
        bold_name = "RetailThermalSans-Bold"
        try:
            registered = set(pdfmetrics.getRegisteredFontNames())
            if reg_name not in registered:
                pdfmetrics.registerFont(TTFont(reg_name, str(reg_p)))
            if bold_name not in registered:
                pdfmetrics.registerFont(TTFont(bold_name, str(bold_p)))
            supports = (
                _ttf_supports_char(reg_p, require_char) and _ttf_supports_char(bold_p, require_char)
                if require_char
                else True
            )
            return reg_name, bold_name, supports
        except Exception:
            pass
    return "Helvetica", "Helvetica-Bold", False


def render_thermal_png(
    ctx: dict[str, Any],
    logo_finder: Optional[Callable[[str], Optional[_Path]]] = None,
    paper_width: Optional[str] = None,
) -> bytes:
    """Render photo-matched 80mm (or 58mm) thermal POS receipt PNG from 100% dynamic context."""
    from PIL import Image, ImageDraw, ImageFont

    eff_pw = resolve_paper_width(paper_width, ctx.get("paper_width") or ctx.get("document_template"))
    bd = _compute_thermal_breakdown(ctx)
    items = bd["items"]
    curr = str(ctx.get("currency_symbol") or "₹")
    width = 576  # 80mm at 203 DPI
    pad_x = 34
    content_w = width - 2 * pad_x

    doc_num = str(ctx.get("invoice_number") or ctx.get("order_number") or "")
    doc_label = str(ctx.get("doc_number_label") or ("Bill No" if ctx.get("invoice_number") else "Order No"))

    req_char = curr if len(curr.strip()) == 1 else ""
    bold_p, reg_p = resolve_thermal_font_paths(require_char=req_char)
    fonts, has_curr_glyph = load_thermal_pil_fonts(
        {
            "title": (21, True),
            "head": (17, True),
            "subhead": (14, True),
            "bold": (13, True),
            "regular": (13, False),
            "small": (11, False),
            "gt": (19, True),
        },
        require_char=req_char,
    )
    font_title = fonts["title"]
    font_subhead = fonts["subhead"]
    font_bold = fonts["bold"]
    font_regular = fonts["regular"]
    font_small = fonts["small"]
    font_gt = fonts["gt"]

    if curr == "₹" and not has_curr_glyph:
        curr = "Rs. "

    _font_cache: dict[tuple[int, bool], Any] = {}

    def get_pil_font(sz: float, is_bold: bool):
        px = max(8, int(round(sz)))
        key = (px, is_bold)
        if key in _font_cache:
            return _font_cache[key]
        if px == 13:
            fnt = font_bold if is_bold else font_regular
        elif px == 11 and not is_bold:
            fnt = font_small
        elif bold_p and reg_p:
            try:
                fnt = ImageFont.truetype(str(bold_p if is_bold else reg_p), px)
            except Exception:
                fnt = font_bold if is_bold else font_regular
        else:
            try:
                fnt = ImageFont.load_default(size=px)
            except TypeError:
                fnt = font_bold if is_bold else font_regular
        _font_cache[key] = fnt
        return fnt

    scratch_img = Image.new("RGB", (1, 1), color=(255, 255, 255))
    scratch_draw = ImageDraw.Draw(scratch_img)

    def pil_text_w(text: str, fnt) -> float:
        if not text:
            return 0.0
        bb = scratch_draw.textbbox((0, 0), text, font=fnt)
        return float(bb[2] - bb[0])

    def pil_measure_fn(text: str, is_bold: bool, sz: float) -> float:
        return pil_text_w(text, get_pil_font(sz, is_bold))

    table_layout = _compute_thermal_table_layout(
        items=items,
        content_w=float(content_w),
        left_x=float(pad_x),
        base_sz=13.0,
        min_sz=10.5,
        min_item_w=135.0,
        base_gap=10.0,
        measure_fn=pil_measure_fn,
    )
    tbl_sz = table_layout["font_sz"]
    tbl_reg_font = get_pil_font(tbl_sz, False)
    tbl_bold_font = get_pil_font(tbl_sz, True)
    tbl_item_font = tbl_bold_font if table_layout["mode"] == "stacked" else tbl_reg_font

    wrapped_items: list[list[str]] = [
        _wrap_measured_lines(
            it["name"],
            table_layout["item_max_w"],
            lambda t: pil_text_w(t, tbl_item_font),
        )
        or ["Item"]
        for it in items
    ]

    store_txt = str(ctx.get("store_name") or "RETAIL STORE").upper()
    store_lines = _wrap_measured_lines(store_txt, float(content_w), lambda t: pil_text_w(t, font_title)) or [store_txt]
    branch_name = str(ctx.get("branch_name") or "").strip()
    branch_lines = (
        _wrap_measured_lines(f"Branch: {branch_name}", float(content_w), lambda t: pil_text_w(t, font_small))
        if (branch_name and branch_name.lower() != store_txt.lower())
        else []
    )
    addr_lines = (
        _wrap_measured_lines(bd["store_address_line"], float(content_w), lambda t: pil_text_w(t, font_small))
        if bd["store_address_line"]
        else []
    )
    contact_lines = (
        _wrap_measured_lines(bd["contact_gstin_line"], float(content_w), lambda t: pil_text_w(t, font_small))
        if bd["contact_gstin_line"]
        else []
    )
    foot_txt = bd["footer_note"]
    foot_lines = _wrap_measured_lines(foot_txt, float(content_w), lambda t: pil_text_w(t, font_bold)) if foot_txt else []
    terms_lines: list[str] = []
    if ctx.get("terms_and_conditions"):
        for ln in str(ctx["terms_and_conditions"]).splitlines():
            ln_clean = ln.strip()
            if ln_clean:
                terms_lines.extend(_wrap_measured_lines(ln_clean, float(content_w), lambda t: pil_text_w(t, font_small)))

    item_height_est = 0
    for w_lines in wrapped_items:
        if table_layout["mode"] == "stacked":
            item_height_est += len(w_lines) * 19 + 24
        else:
            item_height_est += 22 + max(0, len(w_lines) - 1) * 19

    est_height = (
        960
        + len(store_lines) * 28
        + len(branch_lines) * 20
        + len(addr_lines) * 20
        + len(contact_lines) * 20
        + item_height_est
        + len(foot_lines) * 22
        + len(terms_lines) * 20
        + (260 if (ctx.get("show_qr", True) and ctx.get("qr_data")) else 0)
        + (130 if doc_num else 0)
        + (100 if ctx.get("logo_url") else 65)
    )

    img = Image.new("RGB", (width, est_height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)

    def draw_center(text: str, fnt, fill=(0, 0, 0), step: int = 20) -> None:
        nonlocal y
        bb = draw.textbbox((0, 0), text, font=fnt)
        draw.text(((width - (bb[2] - bb[0])) // 2, y), text, font=fnt, fill=fill)
        y += step

    def draw_dashed(gap_after: int = 10) -> None:
        nonlocal y
        for x in range(pad_x, width - pad_x, 10):
            draw.line([(x, y), (min(x + 5, width - pad_x), y)], fill=(0, 0, 0), width=1)
        y += gap_after

    def draw_kv_right(label: str, val: str, fl=font_regular, fr=font_regular, cl=(0, 0, 0), cr=(0, 0, 0), step: int = 22) -> None:
        nonlocal y
        draw.text((pad_x, y), label, font=fl, fill=cl)
        lbl_w = pil_text_w(label, fl)
        avail_val_w = max(40.0, float(content_w) - lbl_w - 10.0)
        use_fr = fr
        if pil_text_w(val, use_fr) > avail_val_w:
            for cand_px in (12, 11, 10, 9):
                cand_f = get_pil_font(cand_px, use_fr == font_bold)
                if pil_text_w(val, cand_f) <= avail_val_w or cand_px == 9:
                    use_fr = cand_f
                    break
        bb = draw.textbbox((0, 0), val, font=use_fr)
        draw.text((width - pad_x - (bb[2] - bb[0]), y), val, font=use_fr, fill=cr)
        y += step

    def draw_right_at(x_right: float, top_y: int, val: str, fnt=font_regular, fill=(0, 0, 0)) -> None:
        bb = draw.textbbox((0, 0), val, font=fnt)
        draw.text((int(round(x_right)) - (bb[2] - bb[0]), top_y), val, font=fnt, fill=fill)

    def draw_meta_colon(label: str, val: str, colon_x: Optional[int] = None, step: int = 20) -> None:
        nonlocal y
        cx = (pad_x + 80) if colon_x is None else colon_x
        draw.text((pad_x, y), label, font=font_regular, fill=(0, 0, 0))
        draw.text((cx, y), ":", font=font_regular, fill=(0, 0, 0))
        val_x = cx + 12
        avail_w = max(80.0, float(width - pad_x - val_x))
        wrapped = _wrap_measured_lines(str(val or ""), avail_w, lambda t: pil_text_w(t, font_regular)) or [""]
        for ln in wrapped:
            draw.text((val_x, y), ln, font=font_regular, fill=(0, 0, 0))
            y += step

    y = 22

    # 1. Store Logo (uploaded) OR Cart Outline Icon (photo style)
    logo_drawn = False
    logo_url = ctx.get("logo_url")
    _finder = logo_finder or resolve_logo_file
    if logo_url:
        try:
            logo_file = _finder(logo_url)
            if logo_file and logo_file.is_file():
                raw_logo = Image.open(str(logo_file))
                if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                    rgba = raw_logo.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    flat = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    flat = raw_logo.convert("RGB")
                max_w, max_h = 260.0, 72.0
                aspect = flat.width / float(flat.height or 1)
                if (max_w / aspect) <= max_h:
                    lw, lh = int(max_w), int(max_w / aspect)
                else:
                    lh, lw = int(max_h), int(max_h * aspect)
                img.paste(flat.resize((lw, lh), Image.LANCZOS), ((width - lw) // 2, y))
                y += lh + 10
                logo_drawn = True
        except Exception:
            logo_drawn = False

    if not logo_drawn:
        y += _draw_cart_icon_pil(draw, width // 2, y) + 6

    # 2. Centered Header
    for sln in store_lines:
        draw_center(sln, font_title, fill=(0, 0, 0), step=26)

    for bln in branch_lines:
        draw_center(bln, font_small, fill=(0, 0, 0), step=18)

    for aln in addr_lines:
        draw_center(aln, font_small, fill=(0, 0, 0), step=18)

    for cln in contact_lines:
        draw_center(cln, font_small, fill=(0, 0, 0), step=19)

    y += 4
    draw_center(bd["doc_title"], font_subhead, fill=(0, 0, 0), step=22)

    if ctx.get("is_reprint"):
        rep_banner = "*** DUPLICATE / REPRINT ***"
        rbb = draw.textbbox((0, 0), rep_banner, font=font_bold)
        bw = (rbb[2] - rbb[0]) + 18
        bx0 = (width - bw) // 2
        draw.rectangle([(bx0, y), (bx0 + bw, y + 22)], fill=(254, 226, 226), outline=(153, 27, 27), width=1)
        draw.text(((width - (rbb[2] - rbb[0])) // 2, y + 3), rep_banner, font=font_bold, fill=(153, 27, 27))
        y += 28

    draw_dashed(10)

    # 3. Transaction Metadata (aligned colons matching photo)
    draw_meta_colon(doc_label, doc_num)
    dt_str = _format_thermal_datetime(
        ctx.get("created_at"),
        date_format=str(ctx.get("date_format") or "DD-MM-YYYY"),
        time_format=str(ctx.get("time_format") or "12h"),
    )
    if dt_str:
        draw_meta_colon("Date", dt_str)
    if ctx.get("cashier_name"):
        draw_meta_colon("Cashier", str(ctx["cashier_name"]))
    c_name = str(ctx.get("customer_name") or "Walk-in").strip()
    c_mob = str(ctx.get("customer_mobile") or "").strip()
    cust_disp = f"{c_name} / {c_mob}" if c_mob else c_name
    draw_meta_colon("Customer", cust_disp, step=24)

    draw_dashed(10)

    # 4. 6-Column Item Table (Dynamic non-overlapping widths + 2-line fallback for large amounts)
    col_qty_r = table_layout["qty_r"]
    col_gst_r = table_layout["gst_r"]
    col_mrp_r = table_layout["mrp_r"]
    col_rate_r = table_layout["rate_r"]
    col_amt_r = table_layout["amt_r"]

    if table_layout["mode"] == "stacked":
        draw.text((pad_x, y), "Item", font=tbl_bold_font, fill=(0, 0, 0))
        y += 18
        draw_right_at(col_qty_r, y, "Qty", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_gst_r, y, "GST", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_mrp_r, y, "MRP", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_rate_r, y, "Rate", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_amt_r, y, "Amount", fnt=tbl_bold_font, fill=(0, 0, 0))
        y += 20
    else:
        draw.text((pad_x, y), "Item", font=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_qty_r, y, "Qty", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_gst_r, y, "GST", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_mrp_r, y, "MRP", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_rate_r, y, "Rate", fnt=tbl_bold_font, fill=(0, 0, 0))
        draw_right_at(col_amt_r, y, "Amount", fnt=tbl_bold_font, fill=(0, 0, 0))
        y += 20
    draw_dashed(10)

    row_step = max(17, int(round(20 * (tbl_sz / 13.0))))
    extra_step = max(16, int(round(18 * (tbl_sz / 13.0))))
    for row_vals, wrapped_name in zip(table_layout["rows"], wrapped_items):
        if table_layout["mode"] == "stacked":
            for ln in wrapped_name:
                draw.text((pad_x, y), ln, font=tbl_item_font, fill=(0, 0, 0))
                y += extra_step
            draw_right_at(col_qty_r, y, row_vals["qty"], fnt=tbl_reg_font)
            draw_right_at(col_gst_r, y, row_vals["gst"], fnt=tbl_reg_font)
            draw_right_at(col_mrp_r, y, row_vals["mrp"], fnt=tbl_reg_font)
            draw_right_at(col_rate_r, y, row_vals["rate"], fnt=tbl_reg_font)
            draw_right_at(col_amt_r, y, row_vals["amt"], fnt=tbl_reg_font)
            y += row_step + 4
        else:
            first_y = y
            draw.text((pad_x, first_y), wrapped_name[0], font=tbl_reg_font, fill=(0, 0, 0))
            draw_right_at(col_qty_r, first_y, row_vals["qty"], fnt=tbl_reg_font)
            draw_right_at(col_gst_r, first_y, row_vals["gst"], fnt=tbl_reg_font)
            draw_right_at(col_mrp_r, first_y, row_vals["mrp"], fnt=tbl_reg_font)
            draw_right_at(col_rate_r, first_y, row_vals["rate"], fnt=tbl_reg_font)
            draw_right_at(col_amt_r, first_y, row_vals["amt"], fnt=tbl_reg_font)
            y += row_step
            for extra_ln in wrapped_name[1:]:
                draw.text((pad_x, y), extra_ln, font=tbl_reg_font, fill=(0, 0, 0))
                y += extra_step

    y += 4
    draw_dashed(10)

    # 5. Financial Breakdown
    draw_kv_right("Subtotal:", _fmt_curr(bd["display_subtotal"], curr))
    if bd["display_discount"] > Decimal("0.00"):
        disc_lbl = "Item Discount:" if bd["has_mrp_savings"] else "Discount:"
        draw_kv_right(disc_lbl, f"-{curr}{_fmt_indian_number(bd['display_discount'])}")
    if bd["total_gst"] > Decimal("0.00"):
        draw_kv_right("Taxable Value:", _fmt_curr(bd["taxable_value"], curr))
        draw_kv_right("Total GST:", _fmt_curr(bd["total_gst"], curr))

    if bd["round_off"] != Decimal("0.00"):
        draw_kv_right("Round Off:", _fmt_curr(bd["round_off"], curr, signed=True))

    y += 4
    gt_val_str = _fmt_curr(bd["grand_total"], curr)
    gt_fnt = font_gt
    gt_lbl_w = pil_text_w("GRAND TOTAL:", gt_fnt)
    if gt_lbl_w + pil_text_w(gt_val_str, gt_fnt) + 12 > content_w:
        for cand_px in (16, 14, 13, 12, 11):
            cand_f = get_pil_font(cand_px, True)
            if pil_text_w("GRAND TOTAL:", cand_f) + pil_text_w(gt_val_str, cand_f) + 10 <= content_w or cand_px == 11:
                gt_fnt = cand_f
                break
    draw.text((pad_x, y + 1), "GRAND TOTAL:", font=gt_fnt, fill=(0, 0, 0))
    draw_right_at(width - pad_x, y, gt_val_str, fnt=gt_fnt, fill=(0, 0, 0))
    y += 34

    # 6. Rounded Pill Savings Box (Photo style)
    if bd["total_mrp_savings"] > Decimal("0.00"):
        sav_txt = f"YOU SAVED: {curr}{_fmt_indian_number(bd['total_mrp_savings'])} ON MRP!"
        bx0, bx1, by0, by1 = pad_x, width - pad_x, y, y + 34
        draw.rounded_rectangle([(bx0, by0), (bx1, by1)], radius=8, fill=(250, 250, 250), outline=(30, 30, 30), width=2)
        sav_fnt = font_subhead
        if pil_text_w(sav_txt, sav_fnt) > content_w - 16:
            for cand_px in (12, 11, 10, 9):
                cand_f = get_pil_font(cand_px, True)
                if pil_text_w(sav_txt, cand_f) <= content_w - 14 or cand_px == 9:
                    sav_fnt = cand_f
                    break
        sbb = draw.textbbox((0, 0), sav_txt, font=sav_fnt)
        draw.text(((width - (sbb[2] - sbb[0])) // 2, by0 + (34 - (sbb[3] - sbb[1])) // 2 - 1), sav_txt, font=sav_fnt, fill=(10, 10, 10))
        y += 44

    # 7. Payment Details (aligned colons matching photo)
    draw_meta_colon("Mode", bd["mode_str"], colon_x=pad_x + 62)
    draw_meta_colon("Paid", f"{_fmt_curr(bd['paid_val'], curr)} | Change : {_fmt_curr(bd['change_val'], curr)}", colon_x=pad_x + 62)
    if ctx.get("transaction_id"):
        draw_meta_colon("Txn ID", str(ctx["transaction_id"])[:34], colon_x=pad_x + 62)

    y += 4
    draw_dashed(12)

    # 8. Scannable QR Code + Dynamic Caption
    if ctx.get("show_qr", True) and ctx.get("qr_data"):
        try:
            qr_pil = build_scannable_qr_pil(str(ctx["qr_data"]), target_px=184)
            img.paste(qr_pil, ((width - qr_pil.width) // 2, y))
            y += qr_pil.height + 6
            qr_s = str(ctx["qr_data"])
            if qr_s.startswith("upi://"):
                qr_cap = "Scan to Pay via UPI"
            elif qr_s.startswith("http"):
                qr_cap = "Scan for Digital Invoice / UPI"
            else:
                qr_cap = "Scan to Verify Invoice"
            draw_center(qr_cap, font_small, fill=(0, 0, 0), step=22)
        except Exception:
            pass

    # 9. Dynamic Bold Footer & Terms
    for fln in foot_lines:
        draw_center(fln, font_bold, fill=(0, 0, 0), step=20)
    for tln in terms_lines:
        draw_center(tln, font_small, fill=(0, 0, 0), step=18)

    # 10. Crisp Code128 Barcode at Bottom + Doc Number
    if doc_num:
        try:
            y += 6
            bc_bytes = render_code128_png_bytes(doc_num, width=380, height=48)
            bc_img = Image.open(io.BytesIO(bc_bytes)).convert("RGB")
            img.paste(bc_img, ((width - bc_img.width) // 2, y))
            y += bc_img.height + 6
            draw_center(doc_num, font_small, fill=(0, 0, 0), step=20)
        except Exception:
            draw_center(doc_num, font_small, fill=(0, 0, 0), step=20)

    actual_height = min(est_height, y + 16)
    cropped = img.crop((0, 0, width, actual_height))
    draw_final = ImageDraw.Draw(cropped)
    draw_final.rectangle([(4, 4), (width - 5, actual_height - 5)], outline=(225, 225, 225), width=1)

    if eff_pw == "58mm":
        target_h = max(1, int(round(cropped.height * (384.0 / float(width)))))
        cropped = cropped.resize((384, target_h), Image.LANCZOS)

    out = io.BytesIO()
    cropped.save(out, format="PNG")
    out.seek(0)
    return out.read()


def render_thermal_pdf(
    ctx: dict[str, Any],
    logo_finder: Optional[Callable[[str], Optional[_Path]]] = None,
    paper_width: Optional[str] = None,
) -> bytes:
    """
    Render a 100% vector, print-sharp 80mm (or 58mm) Thermal POS Receipt PDF using ReportLab:
    - Vector TrueType Unicode typography (guaranteed crisp ₹ symbol on Linux & Windows)
    - Vector dashed dividers, pill savings box, QR matrix, and Code128 barcode
    - Exact continuous-roll page height matching receipt content
    """
    from PIL import Image
    import qrcode as _qr_mod
    from reportlab.graphics.barcode import code128
    from reportlab.lib import colors
    from reportlab.lib.utils import ImageReader, simpleSplit
    from reportlab.pdfgen import canvas

    eff_pw = resolve_paper_width(paper_width, ctx.get("paper_width") or ctx.get("document_template"))
    mm_width = 58.0 if eff_pw == "58mm" else 80.0
    page_width = mm_width / 25.4 * 72.0  # ~226.77pt for 80mm, ~164.41pt for 58mm
    s = page_width / 226.77165  # Uniform scale factor (1.0 on 80mm, ~0.725 on 58mm)

    bd = _compute_thermal_breakdown(ctx)
    items = bd["items"]
    curr = str(ctx.get("currency_symbol") or "₹")
    reg_font, bold_font, has_curr = register_reportlab_thermal_fonts(
        require_char=(curr if len(curr.strip()) == 1 else "")
    )
    if curr == "₹" and not has_curr:
        curr = "Rs. "

    doc_num = str(ctx.get("invoice_number") or ctx.get("order_number") or "")
    doc_label = str(ctx.get("doc_number_label") or ("Bill No" if ctx.get("invoice_number") else "Order No"))

    # Leave >= 5.5mm horizontal margin so content (~68.7mm on 80mm / ~47mm on 58mm) fits
    # safely inside thermal print heads (72mm on Epson TM-T82X 80mm, 48mm on 58mm) without edge clipping.
    margin = 16.0 if eff_pw == "80mm" else 15.5
    content_w = page_width - 2.0 * margin

    # Prepare logo bytes once if available
    logo_reader = None
    logo_dims = (0.0, 0.0)
    logo_url = ctx.get("logo_url")
    _finder = logo_finder or resolve_logo_file
    if logo_url:
        try:
            logo_file = _finder(logo_url)
            if logo_file and logo_file.is_file():
                raw_logo = Image.open(str(logo_file))
                if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                    rgba = raw_logo.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    flat = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    flat = raw_logo.convert("RGB")
                max_w, max_h = 100.0 * s, 28.0 * s
                aspect = flat.width / float(flat.height or 1)
                if (max_w / aspect) <= max_h:
                    lw, lh = max_w, max_w / aspect
                else:
                    lh, lw = max_h, max_h * aspect
                lbuf = io.BytesIO()
                flat.save(lbuf, format="PNG")
                lbuf.seek(0)
                logo_reader = ImageReader(lbuf)
                logo_dims = (lw, lh)
        except Exception:
            logo_reader = None

    def _draw_pass(c: canvas.Canvas, start_y: float) -> float:
        y = start_y

        def draw_center(text: str, fnt: str, sz: float, fill=colors.black, step: float = 8.4) -> None:
            nonlocal y
            c.setFont(fnt, sz)
            c.setFillColor(fill)
            c.drawCentredString(page_width / 2.0, y, text)
            y -= step * s

        def draw_dashed(gap_after: float = 6.5) -> None:
            nonlocal y
            c.saveState()
            c.setStrokeColor(colors.black)
            c.setLineWidth(0.75 * s)
            c.setDash(2.6 * s, 2.0 * s)
            c.line(margin, y, page_width - margin, y)
            c.restoreState()
            y -= gap_after * s

        def draw_kv_right(
            label: str,
            val: str,
            fl: str = reg_font,
            fr: str = bold_font,
            sz: float = 6.1 * s,
            step: float = 9.2,
        ) -> None:
            nonlocal y
            c.setFont(fl, sz)
            c.setFillColor(colors.black)
            c.drawString(margin, y, label)
            lbl_w = c.stringWidth(label, fl, sz)
            avail_val_w = max(30.0 * s, content_w - lbl_w - 6.0 * s)
            val_sz = sz
            val_w = c.stringWidth(val, fr, val_sz)
            if val_w > avail_val_w and val_w > 0:
                val_sz = max(3.5 * s, val_sz * (avail_val_w / val_w))
            c.setFont(fr, val_sz)
            c.setFillColor(colors.black)
            c.drawRightString(page_width - margin, y, val)
            y -= step * s

        def draw_meta_colon(label: str, val: str, colon_x: Optional[float] = None, step: float = 8.6) -> None:
            nonlocal y
            cx = (margin + 34.0 * s) if colon_x is None else colon_x
            sz = 6.1 * s
            c.setFont(reg_font, sz)
            c.setFillColor(colors.black)
            c.drawString(margin, y, label)
            c.drawString(cx, y, ":")
            val_x = cx + 4.5 * s
            avail_w = max(40.0 * s, page_width - margin - val_x)
            wrapped = _wrap_measured_lines(str(val or ""), avail_w, lambda t: c.stringWidth(t, reg_font, sz)) or [""]
            for ln in wrapped[:6]:
                c.drawString(val_x, y, ln)
                y -= step * s

        # 1. Logo or Vector Cart Icon
        if logo_reader is not None:
            lw, lh = logo_dims
            c.drawImage(logo_reader, (page_width - lw) / 2.0, y - lh, width=lw, height=lh, mask="auto")
            y -= lh + 9.0 * s
        else:
            cx = page_width / 2.0
            c.saveState()
            c.setStrokeColor(colors.black)
            c.setLineWidth(1.15 * s)
            c.setLineCap(1)
            c.setLineJoin(1)
            p = c.beginPath()
            p.moveTo(cx - 10 * s, y - 2 * s)
            p.lineTo(cx - 7 * s, y - 2 * s)
            p.lineTo(cx - 4.5 * s, y - 10 * s)
            p.lineTo(cx + 6.5 * s, y - 10 * s)
            p.lineTo(cx + 9 * s, y - 4.5 * s)
            p.lineTo(cx - 6 * s, y - 4.5 * s)
            c.drawPath(p, stroke=1, fill=0)
            c.arc(cx - 2.5 * s, y - 7 * s, cx + 4 * s, y - 1 * s, startAng=0, extent=180)
            c.line(cx - 4.5 * s, y - 10 * s, cx - 5.2 * s, y - 12.2 * s)
            c.line(cx - 5.2 * s, y - 12.2 * s, cx + 6.5 * s, y - 12.2 * s)
            c.circle(cx - 3.2 * s, y - 14.2 * s, 1.5 * s, stroke=1, fill=0)
            c.circle(cx + 4.8 * s, y - 14.2 * s, 1.5 * s, stroke=1, fill=0)
            c.restoreState()
            y -= 27.0 * s

        # 2. Store Header
        store_txt = str(ctx.get("store_name") or "RETAIL STORE").upper()
        for sln in (simpleSplit(store_txt, bold_font, 9.4 * s, content_w) or [store_txt]):
            draw_center(sln, bold_font, 9.4 * s, fill=colors.black, step=11.0)

        branch_name = str(ctx.get("branch_name") or "").strip()
        if branch_name and branch_name.lower() != store_txt.lower():
            for bln in (simpleSplit(f"Branch: {branch_name}", bold_font, 5.8 * s, content_w) or [f"Branch: {branch_name}"]):
                draw_center(bln, bold_font, 5.8 * s, fill=colors.black, step=8.0)

        if bd["store_address_line"]:
            for aln in simpleSplit(bd["store_address_line"], reg_font, 5.7 * s, content_w):
                draw_center(aln, reg_font, 5.7 * s, fill=colors.black, step=7.8)

        if bd["contact_gstin_line"]:
            for cln in simpleSplit(bd["contact_gstin_line"], reg_font, 5.7 * s, content_w):
                draw_center(cln, reg_font, 5.7 * s, fill=colors.black, step=8.0)

        y -= 2.0 * s
        draw_center(bd["doc_title"], bold_font, 6.6 * s, fill=colors.black, step=9.5)

        if ctx.get("is_reprint"):
            rep_txt = "*** DUPLICATE / REPRINT ***"
            rw = c.stringWidth(rep_txt, bold_font, 5.5 * s) + 10.0 * s
            rh = 10.5 * s
            rx = (page_width - rw) / 2.0
            c.saveState()
            c.setFillColor(colors.HexColor("#FEE2E2"))
            c.setStrokeColor(colors.HexColor("#991B1B"))
            c.setLineWidth(0.6 * s)
            c.rect(rx, y - 2.0 * s, rw, rh, fill=1, stroke=1)
            c.setFillColor(colors.HexColor("#991B1B"))
            c.setFont(bold_font, 5.5 * s)
            c.drawCentredString(page_width / 2.0, y + 1.5 * s, rep_txt)
            c.restoreState()
            y -= 11.5 * s

        draw_dashed(8.0)

        # 3. Transaction Metadata
        draw_meta_colon(doc_label, doc_num)
        dt_str = _format_thermal_datetime(
            ctx.get("created_at"),
            date_format=str(ctx.get("date_format") or "DD-MM-YYYY"),
            time_format=str(ctx.get("time_format") or "12h"),
        )
        if dt_str:
            draw_meta_colon("Date", dt_str)
        if ctx.get("cashier_name"):
            draw_meta_colon("Cashier", str(ctx["cashier_name"]))
        c_name = str(ctx.get("customer_name") or "Walk-in").strip()
        c_mob = str(ctx.get("customer_mobile") or "").strip()
        cust_disp = f"{c_name} / {c_mob}" if c_mob else c_name
        draw_meta_colon("Customer", cust_disp, step=8.6)

        draw_dashed(8.0)

        # 4. 6-Column Item Table (Dynamic non-overlapping widths + 2-line fallback for large amounts)
        table_layout = _compute_thermal_table_layout(
            items=items,
            content_w=content_w,
            left_x=margin,
            base_sz=5.8 * s,
            min_sz=4.8 * s,
            min_item_w=52.0 * s,
            base_gap=4.5 * s,
            measure_fn=lambda txt, is_bold, fsz: c.stringWidth(txt, bold_font if is_bold else reg_font, fsz),
        )
        tbl_sz = table_layout["font_sz"]
        col_qty_r = table_layout["qty_r"]
        col_gst_r = table_layout["gst_r"]
        col_mrp_r = table_layout["mrp_r"]
        col_rate_r = table_layout["rate_r"]
        col_amt_r = table_layout["amt_r"]
        item_max_w = table_layout["item_max_w"]

        c.setFont(bold_font, tbl_sz)
        c.setFillColor(colors.black)
        if table_layout["mode"] == "stacked":
            c.drawString(margin, y, "Item")
            y -= 7.4 * s
            c.drawRightString(col_qty_r, y, "Qty")
            c.drawRightString(col_gst_r, y, "GST")
            c.drawRightString(col_mrp_r, y, "MRP")
            c.drawRightString(col_rate_r, y, "Rate")
            c.drawRightString(col_amt_r, y, "Amount")
            y -= 5.2 * s
        else:
            c.drawString(margin, y, "Item")
            c.drawRightString(col_qty_r, y, "Qty")
            c.drawRightString(col_gst_r, y, "GST")
            c.drawRightString(col_mrp_r, y, "MRP")
            c.drawRightString(col_rate_r, y, "Rate")
            c.drawRightString(col_amt_r, y, "Amount")
            y -= 5.2 * s
        draw_dashed(8.5)

        item_font = bold_font if table_layout["mode"] == "stacked" else reg_font
        row_step = max(6.8 * s, 8.4 * s * (tbl_sz / (5.8 * s)))
        extra_step = max(6.4 * s, 7.6 * s * (tbl_sz / (5.8 * s)))
        for it, row_vals in zip(items, table_layout["rows"]):
            wrapped_name = _wrap_measured_lines(
                it["name"],
                item_max_w,
                lambda t: c.stringWidth(t, item_font, tbl_sz),
            ) or ["Item"]
            if table_layout["mode"] == "stacked":
                c.setFont(item_font, tbl_sz)
                c.setFillColor(colors.black)
                for ln in wrapped_name:
                    c.drawString(margin, y, ln)
                    y -= extra_step
                c.setFont(reg_font, tbl_sz)
                c.drawRightString(col_qty_r, y, row_vals["qty"])
                c.drawRightString(col_gst_r, y, row_vals["gst"])
                c.drawRightString(col_mrp_r, y, row_vals["mrp"])
                c.drawRightString(col_rate_r, y, row_vals["rate"])
                c.drawRightString(col_amt_r, y, row_vals["amt"])
                y -= row_step + 1.8 * s
            else:
                c.setFont(reg_font, tbl_sz)
                c.setFillColor(colors.black)
                c.drawString(margin, y, wrapped_name[0])
                c.drawRightString(col_qty_r, y, row_vals["qty"])
                c.drawRightString(col_gst_r, y, row_vals["gst"])
                c.drawRightString(col_mrp_r, y, row_vals["mrp"])
                c.drawRightString(col_rate_r, y, row_vals["rate"])
                c.drawRightString(col_amt_r, y, row_vals["amt"])
                y -= row_step
                for extra_ln in wrapped_name[1:]:
                    c.setFont(reg_font, tbl_sz)
                    c.setFillColor(colors.black)
                    c.drawString(margin, y, extra_ln)
                    y -= extra_step

        y -= 1.5 * s
        draw_dashed(8.0)

        # 5. Financial Breakdown
        draw_kv_right("Subtotal:", _fmt_curr(bd["display_subtotal"], curr))
        if bd["display_discount"] > Decimal("0.00"):
            disc_lbl = "Item Discount:" if bd["has_mrp_savings"] else "Discount:"
            draw_kv_right(disc_lbl, f"-{curr}{_fmt_indian_number(bd['display_discount'])}")
        if bd["total_gst"] > Decimal("0.00"):
            draw_kv_right("Taxable Value:", _fmt_curr(bd["taxable_value"], curr))
            draw_kv_right("Total GST:", _fmt_curr(bd["total_gst"], curr))
        if bd["round_off"] != Decimal("0.00"):
            draw_kv_right("Round Off:", _fmt_curr(bd["round_off"], curr, signed=True))

        y -= 2.5 * s
        gt_val_str = _fmt_curr(bd["grand_total"], curr)
        gt_sz = 8.8 * s
        gt_total_w = c.stringWidth("GRAND TOTAL:", bold_font, gt_sz) + c.stringWidth(gt_val_str, bold_font, gt_sz) + 6.0 * s
        if gt_total_w > content_w and gt_total_w > 0:
            gt_sz = max(5.0 * s, gt_sz * (content_w / gt_total_w))
        c.setFont(bold_font, gt_sz)
        c.setFillColor(colors.black)
        c.drawString(margin, y, "GRAND TOTAL:")
        c.drawRightString(page_width - margin, y, gt_val_str)
        y -= 13.5 * s

        # 6. Pill Savings Box
        if bd["total_mrp_savings"] > Decimal("0.00"):
            sav_txt = f"YOU SAVED: {curr}{_fmt_indian_number(bd['total_mrp_savings'])} ON MRP!"
            box_h = 14.0 * s
            sav_sz = 6.2 * s
            sav_w = c.stringWidth(sav_txt, bold_font, sav_sz)
            if sav_w > content_w - 8.0 * s and sav_w > 0:
                sav_sz = max(4.0 * s, sav_sz * ((content_w - 8.0 * s) / sav_w))
            c.saveState()
            c.setFillColor(colors.white)
            c.setStrokeColor(colors.black)
            c.setLineWidth(1.0 * s)
            c.roundRect(margin, y - 3.0 * s, content_w, box_h, radius=3.0 * s, fill=1, stroke=1)
            c.setFillColor(colors.black)
            c.setFont(bold_font, sav_sz)
            c.drawCentredString(page_width / 2.0, y + 1.5 * s, sav_txt)
            c.restoreState()
            y -= 15.5 * s

        # 7. Payment Details
        draw_meta_colon("Mode", bd["mode_str"], colon_x=margin + 25.0 * s)
        draw_meta_colon(
            "Paid",
            f"{_fmt_curr(bd['paid_val'], curr)} | Change : {_fmt_curr(bd['change_val'], curr)}",
            colon_x=margin + 25.0 * s,
        )
        if ctx.get("transaction_id"):
            draw_meta_colon("Txn ID", str(ctx["transaction_id"])[:34], colon_x=margin + 25.0 * s)

        y -= 1.5 * s
        draw_dashed(9.0)

        # 8. Pure Vector QR Code
        if ctx.get("show_qr", True) and ctx.get("qr_data"):
            try:
                qr_obj = _qr_mod.QRCode(error_correction=_qr_mod.constants.ERROR_CORRECT_M, box_size=1, border=1)
                qr_obj.add_data(str(ctx["qr_data"]))
                qr_obj.make(fit=True)
                matrix = qr_obj.modules
                n_mod = len(matrix)
                qr_target = 64.0 * s
                mod_sz = qr_target / float(max(n_mod, 1))
                qr_x0 = (page_width - qr_target) / 2.0
                qr_top_y = y
                c.saveState()
                c.setFillColor(colors.black)
                for r_idx, row in enumerate(matrix):
                    for c_idx, cell in enumerate(row):
                        if cell:
                            rx = qr_x0 + c_idx * mod_sz
                            ry = qr_top_y - (r_idx + 1) * mod_sz
                            c.rect(rx, ry, mod_sz + 0.01, mod_sz + 0.01, fill=1, stroke=0)
                c.restoreState()
                y -= qr_target + 8.0 * s

                qr_s = str(ctx["qr_data"])
                if qr_s.startswith("upi://"):
                    qr_cap = "Scan to Pay via UPI"
                elif qr_s.startswith("http"):
                    qr_cap = "Scan for Digital Invoice / UPI"
                else:
                    qr_cap = "Scan to Verify Invoice"
                draw_center(qr_cap, reg_font, 5.6 * s, fill=colors.black, step=9.2)
            except Exception:
                pass

        # 9. Bold Footer & Terms
        foot_txt = bd["footer_note"]
        if foot_txt:
            for fln in simpleSplit(foot_txt, bold_font, 5.8 * s, content_w):
                draw_center(fln, bold_font, 5.8 * s, fill=colors.black, step=8.2)
        if ctx.get("terms_and_conditions"):
            for raw_ln in str(ctx["terms_and_conditions"]).splitlines():
                clean_ln = raw_ln.strip()
                if not clean_ln:
                    continue
                for tln in simpleSplit(clean_ln, reg_font, 5.4 * s, content_w):
                    draw_center(tln, reg_font, 5.4 * s, fill=colors.black, step=7.6)

        # 10. Pure Vector Code128 Barcode + Doc Number
        if doc_num:
            try:
                y -= 2.0 * s
                bc_h = 18.0 * s
                probe_bc = code128.Code128(doc_num, barHeight=bc_h, barWidth=1.0, quiet=False)
                max_bc_w = content_w * 0.90
                bar_w = min(0.85 * s, max_bc_w / float(max(probe_bc.width, 1.0)))
                bar_w = max(0.32 * s, bar_w)
                bc = code128.Code128(doc_num, barHeight=bc_h, barWidth=bar_w, quiet=False)
                bc_x = (page_width - bc.width) / 2.0
                bc.drawOn(c, bc_x, y - bc_h)
                y -= bc_h + 7.5 * s
                draw_center(doc_num, bold_font, 5.5 * s, fill=colors.black, step=6.5)
            except Exception:
                draw_center(doc_num, bold_font, 5.5 * s, fill=colors.black, step=6.5)

        return y

    # Two-pass exact height measurement so the thermal roll fits cleanly on a single page
    top_pad = 12.0 * s
    bottom_pad = 6.0 * s
    measure_buf = io.BytesIO()
    measure_canvas = canvas.Canvas(measure_buf, pagesize=(page_width, 1000.0))
    end_y = _draw_pass(measure_canvas, 0.0)
    page_height = max(120.0 * s, top_pad + abs(end_y) + bottom_pad)

    out_buf = io.BytesIO()
    c = canvas.Canvas(out_buf, pagesize=(page_width, page_height), pageCompression=0)
    _draw_pass(c, page_height - top_pad)
    c.showPage()
    c.save()
    out_buf.seek(0)
    return out_buf.getvalue()


def render_thermal_html(
    ctx: dict[str, Any],
    auto_print: bool = False,
    logo_finder: Optional[Callable[[str], Optional[_Path]]] = None,
    paper_width: Optional[str] = None,
) -> str:
    """Render photo-matched 80mm/58mm thermal POS receipt HTML with browser & thermal driver @page CSS."""
    eff_pw = resolve_paper_width(paper_width, ctx.get("paper_width") or ctx.get("document_template"))
    page_mm = 58 if eff_pw == "58mm" else 80
    printable_mm = 46 if eff_pw == "58mm" else 69
    preview_px = 260 if eff_pw == "58mm" else 344
    bd = _compute_thermal_breakdown(ctx)
    curr_raw = str(ctx.get("currency_symbol") or "₹")
    curr = _html.escape(curr_raw)

    doc_num = str(ctx.get("invoice_number") or ctx.get("order_number") or "")
    doc_label = str(ctx.get("doc_number_label") or ("Bill No" if ctx.get("invoice_number") else "Order No"))

    dt_str = _format_thermal_datetime(
        ctx.get("created_at"),
        date_format=str(ctx.get("date_format") or "DD-MM-YYYY"),
        time_format=str(ctx.get("time_format") or "12h"),
    )
    auto_print_script = "<script>window.onload = function() { window.print(); };</script>" if auto_print else ""

    logo_html = ""
    logo_url = ctx.get("logo_url")
    _finder = logo_finder or resolve_logo_file
    if logo_url:
        logo_file = _finder(logo_url)
        if logo_file and logo_file.is_file():
            try:
                ext = logo_file.suffix.lower().replace(".", "")
                mime = "image/png" if ext == "png" else "image/jpeg"
                with open(logo_file, "rb") as _f:
                    b64_data = base64.b64encode(_f.read()).decode("utf-8")
                logo_html = f'<div style="text-align:center;margin-bottom:6px;"><img src="data:{mime};base64,{b64_data}" alt="Logo" style="max-height:52px;max-width:190px;object-fit:contain;" /></div>'
            except Exception:
                logo_html = f'<div style="text-align:center;margin-bottom:6px;"><img src="{_html.escape(str(logo_url))}" alt="Logo" style="max-height:52px;max-width:190px;object-fit:contain;" /></div>'
        else:
            logo_html = f'<div style="text-align:center;margin-bottom:6px;"><img src="{_html.escape(str(logo_url))}" alt="Logo" style="max-height:52px;max-width:190px;object-fit:contain;" /></div>'
    else:
        logo_html = f'<div style="text-align:center;">{_cart_icon_svg()}</div>'

    store_name = str(ctx.get("store_name") or "RETAIL STORE")
    branch_name = str(ctx.get("branch_name") or "").strip()
    branch_html = (
        f'<div class="store-meta">Branch: {_html.escape(branch_name)}</div>'
        if branch_name and branch_name.lower() != store_name.strip().lower()
        else ""
    )
    addr_html = f'<div class="store-meta">{_html.escape(bd["store_address_line"])}</div>' if bd["store_address_line"] else ""
    contact_gstin_html = f'<div class="store-meta">{_html.escape(bd["contact_gstin_line"])}</div>' if bd["contact_gstin_line"] else ""
    reprint_html = '<div class="reprint-badge">*** DUPLICATE / REPRINT ***</div>' if ctx.get("is_reprint") else ""

    cashier_html = (
        f'<div class="meta-row"><span class="m-lbl">Cashier</span><span class="m-col">:</span><span class="m-val">{_html.escape(str(ctx["cashier_name"]))}</span></div>'
        if ctx.get("cashier_name")
        else ""
    )
    c_name = str(ctx.get("customer_name") or "Walk-in").strip()
    c_mob = str(ctx.get("customer_mobile") or "").strip()
    cust_disp = f"{c_name} / {c_mob}" if c_mob else c_name

    max_qty_len = max([3] + [len(_fmt_qty(it["qty"])) for it in bd["items"]])
    max_gst_len = max([3] + [len(it["gst_label"]) for it in bd["items"]])
    max_mrp_len = max([3] + [len(_fmt_indian_number(it["mrp"])) for it in bd["items"]])
    max_rate_len = max([4] + [len(_fmt_indian_number(it["rate"])) for it in bd["items"]])
    max_amt_len = max([6] + [len(_fmt_indian_number(it["amt"])) for it in bd["items"]])
    max_num_chars = max_qty_len + max_gst_len + max_mrp_len + max_rate_len + max_amt_len
    use_stacked_html = (max_num_chars > 24) if eff_pw == "58mm" else (max_num_chars > 33)
    tbl_font_px = ("8.8px" if eff_pw == "58mm" else "9.6px") if (use_stacked_html or max_num_chars > 28) else ("9.5px" if eff_pw == "58mm" else "10.5px")

    items_rows_html = ""
    for it in bd["items"]:
        if use_stacked_html:
            items_rows_html += (
                f'<tr class="item-name-row">'
                f'<td colspan="6" class="c-item-full">{_html.escape(it["name"])}</td>'
                f'</tr>'
                f'<tr class="item-num-row">'
                f'<td></td>'
                f'<td class="c-num">{_fmt_qty(it["qty"])}</td>'
                f'<td class="c-num">{_html.escape(it["gst_label"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["mrp"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["rate"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["amt"])}</td>'
                f'</tr>'
            )
        else:
            items_rows_html += (
                f'<tr>'
                f'<td class="c-item">{_html.escape(it["name"])}</td>'
                f'<td class="c-num">{_fmt_qty(it["qty"])}</td>'
                f'<td class="c-num">{_html.escape(it["gst_label"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["mrp"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["rate"])}</td>'
                f'<td class="c-num">{_fmt_indian_number(it["amt"])}</td>'
                f'</tr>'
            )

    disc_row = ""
    if bd["display_discount"] > Decimal("0.00"):
        dlbl = "Item Discount:" if bd["has_mrp_savings"] else "Discount:"
        disc_row = f'<div class="sum-row"><span>{dlbl}</span><span>-{curr}{_fmt_indian_number(bd["display_discount"])}</span></div>'

    taxable_row = ""
    if bd["total_gst"] > Decimal("0.00"):
        taxable_row = f'<div class="sum-row"><span>Taxable Value:</span><span>{_html.escape(_fmt_curr(bd["taxable_value"], curr_raw))}</span></div>'

    total_gst_row = (
        f'<div class="sum-row"><span>Total GST:</span><span>{_html.escape(_fmt_curr(bd["total_gst"], curr_raw))}</span></div>'
        if bd["total_gst"] > 0
        else ""
    )
    round_row = (
        f'<div class="sum-row"><span>Round Off:</span><span>{_html.escape(_fmt_curr(bd["round_off"], curr_raw, signed=True))}</span></div>'
        if bd["round_off"] != Decimal("0.00")
        else ""
    )

    savings_html = ""
    if bd["total_mrp_savings"] > Decimal("0.00"):
        savings_html = (
            f'<div class="savings-box">'
            f'YOU SAVED: {curr}{_fmt_indian_number(bd["total_mrp_savings"])} ON MRP!'
            f'</div>'
        )

    txn_html = f'<div class="meta-line">Txn ID: {_html.escape(str(ctx["transaction_id"])[:34])}</div>' if ctx.get("transaction_id") else ""

    qr_html = ""
    if ctx.get("show_qr", True) and ctx.get("qr_data"):
        try:
            qimg = build_scannable_qr_pil(str(ctx["qr_data"]), target_px=156)
            qbuf = io.BytesIO()
            qimg.save(qbuf, format="PNG")
            qb64 = base64.b64encode(qbuf.getvalue()).decode("utf-8")
            qr_s = str(ctx["qr_data"])
            if qr_s.startswith("upi://"):
                qr_cap = "Scan to Pay via UPI"
            elif qr_s.startswith("http"):
                qr_cap = "Scan for Digital Invoice / UPI"
            else:
                qr_cap = "Scan to Verify Invoice"
            qr_html = (
                f'<div class="qr-wrap">'
                f'<img src="data:image/png;base64,{qb64}" alt="QR Code" style="width:{qimg.width}px;height:{qimg.height}px;" />'
                f'<div class="qr-cap">{qr_cap}</div>'
                f'</div>'
            )
        except Exception:
            qr_html = ""

    footer_val = _html.escape(bd["footer_note"])
    terms_html = ""
    if ctx.get("terms_and_conditions"):
        lines = [_html.escape(t.strip()) for t in str(ctx["terms_and_conditions"]).splitlines() if t.strip()]
        if lines:
            terms_html = '<div class="terms">' + "<br>".join(lines) + "</div>"

    barcode_html = ""
    if doc_num:
        try:
            bc_png = render_code128_png_bytes(doc_num, width=300, height=44)
            bc_b64 = base64.b64encode(bc_png).decode("utf-8")
            barcode_html = (
                f'<div class="barcode-wrap">'
                f'<img src="data:image/png;base64,{bc_b64}" alt="Barcode" />'
                f'<div class="barcode-num">{_html.escape(doc_num)}</div>'
                f'</div>'
            )
        except Exception:
            barcode_html = f'<div class="barcode-num">{_html.escape(doc_num)}</div>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_html.escape(doc_num)} - Thermal Receipt</title>
<style>
  @page {{ size: {page_mm}mm auto; margin: 0mm; }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: 'DejaVu Sans Mono', 'Courier New', Consolas, 'DejaVu Sans', 'Noto Sans', Arial, monospace; }}
  body {{ background: #f1f5f9; display: flex; flex-direction: column; align-items: center; padding: 24px 12px; min-height: 100vh; }}
  .actions-bar {{ margin-bottom: 16px; display: flex; gap: 10px; }}
  .btn-print {{ background: #0f172a; color: #fff; border: none; padding: 8px 16px; border-radius: 6px; font-weight: bold; font-size: 13px; cursor: pointer; }}
  .btn-print:hover {{ background: #334155; }}
  .receipt-box {{ background: #ffffff; width: {preview_px}px; padding: 20px 16px; box-shadow: 0 6px 20px rgba(0,0,0,0.08); border: 1px solid #e2e8f0; color: #111; font-size: {"10.5px" if eff_pw == "58mm" else "11.5px"}; line-height: 1.42; }}
  .header {{ text-align: center; padding-bottom: 8px; }}
  .store-title {{ font-size: 16px; font-weight: 900; text-transform: uppercase; letter-spacing: 0.3px; margin-bottom: 2px; font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif; }}
  .store-meta {{ font-size: 11px; color: #333; margin-top: 1px; }}
  .receipt-type {{ font-size: 12px; font-weight: 800; margin-top: 8px; letter-spacing: 0.4px; font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif; }}
  .reprint-badge {{ display: inline-block; margin-top: 6px; padding: 2px 8px; border: 1px solid #991b1b; font-weight: 800; font-size: 10.5px; background: #fee2e2; color: #991b1b; text-transform: uppercase; }}
  .divider {{ border-top: 1.5px dashed #444; margin: 8px 0; }}
  .meta-block {{ margin: 4px 0; }}
  .meta-row {{ display: grid; grid-template-columns: 68px 10px 1fr; font-size: 11px; color: #111; margin-bottom: 2px; align-items: baseline; }}
  .m-lbl {{ color: #222; }}
  .m-col {{ text-align: center; }}
  .m-val {{ word-break: break-word; }}
  .meta-line {{ font-size: 11px; color: #111; margin-bottom: 2px; }}
  .items-table {{ width: 100%; border-collapse: collapse; font-size: {tbl_font_px}; }}
  .items-table th {{ text-align: right; font-weight: 800; padding: 2px 0 4px; border-bottom: 1.5px dashed #444; font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif; padding-left: 4px; }}
  .items-table th:first-child {{ text-align: left; padding-left: 0; }}
  .items-table td {{ padding: 4px 0 2px; vertical-align: top; }}
  .c-item {{ text-align: left; min-width: 72px; word-break: break-word; overflow-wrap: anywhere; padding-right: 6px !important; }}
  .c-item-full {{ text-align: left; font-weight: 700; word-break: break-word; overflow-wrap: anywhere; padding-top: 5px !important; padding-bottom: 1px !important; }}
  .item-num-row td {{ padding-top: 1px !important; padding-bottom: 4px !important; }}
  .c-num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; padding-left: 5px !important; }}
  .sum-row {{ display: flex; justify-content: space-between; gap: 8px; margin-bottom: 2px; font-size: 11.5px; font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif; }}
  .grand-row {{ display: flex; justify-content: space-between; gap: 8px; font-size: 15px; font-weight: 900; margin: 8px 0 6px; font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif; }}
  .savings-box {{
    margin: 8px 0 10px;
    padding: 7px 6px;
    text-align: center;
    font-weight: 800;
    font-size: 11.5px;
    font-family: 'DejaVu Sans', 'Noto Sans', Arial, Helvetica, sans-serif;
    border: 1.5px solid #222;
    border-radius: 8px;
    background: #fafafa;
  }}
  .qr-wrap {{ text-align: center; margin: 10px 0 4px; }}
  .qr-wrap img {{ max-width: 180px; height: auto; image-rendering: pixelated; }}
  .qr-cap {{ font-size: 11px; color: #222; margin-top: 3px; }}
  .footer-note {{ text-align: center; margin-top: 8px; font-size: 11px; font-weight: 800; color: #111; font-family: Arial, Helvetica, sans-serif; }}
  .terms {{ text-align: center; font-size: 10.5px; color: #444; margin-top: 2px; }}
  .barcode-wrap {{ text-align: center; margin-top: 10px; }}
  .barcode-wrap img {{ width: 84%; max-width: 260px; height: 40px; }}
  .barcode-num {{ text-align: center; font-size: 10.5px; color: #111; margin-top: 2px; letter-spacing: 0.4px; }}
  @media print {{
    html, body {{
      width: {page_mm}mm;
      background: #fff !important;
      padding: 0 !important;
      margin: 0 !important;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    .actions-bar {{ display: none !important; }}
    .receipt-box {{
      box-shadow: none !important;
      border: none !important;
      width: {printable_mm}mm !important;
      max-width: 100% !important;
      padding: 2mm 1.5mm !important;
      margin: 0 auto !important;
      color: #000 !important;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .receipt-box img {{ max-width: 100%; height: auto; }}
    .savings-box, .qr-wrap, .barcode-wrap {{
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .store-meta, .terms, .qr-cap {{ color: #000 !important; }}
    .divider, .items-table th {{ border-color: #000 !important; }}
    .savings-box {{ background: #fff !important; border-color: #000 !important; }}
  }}
</style>
{auto_print_script}
</head>
<body>
<div class="actions-bar">
  <button class="btn-print" onclick="window.print()">Print Receipt</button>
</div>
<div class="receipt-box">
  <div class="header">
    {logo_html}
    <div class="store-title">{_html.escape(store_name)}</div>
    {branch_html}
    {addr_html}
    {contact_gstin_html}
    <div class="receipt-type">{_html.escape(bd["doc_title"])}</div>
    {reprint_html}
  </div>

  <div class="divider"></div>
  <div class="meta-block">
    <div class="meta-row"><span class="m-lbl">{_html.escape(doc_label)}</span><span class="m-col">:</span><span class="m-val">{_html.escape(doc_num)}</span></div>
    <div class="meta-row"><span class="m-lbl">Date</span><span class="m-col">:</span><span class="m-val">{_html.escape(dt_str)}</span></div>
    {cashier_html}
    <div class="meta-row"><span class="m-lbl">Customer</span><span class="m-col">:</span><span class="m-val">{_html.escape(cust_disp)}</span></div>
  </div>

  <div class="divider"></div>
  <table class="items-table">
    <thead>
      <tr>
        <th>Item</th>
        <th>Qty</th>
        <th>GST</th>
        <th>MRP</th>
        <th>Rate</th>
        <th>Amount</th>
      </tr>
    </thead>
    <tbody>
      {items_rows_html}
    </tbody>
  </table>

  <div class="divider"></div>
  <div class="sum-row"><span>Subtotal:</span><span>{_html.escape(_fmt_curr(bd["display_subtotal"], curr_raw))}</span></div>
  {disc_row}
  {taxable_row}
  {total_gst_row}
  {round_row}

  <div class="grand-row">
    <span>GRAND TOTAL:</span>
    <span>{_html.escape(_fmt_curr(bd["grand_total"], curr_raw))}</span>
  </div>

  {savings_html}

  <div class="meta-block">
    <div class="meta-line">Mode: {_html.escape(bd["mode_str"])}</div>
    <div class="meta-line">Paid: {_html.escape(_fmt_curr(bd["paid_val"], curr_raw))} | Change: {_html.escape(_fmt_curr(bd["change_val"], curr_raw))}</div>
    {txn_html}
  </div>

  <div class="divider"></div>
  {qr_html}
  <div class="footer-note">{footer_val}</div>
  {terms_html}
  {barcode_html}
</div>
</body>
</html>"""


def render_thermal_text_from_ctx(
    ctx: dict[str, Any],
    printer_type: PrinterType = "epson",
    paper_width: Optional[str] = None,
) -> str:
    """Clean column-aligned text receipt (32 / 42 / 48 cols) for ESC/POS or plain-text preview."""
    eff_pw = resolve_paper_width(paper_width, ctx.get("paper_width") or ctx.get("document_template"))
    width = resolve_thermal_columns(printer_type, eff_pw)
    bd = _compute_thermal_breakdown(ctx)

    doc_num = str(ctx.get("invoice_number") or ctx.get("order_number") or "")
    doc_label = str(ctx.get("doc_number_label") or ("Bill No" if ctx.get("invoice_number") else "Order No"))
    dt_str = _format_thermal_datetime(
        ctx.get("created_at"),
        date_format=str(ctx.get("date_format") or "DD-MM-YYYY"),
        time_format=str(ctx.get("time_format") or "12h"),
    )

    def kv_row(left: str, right: str) -> str:
        gap = max(1, width - len(left) - len(right))
        return f"{left}{' ' * gap}{right}"

    lines: list[str] = []
    if ctx.get("is_reprint"):
        lines.append("*** DUPLICATE / REPRINT ***".center(width))
    store_name = str(ctx.get("store_name") or "RETAIL STORE").upper()
    for ln in _wrap_text_lines(store_name, width):
        lines.append(ln.center(width))
    branch_name = str(ctx.get("branch_name") or "").strip()
    if branch_name and branch_name.lower() != store_name.lower():
        lines.append(f"Branch: {branch_name}"[:width].center(width))
    for aln in _wrap_text_lines(bd["store_address_line"], width):
        lines.append(aln.center(width))
    if bd["contact_gstin_line"]:
        for cln in _wrap_text_lines(bd["contact_gstin_line"], width):
            lines.append(cln.center(width))
    lines.append(bd["doc_title"][:width].center(width))
    lines.append("-" * width)

    lines.append(f"{doc_label:<9}: {doc_num}"[:width])
    if dt_str:
        lines.append(f"{'Date':<9}: {dt_str}"[:width])
    if ctx.get("cashier_name"):
        lines.append(f"{'Cashier':<9}: {ctx['cashier_name']}"[:width])
    c_name = str(ctx.get("customer_name") or "Walk-in").strip()
    c_mob = str(ctx.get("customer_mobile") or "").strip()
    lines.append(f"{'Customer':<9}: {c_name + (' / ' + c_mob if c_mob else '')}"[:width])
    lines.append("-" * width)

    if width >= 48:
        w_qty = max([3] + [len(_fmt_qty(it["qty"])) for it in bd["items"]])
        w_gst = max([4] + [len(it["gst_label"]) for it in bd["items"]])
        w_mrp = max([5] + [len(f"{it['mrp']:.2f}") for it in bd["items"]])
        w_rate = max([5] + [len(f"{it['rate']:.2f}") for it in bd["items"]])
        w_amt = max([6] + [len(f"{it['amt']:.2f}") for it in bd["items"]])
        num_w = w_qty + 1 + w_gst + 1 + w_mrp + 1 + w_rate + 1 + w_amt
        rem_item_w = width - num_w - 1
        if rem_item_w >= 11:
            item_w = rem_item_w + 1
            lines.append(f"{'Item':<{item_w}}{'Qty':>{w_qty}} {'GST':>{w_gst}} {'MRP':>{w_mrp}} {'Rate':>{w_rate}} {'Amount':>{w_amt}}"[:width])
            lines.append("-" * width)
            for it in bd["items"]:
                wrapped = _wrap_text_lines(it["name"], item_w - 1) or ["Item"]
                first_row = f"{wrapped[0]:<{item_w}}{_fmt_qty(it['qty']):>{w_qty}} {it['gst_label']:>{w_gst}} {it['mrp']:>{w_mrp}.2f} {it['rate']:>{w_rate}.2f} {it['amt']:>{w_amt}.2f}"
                lines.append(first_row[:width])
                for extra in wrapped[1:]:
                    lines.append(f"  {extra}"[:width])
        else:
            lines.append("Item")
            lines.append(f"{'Qty':>{w_qty}} {'GST':>{w_gst}} {'MRP':>{w_mrp}} {'Rate':>{w_rate}} {'Amount':>{w_amt}}".rjust(width))
            lines.append("-" * width)
            for it in bd["items"]:
                for ln in (_wrap_text_lines(it["name"], width) or ["Item"]):
                    lines.append(ln)
                num_row = f"{_fmt_qty(it['qty']):>{w_qty}} {it['gst_label']:>{w_gst}} {it['mrp']:>{w_mrp}.2f} {it['rate']:>{w_rate}.2f} {it['amt']:>{w_amt}.2f}"
                lines.append(num_row.rjust(width) if len(num_row) <= width else num_row)
    elif width >= 42:
        w_qty = max([4] + [len(_fmt_qty(it["qty"])) for it in bd["items"]])
        w_mrp = max([5] + [len(f"{it['mrp']:.2f}") for it in bd["items"]])
        w_rate = max([5] + [len(f"{it['rate']:.2f}") for it in bd["items"]])
        w_amt = max([5] + [len(f"{it['amt']:.2f}") for it in bd["items"]])
        num_w = w_qty + 1 + w_mrp + 1 + w_rate + 1 + w_amt
        rem_item_w = width - num_w - 1
        if rem_item_w >= 10:
            item_w = rem_item_w + 1
            lines.append(f"{'Item':<{item_w}}{'Qty':>{w_qty}} {'MRP':>{w_mrp}} {'Rate':>{w_rate}} {'Amt':>{w_amt}}"[:width])
            lines.append("-" * width)
            for it in bd["items"]:
                wrapped = _wrap_text_lines(it["name"], item_w - 1) or ["Item"]
                first_row = f"{wrapped[0]:<{item_w}}{_fmt_qty(it['qty']):>{w_qty}} {it['mrp']:>{w_mrp}.2f} {it['rate']:>{w_rate}.2f} {it['amt']:>{w_amt}.2f}"
                lines.append(first_row[:width])
                for extra in wrapped[1:]:
                    lines.append(f"  {extra}"[:width])
        else:
            lines.append("Item")
            lines.append(f"{'Qty':>{w_qty}} {'MRP':>{w_mrp}} {'Rate':>{w_rate}} {'Amt':>{w_amt}}".rjust(width))
            lines.append("-" * width)
            for it in bd["items"]:
                for ln in (_wrap_text_lines(it["name"], width) or ["Item"]):
                    lines.append(ln)
                num_row = f"{_fmt_qty(it['qty']):>{w_qty}} {it['mrp']:>{w_mrp}.2f} {it['rate']:>{w_rate}.2f} {it['amt']:>{w_amt}.2f}"
                lines.append(num_row.rjust(width) if len(num_row) <= width else num_row)
    else:
        lines.append(f"{'Item':<14}{'Qty':>4} {'Rate':>6} {'Amt':>7}"[:width])
        lines.append("-" * width)
        for it in bd["items"]:
            for ln in (_wrap_text_lines(it["name"], width) or ["Item"]):
                lines.append(ln[:width])
            qty_s = _fmt_qty(it["qty"])
            gst_note = f" [{it['gst_label']}]" if it["gst_rate"] > 0 else ""
            mrp_note = f" (MRP {it['mrp']:.2f})" if it["mrp"] > it["rate"] else ""
            left_part = f"  {qty_s} x {it['rate']:.2f}{gst_note}{mrp_note}"
            amt_part = f"{it['amt']:.2f}"
            if len(left_part) + 1 + len(amt_part) <= width:
                lines.append(kv_row(left_part, amt_part))
            else:
                lines.append(left_part[:width])
                lines.append(amt_part.rjust(width))

    lines.append("-" * width)
    lines.append(kv_row("Subtotal:", f"Rs. {bd['display_subtotal']:.2f}"))
    if bd["display_discount"] > Decimal("0.00"):
        dlbl = "Item Discount:" if bd["has_mrp_savings"] else "Discount:"
        lines.append(kv_row(dlbl, f"-Rs. {bd['display_discount']:.2f}"))
    if bd["total_gst"] > Decimal("0.00"):
        lines.append(kv_row("Taxable Value:", f"Rs. {bd['taxable_value']:.2f}"))
        lines.append(kv_row("Total GST:", f"Rs. {bd['total_gst']:.2f}"))
    if bd["round_off"] != Decimal("0.00"):
        round_sgn = "+" if bd["round_off"] > 0 else "-"
        lines.append(kv_row("Round Off:", f"{round_sgn}Rs. {abs(bd['round_off']):.2f}"))
    lines.append("=" * width)
    lines.append(kv_row("GRAND TOTAL:", f"Rs. {bd['grand_total']:.2f}"))
    lines.append("=" * width)

    if bd["total_mrp_savings"] > Decimal("0.00"):
        lines.append(f"[ YOU SAVED: Rs. {bd['total_mrp_savings']:.2f} ON MRP! ]"[:width].center(width))
        lines.append("-" * width)

    lines.append(f"Mode: {bd['mode_str']}"[:width])
    lines.append(f"Paid: Rs. {bd['paid_val']:.2f} | Change: Rs. {bd['change_val']:.2f}"[:width])
    if ctx.get("transaction_id"):
        lines.append(f"Txn ID: {ctx['transaction_id']}"[:width])
    if ctx.get("show_qr", True) and ctx.get("qr_data"):
        lines.append(f"QR Link: {ctx['qr_data']}")
    lines.append("-" * width)

    foot_txt = bd["footer_note"]
    for fln in _wrap_text_lines(foot_txt, width):
        lines.append(fln.center(width))
    if ctx.get("terms_and_conditions"):
        for _tl in str(ctx["terms_and_conditions"]).splitlines():
            for wln in _wrap_text_lines(_tl.strip(), width):
                lines.append(wln.center(width))
    lines.append("=" * width)
    return "\n".join(lines) + "\n"


def build_escpos_binary_from_ctx(
    ctx: dict[str, Any],
    printer_type: PrinterType = "epson",
    paper_width: Optional[str] = None,
    open_cash_drawer: bool = False,
) -> bytes:
    """
    Build real ESC/POS binary byte stream tuned for Epson TM-T82X (M352A2) & all 80mm/58mm printers:
    - Hardware init (ESC @) + optional RJ11 drawer pulse
    - Double-height bold Grand Total & center headers
    - Native ESC/POS Model 2 QR Code (GS ( k)
    - Native ESC/POS Code128 Barcode (GS k 73)
    - Feed & GS V 66 0 partial auto-cut
    """
    eff_pw = resolve_paper_width(paper_width, ctx.get("paper_width") or ctx.get("document_template"))
    encoding = "cp437" if printer_type == "epson" else "utf-8"
    bd = _compute_thermal_breakdown(ctx)
    width = resolve_thermal_columns(printer_type, eff_pw)
    doc_num = str(ctx.get("invoice_number") or ctx.get("order_number") or "")

    def enc(s: str) -> bytes:
        clean = _sanitize_escpos_text(s, encoding=encoding)
        return clean.encode(encoding, errors="replace")

    parts: list[bytes] = [b"\x1b\x40"]
    if open_cash_drawer:
        parts.append(_esc_drawer_kick())

    # Full receipt body without plain QR-URL noise when hardware QR renders natively
    body_lines = render_thermal_text_from_ctx(
        {**ctx, "show_qr": False},
        printer_type=printer_type,
        paper_width=eff_pw,
    ).splitlines()

    store_upper = str(ctx.get("store_name") or "RETAIL STORE").upper()
    for ln in body_lines:
        stripped = ln.strip()
        if stripped == "*** DUPLICATE / REPRINT ***" or stripped == store_upper:
            parts.append(b"\x1b\x45\x01" + enc(ln + "\n") + b"\x1b\x45\x00")
        elif ln.startswith("GRAND TOTAL:"):
            parts.append(b"\x1b\x45\x01\x1d\x21\x01" + enc(ln + "\n") + b"\x1d\x21\x00\x1b\x45\x00")
        elif stripped.startswith("[ YOU SAVED:"):
            parts.append(b"\x1b\x45\x01" + enc(ln + "\n") + b"\x1b\x45\x00")
        else:
            parts.append(enc(ln + "\n"))

    # Native Hardware QR Code (GS ( k) — works cleanly on Epson TM-T82X
    if ctx.get("show_qr", True) and ctx.get("qr_data"):
        qr_bytes = _escpos_qr_bytes(str(ctx["qr_data"]), module_size=(4 if eff_pw == "58mm" else 5))
        if qr_bytes:
            parts.append(qr_bytes)
            qr_s = str(ctx["qr_data"])
            cap = "Scan to Pay via UPI" if qr_s.startswith("upi://") else "Scan for Digital Invoice"
            parts.append(b"\x1b\x61\x01" + enc(cap[:width] + "\n") + b"\x1b\x61\x00")

    # Native Hardware Code128 Barcode (GS k 73)
    if doc_num:
        bc_bytes = _escpos_code128_bytes(doc_num, height=(48 if eff_pw == "58mm" else 56))
        if bc_bytes:
            parts.append(bc_bytes)

    # Feed & Auto-Cut (GS V 66 0)
    parts.append(b"\n\n\n\x1d\x56\x42\x00")
    return b"".join(parts)


def generate_thermal_payload(
    invoice_number: str,
    store_name: str,
    items: list[dict],
    subtotal: Decimal,
    discount: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    igst: Decimal,
    grand_total: Decimal,
    payment_modes: list[str] | None = None,
    customer_name: str | None = None,
    customer_mobile: str | None = None,
    gstin: str | None = None,
    printer_type: PrinterType = "generic",
    is_reprint: bool = False,
    store_address: str | None = None,
    store_phone: str | None = None,
    footer_text: str | None = None,
    terms_and_conditions: str | None = None,
    *,
    paper_width: Optional[str] = None,
    qr_data: Optional[str] = None,
    branch_name: Optional[str] = None,
    cashier_name: Optional[str] = None,
    round_off: Optional[Decimal] = None,
    paid_amount: Optional[Decimal] = None,
    amount_tendered: Optional[Decimal] = None,
    change_due: Optional[Decimal] = None,
    transaction_id: Optional[str] = None,
    open_cash_drawer: bool = False,
) -> dict:
    eff_pw = resolve_paper_width(paper_width)
    width = resolve_thermal_columns(printer_type, eff_pw)
    encoding = "cp437" if printer_type == "epson" else "utf-8"

    ctx = {
        "invoice_number": invoice_number,
        "store_name": store_name,
        "branch_name": branch_name,
        "store_address": store_address,
        "store_phone": store_phone,
        "gstin": gstin,
        "customer_name": customer_name,
        "customer_mobile": customer_mobile,
        "cashier_name": cashier_name,
        "items": items,
        "subtotal": subtotal,
        "discount_amount": discount,
        "cgst_amount": cgst,
        "sgst_amount": sgst,
        "igst_amount": igst,
        "round_off": round_off or Decimal("0.00"),
        "total_amount": grand_total,
        "payment_modes": payment_modes,
        "paid_amount": paid_amount,
        "amount_tendered": amount_tendered,
        "change_due": change_due,
        "transaction_id": transaction_id,
        "footer_text": footer_text,
        "terms_and_conditions": terms_and_conditions,
        "show_qr": bool(qr_data),
        "qr_data": qr_data,
        "is_reprint": is_reprint,
        "paper_width": eff_pw,
    }
    raw_bytes = build_escpos_binary_from_ctx(
        ctx,
        printer_type=printer_type,
        paper_width=eff_pw,
        open_cash_drawer=open_cash_drawer,
    )
    payload_text = render_thermal_text_from_ctx(ctx, printer_type=printer_type, paper_width=eff_pw)
    # Keep ESC/POS init + cut framing in text payload for legacy string consumers/tests
    esc_text_payload = f"{_esc_init()}{_sanitize_escpos_text(payload_text, encoding)}{_esc_cut()}"

    return {
        "printer_type": printer_type,
        "paper_width": eff_pw,
        "paper_width_mm": 58 if eff_pw == "58mm" else 80,
        "columns": width,
        "encoding": encoding,
        "payload": esc_text_payload,
        "byte_payload": raw_bytes.hex(),
        "escpos_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }
