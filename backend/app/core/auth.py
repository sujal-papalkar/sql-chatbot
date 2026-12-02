import jwt
from fastapi import Header, HTTPException, status

from app.core.config import settings


class CurrentUser:
    def __init__(
        self,
        user_id: str,
        role: str,
        name: str = "",
        allowed_clinic_ids: list[int] | None = None,
    ):
        self.user_id = str(user_id)
        self.role = role
        self.name = name
        self.allowed_clinic_ids: list[int] = allowed_clinic_ids or []


def conversation_scope_matches(stored_ids: list[int] | None, current_ids: list[int] | None) -> bool:
    if stored_ids is None:
        return not current_ids and settings.app_env.lower() not in {"prod", "production"}
    return sorted(set(stored_ids)) == sorted(set(current_ids or []))


def _decode_jwt(authorization: str | None) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")


async def require_clinic_user(authorization: str | None = Header(default=None)) -> CurrentUser:
    """
    Verifies JWT and checks that the user's role is in settings.allowed_roles.
    Extracts optional allowed_clinic_ids for clinic-level scoping.
    """
    payload = _decode_jwt(authorization)
    role = payload.get("role") or payload.get("roleName") or payload.get("Role") or ""
    normalized_role = (role or "").lower().replace("_", "")

    allowed_roles = {
        r.strip().lower().replace("_", "")
        for r in settings.allowed_roles.split(",")
        if r.strip()
    }
    if normalized_role not in allowed_roles:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Access restricted to authorized clinic roles (got role={role})",
        )

    raw_clinics = payload.get("allowed_clinic_ids") or payload.get("clinicIds") or []
    clinic_ids = [int(c) for c in raw_clinics if str(c).isdigit()] if isinstance(raw_clinics, list) else []

    uid = payload.get("id") or payload.get("userId") or payload.get("UserId") or payload.get("sub")
    if settings.app_env.lower() in {"prod", "production"}:
        if not uid:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token has no user identity")
        if normalized_role in {"doctor", "clinicadmin"} and not clinic_ids:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Token has no authorized clinic scope")
    uid = uid or "anonymous"
    return CurrentUser(
        user_id=str(uid),
        role=role,
        name=payload.get("name") or payload.get("Username") or payload.get("email", ""),
        allowed_clinic_ids=clinic_ids,
    )


async def require_admin(authorization: str | None = Header(default=None)) -> CurrentUser:
    """Restricts admin endpoints (catalog rebuild, metrics) to admin/super_admin roles."""
    user = await require_clinic_user(authorization)
    norm_role = user.role.lower().replace("_", "")
    norm_req = settings.required_role.lower().replace("_", "")
    if norm_role not in {norm_req, "admin", "superadmin"}:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Admin privileges required (got role={user.role})",
        )
    return user


# Backwards-compatible alias for any callers importing require_super_admin
require_super_admin = require_clinic_user
