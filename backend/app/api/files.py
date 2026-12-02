import os
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse

from app.core.auth import CurrentUser, require_clinic_user
from app.export.jobs import REPORTS_DIR, get_export_job

router = APIRouter(prefix="/api/files", tags=["Files"])


def _cleanup_file(filepath: Path) -> None:
    try:
        if filepath.exists():
            os.remove(filepath)
    except Exception:
        pass


@router.get("/jobs/{job_id}")
async def export_job_status(
    job_id: uuid.UUID,
    user: CurrentUser = Depends(require_clinic_user),
):
    try:
        job = await get_export_job(job_id, user.user_id, role=user.role, allowed_clinic_ids=user.allowed_clinic_ids)
    except PermissionError:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized for this export job")
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Export job not found")
    return {
        "file_job_id": str(job["id"]),
        "status": job["status"],
        "format": job["format"],
        "download_url": job.get("download_url"),
        "error": job.get("error"),
    }


@router.get("/download/{job_id:path}")
async def download_file(
    job_id: str,
    background_tasks: BackgroundTasks,
    name: Optional[str] = Query(None),
    user: CurrentUser = Depends(require_clinic_user),
):
    try:
        parsed_job_id = uuid.UUID(job_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Export job not found.")

    try:
        job = await get_export_job(parsed_job_id, user.user_id, role=user.role, allowed_clinic_ids=user.allowed_clinic_ids)
    except PermissionError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Export job not found.")

    if job is None or job.get("status") != "done" or not job.get("file_path"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File has expired or does not exist.")

    reports_root = REPORTS_DIR.resolve()
    filepath = Path(job["file_path"]).resolve()
    if not filepath.is_relative_to(reports_root) or not filepath.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File has expired or does not exist.")

    background_tasks.add_task(_cleanup_file, filepath)
    ext = filepath.suffix.lower()
    media_types = {
        ".pdf": "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    return FileResponse(
        path=filepath,
        filename=name or job.get("file_name") or f"Report{ext}",
        media_type=media_types.get(ext, "application/octet-stream"),
    )
