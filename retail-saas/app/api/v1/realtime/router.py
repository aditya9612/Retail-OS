import asyncio
import json
import logging
from datetime import datetime
from typing import Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, WebSocketException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user, get_current_user_ws
from app.models.payment import Payment
from app.models.user import User

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/payments/realtime",
    tags=["payments", "realtime"],
)


class PaymentStatusManager:
    def __init__(self):
        self._connections: Dict[int, Dict[str, Set[WebSocket]]] = {}
        self._payment_subscriptions: Dict[str, Set[WebSocket]] = {}

    def _get_tenant_connections(self, tenant_id: int) -> Dict[str, Set[WebSocket]]:
        if tenant_id not in self._connections:
            self._connections[tenant_id] = {}
        return self._connections[tenant_id]

    async def connect(self, websocket: WebSocket, tenant_id: int, user_id: int):
        await websocket.accept()
        tenant_conns = self._get_tenant_connections(tenant_id)
        if user_id not in tenant_conns:
            tenant_conns[user_id] = set()
        tenant_conns[user_id].add(websocket)
        logger.info(f"WebSocket connected: tenant={tenant_id}, user={user_id}")

    def disconnect(self, websocket: WebSocket, tenant_id: int, user_id: int):
        tenant_conns = self._connections.get(tenant_id, {})
        user_conns = tenant_conns.get(user_id, set())
        user_conns.discard(websocket)
        if not user_conns:
            tenant_conns.pop(user_id, None)
        if not tenant_conns:
            self._connections.pop(tenant_id, None)
        logger.info(f"WebSocket disconnected: tenant={tenant_id}, user={user_id}")

    def subscribe_payment(self, websocket: WebSocket, merchant_order_id: str):
        if merchant_order_id not in self._payment_subscriptions:
            self._payment_subscriptions[merchant_order_id] = set()
        self._payment_subscriptions[merchant_order_id].add(websocket)

    def unsubscribe_payment(self, websocket: WebSocket, merchant_order_id: str):
        subs = self._payment_subscriptions.get(merchant_order_id, set())
        subs.discard(websocket)
        if not subs:
            self._payment_subscriptions.pop(merchant_order_id, None)

    async def broadcast_payment_update(
        self,
        tenant_id: int,
        merchant_order_id: str,
        status: str,
        payment_data: dict,
    ):
        # Notify specific payment subscribers
        subscribers = self._payment_subscriptions.get(merchant_order_id, set())
        message = {
            "type": "payment_status",
            "merchant_order_id": merchant_order_id,
            "status": status,
            "data": payment_data,
            "timestamp": datetime.utcnow().isoformat(),
        }
        dead_connections = set()
        for ws in subscribers:
            try:
                await ws.send_json(message)
            except Exception:
                dead_connections.add(ws)
        for ws in dead_connections:
            self.unsubscribe_payment(ws, merchant_order_id)

        # Notify user-level connections
        tenant_conns = self._connections.get(tenant_id, {})
        for user_conns in tenant_conns.values():
            for ws in user_conns:
                try:
                    await ws.send_json(message)
                except Exception:
                    pass  # Will be cleaned up on disconnect


payment_status_manager = PaymentStatusManager()


async def get_websocket_user(
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db),
) -> User:
    try:
        return get_current_user_ws(token=token, db=db)
    except Exception:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")


@router.websocket("/ws/payment-status")
async def payment_status_websocket(
    websocket: WebSocket,
    token: str = Query(...),
    merchant_order_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    user = await get_websocket_user(websocket, token, db)
    tenant_id = user.tenant_id
    user_id = user.id

    await payment_status_manager.connect(websocket, tenant_id, user_id)

    if merchant_order_id:
        payment_status_manager.subscribe_payment(websocket, merchant_order_id)
        await websocket.send_json({
            "type": "subscribed",
            "merchant_order_id": merchant_order_id,
        })

    try:
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "subscribe" and data.get("merchant_order_id"):
                payment_status_manager.subscribe_payment(websocket, data["merchant_order_id"])
                await websocket.send_json({
                    "type": "subscribed",
                    "merchant_order_id": data["merchant_order_id"],
                })
            elif data.get("type") == "unsubscribe" and data.get("merchant_order_id"):
                payment_status_manager.unsubscribe_payment(websocket, data["merchant_order_id"])
                await websocket.send_json({
                    "type": "unsubscribed",
                    "merchant_order_id": data["merchant_order_id"],
                })
            elif data.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        payment_status_manager.disconnect(websocket, tenant_id, user_id)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        payment_status_manager.disconnect(websocket, tenant_id, user_id)


@router.get(
    "/sse/payment-status",
    summary="Server-Sent Events for Payment Status",
    description="SSE endpoint for real-time payment status updates. Alternative to WebSocket.",
)
async def payment_status_sse(
    merchant_order_id: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from fastapi.responses import StreamingResponse
    from sqlalchemy import or_
    from app.models.order import Order
    from app.models.payment import Payment
    from app.core.security import enforce_single_store_access

    if merchant_order_id:
        initial_check = db.query(Payment).filter(
            Payment.tenant_id == user.tenant_id,
            or_(
                Payment.transaction_id == merchant_order_id,
                Payment.gateway_transaction_id == merchant_order_id,
            ),
        ).first()
        if initial_check and initial_check.order_id is not None:
            order_row = db.query(Order).filter(
                Order.id == initial_check.order_id,
                Order.tenant_id == user.tenant_id,
            ).first()
            if order_row is not None:
                enforce_single_store_access(
                    db,
                    user,
                    order_row.store_id,
                    cross_store_msg="Access denied: payment belongs to another store",
                    not_found_msg="Payment not found",
                )

    def _query_payment():
        db.expire_all()
        return db.query(Payment).filter(
            Payment.tenant_id == user.tenant_id,
            or_(
                Payment.transaction_id == merchant_order_id,
                Payment.gateway_transaction_id == merchant_order_id,
            ),
        ).first()

    def _format_event(payment: Payment) -> str:
        payload = {
            "type": "payment_status",
            "merchant_order_id": merchant_order_id,
            "status": payment.status,
            "data": {
                "payment_id": payment.id,
                "amount": float(payment.amount),
                "gateway_transaction_id": payment.gateway_transaction_id,
            },
            "timestamp": datetime.utcnow().isoformat(),
        }
        return f"data: {json.dumps(payload)}\n\n"

    async def event_generator():
        try:
            last_state = None
            if merchant_order_id:
                payment = _query_payment()
                if payment:
                    last_state = (payment.status, payment.gateway_transaction_id)
                    yield _format_event(payment)

            while True:
                await asyncio.sleep(2)
                if merchant_order_id:
                    payment = _query_payment()
                    if payment:
                        cur_state = (payment.status, payment.gateway_transaction_id)
                        if cur_state != last_state:
                            last_state = cur_state
                            yield _format_event(payment)
                            continue
                yield ": keepalive\n\n"
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"SSE error: {e}")
            return

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/status/{merchant_order_id}",
    summary="Get Real-time Payment Status (Polling)",
    description="Simple polling endpoint for payment status. Use WebSocket or SSE for real-time updates.",
)
async def get_realtime_payment_status(
    merchant_order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from sqlalchemy import or_
    from app.models.order import Order
    from app.models.payment import Payment
    from app.core.security import enforce_single_store_access

    payment = db.query(Payment).filter(
        Payment.tenant_id == user.tenant_id,
        or_(
            Payment.transaction_id == merchant_order_id,
            Payment.gateway_transaction_id == merchant_order_id,
        ),
    ).first()

    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")

    if payment.order_id is not None:
        order_row = db.query(Order).filter(
            Order.id == payment.order_id,
            Order.tenant_id == user.tenant_id,
        ).first()
        if order_row is not None:
            enforce_single_store_access(
                db,
                user,
                order_row.store_id,
                cross_store_msg="Access denied: payment belongs to another store",
                not_found_msg="Payment not found",
            )

    return {
        "merchant_order_id": merchant_order_id,
        "payment_id": payment.id,
        "status": payment.status,
        "amount": float(payment.amount),
        "payment_method": payment.payment_method,
        "transaction_id": payment.transaction_id,
        "gateway_transaction_id": payment.gateway_transaction_id,
        "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
        "gateway_response": payment.gateway_response,
        "timestamp": datetime.utcnow().isoformat(),
    }


@router.websocket("/ws/payments")
async def payments_websocket(
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    user = await get_websocket_user(websocket, token, db)
    tenant_id = user.tenant_id
    user_id = user.id

    await payment_status_manager.connect(websocket, tenant_id, user_id)

    try:
        while True:
            data = await websocket.receive_json()
            if data.get("type") == "subscribe" and data.get("merchant_order_id"):
                payment_status_manager.subscribe_payment(websocket, data["merchant_order_id"])
                await websocket.send_json({
                    "type": "subscribed",
                    "merchant_order_id": data["merchant_order_id"],
                })
            elif data.get("type") == "unsubscribe" and data.get("merchant_order_id"):
                payment_status_manager.unsubscribe_payment(websocket, data["merchant_order_id"])
                await websocket.send_json({
                    "type": "unsubscribed",
                    "merchant_order_id": data["merchant_order_id"],
                })
            elif data.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        payment_status_manager.disconnect(websocket, tenant_id, user_id)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        payment_status_manager.disconnect(websocket, tenant_id, user_id)


def notify_payment_update(
    db: Session,
    tenant_id: int,
    merchant_order_id: str,
    status: str,
    payment_data: dict,
):
    """Call this function from webhook handlers to notify real-time clients."""
    import asyncio
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(
                payment_status_manager.broadcast_payment_update(
                    tenant_id, merchant_order_id, status, payment_data
                )
            )
        else:
            asyncio.run(
                payment_status_manager.broadcast_payment_update(
                    tenant_id, merchant_order_id, status, payment_data
                )
            )
    except Exception:
        pass  # Ignore if no event loop