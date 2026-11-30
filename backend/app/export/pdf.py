"""PDF export generator reusing the existing Jinja2 + Playwright template pipeline."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.export._renderer import convert_file_local


async def generate_pdf_file(tables_data: list[dict[str, Any]]) -> dict[str, Any]:
    return await convert_file_local(tables_data, "pdf")
