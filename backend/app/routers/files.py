import os
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse

router = APIRouter()

REPORTS_DIR = Path(__file__).parent.parent.parent / "tmp_reports"

def cleanup_file(filepath: Path):
    try:
        if filepath.exists():
            os.remove(filepath)
    except Exception as e:
        print(f"Failed to cleanup {filepath}: {e}")

@router.get("/download/{filename}", tags=["File Generation"])
async def download_file(
    filename: str,
    background_tasks: BackgroundTasks,
    name: Optional[str] = Query(None, description="Document name for the downloaded file"),
):
    filepath = REPORTS_DIR / filename
    
    if not filepath.exists():
        raise HTTPException(status_code=404, detail="File has expired or does not exist.")
        
    background_tasks.add_task(cleanup_file, filepath)

    ext = filepath.suffix.lower()
    
    media_types = {
        ".pdf": "application/pdf",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    }
    
    download_filename = name if name else f"Report{ext}"
    media_type = media_types.get(ext, "application/octet-stream")
    
    return FileResponse(
        path=filepath, 
        filename=download_filename, 
        media_type=media_type
    )

