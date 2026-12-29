"""Shared CSV export utilities for unified UTF-8 BOM, formula sanitization, and branding headers."""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Optional

from fastapi.responses import Response


_SAFE_SIGNED_NUMBER_RE = re.compile(r"^[+-]\d+(\.\d+)?$")


def sanitize_csv_cell(val: Any) -> str:
    """Neutralize CSV/Excel formula injection while preserving clean signed numbers."""
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        if _SAFE_SIGNED_NUMBER_RE.match(s):
            return s
        return "'" + s
    return s


def build_csv_bytes(
    headers: list[str],
    rows: list[list[Any]],
    *,
    branding: Any = None,
    title: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    include_bom: bool = True,
) -> bytes:
    """Build standardized UTF-8 (with optional BOM) CSV bytes with branding & formula protection."""
    buf = io.StringIO()
    writer = csv.writer(buf)

    if branding is not None:
        from app.services.document_renderer_service import _build_full_address

        biz_name = getattr(branding, "business_name", None)
        addr = _build_full_address(
            getattr(branding, "address", None),
            getattr(branding, "city", None),
            getattr(branding, "state", None),
            getattr(branding, "pincode", None),
            getattr(branding, "country", None),
        )
        phone = getattr(branding, "phone", None)
        email = getattr(branding, "email", None)
        show_gstin = getattr(branding, "show_gstin", True)
        gstin = getattr(branding, "gstin", None) if show_gstin else None

        if biz_name:
            writer.writerow([f"# Business: {biz_name}"])
        contact_parts = []
        if addr:
            contact_parts.append(f"Address: {addr}")
        if phone:
            contact_parts.append(f"Phone: {phone}")
        if email:
            contact_parts.append(f"Email: {email}")
        if gstin:
            contact_parts.append(f"GSTIN: {gstin}")
        if contact_parts:
            writer.writerow([f"# {' | '.join(contact_parts)}"])

    if title:
        writer.writerow([f"# Report: {title}"])

    if metadata:
        meta_parts = [f"{k}: {v if v is not None else 'N/A'}" for k, v in metadata.items()]
        if meta_parts:
            writer.writerow([f"# {' | '.join(meta_parts)}"])

    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])

    encoding = "utf-8-sig" if include_bom else "utf-8"
    return buf.getvalue().encode(encoding)


def build_csv_response(
    headers: list[str],
    rows: list[list[Any]],
    *,
    filename: str,
    branding: Any = None,
    title: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    disposition: str = "attachment",
) -> Response:
    """Build a FastAPI Response for standardized CSV downloads with BOM & nosniff header."""
    clean_name = filename if filename.endswith(".csv") else f"{filename}.csv"
    clean_name = re.sub(r"[^A-Za-z0-9._-]", "_", clean_name)
    csv_bytes = build_csv_bytes(
        headers=headers,
        rows=rows,
        branding=branding,
        title=title,
        metadata=metadata,
        include_bom=True,
    )
    disp_type = "inline" if str(disposition).lower() == "inline" else "attachment"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"{disp_type}; filename={clean_name}",
            "X-Content-Type-Options": "nosniff",
        },
    )
