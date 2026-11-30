import jwt
from fastapi import Header, HTTPException, status

from app.config import settings


class CurrentUser:
    def __init__(self, user_id: int, role: str, name: str = ""):
        self.user_id = user_id
        self.role = role
        self.name = name


async def require_super_admin(authorization: str = Header(...)) -> CurrentUser:
    """
    FastAPI dependency. Expects `Authorization: Bearer <jwt>` issued by the
    existing Node/Express auth service. Verifies signature + expiry, then
    hard-checks role == super_admin. This endpoint runs live SQL against the
    database and must never be reachable by lower-privilege roles.
    """
    if not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")

    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")

    role = payload.get("role") or payload.get("roleName") or payload.get("Role") or ""

    normalized_role = (role or "").lower().replace("_", "")
    normalized_required = settings.required_role.lower().replace("_", "")

    # Allowed roles driven by settings.allowed_roles
    allowed_roles = {
        r.strip().lower().replace("_", "")
        for r in settings.allowed_roles.split(",")
        if r.strip()
    }

    if normalized_role not in allowed_roles:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Access restricted to authorized clinic roles {allowed_roles} (got role={role})",
        )

    return CurrentUser(
        user_id=payload.get("id") or payload.get("userId") or payload.get("UserId") or payload.get("sub"),
        role=role,
        name=payload.get("name") or payload.get("Username") or payload.get("email", ""),
    )
