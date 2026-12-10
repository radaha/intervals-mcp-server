"""
Per-request Intervals.icu credentials for multi-user deployments.

When multi-user mode is on (see ``auth.py``), each connected person signs in
with their own athlete ID and API key. Those are carried inside the OAuth
access token and surface here as claims. Tools and the API client read them
so that every request uses the caller's own key, never the owner's
``API_KEY`` / ``ATHLETE_ID`` from the environment.
"""

from dataclasses import dataclass

USER_ATHLETE_ID_CLAIM = "intervals_athlete_id"
USER_API_KEY_CLAIM = "intervals_api_key"


@dataclass(frozen=True)
class UserCredentials:
    """Intervals.icu credentials of the person who made the current request."""

    athlete_id: str
    api_key: str


def current_user_credentials() -> UserCredentials | None:
    """Return the caller's credentials, or None outside a multi-user request.

    None means the request came from the owner (single-client token), from
    stdio, or from a test without an HTTP context; callers then fall back to
    the environment configuration as before.
    """
    try:
        # Imported lazily so that stdio use and the unit tests do not need an
        # HTTP request context.
        from fastmcp.server.dependencies import (  # pylint: disable=import-outside-toplevel
            get_access_token,
        )

        token = get_access_token()
    except Exception:  # pylint: disable=broad-except  # noqa: BLE001 - no context means no user
        return None
    if token is None:
        return None
    claims = getattr(token, "claims", None) or {}
    athlete_id = claims.get(USER_ATHLETE_ID_CLAIM)
    api_key = claims.get(USER_API_KEY_CLAIM)
    if not athlete_id or not api_key:
        return None
    return UserCredentials(athlete_id=str(athlete_id), api_key=str(api_key))
