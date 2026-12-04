import time
import jwt
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter(prefix="/api/dev", tags=["DevAuth"])

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}

_DEV_ROLE_USERS = {
    "doctor": {"id": 1, "name": "Dr. Sujal"},
}


class DevTokenRequest(BaseModel):
    role: str = "doctor"
    name: str | None = None
    allowed_clinic_ids: list[int] | None = None


@router.post("/token")
async def issue_dev_token(req: DevTokenRequest, request: Request):
    if settings.app_env.lower() != "dev":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_HOSTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")

    norm_role = (req.role or "").strip().lower().replace("_", "")
    allowed_roles = {
        r.strip().lower().replace("_", "")
        for r in settings.allowed_roles.split(",")
        if r.strip()
    }
    if norm_role not in allowed_roles or norm_role != "doctor":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unsupported role: {req.role}")

    defaults = _DEV_ROLE_USERS.get(req.role, {"id": 1, "name": f"Dev {req.role}"})
    now = int(time.time())
    payload = {
        "id": defaults["id"],
        "name": req.name or defaults["name"],
        "role": req.role,
        "iat": now,
        "exp": now + 3600,
    }
    if req.allowed_clinic_ids is not None:
        payload["allowed_clinic_ids"] = req.allowed_clinic_ids

    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return {"token": token, "role": req.role, "expires_in": 3600}
