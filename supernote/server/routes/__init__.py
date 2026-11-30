"""Route handlers for the Supernote Private Cloud HTTP and WebSocket APIs.

Routes are organized by functional domain using `aiohttp.web.RouteTableDef`:
- `supernote.server.routes.admin`: User provisioning, password resets, and quotas (`/api/admin/users*`).
- `supernote.server.routes.system`: Server discovery and health endpoints.
"""

__all__ = [
    "admin",
    "decorators",
    "system",
]
