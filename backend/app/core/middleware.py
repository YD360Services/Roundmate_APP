"""
Enterprise Gateway Middleware for RoundMate AI.
Handles distributed trace correlation, latency instrumentation, tenant resolution, and structured audit logs.
"""

import re
import time
import uuid
import logging
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.alerts import security_event
from app.core.context import set_trace_id, set_tenant_id

logger = logging.getLogger("roundmate.gateway")

_ID_SEGMENT = re.compile(r"/(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|\d+)(?=/|$)")


def route_template(path: str) -> str:
    """Path with ids replaced by {id}: span names stay low-cardinality and carry no identifiers (LLD #57)."""
    return _ID_SEGMENT.sub("/{id}", path)


class EnterpriseGatewayMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        # Ignore raw WebSocket handshakes from HTTP lifecycle interception
        if request.scope.get("type") != "http":
            return await call_next(request)

        # 1. Distributed Trace Correlation
        # Look for existing W3C traceparent, X-Trace-ID, or X-Request-ID
        incoming_trace = (
            request.headers.get("x-trace-id")
            or request.headers.get("x-request-id")
            or request.headers.get("traceparent")
        )
        trace_id = incoming_trace or f"rm-{uuid.uuid4().hex[:16]}"
        request.state.trace_id = trace_id
        set_trace_id(trace_id)

        # 2. Tenant scope is NEVER taken from client headers (LLD: identity comes from the authenticated
        # principal). Start unscoped; app.core.deps sets the tenant after verifying the credential.
        tenant_id = "unauthenticated"
        set_tenant_id(tenant_id)

        # 3. High-resolution Request Latency Profiling
        start_time = time.perf_counter()
        
        from app.core.telemetry import span_tracer
        route = route_template(request.url.path)
        with span_tracer.start_span(f"{request.method} {route}", trace_id=trace_id, kind=2,
                                    attributes={"http.method": request.method, "http.route": route}) as span:
            try:
                response: Response = await call_next(request)
            except Exception:
                # Let global exception handlers deal with the error while guaranteeing context preservation
                raise
            finally:
                latency_ms = (time.perf_counter() - start_time) * 1000
            span["attributes"]["http.status_code"] = response.status_code

        # 4. Attach Observability Headers
        response.headers["X-Trace-ID"] = trace_id
        response.headers["X-Response-Time-MS"] = f"{latency_ms:.2f}"

        # 5. Structured Audit Logging
        status_code = response.status_code
        method = request.method
        path = request.url.path
        
        if status_code in (401, 403):
            security_event("auth_denied")
        if status_code >= 400:
            logger.warning(
                f"[Audit Error] {method} {path} status={status_code} "
                f"latency={latency_ms:.2f}ms trace_id={trace_id}"
            )
        else:
            logger.info(
                f"[Audit Access] {method} {path} status={status_code} "
                f"latency={latency_ms:.2f}ms trace_id={trace_id}"
            )

        return response

