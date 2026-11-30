import re
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import jwt
from fastapi.testclient import TestClient

from app.core.config import settings
from app.export.jobs import REPORTS_DIR
from app.main import app


def _mint_token(user_id: str, role: str = "doctor") -> str:
    return jwt.encode({"id": user_id, "role": role}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def test_download_requires_auth_and_ownership_and_blocks_traversal():
    client = TestClient(app, raise_server_exceptions=False)
    job_id = uuid.uuid4()
    tmp_file = REPORTS_DIR / f"test_{job_id}.pdf"
    tmp_file.write_bytes(b"%PDF-1.4 test")

    try:
        # 1. No token -> 401
        resp = client.get(f"/api/files/download/{job_id}")
        assert resp.status_code == 401

        # 2. Another user's job -> 404
        other_token = _mint_token("user_2")
        with patch("app.api.files.get_export_job", new=AsyncMock(side_effect=PermissionError("forbidden"))):
            resp = client.get(
                f"/api/files/download/{job_id}",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert resp.status_code == 404

        # 3. Path traversal in URL -> 404
        owner_token = _mint_token("user_1")
        resp = client.get(
            "/api/files/download/../../etc/passwd",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        assert resp.status_code in (400, 404)

        # 4. Path traversal in stored file_path -> 404
        outside_path = str(Path(REPORTS_DIR).parent / "outside.pdf")
        with patch(
            "app.api.files.get_export_job",
            new=AsyncMock(return_value={"id": job_id, "user_id": "user_1", "status": "done", "file_path": outside_path, "file_name": "outside.pdf"}),
        ):
            resp = client.get(
                f"/api/files/download/{job_id}",
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert resp.status_code == 404

        # 5. Owner with valid file -> 200
        with patch(
            "app.api.files.get_export_job",
            new=AsyncMock(return_value={"id": job_id, "user_id": "user_1", "status": "done", "file_path": str(tmp_file), "file_name": "report.pdf"}),
        ):
            resp = client.get(
                f"/api/files/download/{job_id}",
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert resp.status_code == 200
            assert resp.content == b"%PDF-1.4 test"
    finally:
        if tmp_file.exists():
            tmp_file.unlink()


def test_dev_token_endpoint_and_no_jwt_in_frontend():
    client = TestClient(app, raise_server_exceptions=False)

    # In dev mode -> issues valid short-lived JWT
    with patch.object(settings, "app_env", "dev"):
        resp = client.post("/api/dev/token", json={"role": "doctor"})
        assert resp.status_code == 200
        tok = resp.json()["token"]
        decoded = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        assert decoded["role"] == "doctor"

    # Outside dev mode -> 404
    with patch.object(settings, "app_env", "prod"):
        resp = client.post("/api/dev/token", json={"role": "doctor"})
        assert resp.status_code == 404

    # No JWT-shaped strings in frontend/src
    frontend_src = Path(__file__).resolve().parent.parent.parent / "frontend" / "src"
    jwt_re = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
    for p in frontend_src.rglob("*"):
        if p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            assert not jwt_re.search(text), f"JWT-shaped string found in {p}"
