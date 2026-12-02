from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.tenant import (
    request_store_id_ctx,
    store_id_ctx,
    tenant_id_ctx,
    user_id_ctx,
)


class TenantMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        initial_tenant = None
        initial_request_store = None
        if scope.get("type") == "http":
            for name, val in scope.get("headers", []):
                lname = name.lower()
                header_str = val.decode("latin1", errors="ignore").strip()
                if lname == b"x-tenant-id":
                    if header_str.isdigit():
                        initial_tenant = int(header_str)
                elif lname == b"x-store-id":
                    if header_str and header_str.lower() not in {"all", "null", "none", "undefined"}:
                        try:
                            parsed_store = int(header_str)
                            if parsed_store > 0:
                                initial_request_store = parsed_store
                        except ValueError:
                            # Invalid non-integer values are rejected with 422 in get_current_user.
                            pass

        t_tok = tenant_id_ctx.set(initial_tenant)
        u_tok = user_id_ctx.set(None)
        s_tok = store_id_ctx.set(None)
        rs_tok = request_store_id_ctx.set(initial_request_store)
        try:
            await self.app(scope, receive, send)
        finally:
            request_store_id_ctx.reset(rs_tok)
            store_id_ctx.reset(s_tok)
            user_id_ctx.reset(u_tok)
            tenant_id_ctx.reset(t_tok)


