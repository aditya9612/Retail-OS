from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.schemas.printer import (
    DiscoveredPrinter,
    PrinterCreate,
    PrinterDiscoverResponse,
    PrinterResponse,
    PrinterSetDefaultRequest,
    PrinterTestRequest,
    PrinterTestResponse,
    PrinterUpdate,
    PrintJobListResponse,
    PrintJobRequest,
    PrintJobResponse,
)
from app.services.printer_service import PrinterService


router = APIRouter(
    prefix="/printer",
    tags=["Printer"],
)


def get_printer_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PrinterService:
    return PrinterService(db)


@router.post(
    "",
    response_model=PrinterResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Configure a new thermal printer",
    description="Adds a USB, Bluetooth, or network thermal printer for the authenticated user.",
)
def create_printer(
    payload: PrinterCreate,
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store ID"),
    user: User = Depends(require_permission("printer:create")),
    service: PrinterService = Depends(get_printer_service),
):
    effective_store_id = store_id
    if store_id is not None:
        from app.core.security import resolve_authorized_store_id
        effective_store_id = resolve_authorized_store_id(
            service.db,
            user,
            store_id,
            cross_store_msg="Access denied: cannot configure printer for another store",
        )
    return service.create_printer(user.tenant_id, user.id, payload, effective_store_id)


@router.get(
    "",
    response_model=list[PrinterResponse],
    summary="List configured printers",
    description="Returns all printers configured for the authenticated user.",
)
def list_printers(
    user: User = Depends(require_permission("printer:read")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.list_printers(user.tenant_id, user.id)


@router.get(
    "/discover",
    response_model=PrinterDiscoverResponse,
    summary="Discover available printers",
    description="Scans for USB and Bluetooth thermal printers on the system.",
)
def discover_printers(
    user: User = Depends(require_permission("printer:read")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.discover_printers(user.tenant_id, user.id)


@router.get(
    "/default",
    response_model=Optional[PrinterResponse],
    summary="Get default printer",
    description="Returns the user's default printer if configured.",
)
def get_default_printer(
    user: User = Depends(require_permission("printer:read")),
    service: PrinterService = Depends(get_printer_service),
):
    printer = service.get_default_printer(user.tenant_id, user.id)
    return printer


@router.get(
    "/{printer_id}",
    response_model=PrinterResponse,
    summary="Get printer details",
    description="Returns detailed information about a specific printer.",
)
def get_printer(
    printer_id: int,
    user: User = Depends(require_permission("printer:read")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.get_printer(user.tenant_id, user.id, printer_id)


@router.put(
    "/{printer_id}",
    response_model=PrinterResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update printer configuration",
    description="Updates printer settings (name, connection details, preferences).",
)
def update_printer(
    printer_id: int,
    payload: PrinterUpdate,
    user: User = Depends(require_permission("printer:update")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.update_printer(user.tenant_id, user.id, printer_id, payload)


@router.post(
    "/set-default",
    response_model=PrinterResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Set default printer",
    description="Sets the specified printer as the default for the user.",
)
def set_default_printer(
    payload: PrinterSetDefaultRequest,
    user: User = Depends(require_permission("printer:update")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.set_default_printer(user.tenant_id, user.id, payload.printer_id)


@router.post(
    "/{printer_id}/test",
    response_model=PrinterTestResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Test printer",
    description="Sends a test print to verify the printer configuration.",
)
def test_printer(
    printer_id: int,
    payload: PrinterTestRequest,
    user: User = Depends(require_permission("printer:test")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.test_printer(user.tenant_id, user.id, printer_id, payload)


@router.post(
    "/print",
    response_model=PrintJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_operational_write)],
    summary="Print document",
    description="Prints an invoice, receipt, kitchen order, or test page using the default or specified printer.",
)
def print_document(
    payload: PrintJobRequest,
    user: User = Depends(require_permission("printer:print")),
    service: PrinterService = Depends(get_printer_service),
):
    return service.print_document(user.tenant_id, user.id, payload)


@router.get(
    "/jobs/history",
    response_model=PrintJobListResponse,
    summary="Print job history",
    description="Returns paginated print job history for the user.",
)
def list_print_jobs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(require_permission("printer:read")),
    service: PrinterService = Depends(get_printer_service),
):
    result = service.list_print_jobs(user.tenant_id, user.id, page, page_size)
    return PrintJobListResponse(**result)


@router.delete(
    "/{printer_id}",
    response_model=dict,
    dependencies=[Depends(require_operational_write)],
    summary="Delete printer",
    description="Removes a printer configuration. If it was the default, the next printer becomes default.",
)
def delete_printer(
    printer_id: int,
    user: User = Depends(require_permission("printer:delete")),
    service: PrinterService = Depends(get_printer_service),
):
    service.delete_printer(user.tenant_id, user.id, printer_id)
    return {"success": True, "message": "Printer deleted"}
