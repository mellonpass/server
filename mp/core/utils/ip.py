from django.http import HttpRequest
from ipware import get_client_ip


# Used for ratelimiting.
# Detect CLIENT_IP properly using ipware.
def rl_client_ip(group: object, request: HttpRequest) -> str:  # noqa: ARG001
    """Return a ratelimit key scoped to the client IP or 'unknown'."""
    client_ip, _ = get_client_ip(request)
    return client_ip or "unknown"


def rl_user_or_ip(group: object, request: HttpRequest) -> str:
    """Return a ratelimit key scoped to the authenticated user or client IP."""
    if request.user.is_authenticated:
        return str(request.user.pk)
    return rl_client_ip(group, request)
