import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.category import Category
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.store import Store
from app.schemas.document_setting import BrandingContext
from app.schemas.report import ReportExportRequest

logger = logging.getLogger(__name__)


def _format_currency(val: Any, branding: Optional[BrandingContext] = None) -> str:
    """Format decimal/float with Indian grouping for INR (₹1,15,000.00) or configured currency symbol."""
    curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
    curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
    if val is None or val == "":
        return f"{curr_sym}0.00"
    try:
        from app.services.document_renderer_service import _format_number_grouped

        dec = Decimal(str(val))
        sign = "-" if dec < 0 else ""
        return f"{sign}{curr_sym}{_format_number_grouped(abs(dec), currency_code=curr_code, decimals=2)}"
    except Exception:
        return f"{curr_sym}{val}"


def _format_grouped_num(val: Any, branding: Optional[BrandingContext] = None) -> str:
    curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
    try:
        from app.services.document_renderer_service import _format_number_grouped

        return _format_number_grouped(val, currency_code=curr_code, decimals=2)
    except Exception:
        return str(val or "0.00")


def _format_date_cfg(val: Any, branding: Optional[BrandingContext] = None) -> str:
    if val is None or str(val).strip() == "":
        return "N/A"
    from app.services.document_renderer_service import _format_doc_datetime

    return _format_doc_datetime(val, branding, include_time=False)


def _format_number(val: Any) -> str:
    """Format integer/number with commas."""
    if val is None or val == "":
        return "0"
    try:
        f = float(val)
        if f.is_integer():
            return f"{int(f):,}"
        return f"{f:,.2f}"
    except (ValueError, TypeError):
        return str(val)


def _format_year(val: Any) -> str:
    """Format calendar year without thousands separators (e.g., 2026)."""
    if val is None or val == "":
        return "N/A"
    try:
        return str(int(float(str(val))))
    except (ValueError, TypeError):
        return str(val)


def _format_month_year(year_val: Any, month_val: Any) -> str:
    """Format month and year cleanly (e.g., December 2026)."""
    if month_val is None or month_val == "":
        return "N/A"
    try:
        m_int = int(float(str(month_val)))
        y_int = int(float(str(year_val))) if year_val not in (None, "") else date.today().year
        return datetime(y_int, m_int, 1).strftime("%B %Y")
    except (ValueError, TypeError):
        return str(month_val)


def _format_qty(val: Any) -> str:
    """Format quantities cleanly (integers without .0000; decimals trimmed up to 2 places)."""
    if val is None or val == "":
        return "0"
    try:
        d = Decimal(str(val))
        if d == d.to_integral_value():
            return f"{int(d):,}"
        q = d.normalize()
        return f"{float(q):,.2f}"
    except Exception:
        return str(val)


def _format_pct(val: Any) -> str:
    """Format percentage or return N/A when unavailable."""
    if val is None or str(val).strip() in ("", "N/A", "None"):
        return "N/A"
    s = str(val).strip().rstrip("%").strip()
    try:
        return f"{float(s):.2f}%"
    except (ValueError, TypeError):
        return str(val)


_PDF_CURRENCY_HEADERS = {
    "gross sales",
    "net sales",
    "total sales",
    "aov",
    "net revenue",
    "gross profit",
    "net profit",
    "cost valuation",
    "retail valuation",
    "total spend",
    "total amount",
    "revenue",
    "cost",
    "profit",
    "cost price",
    "retail price",
    "total cost value",
    "total retail value",
    "avg bill size",
    "expenses",
    "taxable amount",
    "taxable value",
    "tax amount",
    "amount collected",
    "operating expenses",
    "cogs",
}


def _format_kv_pdf_rows(
    rows: Optional[List[List[Any]]],
    res: Any,
    branding: Optional[BrandingContext],
) -> List[List[Any]]:
    """Apply semantic PDF formatting (currency, year, month, period, int, pct) to 2-column Metric/Value rows."""
    out: List[List[Any]] = []
    if not rows:
        return out
    yr_ctx = res.get("year") if isinstance(res, dict) else getattr(res, "year", None)
    for r in rows:
        if len(r) < 2:
            out.append(list(r))
            continue
        k = str(r[0] or "").strip()
        kl = k.lower()
        v = r[1]
        if v is None or str(v).strip() == "":
            fmt_v = "N/A"
        elif kl == "year":
            fmt_v = _format_year(v)
        elif kl == "month":
            fmt_v = _format_month_year(yr_ctx, v)
        elif kl == "period" and " to " in str(v):
            parts = [p.strip() for p in str(v).split(" to ", 1)]
            fmt_v = f"{_format_date_cfg(parts[0], branding)} to {_format_date_cfg(parts[1], branding)}"
        elif kl in ("date", "start date", "end date", "as of date"):
            fmt_v = _format_date_cfg(v, branding)
        elif any(tok in kl.split() for tok in ("count", "invoices", "orders", "customers", "points", "skus", "threshold")):
            try:
                fmt_v = _format_number(int(float(str(v))))
            except (ValueError, TypeError):
                fmt_v = str(v)
        elif any(tok in kl for tok in ("rate", "margin", "share", "%")):
            fmt_v = _format_pct(v)
        elif any(
            tok in kl
            for tok in (
                "sales",
                "tax",
                "cgst",
                "sgst",
                "igst",
                "amount",
                "discount",
                "refund",
                "aov",
                "revenue",
                "cogs",
                "expense",
                "profit",
                "spend",
                "collection",
                "liability",
                "credit",
                "ltv",
                "cost",
                "valuation",
            )
        ):
            fmt_v = _format_currency(v, branding=branding)
        else:
            fmt_v = str(v)
        out.append([k, fmt_v])
    return out


def _sanitize_pdf_detail_table(
    headers: Optional[List[str]],
    rows: Optional[List[List[Any]]],
    branding: Optional[BrandingContext],
    replace_store_id_with_index: bool = False,
) -> Tuple[List[str], List[List[Any]]]:
    """Hide internal ID columns and format monetary/qty cells for visible PDF tables without mutating raw export rows."""
    src_headers = list(headers or [])
    src_rows = [list(r) for r in (rows or [])]
    if not src_headers:
        return src_headers, src_rows

    keep_indices: List[int] = []
    out_headers: List[str] = []
    replace_idx_pos: Optional[int] = None
    currency_cols: set[int] = set()
    qty_cols: set[int] = set()

    for idx, h in enumerate(src_headers):
        hl = str(h or "").strip().lower()
        if hl in ("store id", "customer id"):
            if replace_store_id_with_index and replace_idx_pos is None:
                replace_idx_pos = len(out_headers)
                keep_indices.append(idx)
                out_headers.append("#")
            continue
        out_col = len(out_headers)
        keep_indices.append(idx)
        out_headers.append(str(h))
        if hl in _PDF_CURRENCY_HEADERS:
            currency_cols.add(out_col)
        elif hl in ("quantity", "qty sold", "stock qty", "deficit", "quantity sold"):
            qty_cols.add(out_col)

    out_rows: List[List[Any]] = []
    curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
    for r_num, row in enumerate(src_rows, start=1):
        new_row: List[Any] = []
        for out_col, src_idx in enumerate(keep_indices):
            if replace_idx_pos is not None and out_col == replace_idx_pos:
                new_row.append(r_num)
                continue
            val = row[src_idx] if src_idx < len(row) else ""
            if out_col in currency_cols and val not in (None, "", "—", "-", "N/A"):
                s_val = str(val).strip()
                if not any(s_val.startswith(sym) for sym in (curr_sym, "₹", "$", "€", "£")):
                    val = _format_currency(val, branding=branding)
            elif out_col in qty_cols and val not in (None, "", "—", "-", "N/A"):
                val = _format_qty(val)
            new_row.append(val)
        out_rows.append(new_row)

    return out_headers, out_rows


@dataclass
class ReportPresentationData:
    title: str
    report_type: str
    store_info: str
    period_str: str
    generated_on: str
    generated_by: str
    currency: str
    branding: BrandingContext
    kpi_cards: List[Dict[str, Any]]  # Exactly 4 cards: label, value, raw_value, icon, tint
    summary_table: Optional[Dict[str, Any]] = None  # title, headers, rows, total_row
    chart_data: Optional[Dict[str, Any]] = None  # type: 'donut' | 'bar' | 'col', title, labels, values
    detail_table: Dict[str, Any] = field(default_factory=dict)  # title, headers, rows, total_row
    exception_section: Optional[Dict[str, Any]] = None  # title, headers, rows, empty_message
    valuation_summary: Optional[List[Dict[str, Any]]] = None  # metric, amount
    notes: List[str] = field(default_factory=list)
    worksheets: List[Dict[str, Any]] = field(default_factory=list)  # multi-sheet config for Excel
    subtitle: str = ""
    secondary_chart_data: Optional[Dict[str, Any]] = None
    key_takeaways: List[str] = field(default_factory=list)
    period_label: str = "Report Period :"
    empty_chart_message: Optional[str] = None
    detail_first: bool = False


class ReportDesignBuilder:
    """
    Standardized Report Design & Presentation Builder for Retail-OS.
    Constructs reference-matched layouts with exact 4-card KPI summaries,
    category/component distributions, charts, exception tables, and multi-sheet Excel tabs.
    """

    def __init__(self, db: Session):
        self.db = db

    def build_presentation(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        user: Any,
        branding: Optional[BrandingContext] = None,
        raw_headers: Optional[List[str]] = None,
        raw_rows: Optional[List[List[Any]]] = None,
    ) -> ReportPresentationData:
        from app.core.tenant import get_request_store_id_ctx

        tenant_id = getattr(user, "tenant_id", None) or 1
        resolved_store_id = data.store_id or get_request_store_id_ctx() or getattr(user, "store_id", None)

        # 1. Resolve Branding first so store fallback, currency, date_format, and timezone apply consistently
        if not branding:
            try:
                from app.services.document_settings_service import DocumentSettingsService
                branding_store_id = resolved_store_id
                if branding_store_id is None and getattr(data, "store_ids", None) and len(data.store_ids) == 1:
                    branding_store_id = data.store_ids[0]
                branding = DocumentSettingsService(self.db).resolve_branding(
                    tenant_id=tenant_id,
                    store_id=branding_store_id,
                )
            except Exception:
                branding = None

        if not branding:
            branding = BrandingContext(
                business_name="Retail Store",
                address="",
                phone="",
                email="",
                gstin="",
                footer_text="Generated by Retail-OS.",
            )

        # 2. Resolve Store Name without exposing internal DB IDs
        store_info = "All Stores"
        if resolved_store_id:
            store_obj = (
                self.db.query(Store)
                .filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if store_obj and store_obj.name:
                store_info = store_obj.name.strip()
            else:
                store_info = str(getattr(branding, "business_name", None) or "Selected Store")

        # 3. Resolve Period & Metadata using configured date_format, time_format, timezone, and currency
        period_label, period_str = self._resolve_period_str(data, branding=branding, rtype=rtype, res=res)

        from datetime import timezone as _tz
        from app.services.document_renderer_service import _format_doc_datetime
        generated_on = _format_doc_datetime(datetime.now(_tz.utc), branding, include_time=True, include_tz=True)
        generated_by = (
            getattr(user, "full_name", None)
            or getattr(user, "email", "Admin")
            or "Administrator"
        )
        curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        currency = f"{curr_code} ({curr_sym})"

        # 4. Dispatch based on report type
        if rtype == "inventory_valuation":
            pres = self._build_inventory_valuation(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding
            )
        elif rtype in ("sales_daily", "daily_billing", "daily_billing_closure"):
            pres = self._build_sales_daily(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype == "sales_monthly":
            pres = self._build_sales_monthly(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype == "sales_yearly":
            pres = self._build_sales_yearly(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype in ("gst_sales", "gst_summary"):
            pres = self._build_gst_report(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype in ("inventory_stock", "inventory_low"):
            pres = self._build_inventory_stock_low(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype in ("products_top_selling", "products_slow_moving", "products_profitability"):
            pres = self._build_product_reports(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype == "profit_loss":
            pres = self._build_profit_loss(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype in ("customers_overview", "customers_retention", "customers_lifetime_value", "customers_segments"):
            pres = self._build_customer_reports(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype == "payment_summary":
            pres = self._build_payment_summary(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        elif rtype.startswith("multi_store_"):
            pres = self._build_multi_store(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        else:
            pres = self._build_generic(
                rtype, data, res, store_info, period_str, generated_on, generated_by, currency, branding, raw_headers, raw_rows
            )
        pres.period_label = period_label
        return pres

    def _resolve_period_str(
        self,
        data: ReportExportRequest,
        branding: Optional[BrandingContext] = None,
        rtype: str = "",
        res: Any = None,
    ) -> Tuple[str, str]:
        from datetime import timezone as _tz
        from zoneinfo import ZoneInfo

        tz_name = str(getattr(branding, "timezone", None) or "Asia/Kolkata").strip()
        try:
            today_local = datetime.now(_tz.utc).astimezone(ZoneInfo(tz_name)).date()
        except Exception:
            today_local = date.today()

        def _rget(k: str) -> Any:
            if res is None:
                return None
            return res.get(k) if isinstance(res, dict) else getattr(res, k, None)

        def _to_date(val: Any) -> Optional[date]:
            if isinstance(val, datetime):
                return val.date()
            if isinstance(val, date):
                return val
            if isinstance(val, str) and len(val) >= 10:
                try:
                    return date.fromisoformat(val[:10])
                except ValueError:
                    return None
            return None

        if rtype in ("sales_daily", "daily_billing", "daily_billing_closure"):
            t_d = _to_date(_rget("date")) or data.target_date or data.start_date or today_local
            return "Report Date :", _format_date_cfg(t_d, branding)

        if rtype == "sales_monthly":
            yr = int(_rget("year") or data.year or today_local.year)
            mo = int(_rget("month") or data.month or today_local.month)
            m_start = date(yr, mo, 1)
            next_m = date(yr + 1, 1, 1) if mo == 12 else date(yr, mo + 1, 1)
            m_end = next_m - timedelta(days=1) if hasattr(date, "today") else m_start
            eff_end = min(m_end, today_local) if (yr == today_local.year and mo == today_local.month) else m_end
            m_name = datetime(yr, mo, 1).strftime("%B")
            return "Report Period :", f"{m_name} {yr} ({_format_date_cfg(m_start, branding)} to {_format_date_cfg(eff_end, branding)})"

        if rtype == "sales_yearly":
            yr = int(_rget("year") or data.year or today_local.year)
            y_start = date(yr, 1, 1)
            y_end = date(yr, 12, 31)
            eff_end = min(y_end, today_local) if yr == today_local.year else y_end
            return "Report Period :", f"{yr} ({_format_date_cfg(y_start, branding)} to {_format_date_cfg(eff_end, branding)})"

        if rtype in ("inventory_stock", "inventory_low", "inventory_valuation", "multi_store_inventory"):
            as_of = _to_date(_rget("as_of_date")) or today_local
            return "As of Date :", _format_date_cfg(as_of, branding)

        s_d = data.start_date or _to_date(_rget("start_date"))
        e_d = data.end_date or _to_date(_rget("end_date"))
        if s_d and e_d:
            return "Report Period :", f"{_format_date_cfg(s_d, branding)} to {_format_date_cfg(e_d, branding)}"
        if s_d:
            return "Report Period :", f"From {_format_date_cfg(s_d, branding)}"
        if e_d:
            return "Report Period :", f"Through {_format_date_cfg(e_d, branding)}"
        if rtype.startswith("products_") or rtype.startswith("customers_"):
            return "Snapshot Date :", _format_date_cfg(today_local, branding)
        return "As of Date :", _format_date_cfg(today_local, branding)

    # -------------------------------------------------------------------------
    # 1. INVENTORY VALUATION (Exact Reference Match)
    # -------------------------------------------------------------------------
    def _build_inventory_valuation(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
    ) -> ReportPresentationData:
        total_products = res.get("total_products", 0)
        total_units = res.get("total_units", 0)
        cost_val = Decimal(str(res.get("cost_valuation", "0.00")))
        retail_val = Decimal(str(res.get("retail_valuation", "0.00")))

        # 4 KPI cards matching reference image
        kpi_cards = [
            {
                "label": "TOTAL PRODUCTS",
                "value": _format_number(total_products),
                "raw_value": total_products,
                "icon": "box",
                "tint": "blue",
            },
            {
                "label": "TOTAL UNITS",
                "value": _format_number(total_units),
                "raw_value": total_units,
                "icon": "layers",
                "tint": "green",
            },
            {
                "label": "COST VALUATION",
                "value": _format_currency(cost_val),
                "raw_value": float(cost_val),
                "icon": "currency",
                "tint": "orange",
            },
            {
                "label": "RETAIL VALUATION",
                "value": _format_currency(retail_val),
                "raw_value": float(retail_val),
                "icon": "chart",
                "tint": "purple",
            },
        ]

        # Category-wise valuation table
        cat_items = res.get("category_summary", [])
        cat_headers = ["#", "Category", "Products", "Units", "Cost Value (₹)", "Retail Value (₹)", "% Share"]
        cat_rows = []
        chart_labels = []
        chart_values = []

        total_cat_prods = 0
        total_cat_units = 0
        total_cat_cost = Decimal("0.00")
        total_cat_retail = Decimal("0.00")

        for idx, c in enumerate(cat_items, start=1):
            c_name = c["category"]
            c_prods = c["products_count"]
            c_units = c["units"]
            c_cost = Decimal(str(c["cost_value"]))
            c_ret = Decimal(str(c["retail_value"]))
            c_share = c["share_pct"]

            total_cat_prods += c_prods
            total_cat_units += c_units
            total_cat_cost += c_cost
            total_cat_retail += c_ret

            cat_rows.append([
                idx,
                c_name,
                c_prods,
                c_units,
                f"{float(c_cost):,.2f}",
                f"{float(c_ret):,.2f}",
                f"{c_share:.2f}%",
            ])
            chart_labels.append(c_name)
            chart_values.append(float(c_ret))

        # Fallback if no category summary
        if not cat_rows:
            cat_rows.append([1, "General", total_products, total_units, f"{float(cost_val):,.2f}", f"{float(retail_val):,.2f}", "100.00%"])
            chart_labels = ["General"]
            chart_values = [float(retail_val)]
            total_cat_prods = total_products
            total_cat_units = total_units
            total_cat_cost = cost_val
            total_cat_retail = retail_val

        summary_table = {
            "title": "Category-wise Valuation",
            "headers": cat_headers,
            "rows": cat_rows,
            "total_row": [
                "",
                "Total",
                total_cat_prods,
                total_cat_units,
                f"{float(total_cat_cost):,.2f}",
                f"{float(total_cat_retail):,.2f}",
                "100.00%",
            ],
        }

        # Donut Chart: Retail Value by Category
        chart_data = {
            "title": "Retail Value by Category",
            "type": "donut",
            "labels": chart_labels,
            "values": chart_values,
        }

        # Top Products by Retail Value Table
        items = res.get("items", [])
        detail_headers = ["#", "Product Name", "SKU", "HSN/SAC", "Category", "Stock Qty", "Cost Price (₹)", "Retail Price (₹)", "Total Value (₹)"]
        detail_rows = []
        tot_qty = 0
        tot_val = Decimal("0.00")

        for idx, it in enumerate(items[:15], start=1):
            p_name = it["product_name"]
            sku = it["sku"]
            hsn = it.get("hsn_code") or it.get("hsn_sac") or "-"
            cat = it["category"]
            qty = it["stock_qty"]
            cp = Decimal(str(it["cost_price"]))
            rp = Decimal(str(it["retail_price"]))
            tv = Decimal(str(it["total_retail_value"]))

            tot_qty += qty
            tot_val += tv

            detail_rows.append([
                idx,
                p_name,
                sku,
                hsn,
                cat,
                qty,
                f"{float(cp):,.2f}",
                f"{float(rp):,.2f}",
                f"{float(tv):,.2f}",
            ])

        detail_table = {
            "title": "Top Products by Retail Value",
            "headers": detail_headers,
            "rows": detail_rows,
            "total_row": [
                "",
                "Total",
                "",
                "",
                "",
                tot_qty,
                "",
                "",
                f"{float(tot_val):,.2f}",
            ],
        }

        # Low Stock Section
        low_items = res.get("low_stock_items", [])
        low_headers = ["#", "Product Name", "SKU", "Category", "Current Stock", "Minimum Stock", "Status"]
        low_rows = []
        for idx, it in enumerate(low_items, start=1):
            low_rows.append([
                idx,
                it["product_name"],
                it["sku"],
                it["category"],
                it["current_stock"],
                it["minimum_stock"],
                it["status"],
            ])

        exception_section = {
            "title": "Low Stock Items",
            "headers": low_headers,
            "rows": low_rows,
            "empty_message": "No low stock items found.",
        }

        # Valuation Summary table (Metric | Amount)
        valuation_summary = [
            {"metric": "Total Products", "amount": _format_number(total_products)},
            {"metric": "Total Units", "amount": _format_number(total_units)},
            {"metric": "Total Cost Value", "amount": f"{float(cost_val):,.2f}"},
            {"metric": "Total Retail Value", "amount": f"{float(retail_val):,.2f}"},
        ]

        # Notes bullets
        notes = [
            "Stock valuation is based on current available stock.",
            "Cost valuation uses purchase cost (or configured method).",
            "Retail valuation uses configured selling price.",
            "This report is generated for the selected store and period.",
            "Values are in INR (₹).",
        ]

        # Multi-sheet Excel workbook structure
        # Sheet 1: Overview
        # Sheet 2: Product Details
        # Sheet 3: Category Wise
        # Sheet 4: Low Stock
        # Sheet 5: Raw Data
        all_product_rows = []
        for idx, it in enumerate(items, start=1):
            all_product_rows.append([
                idx,
                it["product_name"],
                it["sku"],
                it.get("hsn_sac") or "",
                it["category"],
                it["stock_qty"],
                float(it["cost_price"]),
                float(it["retail_price"]),
                float(it["total_cost_value"]),
                float(it["total_retail_value"]),
            ])

        worksheets = [
            {
                "title": "Overview",
                "is_dashboard": True,
            },
            {
                "title": "Product Details",
                "headers": ["#", "Product Name", "SKU", "HSN/SAC", "Category", "Stock Qty", "Cost Price (₹)", "Retail Price (₹)", "Cost Value (₹)", "Retail Value (₹)"],
                "rows": all_product_rows,
                "has_total": True,
                "total_cols": [6, 9, 10],  # Qty, Cost Val, Retail Val
            },
            {
                "title": "Category Wise",
                "headers": cat_headers,
                "rows": cat_rows,
                "has_total": True,
                "total_cols": [3, 4, 5, 6],
            },
            {
                "title": "Low Stock",
                "headers": low_headers,
                "rows": low_rows,
                "has_total": False,
            },
            {
                "title": "Raw Data",
                "headers": ["Product ID", "Product Name", "SKU", "Category", "Quantity", "Cost Price", "Selling Price", "Total Cost", "Total Retail"],
                "rows": [
                    [it["product_id"], it["product_name"], it["sku"], it["category"], it["stock_qty"], float(it["cost_price"]), float(it["retail_price"]), float(it["total_cost_value"]), float(it["total_retail_value"])]
                    for it in items
                ],
                "has_total": False,
            },
        ]

        potential_profit = max(Decimal("0.00"), retail_val - cost_val)
        secondary_chart_data = {
            "title": "Stock Value Summary",
            "type": "col",
            "labels": ["Retail Value", "Cost Value", "Est. Margin"],
            "values": [float(retail_val), float(cost_val), float(potential_profit)],
        }
        key_takeaways = [
            f"{_format_number(total_products)} SKUs audited totaling {_format_number(total_units)} stock units.",
            f"Total retail stock valuation is {_format_currency(retail_val)} against cost valuation of {_format_currency(cost_val)}.",
            f"{_format_number(len(low_items))} items are currently flagged below minimum stock threshold." if low_items else "All audited SKUs are above minimum reorder thresholds.",
        ]

        return ReportPresentationData(
            title="INVENTORY VALUATION REPORT",
            subtitle="Store Stock Valuation, Category Distribution & Low-Stock Exceptions",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            summary_table=summary_table,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            detail_table=detail_table,
            exception_section=exception_section,
            valuation_summary=valuation_summary,
            notes=notes,
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 2. DAILY SALES & DAILY BILLING
    # -------------------------------------------------------------------------
    def _build_sales_daily(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_code = str(getattr(branding, "currency", None) or "INR").strip().upper() or "INR"
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"

        order_count = int(res.get("order_count") or res.get("invoice_count") or 0)
        gross_sales = Decimal(str(res.get("gross_sales", res.get("total_sales", "0.00"))))
        discounts = Decimal(str(res.get("discount_amount", "0.00")))
        tax_amount = Decimal(str(res.get("tax_amount", "0.00")))
        total_sales = Decimal(str(res.get("total_sales", gross_sales)))
        refund_amount = Decimal(str(res.get("refund_amount", "0.00")))
        net_sales = Decimal(str(res.get("net_sales", res.get("net_collection", "0.00"))))
        aov = Decimal(str(res.get("average_order_value", "0.00")))
        if aov == Decimal("0.00") and order_count > 0:
            aov = (total_sales / Decimal(str(order_count))).quantize(Decimal("0.01"))

        kpi_cards = [
            {"label": "ORDER COUNT", "value": _format_number(order_count), "raw_value": order_count, "icon": "box"},
            {"label": "GROSS SALES", "value": _format_currency(gross_sales, branding), "raw_value": float(gross_sales), "icon": "currency"},
            {"label": "NET SALES", "value": _format_currency(net_sales, branding), "raw_value": float(net_sales), "icon": "chart"},
            {"label": "AVG ORDER VALUE", "value": _format_currency(aov, branding), "raw_value": float(aov), "icon": "layers"},
        ]

        # Payment Breakdown with Transaction Count, Amount Collected, and Percentage Share
        pm = res.get("payment_methods", {}) or {}
        pm_counts = res.get("payment_method_counts", {}) or {}
        if not pm and "cash_sales" in res:
            pm = {
                k: res.get(fld, 0)
                for k, fld in [("CASH", "cash_sales"), ("CARD", "card_sales"), ("UPI", "upi_sales"), ("WALLET", "wallet_sales")]
                if Decimal(str(res.get(fld, 0) or 0)) > 0
            }

        pm_rows = []
        labels = []
        vals = []
        tot_pm = Decimal("0.00")
        tot_tx = 0
        raw_pm_entries: list[tuple[str, int, Decimal]] = []
        for m_name, amt in pm.items():
            d_amt = Decimal(str(amt or "0.00"))
            cnt = int(pm_counts.get(m_name, 0) or 0)
            if d_amt > 0 or cnt > 0:
                tot_pm += d_amt
                tot_tx += cnt
                raw_pm_entries.append((str(m_name).upper(), cnt, d_amt))

        for disp_name, cnt, d_amt in raw_pm_entries:
            share_pct = (d_amt / tot_pm * Decimal("100.00")) if tot_pm > Decimal("0.00") else Decimal("0.00")
            if d_amt > 0:
                labels.append(disp_name)
                vals.append(float(d_amt))
            pm_rows.append([
                disp_name,
                f"{cnt:,}" if cnt > 0 else ("-" if tot_tx == 0 else "0"),
                _format_currency(d_amt, branding),
                f"{float(share_pct):.2f}%",
            ])

        if pm_rows:
            summary_table = {
                "title": "Payment Breakdown",
                "headers": ["Payment Method", "Transaction Count", "Amount Collected", "Percentage Share"],
                "rows": pm_rows,
                "total_row": ["Total Collection", f"{tot_tx:,}" if tot_tx > 0 else "-", _format_currency(tot_pm, branding), "100.00%" if tot_pm > 0 else "0.00%"],
            }
        else:
            summary_table = {
                "title": "Payment Breakdown",
                "headers": ["Payment Method", "Transaction Count", "Amount Collected", "Percentage Share"],
                "rows": [],
                "empty_message": "No payment transactions recorded for this period.",
                "total_row": None,
            }

        # Logical Financial Summary (Gross -> Discounts -> Taxable -> Tax -> Total Invoiced -> Refunds -> Net Sales)
        taxable_sales = max(Decimal("0.00"), gross_sales - discounts)
        fin_rows = [
            ["Gross Sales", _format_currency(gross_sales, branding)],
            ["Discounts", f"-{_format_currency(discounts, branding)}" if discounts > 0 else _format_currency(0, branding)],
            ["Taxable Sales", _format_currency(taxable_sales, branding)],
            ["Tax Amount", _format_currency(tax_amount, branding)],
            ["Total Invoiced Sales", _format_currency(total_sales, branding)],
            ["Refund Amount", f"-{_format_currency(refund_amount, branding)}" if refund_amount > 0 else _format_currency(0, branding)],
            ["Net Sales", _format_currency(net_sales, branding)],
        ]

        detail_table = {
            "title": "Financial Summary",
            "headers": ["Component", f"Amount ({curr_code})"],
            "rows": fin_rows,
            "total_row": None,
            "highlight_last_row": True,
        }

        # Charts: Hide empty/zero-sales chart cleanly; never mix AOV onto aggregate revenue bar chart
        has_revenue_bars = (gross_sales > 0 or tax_amount > 0 or net_sales > 0)
        chart_data = (
            {
                "title": "Sales by Payment Method",
                "type": "donut",
                "labels": labels,
                "values": vals,
            }
            if vals
            else None
        )
        secondary_chart_data = (
            {
                "title": "Revenue Overview",
                "type": "col",
                "labels": ["Gross Sales", "Tax Amount", "Net Sales"],
                "values": [float(gross_sales), float(tax_amount), float(net_sales)],
            }
            if has_revenue_bars
            else None
        )

        empty_chart_message = None
        if not chart_data and not secondary_chart_data:
            if order_count == 0 and refund_amount == 0:
                empty_chart_message = "No sales recorded for the selected reporting period."
            else:
                empty_chart_message = f"{_format_number(order_count)} transaction(s) recorded with zero net revenue ({_format_currency(0, branding)})."

        # Meaningful, non-repetitive insights (only when real activity exists)
        key_takeaways: list[str] = []
        if order_count > 0 or net_sales != Decimal("0.00") or refund_amount > Decimal("0.00"):
            key_takeaways.append(
                f"{_format_number(order_count)} completed order(s) generated {_format_currency(net_sales, branding)} net sales (AOV: {_format_currency(aov, branding)})."
            )
            if raw_pm_entries and tot_pm > 0:
                top_m, _, top_amt = max(raw_pm_entries, key=lambda item: item[2])
                top_share = float(top_amt / tot_pm * Decimal("100"))
                key_takeaways.append(f"Top collection mode: {top_m} contributing {_format_currency(top_amt, branding)} ({top_share:.1f}%).")
            if refund_amount > 0:
                key_takeaways.append(f"Approved refunds deducted for the period: {_format_currency(refund_amount, branding)}.")

        notes = [
            "Reflects confirmed and delivered orders for the target date.",
            "Net sales equals total invoiced sales less approved refunds.",
            f"All monetary figures are reported in {curr_code} ({curr_sym}).",
        ]

        target_d_disp = _format_date_cfg(res.get("date") or data.target_date, branding)
        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Detailed Data", "headers": raw_headers or ["Metric", "Value"], "rows": raw_rows or [], "has_total": False},
            {"title": "Payment Breakdown", "headers": ["Payment Method", "Transaction Count", "Amount Collected", "Percentage Share"], "rows": pm_rows, "has_total": bool(pm_rows), "total_cols": []},
        ]

        rep_title = "DAILY BILLING CLOSURE REPORT" if rtype in ("daily_billing", "daily_billing_closure") else "DAILY SALES REPORT"
        return ReportPresentationData(
            title=rep_title,
            subtitle="Daily Revenue, Tax & Payment Channel Summary",
            report_type=rtype,
            store_info=store_info,
            period_str=target_d_disp if target_d_disp != "N/A" else period_str,
            period_label="Report Date :",
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            summary_table=summary_table,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            empty_chart_message=empty_chart_message,
            detail_table=detail_table,
            detail_first=True,
            notes=notes,
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 3. MONTHLY SALES
    # -------------------------------------------------------------------------
    def _build_sales_monthly(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        order_count = res.get("order_count", 0)
        gross_sales = Decimal(str(res.get("gross_sales", "0.00")))
        net_sales = Decimal(str(res.get("net_sales", "0.00")))
        growth = res.get("growth_rate_pct")
        growth_str = f"{growth}%" if growth is not None else "N/A"

        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        kpi_cards = [
            {"label": "ORDER COUNT", "value": _format_number(order_count), "raw_value": order_count, "icon": "box", "tint": "blue"},
            {"label": "GROSS SALES", "value": _format_currency(gross_sales, branding=branding), "raw_value": float(gross_sales), "icon": "currency", "tint": "green"},
            {"label": "NET SALES", "value": _format_currency(net_sales, branding=branding), "raw_value": float(net_sales), "icon": "chart", "tint": "purple"},
            {"label": "GROWTH RATE", "value": growth_str, "raw_value": growth, "icon": "layers", "tint": "orange"},
        ]

        top_prods = res.get("top_products", [])
        name_counts: Dict[str, int] = {}
        for p in top_prods:
            k_nm = str(p.get("product_name") or "").strip().lower()
            name_counts[k_nm] = name_counts.get(k_nm, 0) + 1

        prod_rows = []
        excel_prod_rows = []
        labels = []
        vals = []
        for idx, p in enumerate(top_prods, start=1):
            p_name = str(p.get("product_name") or "Item")
            if name_counts.get(p_name.strip().lower(), 0) > 1 and p.get("sku"):
                p_disp = f"{p_name} [{p['sku']}]"
            else:
                p_disp = p_name
            qty = p["quantity_sold"]
            rev = Decimal(str(p["revenue"]))
            prod_rows.append([idx, p_disp, _format_qty(qty), _format_grouped_num(rev, branding=branding)])
            excel_prod_rows.append([idx, p_disp, float(qty), float(rev)])
            labels.append(p_disp)
            vals.append(float(rev))

        summary_table = {
            "title": "Top Selling Products This Month (Tax-Incl.)",
            "headers": ["#", "Product Name", "Quantity Sold", f"Revenue ({curr_sym})"],
            "rows": prod_rows,
            "total_row": None,
            "empty_message": "No product sales recorded for the selected month.",
        }

        chart_data = {
            "title": "Top Products Revenue Share",
            "type": "donut",
            "labels": labels,
            "values": vals,
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Metric", "Value"],
            raw_rows or [],
            branding=branding,
        )
        if pdf_det_h == ["Metric", "Value"]:
            pdf_det_r = _format_kv_pdf_rows(pdf_det_r, res, branding)
        detail_table = {
            "title": "Monthly Performance Summary",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": "No monthly sales recorded for the selected period.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Metrics Summary", "headers": raw_headers or ["Metric", "Value"], "rows": raw_rows or [], "has_total": False, "empty_message": "No monthly summary metrics available."},
            {"title": "Top Products", "headers": ["#", "Product Name", "Quantity Sold", f"Revenue ({curr_sym})"], "rows": excel_prod_rows, "has_total": False, "empty_message": "No product sales recorded for the selected month."},
        ]

        secondary_chart_data = {
            "title": "Monthly Revenue Comparison",
            "type": "col",
            "labels": ["Gross Sales", "Net Sales"],
            "values": [float(gross_sales), float(net_sales)],
        }
        key_takeaways = (
            [
                f"{_format_number(order_count)} completed orders generated {_format_currency(net_sales, branding=branding)} net sales (pre-tax gross: {_format_currency(gross_sales, branding=branding)}).",
                f"Month-over-month revenue growth rate: {growth_str}.",
            ]
            if order_count > 0 or net_sales > 0
            else []
        )

        return ReportPresentationData(
            title=f"MONTHLY SALES REPORT ({res.get('year', 2026)}-{res.get('month', 10):02d})",
            subtitle="Monthly Revenue Performance & Top Selling Products",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            summary_table=summary_table,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            empty_chart_message="No sales recorded for the selected reporting month.",
            detail_table=detail_table,
            notes=[
                "Gross Sales sums pre-tax Order.subtotal; Net Sales sums tax-inclusive Order.total_amount less approved refunds.",
                "Top Products revenue reflects tax-inclusive line totals (OrderItem.total_amount) for the top 5 products; differences vs Gross Sales reflect line taxes, discounts, or unranked SKUs.",
                f"Values reported in {currency}.",
            ],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 4. YEARLY SALES
    # -------------------------------------------------------------------------
    def _build_sales_yearly(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        tot_orders = res.get("total_orders", 0)
        gross = Decimal(str(res.get("gross_sales", "0.00")))
        sales = Decimal(str(res.get("total_sales", "0.00")))
        net = Decimal(str(res.get("net_sales", "0.00")))

        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        kpi_cards = [
            {"label": "TOTAL ORDERS", "value": _format_number(tot_orders), "raw_value": tot_orders, "icon": "box", "tint": "blue"},
            {"label": "GROSS SALES", "value": _format_currency(gross, branding=branding), "raw_value": float(gross), "icon": "currency", "tint": "green"},
            {"label": "TOTAL SALES", "value": _format_currency(sales, branding=branding), "raw_value": float(sales), "icon": "layers", "tint": "orange"},
            {"label": "NET SALES", "value": _format_currency(net, branding=branding), "raw_value": float(net), "icon": "chart", "tint": "purple"},
        ]

        mb = res.get("monthly_breakdown", [])
        m_rows = []
        labels = []
        vals = []
        tot_m_orders = 0
        tot_m_net = Decimal("0.00")

        for m in mb:
            m_name = m["month_name"]
            o_cnt = m["order_count"]
            g_amt = Decimal(str(m["gross_sales"]))
            t_amt = Decimal(str(m["total_sales"]))
            n_amt = Decimal(str(m["net_sales"]))

            tot_m_orders += o_cnt
            tot_m_net += n_amt

            m_rows.append([
                m_name,
                o_cnt,
                _format_grouped_num(g_amt, branding=branding),
                _format_grouped_num(t_amt, branding=branding),
                _format_grouped_num(n_amt, branding=branding),
            ])
            labels.append(m_name[:3])
            vals.append(float(n_amt))

        summary_table = {
            "title": "Month-by-Month Sales Breakdown",
            "headers": ["Month", "Orders", f"Gross Sales ({curr_sym})", f"Total Sales ({curr_sym})", f"Net Sales ({curr_sym})"],
            "rows": m_rows,
            "total_row": [
                "Total",
                tot_m_orders,
                _format_grouped_num(gross, branding=branding),
                _format_grouped_num(sales, branding=branding),
                _format_grouped_num(tot_m_net, branding=branding),
            ],
        }

        chart_data = {
            "title": f"Annual Sales Trend ({res.get('year', 2026)})",
            "type": "col",
            "labels": labels,
            "values": vals,
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Monthly Breakdown", "headers": ["Month", "Orders", f"Gross Sales ({curr_sym})", f"Total Sales ({curr_sym})", f"Net Sales ({curr_sym})"], "rows": m_rows, "has_total": True, "total_cols": [2, 3, 4, 5]},
        ]

        secondary_chart_data = {
            "title": "Sales Distribution Summary",
            "type": "donut",
            "labels": [lbl for lbl, v in zip(labels, vals) if v > 0][:6],
            "values": [v for v in vals if v > 0][:6],
        }
        key_takeaways = (
            [
                f"Annual net sales reached {_format_currency(net, branding=branding)} across {_format_number(tot_orders)} total orders.",
                f"Gross sales totaled {_format_currency(gross, branding=branding)} for {res.get('year', 2026)}.",
            ]
            if tot_orders > 0 or net > 0
            else []
        )

        return ReportPresentationData(
            title=f"YEARLY SALES REPORT ({res.get('year', 2026)})",
            subtitle="12-Month Revenue Trajectory & Order Volume",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            summary_table=None,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data if secondary_chart_data["values"] else None,
            empty_chart_message="No sales recorded for the selected calendar year.",
            detail_table=summary_table,
            notes=["Full 12-month calendar aggregation including confirmed/delivered orders and approved refunds.", f"Values reported in {currency}."],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 5. GST REPORTS
    # -------------------------------------------------------------------------
    def _build_gst_report(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        inv_cnt = res.get("invoice_count", 0)
        if rtype == "gst_summary":
            out_tax = Decimal(str(res.get("total_output_tax", "0.00")))
            itc_val = Decimal(str(res.get("total_input_tax_credit", "0.00")))
            net_tax = Decimal(str(res.get("net_tax_liability", "0.00")))
            kpi_cards = [
                {"label": "INVOICE COUNT", "value": _format_number(inv_cnt), "raw_value": inv_cnt, "icon": "box", "tint": "blue"},
                {"label": "OUTPUT TAX", "value": _format_currency(out_tax, branding=branding), "raw_value": float(out_tax), "icon": "currency", "tint": "orange"},
                {"label": "INPUT TAX CREDIT", "value": _format_currency(itc_val, branding=branding), "raw_value": float(itc_val), "icon": "layers", "tint": "green"},
                {"label": "NET TAX LIABILITY", "value": _format_currency(net_tax, branding=branding), "raw_value": float(net_tax), "icon": "chart", "tint": "purple"},
            ]
            taxable = Decimal(str(res.get("taxable_amount", "0.00")))
            tot_tax = out_tax
            tot_amt = net_tax
        else:
            taxable = Decimal(str(res.get("taxable_amount", "0.00")))
            tot_tax = Decimal(str(res.get("total_tax", res.get("total_output_tax", "0.00"))))
            tot_amt = Decimal(str(res.get("total_amount", res.get("net_tax_liability", "0.00"))))

            kpi_cards = [
                {"label": "INVOICE COUNT", "value": _format_number(inv_cnt), "raw_value": inv_cnt, "icon": "box", "tint": "blue"},
                {"label": "TAXABLE VALUE", "value": _format_currency(taxable, branding=branding), "raw_value": float(taxable), "icon": "currency", "tint": "green"},
                {"label": "TOTAL TAX", "value": _format_currency(tot_tax, branding=branding), "raw_value": float(tot_tax), "icon": "layers", "tint": "orange"},
                {"label": "TOTAL INVOICED", "value": _format_currency(tot_amt, branding=branding), "raw_value": float(tot_amt), "icon": "chart", "tint": "purple"},
            ]

        rb = res.get("rate_breakdown", {})
        rb_rows = []
        labels = []
        vals = []
        for idx, (rate_k, vals_d) in enumerate(rb.items(), start=1):
            t_tax = Decimal(str(vals_d.get("tax_amount", 0)))
            t_val = Decimal(str(vals_d.get("taxable_amount", 0)))
            rb_rows.append([idx, rate_k, _format_grouped_num(t_val, branding=branding), _format_grouped_num(t_tax, branding=branding)])
            if t_tax > 0:
                labels.append(rate_k)
                vals.append(float(t_tax))

        summary_table = (
            {
                "title": "GST Rate Breakdown",
                "headers": ["#", "GST Slab", f"Taxable Value ({curr_sym})", f"Tax Collected ({curr_sym})"],
                "rows": rb_rows,
                "total_row": ["", "Total", _format_grouped_num(taxable, branding=branding), _format_grouped_num(tot_tax, branding=branding)],
                "empty_message": "No eligible tax invoices found for the selected reporting period.",
            }
            if rb_rows
            else None
        )

        chart_data = {
            "title": "Tax Collected by GST Slab",
            "type": "donut",
            "labels": labels,
            "values": vals,
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Component", "Value"],
            raw_rows or [],
            branding=branding,
        )
        if pdf_det_h == ["Metric", "Value"]:
            pdf_det_r = _format_kv_pdf_rows(pdf_det_r, res, branding)
        detail_table = {
            "title": "GST Tax Statement",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": "No eligible tax invoices found for the selected reporting period.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Rate Breakdown", "headers": ["#", "GST Slab", f"Taxable Value ({curr_sym})", f"Tax Collected ({curr_sym})"], "rows": rb_rows, "has_total": True, "total_cols": [3, 4], "empty_message": "No GST rate breakdown records for the selected period."},
            {"title": "GST Register", "headers": raw_headers or ["Component", "Value"], "rows": raw_rows or [], "has_total": False, "empty_message": "No eligible tax invoices found for the selected period."},
        ]

        if rtype == "gst_summary":
            secondary_chart_data = {
                "title": "GST Output vs Input Credit vs Net Liability",
                "type": "col",
                "labels": ["Output Tax", "Input Credit", "Net Liability"],
                "values": [float(out_tax), float(itc_val), float(net_tax)],
            }
            key_takeaways = (
                [
                    f"{_format_number(inv_cnt)} tax invoices recorded with total Output GST {_format_currency(out_tax, branding=branding)}.",
                    f"Input Tax Credit claimed: {_format_currency(itc_val, branding=branding)} | Net GST Liability: {_format_currency(net_tax, branding=branding)}.",
                ]
                if inv_cnt > 0 or out_tax > 0 or itc_val > 0
                else []
            )
            gst_title = "GST TAX SUMMARY REPORT"
            gst_subtitle = "Output Tax Liability Summary & ITC Position"
        else:
            secondary_chart_data = {
                "title": "Taxable Value vs Tax Collected",
                "type": "col",
                "labels": ["Taxable Value", "Total Tax", "Total Invoiced"],
                "values": [float(taxable), float(tot_tax), float(tot_amt)],
            }
            key_takeaways = (
                [
                    f"{_format_number(inv_cnt)} tax invoices included with taxable value {_format_currency(taxable, branding=branding)}.",
                    f"Total invoice GST computed: {_format_currency(tot_tax, branding=branding)} (Gross invoiced: {_format_currency(tot_amt, branding=branding)}).",
                ]
                if inv_cnt > 0 or tot_amt > 0
                else []
            )
            gst_title = "GST SALES REGISTER REPORT"
            gst_subtitle = "Output GST Slab Distribution & Taxable Turnover"

        return ReportPresentationData(
            title=gst_title,
            subtitle=gst_subtitle,
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            summary_table=summary_table,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            empty_chart_message="No eligible tax invoices found for the selected reporting period.",
            detail_table=detail_table,
            notes=[
                "Aggregates tax snapshots persisted on invoices generated during the selected date range.",
                "0% GST slab includes zero-rated, exempt, nil-rated, or untaxed invoice lines as recorded; verify product HSN/GST configuration independently.",
                "Rate breakdown sums item-level taxable values; invoice-level coupon discounts (if applied) are reflected in total Taxable Amount.",
                "Figures reflect invoiced tax totals rather than payment collection timing or statutory filing verification.",
            ],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 6. INVENTORY STOCK & LOW STOCK
    # -------------------------------------------------------------------------
    def _build_inventory_stock_low(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        items = res.get("items", [])
        tot_items = len(items)
        tot_qty = sum((Decimal(str(it.get("quantity", 0) or 0)) for it in items), Decimal("0"))
        tot_deficit = sum((Decimal(str(it.get("deficit", 0) or 0)) for it in items), Decimal("0"))
        out_of_stock_cnt = len([i for i in items if (i.get("quantity") or 0) <= 0])
        low_stock_cnt = len([i for i in items if 0 < (i.get("quantity") or 0) <= (i.get("min_stock_level") or i.get("min_stock") or 0)])
        in_stock_cnt = max(0, tot_items - out_of_stock_cnt - low_stock_cnt)
        reorder_cnt = out_of_stock_cnt + low_stock_cnt
        total_audited = int(res.get("total_inventory_skus") or 0)

        if rtype == "inventory_low":
            kpi_cards = [
                {"label": "SKUs AUDITED", "value": _format_number(total_audited if total_audited else tot_items), "raw_value": total_audited if total_audited else tot_items, "icon": "box", "tint": "blue"},
                {"label": "LOW STOCK SKUs", "value": _format_number(tot_items), "raw_value": tot_items, "icon": "alert", "tint": "orange"},
                {"label": "OUT OF STOCK SKUs", "value": _format_number(out_of_stock_cnt), "raw_value": out_of_stock_cnt, "icon": "cart", "tint": "purple"},
                {"label": "TOTAL DEFICIT UNITS", "value": _format_qty(tot_deficit), "raw_value": float(tot_deficit), "icon": "layers", "tint": "green"},
            ]
            rep_title = "LOW STOCK & REORDER REPORT"
            rep_subtitle = "Active SKUs At or Below Minimum Stock Threshold"
            if tot_items == 0:
                if total_audited == 0:
                    empty_msg = ""
                    empty_tbl_msg = "No inventory records available for the selected store."
                    key_takeaways = ["No active inventory records were found in this scope; configure store inventory before tracking reorder thresholds."]
                else:
                    empty_msg = ""
                    empty_tbl_msg = f"All {_format_number(total_audited)} audited SKUs are above minimum stock levels — no low-stock items found for the selected store."
                    key_takeaways = [f"All {_format_number(total_audited)} audited SKUs meet or exceed their configured minimum stock thresholds."]
            else:
                empty_msg = ""
                empty_tbl_msg = "No low-stock items found for the selected store."
                key_takeaways = []
                if low_stock_cnt > 0:
                    key_takeaways.append(f"{_format_number(low_stock_cnt)} SKUs are below minimum stock threshold (but above zero).")
                if out_of_stock_cnt > 0:
                    key_takeaways.append(f"{_format_number(out_of_stock_cnt)} SKUs are currently out of stock.")
                key_takeaways.append(f"{_format_number(tot_items)} SKUs require immediate reorder (Total Deficit: {_format_qty(tot_deficit)} units).")

            chart_data = {
                "title": "Low Stock Severity Breakdown",
                "type": "donut",
                "center_label": "Flagged SKUs",
                "labels": ["Low Stock", "Out of Stock"],
                "values": [low_stock_cnt, out_of_stock_cnt],
            } if tot_items > 0 else None
            secondary_chart_data = {
                "title": "Flagged Inventory Summary",
                "type": "col",
                "labels": ["Flagged SKUs", "Low Stock", "Out of Stock"],
                "values": [tot_items, low_stock_cnt, out_of_stock_cnt],
            } if tot_items > 0 else None
            inv_notes = [
                "Filters active store inventory rows where current quantity <= minimum stock level.",
                "Good-stock items above minimum threshold are excluded from this exception report.",
                "Deficit represents units required to restore each item to its configured minimum stock level.",
            ]
        else:
            kpi_cards = [
                {"label": "TOTAL SKUs AUDITED", "value": _format_number(tot_items), "raw_value": tot_items, "icon": "box", "tint": "blue"},
                {"label": "CURRENT STOCK UNITS", "value": _format_qty(tot_qty), "raw_value": float(tot_qty), "icon": "layers", "tint": "green"},
                {"label": "DEFICIT / SHORTAGE SKUs", "value": _format_number(reorder_cnt), "raw_value": reorder_cnt, "icon": "alert", "tint": "orange"},
                {"label": "REORDER REQUIRED", "value": _format_number(reorder_cnt), "raw_value": reorder_cnt, "icon": "cart", "tint": "purple"},
            ]
            rep_title = "INVENTORY STOCK REPORT"
            rep_subtitle = "Real-time Store Stock Position & Threshold Status"
            empty_msg = "No inventory records available for the selected store."
            empty_tbl_msg = "No inventory records available for the selected store."
            chart_data = {
                "title": "Stock Status (by SKU Count)",
                "type": "donut",
                "center_label": "Total SKUs",
                "labels": ["In Stock", "Low Stock", "Out of Stock"],
                "values": [in_stock_cnt, low_stock_cnt, out_of_stock_cnt],
            }
            secondary_chart_data = {
                "title": "Stock Health Summary",
                "type": "col",
                "labels": ["Total SKUs", "In Stock", "Low Stock", "Out of Stock"],
                "values": [tot_items, in_stock_cnt, low_stock_cnt, out_of_stock_cnt],
            }
            if tot_items == 0:
                key_takeaways = ["No active inventory records were found in this scope."]
            elif reorder_cnt == 0 and low_stock_cnt == 0 and out_of_stock_cnt == 0:
                key_takeaways = [f"All {_format_number(tot_items)} audited SKUs are sufficiently stocked above minimum thresholds ({_format_qty(tot_qty)} total units)."]
            else:
                key_takeaways = []
                if low_stock_cnt > 0:
                    key_takeaways.append(f"{_format_number(low_stock_cnt)} SKUs are below minimum stock threshold.")
                if out_of_stock_cnt > 0:
                    key_takeaways.append(f"{_format_number(out_of_stock_cnt)} SKUs are currently out of stock.")
                key_takeaways.append(f"{_format_number(reorder_cnt)} SKUs require immediate reorder.")
            inv_notes = [
                "Reflects current unbatched inventory balances synchronized from store stock records.",
                "Includes in-stock, low-stock, and out-of-stock active SKUs.",
                "Reorder status compares current quantity against configured minimum stock thresholds.",
            ]

        detail_headers = list(raw_headers or ["Product", "SKU", "Store", "Quantity", "Min Stock", "Deficit"])
        detail_rows = [list(r) for r in (raw_rows or [])]
        if detail_headers and not any("status" in str(h).lower() for h in detail_headers):
            detail_headers.append("Status")
            for idx_r, r_vals in enumerate(detail_rows):
                it = items[idx_r] if idx_r < len(items) else {}
                q_val = it.get("quantity", 0) or 0
                m_val = it.get("min_stock_level") or it.get("min_stock") or 0
                if q_val <= 0:
                    st_lbl = "Out of Stock"
                elif q_val <= m_val:
                    st_lbl = "Low Stock"
                else:
                    st_lbl = "In Stock"
                r_vals.append(st_lbl)

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            detail_headers,
            detail_rows,
            branding=branding,
        )
        detail_table = {
            "title": "Low Stock & Reorder Exceptions" if rtype == "inventory_low" else "Inventory Stock Details",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": empty_tbl_msg,
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Low Stock Items" if rtype == "inventory_low" else "Stock Items", "headers": raw_headers or ["Product", "SKU", "Store", "Quantity", "Min Stock", "Status"], "rows": raw_rows or [], "has_total": False, "empty_message": empty_tbl_msg},
        ]

        return ReportPresentationData(
            title=rep_title,
            subtitle=rep_subtitle,
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            empty_chart_message=empty_msg or None,
            detail_table=detail_table,
            notes=inv_notes,
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 7. PRODUCT ANALYTICS
    # -------------------------------------------------------------------------
    def _build_product_reports(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        prods = res.get("products", [])
        prod_count = len(prods)
        tot_qty = sum(p.get("quantity_sold", 0) for p in prods)
        tot_rev = Decimal(str(sum(Decimal(str(p.get("revenue", 0))) for p in prods)))
        avg_rev = round(tot_rev / Decimal(str(prod_count)), 2) if prod_count > 0 else Decimal("0.00")

        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        kpi_cards = [
            {"label": "PRODUCTS ANALYZED", "value": _format_number(prod_count), "raw_value": prod_count, "icon": "box", "tint": "blue"},
            {"label": "TOTAL UNITS SOLD", "value": _format_number(tot_qty), "raw_value": tot_qty, "icon": "layers", "tint": "green"},
            {"label": "TOTAL REVENUE", "value": _format_currency(tot_rev, branding=branding), "raw_value": float(tot_rev), "icon": "chart", "tint": "purple"},
            {"label": "AVG PRODUCT REVENUE", "value": _format_currency(avg_rev, branding=branding), "raw_value": float(avg_rev), "icon": "currency", "tint": "orange"},
        ]

        labels = [p.get("product_name", "Item")[:14] for p in prods[:6]]
        vals = [float(p.get("revenue", 0)) for p in prods[:6]]

        chart_data = {
            "title": "Top Products by Revenue",
            "type": "col",
            "labels": labels,
            "values": vals,
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Product", "SKU", "Qty Sold", "Revenue", "Orders"],
            raw_rows or [],
            branding=branding,
        )
        detail_table = {
            "title": "Product Performance Rankings",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": "No eligible product records found for the selected criteria.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Product Rankings", "headers": raw_headers or ["Product", "SKU", "Qty Sold", "Revenue", "Orders"], "rows": raw_rows or [], "has_total": False, "empty_message": "No eligible product records found."},
        ]

        secondary_chart_data = {
            "title": "Revenue Share (Top SKUs)",
            "type": "donut",
            "labels": labels[:5],
            "values": vals[:5],
        }
        key_takeaways = (
            [
                f"{_format_number(prod_count)} products analyzed totaling {_format_qty(tot_qty)} units sold.",
                f"Combined product revenue is {_format_currency(tot_rev, branding=branding)} (Average per SKU: {_format_currency(avg_rev, branding=branding)}).",
            ]
            if prod_count > 0 or tot_rev > 0
            else []
        )

        return ReportPresentationData(
            title="PRODUCT PERFORMANCE & SALES REPORT",
            subtitle="SKU Velocity, Revenue Contribution & Ranking",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data if vals else None,
            empty_chart_message="No eligible product records found for the selected criteria.",
            detail_table=detail_table,
            notes=[
                "Revenue reflects tax-inclusive line totals (OrderItem.total_amount) across confirmed/delivered orders.",
                "Profitability cost prioritizes FIFO/FEFO batch allocation unit_cost, then variant/product cost_price or latest PO cost (differing from pre-tax Profit & Loss COGS).",
                f"Values reported in {currency}.",
            ],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 8. PROFIT AND LOSS
    # -------------------------------------------------------------------------
    def _build_profit_loss(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        gross_sales = Decimal(str(res.get("gross_sales", "0.00")))
        gross_profit = Decimal(str(res.get("gross_profit", "0.00")))
        expenses = Decimal(str(res.get("operating_expenses", "0.00")))
        net_profit = Decimal(str(res.get("net_profit", "0.00")))

        kpi_cards = [
            {"label": "GROSS SALES", "value": _format_currency(gross_sales, branding=branding), "raw_value": float(gross_sales), "icon": "box", "tint": "blue"},
            {"label": "GROSS PROFIT", "value": _format_currency(gross_profit, branding=branding), "raw_value": float(gross_profit), "icon": "currency", "tint": "green"},
            {"label": "OPERATING EXPENSES", "value": _format_currency(expenses, branding=branding), "raw_value": float(expenses), "icon": "layers", "tint": "orange"},
            {"label": "NET PROFIT", "value": _format_currency(net_profit, branding=branding), "raw_value": float(net_profit), "icon": "chart", "tint": "purple"},
        ]

        chart_data = {
            "title": "Financial Breakdown",
            "type": "col",
            "labels": ["Gross Sales", "COGS", "Expenses", "Net Profit"],
            "values": [float(gross_sales), float(res.get("cogs", 0)), float(expenses), float(net_profit)],
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Financial Component", f"Amount ({curr_sym})"],
            raw_rows or [],
            branding=branding,
        )
        if len(pdf_det_h) == 2 and pdf_det_h[0] == "Financial Component":
            pdf_det_r = _format_kv_pdf_rows(pdf_det_r, res, branding)
        detail_table = {
            "title": "Profit & Loss Financial Statement",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "highlight_last_row": True,
            "empty_message": "No financial transactions recorded for the selected reporting period.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Statement", "headers": raw_headers or ["Financial Component", f"Amount ({curr_sym})"], "rows": raw_rows or [], "has_total": False, "empty_message": "No financial statement rows available."},
        ]

        cogs_f = max(0.0, float(res.get("cogs", 0) or 0))
        exp_f = max(0.0, float(expenses or 0))
        net_f = max(0.0, float(net_profit or 0))
        secondary_chart_data = {
            "title": "Revenue Allocation Mix",
            "type": "donut",
            "labels": ["COGS", "Operating Expenses", "Net Profit"],
            "values": [cogs_f, exp_f, net_f],
        }
        key_takeaways = (
            [
                f"Gross sales of {_format_currency(gross_sales, branding=branding)} yielded gross profit of {_format_currency(gross_profit, branding=branding)}.",
                f"Operating expenses stood at {_format_currency(expenses, branding=branding)}, resulting in net profit of {_format_currency(net_profit, branding=branding)}.",
            ]
            if gross_sales != 0 or expenses != 0 or net_profit != 0
            else []
        )

        return ReportPresentationData(
            title="PROFIT AND LOSS STATEMENT",
            subtitle="Gross Margin, COGS & Operating Expense Analysis",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data if (cogs_f + exp_f + net_f) > 0 else None,
            empty_chart_message="No financial transactions recorded for the selected reporting period.",
            detail_table=detail_table,
            notes=["Accrual basis financial reporting.", "Operating expenses include active store expenses in the reporting period.", f"Values reported in {currency}."],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 9. CUSTOMER ANALYTICS
    # -------------------------------------------------------------------------
    def _build_customer_reports(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        tot_cust = res.get("total_customers", res.get("total_categorized", res.get("total_customers_counted", 0)))
        act_cust = res.get("active_customers", 0)
        rep_cust = res.get("repeat_customers", 0)
        spend = Decimal(str(res.get("total_spend_all_customers", res.get("average_lifetime_value", "0.00"))))
        spend_label = "AVG LIFETIME VALUE" if "average_lifetime_value" in res and "total_spend_all_customers" not in res else "CUSTOMER SPEND"

        kpi_cards = [
            {"label": "TOTAL CUSTOMERS", "value": _format_number(tot_cust), "raw_value": tot_cust, "icon": "box", "tint": "blue"},
            {"label": "ACTIVE CUSTOMERS", "value": _format_number(act_cust), "raw_value": act_cust, "icon": "layers", "tint": "green"},
            {"label": "REPEAT CUSTOMERS", "value": _format_number(rep_cust), "raw_value": rep_cust, "icon": "layers", "tint": "orange"},
            {"label": spend_label, "value": _format_currency(spend, branding=branding), "raw_value": float(spend), "icon": "chart", "tint": "purple"},
        ]

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Metric", "Value"],
            raw_rows or [],
            branding=branding,
        )
        if pdf_det_h == ["Metric", "Value"]:
            pdf_det_r = _format_kv_pdf_rows(pdf_det_r, res, branding)
        detail_table = {
            "title": "Customer Relationship Analytics",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": "No customer records found for the selected scope.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Customer Data", "headers": raw_headers or ["Metric", "Value"], "rows": raw_rows or [], "has_total": False, "empty_message": "No customer records found for the selected scope."},
        ]

        inactive_cust = max(0, int(tot_cust or 0) - int(act_cust or 0))
        one_time_cust = max(0, int(act_cust or 0) - int(rep_cust or 0))
        chart_data = {
            "title": "Customer Engagement Mix",
            "type": "donut",
            "center_label": "Customers",
            "labels": ["Repeat", "Single-Order", "Inactive"],
            "values": [int(rep_cust or 0), one_time_cust, inactive_cust],
        }
        secondary_chart_data = {
            "title": "Customer Base Overview",
            "type": "col",
            "labels": ["Total", "Active", "Repeat"],
            "values": [int(tot_cust or 0), int(act_cust or 0), int(rep_cust or 0)],
        }
        key_takeaways = (
            [
                f"{_format_number(act_cust)} active customers out of {_format_number(tot_cust)} total profiles.",
                f"{_format_number(rep_cust)} repeat buyers contributing to {_format_currency(spend, branding=branding)} customer spend.",
            ]
            if tot_cust or act_cust or spend > 0
            else []
        )

        return ReportPresentationData(
            title="CUSTOMER ANALYTICS & RETENTION REPORT",
            subtitle="Customer Engagement, Retention & Spend Insights",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            empty_chart_message="No customer records found for the selected scope.",
            detail_table=detail_table,
            notes=["Analyzes registered customer profiles matching the selected tenant and store filters.", "Repeat customers are measured by 2+ confirmed/delivered orders."],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 10. PAYMENT SUMMARY
    # -------------------------------------------------------------------------
    def _build_payment_summary(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        grand_total = Decimal(str(res.get("grand_total", "0.00")))
        pb = res.get("payment_breakdown", {})
        methods_count = len(pb)
        tx_count = sum(vals.get("transaction_count", 0) for vals in pb.values())
        avg_tx = round(grand_total / Decimal(str(tx_count)), 2) if tx_count > 0 else Decimal("0.00")

        kpi_cards = [
            {"label": "GRAND TOTAL", "value": _format_currency(grand_total, branding=branding), "raw_value": float(grand_total), "icon": "currency", "tint": "green"},
            {"label": "TRANSACTIONS", "value": _format_number(tx_count), "raw_value": tx_count, "icon": "box", "tint": "blue"},
            {"label": "PAYMENT MODES", "value": _format_number(methods_count), "raw_value": methods_count, "icon": "layers", "tint": "orange"},
            {"label": "AVG TICKET SIZE", "value": _format_currency(avg_tx, branding=branding), "raw_value": float(avg_tx), "icon": "chart", "tint": "purple"},
        ]

        labels = []
        vals = []
        for m_name, d_vals in pb.items():
            labels.append(m_name)
            vals.append(float(d_vals.get("total_amount", 0)))

        chart_data = {
            "title": "Payment Channel Share",
            "type": "donut",
            "labels": labels,
            "values": vals,
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Payment Method", "Transactions", "Total Amount"],
            raw_rows or [],
            branding=branding,
        )
        detail_table = {
            "title": "Payment Channels Summary",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": ["Total", str(tx_count), _format_currency(grand_total, branding=branding)] if pdf_det_r else None,
            "empty_message": "No payment transactions recorded for the selected reporting period.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Payment Channels", "headers": raw_headers or ["Payment Method", "Transactions", "Total Amount"], "rows": raw_rows or [], "has_total": True, "total_cols": [2, 3], "empty_message": "No payment transactions recorded for the selected period."},
        ]

        tx_counts = [float(d_vals.get("transaction_count", 0)) for d_vals in pb.values()]
        secondary_chart_data = {
            "title": "Transactions by Payment Mode",
            "type": "col",
            "labels": labels,
            "values": tx_counts,
        }
        key_takeaways = (
            [
                f"Total collection of {_format_currency(grand_total, branding=branding)} across {_format_number(tx_count)} transactions.",
                f"Average ticket size across {methods_count} active payment channels is {_format_currency(avg_tx, branding=branding)}.",
            ]
            if tx_count > 0 or grand_total > 0
            else []
        )

        return ReportPresentationData(
            title="PAYMENT RECONCILIATION SUMMARY",
            subtitle="Mode-wise Collection & Transaction Volume",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data if labels else None,
            empty_chart_message="No payment transactions recorded for the selected reporting period.",
            detail_table=detail_table,
            notes=["Payment mode reconciliation across completed transactions.", f"Values reported in {currency}."],
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 11. MULTI-STORE COMPARISONS
    # -------------------------------------------------------------------------
    def _build_multi_store(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Any,
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        store_cnt = getattr(res, "store_count", 0)
        stores_list = getattr(res, "stores", [])

        if rtype == "multi_store_profit":
            net_rev = Decimal(str(getattr(res, "total_tenant_net_revenue", "0.00")))
            gross_p = Decimal(str(getattr(res, "total_tenant_gross_profit", "0.00")))
            net_p = Decimal(str(getattr(res, "total_tenant_net_profit", "0.00")))
            kpi_cards = [
                {"label": "OUTLETS COMPARED", "value": _format_number(store_cnt), "raw_value": store_cnt, "icon": "box", "tint": "blue"},
                {"label": "NET REVENUE", "value": _format_currency(net_rev, branding=branding), "raw_value": float(net_rev), "icon": "currency", "tint": "green"},
                {"label": "GROSS PROFIT", "value": _format_currency(gross_p, branding=branding), "raw_value": float(gross_p), "icon": "chart", "tint": "purple"},
                {"label": "NET PROFIT", "value": _format_currency(net_p, branding=branding), "raw_value": float(net_p), "icon": "layers", "tint": "orange"},
            ]
            chart_title = "Net Profit by Store"
            labels = [s.store_name for s in stores_list[:6]]
            vals = [float(getattr(s, "net_profit", 0)) for s in stores_list[:6]]
            rep_title = "MULTI-STORE PROFIT COMPARISON"

        elif rtype == "multi_store_inventory":
            tot_units = getattr(res, "total_tenant_units", 0)
            cost_val = Decimal(str(getattr(res, "total_tenant_cost_valuation", "0.00")))
            ret_val = Decimal(str(getattr(res, "total_tenant_retail_valuation", "0.00")))
            kpi_cards = [
                {"label": "OUTLETS COMPARED", "value": _format_number(store_cnt), "raw_value": store_cnt, "icon": "box", "tint": "blue"},
                {"label": "TOTAL STOCK UNITS", "value": _format_number(tot_units), "raw_value": tot_units, "icon": "layers", "tint": "orange"},
                {"label": "COST VALUATION", "value": _format_currency(cost_val, branding=branding), "raw_value": float(cost_val), "icon": "chart", "tint": "purple"},
                {"label": "RETAIL VALUATION", "value": _format_currency(ret_val, branding=branding), "raw_value": float(ret_val), "icon": "currency", "tint": "green"},
            ]
            chart_title = "Retail Valuation by Store"
            labels = [s.store_name for s in stores_list[:6]]
            vals = [float(getattr(s, "retail_valuation", 0)) for s in stores_list[:6]]
            rep_title = "MULTI-STORE INVENTORY COMPARISON"

        elif rtype == "multi_store_customer":
            tot_cust = getattr(res, "total_tenant_unique_customers", 0)
            tot_orders = getattr(res, "total_tenant_orders", 0)
            tot_spend = Decimal(str(getattr(res, "total_tenant_spend", "0.00")))
            kpi_cards = [
                {"label": "OUTLETS COMPARED", "value": _format_number(store_cnt), "raw_value": store_cnt, "icon": "box", "tint": "blue"},
                {"label": "UNIQUE CUSTOMERS", "value": _format_number(tot_cust), "raw_value": tot_cust, "icon": "layers", "tint": "orange"},
                {"label": "TOTAL ORDERS", "value": _format_number(tot_orders), "raw_value": tot_orders, "icon": "chart", "tint": "purple"},
                {"label": "TOTAL SPEND", "value": _format_currency(tot_spend, branding=branding), "raw_value": float(tot_spend), "icon": "currency", "tint": "green"},
            ]
            chart_title = "Customer Spend by Store"
            labels = [s.store_name for s in stores_list[:6]]
            vals = [float(getattr(s, "total_spend", 0)) for s in stores_list[:6]]
            rep_title = "MULTI-STORE CUSTOMER COMPARISON"

        else:
            tot_rev = Decimal(str(getattr(res, "total_tenant_net_sales", "0.00")))
            tot_gross = Decimal(str(getattr(res, "total_tenant_gross_sales", "0.00")))
            tot_orders = getattr(res, "total_tenant_orders", 0)
            kpi_cards = [
                {"label": "OUTLETS COMPARED", "value": _format_number(store_cnt), "raw_value": store_cnt, "icon": "box", "tint": "blue"},
                {"label": "NET SALES", "value": _format_currency(tot_rev, branding=branding), "raw_value": float(tot_rev), "icon": "currency", "tint": "green"},
                {"label": "GROSS SALES", "value": _format_currency(tot_gross, branding=branding), "raw_value": float(tot_gross), "icon": "chart", "tint": "purple"},
                {"label": "TOTAL ORDERS", "value": _format_number(tot_orders), "raw_value": tot_orders, "icon": "layers", "tint": "orange"},
            ]
            chart_title = "Revenue by Store"
            labels = [s.store_name for s in stores_list[:6]]
            vals = [float(getattr(s, "net_sales", 0)) for s in stores_list[:6]]
            rep_title = "MULTI-STORE REVENUE COMPARISON"

        chart_data = {
            "title": chart_title,
            "type": "col",
            "labels": labels,
            "values": vals,
        }

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["#", "Store Name", "Orders", "Gross Sales", "Net Sales", "AOV"],
            raw_rows or [],
            branding=branding,
            replace_store_id_with_index=True,
        )
        detail_table = {
            "title": "Multi-Store Performance Matrix",
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
            "empty_message": "No store performance records found for the selected outlets.",
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Store Comparison", "headers": raw_headers or ["Store ID", "Store Name", "Metric 1", "Metric 2"], "rows": raw_rows or [], "has_total": False, "empty_message": "No store records found for comparison."},
        ]

        secondary_chart_data = {
            "title": "Share by Outlet",
            "type": "donut",
            "labels": [l for l, v in zip(labels, vals) if v > 0],
            "values": [v for v in vals if v > 0],
        }
        outlet_word = "outlet" if store_cnt == 1 else "outlets"
        if rtype == "multi_store_profit":
            active_stores = [
                s for s in stores_list
                if float(getattr(s, "net_revenue", 0) or 0) != 0
                or float(getattr(s, "cogs", 0) or 0) != 0
                or float(getattr(s, "operating_expenses", 0) or 0) != 0
            ]
            top_store = max(active_stores, key=lambda s: float(getattr(s, "net_profit", 0) or 0)) if active_stores else None
            ms_notes = [
                "COGS uses OrderItem.quantity * current Product.cost_price; negative profit reflects catalog cost_price + expenses exceeding net revenue.",
                f"Values reported in {currency}.",
            ]
        elif rtype == "multi_store_inventory":
            active_stores = [s for s in stores_list if float(getattr(s, "retail_valuation", 0) or 0) > 0]
            top_store = active_stores[0] if active_stores else None
            ms_notes = ["Multi-store benchmark across unbatched active inventory.", f"Values reported in {currency}."]
        elif rtype == "multi_store_customer":
            active_stores = [s for s in stores_list if int(getattr(s, "total_orders", 0) or 0) > 0 or float(getattr(s, "total_spend", 0) or 0) > 0]
            top_store = active_stores[0] if active_stores else None
            ms_notes = ["Multi-store benchmark across confirmed/delivered customer orders.", f"Values reported in {currency}."]
        else:
            active_stores = [s for s in stores_list if float(getattr(s, "net_sales", 0) or 0) > 0 or int(getattr(s, "order_count", 0) or 0) > 0]
            top_store = active_stores[0] if active_stores else None
            ms_notes = ["Multi-store revenue benchmark comparison across tenant stores.", f"Values reported in {currency}."]

        key_takeaways = []
        if store_cnt > 0:
            key_takeaways.append(f"Benchmark covers {_format_number(store_cnt)} {outlet_word} within the tenant.")
            if top_store is not None:
                key_takeaways.append(f"Leading active store in comparison: {top_store.store_name}.")
            else:
                key_takeaways.append("No active store transactions or stock recorded in this comparison period.")

        has_any_active = bool(active_stores)
        return ReportPresentationData(
            title=rep_title,
            subtitle="Cross-Outlet Benchmark & Store Performance Matrix",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data if secondary_chart_data["values"] else None,
            empty_chart_message=None if has_any_active else "No store performance records found for the selected reporting period.",
            detail_table=detail_table,
            notes=ms_notes,
            key_takeaways=key_takeaways,
            worksheets=worksheets,
        )

    # -------------------------------------------------------------------------
    # 12. GENERIC FALLBACK
    # -------------------------------------------------------------------------
    def _build_generic(
        self,
        rtype: str,
        data: ReportExportRequest,
        res: Dict[str, Any],
        store_info: str,
        period_str: str,
        generated_on: str,
        generated_by: str,
        currency: str,
        branding: BrandingContext,
        raw_headers: Optional[List[str]],
        raw_rows: Optional[List[List[Any]]],
    ) -> ReportPresentationData:
        curr_sym = str(getattr(branding, "currency_symbol", None) or "₹").strip() or "₹"
        kpi_cards = [
            {"label": "RECORD COUNT", "value": _format_number(len(raw_rows or [])), "raw_value": len(raw_rows or []), "icon": "box", "tint": "blue"},
            {"label": "GENERATED STATUS", "value": "COMPLETED", "raw_value": "COMPLETED", "icon": "layers", "tint": "green"},
            {"label": "STORE SCOPE", "value": store_info[:18], "raw_value": store_info, "icon": "currency", "tint": "orange"},
            {"label": "CURRENCY", "value": currency, "raw_value": currency, "icon": "chart", "tint": "purple"},
        ]

        pdf_det_h, pdf_det_r = _sanitize_pdf_detail_table(
            raw_headers or ["Metric", "Value"],
            raw_rows or [],
            branding=branding,
        )
        detail_table = {
            "title": rtype.replace("_", " ").title(),
            "headers": pdf_det_h,
            "rows": pdf_det_r,
            "total_row": None,
        }

        worksheets = [
            {"title": "Overview", "is_dashboard": True},
            {"title": "Data", "headers": raw_headers or ["Metric", "Value"], "rows": raw_rows or [], "has_total": False},
        ]

        return ReportPresentationData(
            title=rtype.replace("_", " ").upper(),
            subtitle="Operational Data Export & Summary",
            report_type=rtype,
            store_info=store_info,
            period_str=period_str,
            generated_on=generated_on,
            generated_by=generated_by,
            currency=currency,
            branding=branding,
            kpi_cards=kpi_cards,
            detail_table=detail_table,
            notes=["Generated automatically by Retail-OS Enterprise.", f"Values reported in {currency}."],
            key_takeaways=[
                f"Total records exported: {_format_number(len(raw_rows or []))}.",
                f"Scope: {store_info} ({period_str}).",
            ],
            worksheets=worksheets,
        )
