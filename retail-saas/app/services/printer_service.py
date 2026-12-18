import hashlib
import json
import platform
import subprocess
import threading
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AppException, NotFoundException
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.printer import PrintJob, Printer
from app.schemas.printer import (
    DiscoveredPrinter,
    PrinterCreate,
    PrinterDiscoverResponse,
    PrinterSetDefaultRequest,
    PrinterTestRequest,
    PrinterTestResponse,
    PrinterUpdate,
    PrintJobRequest,
    PrintJobResponse,
)


class PrinterService:
    def __init__(self, db: Session):
        self.db = db
        self._lock = threading.Lock()
        self._platform = platform.system().lower()

    def _get_user_printers_query(self, user_id: int, tenant_id: int):
        return self.db.query(Printer).filter(
            Printer.user_id == user_id,
            Printer.tenant_id == tenant_id,
        )

    def create_printer(
        self,
        tenant_id: int,
        user_id: int,
        data: PrinterCreate,
        store_id: Optional[int] = None,
    ) -> Printer:
        existing_default = self._get_user_printers_query(user_id, tenant_id).filter(
            Printer.is_default == True
        ).first()
        
        printer = Printer(
            user_id=user_id,
            tenant_id=tenant_id,
            store_id=store_id,
            name=data.name,
            connection_type=data.connection_type,
            usb_vendor_id=data.usb_vendor_id,
            usb_product_id=data.usb_product_id,
            usb_device_path=data.usb_device_path,
            bluetooth_mac=data.bluetooth_mac,
            bluetooth_name=data.bluetooth_name,
            network_ip=data.network_ip,
            network_port=data.network_port,
            paper_width_mm=data.paper_width_mm,
            chars_per_line=data.chars_per_line,
            supports_barcode=data.supports_barcode,
            supports_qr=data.supports_qr,
            supports_image=data.supports_image,
            auto_cut=data.auto_cut,
            print_density=data.print_density,
            print_speed=data.print_speed,
            is_default=existing_default is None,
            is_active=True,
        )
        self.db.add(printer)
        self.db.commit()
        self.db.refresh(printer)
        return printer

    def get_printer(self, tenant_id: int, user_id: int, printer_id: int) -> Printer:
        printer = self._get_user_printers_query(user_id, tenant_id).filter(
            Printer.id == printer_id
        ).first()
        if not printer:
            raise NotFoundException("Printer not found")
        return printer

    def list_printers(self, tenant_id: int, user_id: int) -> list[Printer]:
        return self._get_user_printers_query(user_id, tenant_id).order_by(
            Printer.is_default.desc(), Printer.created_at.desc()
        ).all()

    def update_printer(
        self,
        tenant_id: int,
        user_id: int,
        printer_id: int,
        data: PrinterUpdate,
    ) -> Printer:
        printer = self.get_printer(tenant_id, user_id, printer_id)
        
        updates = data.model_dump(exclude_unset=True)
        for key, value in updates.items():
            setattr(printer, key, value)
        
        self.db.commit()
        self.db.refresh(printer)
        return printer

    def set_default_printer(
        self,
        tenant_id: int,
        user_id: int,
        printer_id: int,
    ) -> Printer:
        target = self.get_printer(tenant_id, user_id, printer_id)
        
        self._get_user_printers_query(user_id, tenant_id).filter(
            Printer.id != printer_id,
            Printer.is_default == True
        ).update({Printer.is_default: False})
        
        target.is_default = True
        self.db.commit()
        self.db.refresh(target)
        return target

    def get_default_printer(self, tenant_id: int, user_id: int) -> Optional[Printer]:
        return self._get_user_printers_query(user_id, tenant_id).filter(
            Printer.is_default == True,
            Printer.is_active == True,
        ).first()

    def delete_printer(
        self,
        tenant_id: int,
        user_id: int,
        printer_id: int,
    ) -> None:
        printer = self.get_printer(tenant_id, user_id, printer_id)
        was_default = printer.is_default
        self.db.delete(printer)
        self.db.commit()
        
        if was_default:
            next_printer = self._get_user_printers_query(user_id, tenant_id).order_by(
                Printer.created_at.desc()
            ).first()
            if next_printer:
                next_printer.is_default = True
                self.db.commit()

    def test_printer(
        self,
        tenant_id: int,
        user_id: int,
        printer_id: int,
        data: PrinterTestRequest,
    ) -> PrinterTestResponse:
        printer = self.get_printer(tenant_id, user_id, printer_id)
        
        test_content = self._generate_test_content(printer, data)
        success, error = self._send_to_printer(printer, test_content)
        
        if success:
            printer.last_connected_at = datetime.utcnow()
            printer.last_error = None
        else:
            printer.last_error = error
        self.db.commit()
        
        return PrinterTestResponse(
            success=success,
            message="Test print sent successfully" if success else f"Test print failed: {error}",
            printer_id=printer.id,
            status="sent" if success else "failed",
            error_message=error,
        )

    def discover_printers(self, tenant_id: int, user_id: int) -> PrinterDiscoverResponse:
        discovered = []
        
        if self._platform == "linux":
            discovered.extend(self._discover_usb_linux())
            discovered.extend(self._discover_bluetooth_linux())
        elif self._platform == "windows":
            discovered.extend(self._discover_usb_windows())
            discovered.extend(self._discover_bluetooth_windows())
        
        configured_ids = set(
            self._get_user_printers_query(user_id, tenant_id).with_entities(
                Printer.usb_device_path, Printer.bluetooth_mac
            ).all()
        )
        configured_usb = {p[0] for p in configured_ids if p[0]}
        configured_bt = {p[1] for p in configured_ids if p[1]}
        
        for p in discovered:
            if p.connection_type == "usb":
                p.is_configured = p.identifier in configured_usb
            elif p.connection_type == "bluetooth":
                p.is_configured = p.identifier in configured_bt
        
        return PrinterDiscoverResponse(printers=discovered)

    def _resolve_printer(
        self,
        tenant_id: int,
        user_id: int,
        printer_id: Optional[int] = None,
    ) -> Printer:
        if printer_id:
            return self.get_printer(tenant_id, user_id, printer_id)
        printer = self.get_default_printer(tenant_id, user_id)
        if not printer:
            raise AppException(
                "No default printer configured. Please configure a printer first.",
                status_code=400,
            )
        return printer

    def _execute_print_job(
        self,
        tenant_id: int,
        user_id: int,
        printer: Printer,
        document_type: str,
        document_id: Optional[int],
        content: str,
        copies: int = 1,
    ) -> PrintJobResponse:
        job = PrintJob(
            printer_id=printer.id,
            user_id=user_id,
            tenant_id=tenant_id,
            document_type=document_type,
            document_id=document_id,
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            copies=copies,
            status="pending",
        )
        self.db.add(job)
        self.db.commit()
        self.db.refresh(job)

        for _ in range(copies):
            success, error = self._send_to_printer(printer, content)
            if not success:
                job.status = "failed"
                job.error_message = error
                self.db.commit()
                return PrintJobResponse.model_validate(job)

        job.status = "completed"
        job.sent_at = datetime.utcnow()
        job.completed_at = datetime.utcnow()
        printer.last_connected_at = datetime.utcnow()
        printer.last_error = None
        self.db.commit()
        self.db.refresh(job)

        return PrintJobResponse.model_validate(job)

    def print_document(
        self,
        tenant_id: int,
        user_id: int,
        data: PrintJobRequest,
    ) -> PrintJobResponse:
        printer = self._resolve_printer(tenant_id, user_id, data.printer_id)

        content = self._generate_document_content(tenant_id, user_id, data)
        if not content:
            raise AppException(
                f"Could not generate content for {data.document_type}",
                status_code=422,
            )

        return self._execute_print_job(
            tenant_id=tenant_id,
            user_id=user_id,
            printer=printer,
            document_type=data.document_type,
            document_id=data.document_id,
            content=content,
            copies=data.copies,
        )

    def print_cart_receipt(
        self,
        tenant_id: int,
        user_id: int,
        cart: dict,
        copies: int = 1,
        printer_id: Optional[int] = None,
    ) -> PrintJobResponse:
        """Render and send a thermal receipt for an active POS cart."""
        printer = self._resolve_printer(tenant_id, user_id, printer_id)
        width = printer.chars_per_line if printer else 48
        items = cart.get("items") or []

        lines = [
            "=" * width,
            "CART RECEIPT".center(width),
            "=" * width,
            f"Date: {datetime.utcnow().strftime('%d-%m-%Y %H:%M')}".ljust(width),
            "-" * width,
            f"{'Item':<20}{'Qty':>4}{'Rate':>10}{'Amt':>10}",
            "-" * width,
        ]

        for item in items:
            name = str(item.get("product_name") or item.get("name") or "Item")[:20]
            qty_val = Decimal(str(item.get("quantity", "1")))
            qty = f"{qty_val:.3f}" if qty_val != int(qty_val) else str(int(qty_val))
            rate = f"{Decimal(str(item.get('unit_price', '0.00'))):>10.2f}"
            amt = f"{Decimal(str(item.get('total_amount', '0.00'))):>10.2f}"
            lines.append(f"{name:<20}{qty:>4}{rate}{amt}")

        subtotal = Decimal(str(cart.get("subtotal", "0.00")))
        discount = Decimal(str(cart.get("discount_amount", "0.00")))
        tax_total = Decimal(str(cart.get("gst_amount", "0.00")))
        grand_total = Decimal(str(cart.get("total_amount", "0.00")))

        lines.extend([
            "-" * width,
            f"{'Subtotal':<34}{subtotal:>10.2f}",
            f"{'Discount':<34}{discount:>10.2f}",
            f"{'Tax':<34}{tax_total:>10.2f}",
            "=" * width,
            f"{'TOTAL':<34}{grand_total:>10.2f}",
            "=" * width,
            "Thank you!".center(width),
            "\n\n\n",
        ])

        return self._execute_print_job(
            tenant_id=tenant_id,
            user_id=user_id,
            printer=printer,
            document_type="receipt",
            document_id=cart.get("cart_id"),
            content="\n".join(lines),
            copies=copies,
        )

    def list_print_jobs(
        self,
        tenant_id: int,
        user_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query = self.db.query(PrintJob).filter(
            PrintJob.tenant_id == tenant_id,
            PrintJob.user_id == user_id,
        ).order_by(PrintJob.created_at.desc())
        
        total = query.with_entities(func.count(PrintJob.id)).scalar() or 0
        items = query.offset((page - 1) * page_size).limit(page_size).all()
        
        return {
            "items": [PrintJobResponse.model_validate(j) for j in items],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
        }

    def _generate_test_content(self, printer: Printer, data: PrinterTestRequest) -> str:
        if data.test_type == "text":
            return data.custom_text or self._default_test_text(printer)
        elif data.test_type == "receipt":
            return self._sample_receipt(printer)
        elif data.test_type == "barcode":
            return self._barcode_test(printer)
        elif data.test_type == "qr":
            return self._qr_test(printer)
        elif data.test_type == "image":
            return self._image_test(printer)
        return self._default_test_text(printer)

    def _default_test_text(self, printer: Printer) -> str:
        width = printer.chars_per_line
        lines = [
            "=" * width,
            "PRINTER TEST PAGE".center(width),
            "=" * width,
            f"Printer: {printer.name}".center(width),
            f"Type: {printer.connection_type.upper()}".center(width),
            f"Paper: {printer.paper_width_mm}mm".center(width),
            "-" * width,
            "Test completed successfully!".center(width),
            "=" * width,
            "\n\n\n",
        ]
        return "\n".join(lines)

    def _sample_receipt(self, printer: Printer) -> str:
        width = printer.chars_per_line
        lines = [
            "=" * width,
            "SAMPLE RECEIPT".center(width),
            "Retail Store Demo".center(width),
            "123 Main Street, City".center(width),
            "Phone: +91-9876543210".center(width),
            "=" * width,
            f"{'Item':<20}{'Qty':>4}{'Price':>10}{'Total':>10}",
            "-" * width,
            f"{'Apple 1kg':<20}{'2':>4}{'150.00':>10}{'300.00':>10}",
            f"{'Banana 1kg':<20}{'3':>4}{'80.00':>10}{'240.00':>10}",
            f"{'Milk 1L':<20}{'1':>4}{'60.00':>10}{'60.00':>10}",
            "-" * width,
            f"{'Subtotal':<34}{'600.00':>10}",
            f"{'GST (18%)':<34}{'108.00':>10}",
            f"{'TOTAL':<34}{'708.00':>10}",
            "=" * width,
            "Thank you for shopping!".center(width),
            "Visit again".center(width),
            "\n\n\n",
        ]
        return "\n".join(lines)

    def _barcode_test(self, printer: Printer) -> str:
        if not printer.supports_barcode:
            return "Barcode not supported on this printer"
        width = printer.chars_per_line
        lines = [
            "=" * width,
            "BARCODE TEST".center(width),
            "=" * width,
            "CODE128: 123456789012".center(width),
            "[BARCODE:123456789012:CODE128]".center(width),
            "\n",
            "EAN13: 8901234567890".center(width),
            "[BARCODE:8901234567890:EAN13]".center(width),
            "\n\n\n",
        ]
        return "\n".join(lines)

    def _qr_test(self, printer: Printer) -> str:
        if not printer.supports_qr:
            return "QR code not supported on this printer"
        width = printer.chars_per_line
        lines = [
            "=" * width,
            "QR CODE TEST".center(width),
            "=" * width,
            "[QR:https://retail-os.example.com/invoice/123]".center(width),
            "\n",
            "Scan to view invoice".center(width),
            "\n\n\n",
        ]
        return "\n".join(lines)

    def _image_test(self, printer: Printer) -> str:
        if not printer.supports_image:
            return "Image printing not supported on this printer"
        width = printer.chars_per_line
        lines = [
            "=" * width,
            "IMAGE TEST".center(width),
            "=" * width,
            "[IMAGE:logo.png]".center(width),
            "\n\n\n",
        ]
        return "\n".join(lines)

    def _generate_document_content(
        self,
        tenant_id: int,
        user_id: int,
        data: PrintJobRequest,
    ) -> Optional[str]:
        if data.document_type == "invoice":
            return self._generate_invoice_content(tenant_id, data.document_id)
        elif data.document_type == "receipt":
            return self._generate_receipt_content(tenant_id, data.document_id)
        elif data.document_type == "kitchen_order":
            return self._generate_kitchen_order_content(tenant_id, data.document_id)
        elif data.document_type == "test":
            return "TEST PRINT\n\n\n"
        return None

    def _generate_invoice_content(self, tenant_id: int, invoice_id: Optional[int]) -> Optional[str]:
        if not invoice_id:
            return None
        invoice = (
            self.db.query(Invoice)
            .filter(Invoice.id == invoice_id, Invoice.tenant_id == tenant_id)
            .first()
        )
        if not invoice:
            return None
        
        printer = self.get_default_printer(tenant_id, invoice.user_id) if invoice.user_id else None
        width = printer.chars_per_line if printer else 48
        
        lines = [
            "=" * width,
            "TAX INVOICE".center(width),
            (invoice.store.name if invoice.store else "Retail Store").center(width),
            (invoice.store.address if invoice.store else "").center(width),
            f"GSTIN: {invoice.store.gstin if invoice.store and invoice.store.gstin else 'N/A'}".center(width),
            "=" * width,
            f"Invoice No: {invoice.invoice_number}".ljust(width),
            f"Date: {invoice.bill_date.strftime('%d-%m-%Y %H:%M') if invoice.bill_date else ''}".ljust(width),
            f"Customer: {invoice.customer.name if invoice.customer else 'Walk-in'}".ljust(width),
            f"Phone: {invoice.customer.phone if invoice.customer and invoice.customer.phone else ''}".ljust(width),
            "-" * width,
            f"{'Item':<20}{'Qty':>4}{'Rate':>10}{'Amt':>10}",
            "-" * width,
        ]
        
        for item in invoice.items:
            name = (item.product.name if item.product else "Item")[:20]
            qty = f"{item.quantity:.3f}" if item.quantity != int(item.quantity) else str(int(item.quantity))
            rate = f"{item.unit_price:.2f}"
            amt = f"{item.total_amount:.2f}"
            lines.append(f"{name:<20}{qty:>4}{rate:>10}{amt:>10}")
        
        lines.extend([
            "-" * width,
            f"{'Subtotal':<34}{invoice.subtotal:>10.2f}",
            f"{'Discount':<34}{invoice.discount_amount:>10.2f}",
            f"{'Taxable':<34}{invoice.taxable_amount:>10.2f}",
            f"{'CGST':<34}{invoice.cgst_amount:>10.2f}",
            f"{'SGST':<34}{invoice.sgst_amount:>10.2f}",
            f"{'IGST':<34}{invoice.igst_amount:>10.2f}",
            "=" * width,
            f"{'GRAND TOTAL':<34}{invoice.total_amount:>10.2f}",
            "=" * width,
            f"Payment: {invoice.payment_method or 'Cash'}".ljust(width),
            "Thank you for your business!".center(width),
            "\n\n\n",
        ])
        return "\n".join(lines)

    def _generate_receipt_content(self, tenant_id: int, document_id: Optional[int]) -> Optional[str]:
        if not document_id:
            return None
        invoice = (
            self.db.query(Invoice)
            .filter(Invoice.id == document_id, Invoice.tenant_id == tenant_id)
            .first()
        )
        if not invoice:
            return self._generate_invoice_content(tenant_id, document_id)
        
        printer = self.get_default_printer(tenant_id, invoice.user_id) if invoice.user_id else None
        width = printer.chars_per_line if printer else 48
        
        lines = [
            "=" * width,
            "RECEIPT".center(width),
            (invoice.store.name if invoice.store else "Retail Store").center(width),
            "=" * width,
            f"Invoice: {invoice.invoice_number}".ljust(width),
            f"Date: {invoice.bill_date.strftime('%d-%m-%Y %H:%M') if invoice.bill_date else ''}".ljust(width),
            "-" * width,
        ]
        
        for item in invoice.items:
            name = (item.product.name if item.product else "Item")[:20]
            qty = f"{item.quantity:.3f}" if item.quantity != int(item.quantity) else str(int(item.quantity))
            rate = f"{item.unit_price:.2f}"
            amt = f"{item.total_amount:.2f}"
            lines.append(f"{name:<20}{qty:>4}{rate:>10}{amt:>10}")
        
        lines.extend([
            "-" * width,
            f"{'TOTAL':<34}{invoice.total_amount:>10.2f}",
            f"{'Paid':<34}{invoice.total_amount:>10.2f}",
            "=" * width,
            "Thank you!".center(width),
            "\n\n\n",
        ])
        return "\n".join(lines)

    def _generate_kitchen_order_content(self, tenant_id: int, order_id: Optional[int]) -> Optional[str]:
        if not order_id:
            return None
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            return None
        
        printer = self.get_default_printer(tenant_id, order.user_id) if order.user_id else None
        width = printer.chars_per_line if printer else 48
        
        lines = [
            "=" * width,
            "KITCHEN ORDER".center(width),
            "=" * width,
            f"Order: {order.order_number}".ljust(width),
            f"Time: {order.created_at.strftime('%H:%M') if order.created_at else ''}".ljust(width),
            f"Table: {getattr(order, 'table_number', None) or 'N/A'}".ljust(width),
            "-" * width,
        ]
        
        for item in order.items:
            name = (item.product.name if item.product else "Item")[:20]
            qty = f"{item.quantity:.3f}" if item.quantity != int(item.quantity) else str(int(item.quantity))
            lines.append(f"{qty}x {name}")
            if item.notes:
                lines.append(f"  Note: {item.notes}")
        
        lines.extend([
            "=" * width,
            "FIRE!".center(width),
            "\n\n\n",
        ])
        return "\n".join(lines)

    def _send_to_printer(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        try:
            if printer.connection_type == "usb":
                return self._send_usb(printer, content)
            elif printer.connection_type == "bluetooth":
                return self._send_bluetooth(printer, content)
            elif printer.connection_type == "network":
                return self._send_network(printer, content)
            else:
                return False, f"Unknown connection type: {printer.connection_type}"
        except Exception as e:
            return False, str(e)

    def _send_usb(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        if self._platform == "linux":
            return self._send_usb_linux(printer, content)
        elif self._platform == "windows":
            return self._send_usb_windows(printer, content)
        return False, f"USB printing not supported on {self._platform}"

    def _send_usb_linux(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        device_path = printer.usb_device_path
        if not device_path:
            return False, "USB device path not configured"
        
        try:
            esc_pos = self._format_esc_pos(content, printer)
            with open(device_path, "wb") as f:
                f.write(esc_pos)
            return True, None
        except PermissionError:
            return False, f"Permission denied accessing {device_path}. Add user to 'lp' group."
        except FileNotFoundError:
            return False, f"Device not found: {device_path}"
        except Exception as e:
            return False, str(e)

    def _send_usb_windows(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        device_path = printer.usb_device_path or "COM3"
        try:
            esc_pos = self._format_esc_pos(content, printer)
            result = subprocess.run(
                ["cmd", "/c", f"copy /b - {device_path}"],
                input=esc_pos,
                capture_output=True,
                timeout=10,
            )
            if result.returncode == 0:
                return True, None
            return False, result.stderr.decode() or "Failed to send to printer"
        except subprocess.TimeoutExpired:
            return False, "Print timeout"
        except Exception as e:
            return False, str(e)

    def _send_bluetooth(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        if self._platform == "linux":
            return self._send_bluetooth_linux(printer, content)
        elif self._platform == "windows":
            return self._send_bluetooth_windows(printer, content)
        return False, f"Bluetooth printing not supported on {self._platform}"

    def _send_bluetooth_linux(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        if not printer.bluetooth_mac:
            return False, "Bluetooth MAC not configured"
        
        try:
            import bluetooth
            
            sock = bluetooth.BluetoothSocket(bluetooth.RFCOMM)
            sock.settimeout(10)
            sock.connect((printer.bluetooth_mac, 1))
            
            esc_pos = self._format_esc_pos(content, printer)
            sock.send(esc_pos)
            sock.close()
            return True, None
        except ImportError:
            return False, "pybluez not installed"
        except Exception as e:
            return False, str(e)

    def _send_bluetooth_windows(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        if not printer.bluetooth_mac:
            return False, "Bluetooth MAC not configured"
        
        try:
            import socket
            
            addr = printer.bluetooth_mac.replace("-", ":")
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            sock.settimeout(10)
            sock.connect((addr, 1))
            
            esc_pos = self._format_esc_pos(content, printer)
            sock.send(esc_pos)
            sock.close()
            return True, None
        except Exception as e:
            return False, str(e)

    def _send_network(self, printer: Printer, content: str) -> tuple[bool, Optional[str]]:
        if not printer.network_ip:
            return False, "Network IP not configured"
        
        try:
            import socket
            
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(10)
            port = printer.network_port or 9100
            sock.connect((printer.network_ip, port))
            
            esc_pos = self._format_esc_pos(content, printer)
            sock.send(esc_pos)
            sock.close()
            return True, None
        except Exception as e:
            return False, str(e)

    def _format_esc_pos(self, content: str, printer: Printer) -> bytes:
        ESC = b"\x1b"
        GS = b"\x1d"
        
        commands = bytearray()
        
        # Initialize
        commands.extend(ESC + b"@")
        
        # Set print density
        density = max(1, min(100, printer.print_density))
        commands.extend(GS + b"\x7b" + bytes([density]))
        
        # Set print speed
        speed = max(1, min(100, printer.print_speed))
        commands.extend(GS + b"\x7d" + bytes([speed]))
        
        # Set paper width
        if printer.paper_width_mm == 58:
            commands.extend(ESC + b"W" + b"\x00" + b"\xc8")  # 200 dots
        elif printer.paper_width_mm == 112:
            commands.extend(ESC + b"W" + b"\x00" + b"\x10")  # 256 dots
        else:  # 80mm default
            commands.extend(ESC + b"W" + b"\x00" + b"\xc8")  # 200 dots (approx)
        
        # Character encoding
        commands.extend(ESC + b"t" + b"\x00")  # PC437
        
        # Content
        for line in content.split("\n"):
            # Handle ESC/POS embedded commands
            if line.startswith("[BARCODE:"):
                self._add_barcode(commands, line, printer)
            elif line.startswith("[QR:"):
                self._add_qr(commands, line, printer)
            elif line.startswith("[IMAGE:"):
                self._add_image(commands, line, printer)
            else:
                commands.extend(line.encode("cp437", errors="replace"))
                commands.extend(b"\n")
        
        # Auto cut
        if printer.auto_cut:
            commands.extend(GS + b"V" + b"\x41" + b"\x00")  # Full cut
        
        return bytes(commands)

    def _add_barcode(self, commands: bytearray, line: str, printer: Printer):
        if not printer.supports_barcode:
            return
        try:
            parts = line.strip("[]").split(":")
            if len(parts) >= 3:
                data = parts[1]
                btype = parts[2].upper()
                GS = b"\x1d"
                commands.extend(GS + b"H" + b"\x02")  # HRI below
                commands.extend(GS + b"h" + b"\x50")  # Height 80
                commands.extend(GS + b"w" + b"\x03")  # Width 3
                if btype == "CODE128":
                    commands.extend(GS + b"k" + b"\x49" + data.encode() + b"\x00")
                elif btype == "EAN13":
                    commands.extend(GS + b"k" + b"\x02" + data.encode() + b"\x00")
        except Exception:
            pass

    def _add_qr(self, commands: bytearray, line: str, printer: Printer):
        if not printer.supports_qr:
            return
        try:
            data = line.strip("[]").split(":", 1)[1]
            GS = b"\x1d"
            commands.extend(GS + b"(k" + b"\x04" + b"\x00" + b"\x31" + b"\x41" + b"\x00")  # QR model 2
            commands.extend(GS + b"(k" + b"\x03" + b"\x00" + b"\x31" + b"\x43" + b"\x03")  # Error correction L
            commands.extend(GS + b"(k" + b"\x03" + b"\x00" + b"\x31" + b"\x44" + b"\x02")  # Size
            data_bytes = data.encode()
            n = len(data_bytes) + 3
            commands.extend(GS + b"(k" + bytes([n % 256, n // 256]) + b"\x31" + b"\x50" + b"\x30" + data_bytes)
            commands.extend(GS + b"(k" + b"\x03" + b"\x00" + b"\x31" + b"\x51" + b"\x30")  # Print
            commands.extend(GS + b"(k" + b"\x03" + b"\x00" + b"\x31" + b"\x52" + b"\x30")  # Print end
        except Exception:
            pass

    def _add_image(self, commands: bytearray, line: str, printer: Printer):
        if not printer.supports_image:
            return
        # Placeholder for image printing (would require PIL/Pillow)
        pass

    def _discover_usb_linux(self) -> list[DiscoveredPrinter]:
        discovered = []
        try:
            result = subprocess.run(
                ["lsusb"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            for line in result.stdout.strip().split("\n"):
                if not line:
                    continue
                parts = line.split()
                if len(parts) >= 6:
                    bus = parts[1]
                    dev = parts[3].rstrip(":")
                    vid_pid = parts[5]
                    if ":" in vid_pid:
                        vid, pid = vid_pid.split(":")
                        name = " ".join(parts[6:])
                        discovered.append(DiscoveredPrinter(
                            connection_type="usb",
                            identifier=f"/dev/bus/usb/{bus}/{dev}",
                            name=f"{name} ({vid_pid})",
                            vendor_id=vid,
                            product_id=pid,
                        ))
        except Exception:
            pass
        
        # Also check /dev/usb/lp*
        try:
            result = subprocess.run(
                ["ls", "/dev/usb/lp*"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            for path in result.stdout.strip().split():
                discovered.append(DiscoveredPrinter(
                    connection_type="usb",
                    identifier=path,
                    name=f"USB Printer ({path})",
                ))
        except Exception:
            pass
        
        return discovered

    def _discover_bluetooth_linux(self) -> list[DiscoveredPrinter]:
        discovered = []
        try:
            result = subprocess.run(
                ["hcitool", "scan"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in result.stdout.strip().split("\n")[1:]:
                if not line.strip():
                    continue
                parts = line.strip().split("\t")
                if len(parts) == 2:
                    mac, name = parts
                    discovered.append(DiscoveredPrinter(
                        connection_type="bluetooth",
                        identifier=mac,
                        name=name,
                    ))
        except Exception:
            pass
        return discovered

    def _discover_usb_windows(self) -> list[DiscoveredPrinter]:
        discovered = []
        try:
            result = subprocess.run(
                ["wmic", "path", "Win32_USBControllerDevice", "get", "Dependent"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in result.stdout.strip().split("\n")[1:]:
                if "USB" in line and ("PRINT" in line.upper() or "POS" in line.upper()):
                    discovered.append(DiscoveredPrinter(
                        connection_type="usb",
                        identifier=line.strip(),
                        name=f"USB Device: {line.strip()}",
                    ))
        except Exception:
            pass
        return discovered

    def _discover_bluetooth_windows(self) -> list[DiscoveredPrinter]:
        discovered = []
        try:
            import socket
            devices = socket.btdiscoverdevices()
            for addr, name in devices:
                discovered.append(DiscoveredPrinter(
                    connection_type="bluetooth",
                    identifier=addr,
                    name=name,
                ))
        except Exception:
            pass
        return discovered
