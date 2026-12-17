import hashlib
import html
import io
import random
import time

from barcode.codex import Code128
from barcode.writer import ImageWriter


def calculate_ean13_check_digit(base12: str) -> int:
    s = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(base12[:12]))
    return (10 - (s % 10)) % 10


def is_valid_ean13(barcode: str) -> bool:
    if not barcode or not isinstance(barcode, str):
        return False
    b = barcode.strip()
    if not b.isdigit() or len(b) != 13 or not b.startswith("890"):
        return False
    return int(b[12]) == calculate_ean13_check_digit(b[:12])


def generate_barcode(sku: str) -> str:
    digest = hashlib.sha256(sku.encode()).hexdigest()
    numeric9 = "".join(str(int(c, 16) % 10) for c in digest[:9])
    base12 = f"890{numeric9}"
    check = calculate_ean13_check_digit(base12)
    return f"{base12}{check}"


def generate_ean13_barcode(tenant_id: int = 1) -> str:
    t_part = f"{tenant_id % 100:02d}"
    r_part = f"{random.randint(0, 9999999):07d}"
    base = f"890{t_part}{r_part}"[:12]
    check = calculate_ean13_check_digit(base)
    return f"{base}{check}"


def generate_unique_ean13(
    tenant_id: int,
    is_taken,
    seed_key: str | None = None,
    exclude_barcode: str | None = None,
) -> str | None:
    """
    Generate a unique 13-digit Indian EAN-13 ('890...') barcode.
    Prefers a deterministic SKU-derived barcode when `seed_key` is given so the
    first-time generated barcode is stable; falls back to random EAN-13 candidates.
    """
    if seed_key:
        candidate = generate_barcode(seed_key)
        if (
            len(set(candidate)) > 1
            and candidate != exclude_barcode
            and not is_taken(candidate)
        ):
            return candidate

    for _ in range(50):
        candidate = generate_ean13_barcode(tenant_id)
        if (
            len(set(candidate)) > 1
            and candidate != exclude_barcode
            and not is_taken(candidate)
        ):
            return candidate
    return None


def render_barcode_sticker_html(label) -> str:
    """Render a printable 50x25mm thermal barcode sticker HTML page."""
    store_title = html.escape(str(label.store_name or "RETAIL STORE"))
    product_title = html.escape(str(label.product_name or "Product"))
    barcode_alt = html.escape(str(label.barcode or ""))
    curr = html.escape(str(label.currency_symbol or "₹"))
    mrp_val = float(label.mrp) if label.mrp is not None else 0.0
    price_val = float(label.selling_price) if label.selling_price is not None else 0.0
    mrp_line = f'<span class="mrp">MRP: {curr}{mrp_val:.2f}</span>' if mrp_val > 0 else '<span></span>'
    price_line = f'<span class="price">OUR PRICE: {curr}{price_val:.2f}</span>'
    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Barcode Sticker - {product_title}</title>
    <style>
        @page {{
            size: 50mm 25mm;
            margin: 0;
        }}
        body {{
            margin: 0;
            padding: 24px;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
            background: #f8fafc;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            min-height: 80vh;
        }}
        .controls {{
            margin-bottom: 24px;
            display: flex;
            gap: 12px;
        }}
        .btn {{
            background: #2563eb;
            color: #ffffff;
            border: none;
            padding: 10px 20px;
            border-radius: 8px;
            cursor: pointer;
            font-weight: 600;
            font-size: 15px;
            box-shadow: 0 2px 4px rgba(37, 99, 235, 0.2);
            transition: all 0.2s;
        }}
        .btn:hover {{
            background: #1d4ed8;
            transform: translateY(-1px);
        }}
        .preview-wrapper {{
            padding: 16px;
            background: #ffffff;
            border-radius: 12px;
            box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.1), 0 8px 10px -6px rgba(0, 0, 0, 0.1);
        }}
        .sticker {{
            width: 50mm;
            height: 25mm;
            box-sizing: border-box;
            background: #ffffff;
            border: 1px dashed #94a3b8;
            padding: 1.5mm 2mm;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            align-items: center;
            text-align: center;
        }}
        .store-name {{
            font-size: 7.5pt;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            line-height: 1;
            margin: 0;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            max-width: 46mm;
            color: #0f172a;
        }}
        .prod-name {{
            font-size: 7pt;
            font-weight: 600;
            line-height: 1.1;
            margin: 0;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            max-width: 46mm;
            color: #1e293b;
        }}
        .barcode-img {{
            height: 11mm;
            max-width: 46mm;
            object-fit: contain;
            margin: 0;
        }}
        .pricing {{
            width: 100%;
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-size: 6.5pt;
            line-height: 1;
            margin: 0;
            padding: 0 0.5mm;
            box-sizing: border-box;
        }}
        .mrp {{
            color: #64748b;
            text-decoration: line-through;
            font-weight: 500;
        }}
        .price {{
            font-weight: 800;
            font-size: 7.5pt;
            color: #000000;
        }}
        @media print {{
            body {{
                background: none;
                padding: 0;
                display: block;
            }}
            .controls, .preview-wrapper {{
                background: none;
                padding: 0;
                box-shadow: none;
                border-radius: 0;
            }}
            .controls {{
                display: none !important;
            }}
            .sticker {{
                border: none;
                margin: 0;
                page-break-after: always;
            }}
        }}
    </style>
</head>
<body>
    <div class="controls">
        <button class="btn" onclick="window.print()">Print Barcode Sticker (50x25mm)</button>
    </div>
    <div class="preview-wrapper">
        <div class="sticker">
            <div class="store-name">{store_title}</div>
            <div class="prod-name">{product_title}</div>
            <img class="barcode-img" src="{html.escape(str(label.barcode_image_base64 or ''))}" alt="Barcode {barcode_alt}" />
            <div class="pricing">
                {mrp_line}
                {price_line}
            </div>
        </div>
    </div>
</body>
</html>"""


def generate_barcode_image(barcode_value: str, product_name: str = "") -> bytes:
    buffer = io.BytesIO()
    barcode = Code128(barcode_value, writer=ImageWriter())
    barcode.write(
        buffer,
        options={
            "write_text": True,
            "text": f"{product_name}\n{barcode_value}" if product_name else barcode_value,
            "module_height": 15.0,
            "module_width": 0.4,
            "quiet_zone": 6.5,
            "font_size": 10,
        },
    )
    buffer.seek(0)
    return buffer.read()


def generate_thermal_sticker_image(
    barcode_value: str,
    product_name: str = "",
    selling_price: float = 0.0,
    mrp: float = None,
    store_name: str = None,
    sku: str = None,
    currency_symbol: str = "Rs.",
) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    width, height = 500, 250
    sticker = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(sticker)

    # 1. Clean border
    draw.rectangle([(2, 2), (width - 3, height - 3)], outline=(60, 60, 60), width=2)

    # Fonts
    from app.utils.thermal_printer import load_thermal_pil_fonts
    _fonts, has_ttf = load_thermal_pil_fonts(
        {
            "store": (20, True),
            "prod": (17, False),
            "price": (20, True),
            "mrp": (16, False),
        },
        require_char="₹",
    )
    font_store = _fonts["store"]
    font_prod = _fonts["prod"]
    font_price = _fonts["price"]
    font_mrp = _fonts["mrp"]

    # 2. Store Name (Centered)
    st_title = (store_name or "RETAIL STORE").strip().upper()
    if len(st_title) > 30:
        st_title = st_title[:27] + "..."
    st_bbox = draw.textbbox((0, 0), st_title, font=font_store)
    st_w = st_bbox[2] - st_bbox[0]
    draw.text(((width - st_w) / 2, 10), st_title, font=font_store, fill=(0, 0, 0))

    # 3. Product Name (Centered)
    p_name = (product_name or "Product").strip()
    if len(p_name) > 34:
        p_name = p_name[:31] + "..."
    pr_bbox = draw.textbbox((0, 0), p_name, font=font_prod)
    pr_w = pr_bbox[2] - pr_bbox[0]
    draw.text(((width - pr_w) / 2, 36), p_name, font=font_prod, fill=(30, 30, 30))

    # 4. Barcode Image with digits
    bc_buf = io.BytesIO()
    bc = Code128(barcode_value, writer=ImageWriter())
    bc.write(
        bc_buf,
        options={
            "write_text": True,
            "module_height": 12.0,
            "module_width": 0.35,
            "quiet_zone": 2.0,
            "font_size": 11,
            "text_distance": 4.0,
        },
    )
    bc_buf.seek(0)
    bc_img = Image.open(bc_buf)

    bc_target_w = 420
    bc_target_h = int(bc_img.height * (bc_target_w / bc_img.width))
    bc_resized = bc_img.resize((bc_target_w, min(bc_target_h, 130)), Image.Resampling.LANCZOS)

    bc_x = int((width - bc_target_w) / 2)
    sticker.paste(bc_resized, (bc_x, 66))

    # 5. Pricing Row
    try:
        sp_float = float(selling_price) if selling_price is not None else 0.0
    except Exception:
        sp_float = 0.0

    try:
        mrp_float = float(mrp) if mrp is not None else 0.0
    except Exception:
        mrp_float = 0.0

    curr = (currency_symbol or "Rs.").strip()
    if not has_ttf and curr == "₹":
        curr = "Rs."

    price_str = f"OUR: {curr} {sp_float:.2f}"
    pr_bbox = draw.textbbox((0, 0), price_str, font=font_price)
    pr_w = pr_bbox[2] - pr_bbox[0]
    draw.text((width - pr_w - 24, 210), price_str, font=font_price, fill=(0, 0, 0))

    if mrp_float > 0 and mrp_float > sp_float:
        mrp_str = f"MRP: {curr} {mrp_float:.2f}"
        draw.text((24, 212), mrp_str, font=font_mrp, fill=(110, 110, 110))
        m_bbox = draw.textbbox((24, 212), mrp_str, font=font_mrp)
        mid_y = (m_bbox[1] + m_bbox[3]) / 2
        draw.line([(24, mid_y), (m_bbox[2], mid_y)], fill=(120, 120, 120), width=1)
    elif mrp_float > 0:
        mrp_str = f"MRP: {curr} {mrp_float:.2f}"
        draw.text((24, 212), mrp_str, font=font_mrp, fill=(110, 110, 110))

    out = io.BytesIO()
    sticker.save(out, format="PNG")
    out.seek(0)
    return out.read()

def generate_thermal_shipping_label_image(
    carrier_name: str = "Standard Fleet",
    is_cod: bool = False,
    cod_amount: float = 0.0,
    awb_number: str = "",
    barcode_data: str = "",
    recipient_name: str = "Customer",
    address: str = "No address provided",
    phone: str = "N/A",
    order_number: str = "ORD-N/A",
    dispatch_date: str = "",
    delivery_id: int = 0,
    status: str = "PENDING",
    sender_name: str | None = None,
    sender_address: str | None = None,
    sender_phone: str | None = None,
    currency_symbol: str = "Rs.",
) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    width, height = 400, 600
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)

    # 1. Outer label border
    draw.rectangle([(8, 8), (width - 9, height - 9)], outline=(0, 0, 0), width=3)

    from app.utils.thermal_printer import load_thermal_pil_fonts
    _fonts, has_ttf = load_thermal_pil_fonts(
        {
            "lg": (18, True),
            "md": (14, True),
            "sm": (12, False),
            "xs": (10, False),
        },
        require_char="₹",
    )
    font_lg = _fonts["lg"]
    font_md = _fonts["md"]
    font_sm = _fonts["sm"]
    font_xs = _fonts["xs"]

    # 2. Header: Carrier title & Badge
    c_title = (carrier_name or "STANDARD FLEET").strip().upper()
    if len(c_title) > 22:
        c_title = c_title[:20] + "..."
    draw.text((18, 18), c_title, font=font_lg, fill=(0, 0, 0))

    curr = (currency_symbol or "Rs.").strip()
    if not has_ttf and curr == "₹":
        curr = "Rs."
    badge_text = f"COD: {curr}{cod_amount:.2f}" if is_cod else "PREPAID"
    bbox = draw.textbbox((0, 0), badge_text, font=font_md)
    bw = bbox[2] - bbox[0] + 16
    bh = 26
    bx = width - 18 - bw
    if is_cod:
        draw.rectangle([(bx, 15), (bx + bw, 15 + bh)], fill=(0, 0, 0))
        draw.text((bx + 8, 19), badge_text, font=font_md, fill=(255, 255, 255))
    else:
        draw.rectangle([(bx, 15), (bx + bw, 15 + bh)], outline=(0, 0, 0), width=2)
        draw.text((bx + 8, 19), badge_text, font=font_md, fill=(0, 0, 0))

    draw.line([(8, 48), (width - 9, 48)], fill=(0, 0, 0), width=2)

    # 3. Barcode section
    raw_code = (barcode_data or awb_number or "100000000000").strip()
    clean_bc = "".join(c for c in raw_code if c.isalnum() or c in "-_") or "100000000000"
    try:
        bc_buf = io.BytesIO()
        bc = Code128(clean_bc[:24], writer=ImageWriter())
        bc.write(
            bc_buf,
            options={
                "write_text": False,
                "module_height": 12.0,
                "module_width": 0.35,
                "quiet_zone": 1.0,
            },
        )
        bc_buf.seek(0)
        bc_img = Image.open(bc_buf)
        bc_w, bc_h = 320, 50
        bc_resized = bc_img.resize((bc_w, bc_h), Image.Resampling.LANCZOS)
        img.paste(bc_resized, ((width - bc_w) // 2, 58))
    except Exception:
        draw.rectangle([(40, 58), (360, 108)], fill=(240, 240, 240), outline=(0, 0, 0))

    awb_str = awb_number or clean_bc
    awb_bbox = draw.textbbox((0, 0), awb_str, font=font_sm)
    awb_w = awb_bbox[2] - awb_bbox[0]
    draw.text(((width - awb_w) // 2, 114), awb_str, font=font_sm, fill=(0, 0, 0))

    # Divider dashed line
    for x in range(12, width - 12, 10):
        draw.line([(x, 134), (x + 5, 134)], fill=(120, 120, 120), width=1)

    # 4. Sender & Recipient Address sections
    y_cursor = 140
    if sender_name or sender_address or sender_phone:
        draw.text((18, y_cursor), "SHIP FROM:", font=font_xs, fill=(80, 80, 80))
        y_cursor += 12
        from_parts = [p.strip() for p in (sender_name or "", sender_address or "", f"Tel: {sender_phone}" if sender_phone else "") if p and p.strip()]
        from_line = " | ".join(from_parts)
        draw.text((18, y_cursor), from_line[:52], font=font_xs, fill=(20, 20, 20))
        y_cursor += 16
        draw.line([(18, y_cursor), (width - 18, y_cursor)], fill=(200, 200, 200), width=1)
        y_cursor += 6

    draw.text((18, y_cursor), "SHIP TO / DELIVER TO:", font=font_xs, fill=(80, 80, 80))
    recip = (recipient_name or "Retail Customer").strip()
    if len(recip) > 34:
        recip = recip[:31] + "..."
    draw.text((18, y_cursor + 16), recip, font=font_lg, fill=(0, 0, 0))

    # Multiline address wrap
    addr_lines = []
    words = (address or "No address provided").split()
    cur = ""
    for w in words:
        test = (cur + " " + w).strip()
        if len(test) > 42:
            addr_lines.append(cur)
            cur = w
        else:
            cur = test
    if cur:
        addr_lines.append(cur)

    y_addr = y_cursor + 42
    for line in addr_lines[:4]:
        draw.text((18, y_addr), line, font=font_sm, fill=(20, 20, 20))
        y_addr += 18

    p_val = (phone or "N/A").strip()
    draw.text((18, y_addr + 4), f"Contact: {p_val}", font=font_md, fill=(0, 0, 0))

    draw.line([(8, 440), (width - 9, 440)], fill=(0, 0, 0), width=2)

    # 5. Footer Grid
    mid_x = width // 2
    draw.line([(mid_x, 440), (mid_x, 590)], fill=(0, 0, 0), width=1)
    draw.line([(8, 515), (width - 9, 515)], fill=(0, 0, 0), width=1)

    # Top-Left: ORDER #
    draw.text((18, 448), "ORDER #", font=font_xs, fill=(90, 90, 90))
    draw.text((18, 466), (order_number or "ORD-N/A")[:18], font=font_md, fill=(0, 0, 0))

    # Top-Right: DISPATCH DATE
    draw.text((mid_x + 12, 448), "DISPATCH DATE", font=font_xs, fill=(90, 90, 90))
    draw.text((mid_x + 12, 466), (dispatch_date or "N/A")[:18], font=font_sm, fill=(0, 0, 0))

    # Bottom-Left: DELIVERY ID
    draw.text((18, 523), "DELIVERY ID", font=font_xs, fill=(90, 90, 90))
    draw.text((18, 542), f"#{delivery_id}", font=font_md, fill=(0, 0, 0))

    # Bottom-Right: STATUS
    draw.text((mid_x + 12, 523), "STATUS", font=font_xs, fill=(90, 90, 90))
    draw.text((mid_x + 12, 542), (status or "PENDING").upper()[:16], font=font_md, fill=(0, 0, 0))

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out.read()


def generate_order_return_slip_image(
    return_number: str = "RMA-000000",
    order_number: str = "ORD-000000",
    customer_name: str = "Customer",
    customer_phone: str = "N/A",
    store_name: str = "Main Store",
    return_date: str = "",
    status: str = "REQUESTED",
    return_type: str = "REFUND",
    items: list = None,
    total_amount: float = 0.0,
    refund_amount: float = 0.0,
    reason: str = "Return Request",
    store_address: str | None = None,
    store_phone: str | None = None,
    gstin: str | None = None,
    footer_text: str | None = None,
) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    width, height = 480, 680
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)

    # 1. Outer border
    draw.rectangle([(8, 8), (width - 9, height - 9)], outline=(0, 0, 0), width=3)

    from app.utils.thermal_printer import load_thermal_pil_fonts
    _fonts, _ = load_thermal_pil_fonts(
        {
            "xl": (20, True),
            "lg": (15, True),
            "md": (13, True),
            "sm": (11, False),
            "xs": (9, False),
        }
    )
    font_xl = _fonts["xl"]
    font_lg = _fonts["lg"]
    font_md = _fonts["md"]
    font_sm = _fonts["sm"]
    font_xs = _fonts["xs"]

    # 2. Header
    header_title = f"{(store_name or 'RETAIL-OS').strip().upper()[:20]} RMA SLIP"
    draw.text((18, 16), header_title, font=font_xl, fill=(0, 0, 0))

    # Badge for Status
    st_text = (status or "REQUESTED").upper()
    s_bbox = draw.textbbox((0, 0), st_text, font=font_md)
    sw = s_bbox[2] - s_bbox[0] + 16
    sh = 24
    sx = width - 18 - sw
    draw.rectangle([(sx, 16), (sx + sw, 16 + sh)], fill=(0, 0, 0))
    draw.text((sx + 8, 20), st_text, font=font_md, fill=(255, 255, 255))

    draw.line([(8, 48), (width - 9, 48)], fill=(0, 0, 0), width=2)

    # 3. Barcode section for return_number
    clean_bc = "".join(c for c in return_number if c.isalnum() or c in "-_") or "RMA-000000"
    try:
        bc_buf = io.BytesIO()
        bc = Code128(clean_bc[:24], writer=ImageWriter())
        bc.write(
            bc_buf,
            options={
                "write_text": False,
                "module_height": 10.0,
                "module_width": 0.30,
                "quiet_zone": 1.0,
            },
        )
        bc_buf.seek(0)
        bc_img = Image.open(bc_buf)
        bc_w, bc_h = 320, 45
        bc_resized = bc_img.resize((bc_w, bc_h), Image.Resampling.LANCZOS)
        img.paste(bc_resized, ((width - bc_w) // 2, 56))
    except Exception:
        draw.rectangle([(40, 56), (width - 40, 101)], fill=(240, 240, 240), outline=(0, 0, 0))

    # RMA Number centered text
    rma_str = f"RMA: {return_number}"
    rma_bbox = draw.textbbox((0, 0), rma_str, font=font_md)
    rma_w = rma_bbox[2] - rma_bbox[0]
    draw.text(((width - rma_w) // 2, 106), rma_str, font=font_md, fill=(0, 0, 0))

    # Divider line
    draw.line([(8, 128), (width - 9, 128)], fill=(0, 0, 0), width=1)

    # 4. Meta Details Grid (Order, Customer, Store, Date)
    draw.text((18, 136), "ORDER #:", font=font_xs, fill=(90, 90, 90))
    draw.text((18, 148), (order_number or "N/A")[:20], font=font_md, fill=(0, 0, 0))

    draw.text((250, 136), "RETURN DATE:", font=font_xs, fill=(90, 90, 90))
    draw.text((250, 148), (return_date or "N/A")[:22], font=font_sm, fill=(0, 0, 0))

    draw.text((18, 172), "CUSTOMER:", font=font_xs, fill=(90, 90, 90))
    draw.text((18, 184), (customer_name or "Retail Customer")[:25], font=font_md, fill=(0, 0, 0))

    draw.text((250, 172), "PHONE / STORE:", font=font_xs, fill=(90, 90, 90))
    draw.text((250, 184), f"{customer_phone} | {store_name}"[:30], font=font_sm, fill=(0, 0, 0))

    draw.text((18, 208), "RETURN TYPE:", font=font_xs, fill=(90, 90, 90))
    draw.text((18, 220), (return_type or "REFUND").upper(), font=font_md, fill=(0, 0, 0))

    draw.text((250, 208), "REASON:", font=font_xs, fill=(90, 90, 90))
    draw.text((250, 220), (reason or "Return")[:32], font=font_sm, fill=(0, 0, 0))

    draw.line([(8, 244), (width - 9, 244)], fill=(0, 0, 0), width=2)

    # 5. Returned Items Table Header
    draw.rectangle([(8, 244), (width - 9, 270)], fill=(245, 245, 245))
    draw.text((18, 250), "ITEM DESCRIPTION", font=font_md, fill=(0, 0, 0))
    draw.text((280, 250), "QTY", font=font_md, fill=(0, 0, 0))
    draw.text((330, 250), "COND.", font=font_md, fill=(0, 0, 0))
    draw.text((395, 250), "AMOUNT", font=font_md, fill=(0, 0, 0))
    draw.line([(8, 270), (width - 9, 270)], fill=(0, 0, 0), width=1)

    # Items rows
    y = 278
    items_list = items or []
    for it in items_list[:8]:
        p_name = it.get("name") or "Product"
        if len(p_name) > 28:
            p_name = p_name[:26] + "..."
        qty = str(it.get("quantity", 1))
        cond = (it.get("condition") or "sellable").capitalize()[:8]
        amt = f"Rs.{float(it.get('total_amount', 0.0)):.2f}"

        draw.text((18, y), p_name, font=font_sm, fill=(0, 0, 0))
        draw.text((288, y), qty, font=font_sm, fill=(0, 0, 0))
        draw.text((330, y), cond, font=font_xs, fill=(50, 50, 50))
        draw.text((395, y), amt, font=font_sm, fill=(0, 0, 0))

        y += 24
        draw.line([(18, y - 4), (width - 18, y - 4)], fill=(230, 230, 230), width=1)

    if len(items_list) > 8:
        draw.text((18, y), f"+ {len(items_list) - 8} additional items...", font=font_xs, fill=(100, 100, 100))

    # 6. Footer Totals Section
    draw.line([(8, 560), (width - 9, 560)], fill=(0, 0, 0), width=2)
    draw.rectangle([(8, 560), (width - 9, 620)], fill=(250, 250, 250))

    draw.text((18, 570), "TOTAL RETURN VALUE:", font=font_md, fill=(60, 60, 60))
    draw.text((220, 570), f"Rs. {total_amount:.2f}", font=font_md, fill=(0, 0, 0))

    draw.text((18, 592), "REFUND / CREDIT:", font=font_lg, fill=(0, 120, 0))
    draw.text((220, 592), f"Rs. {refund_amount:.2f}", font=font_lg, fill=(0, 120, 0))

    # Verification Signatures
    draw.line([(8, 620), (width - 9, 620)], fill=(0, 0, 0), width=1)
    draw.text((24, 645), "Customer Signature", font=font_xs, fill=(100, 100, 100))
    draw.text((300, 645), "Store Manager Sign & Seal", font=font_xs, fill=(100, 100, 100))
    draw.line([(20, 642), (140, 642)], fill=(120, 120, 120), width=1)
    draw.line([(290, 642), (440, 642)], fill=(120, 120, 120), width=1)
    brand_sub = " | ".join(p for p in [store_address, f"Tel: {store_phone}" if store_phone else None, f"GSTIN: {gstin}" if gstin else None, footer_text] if p)
    if brand_sub:
        draw.text((18, 658), brand_sub[:76], font=font_xs, fill=(90, 90, 90))

    out = io.BytesIO()
    img.save(out, format="PNG")
    out.seek(0)
    return out.read()
