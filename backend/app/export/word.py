"""Word (.docx) export generator."""
from __future__ import annotations

from typing import Any

from app.export._renderer import convert_file_local


async def generate_word_file(tables_data: list[dict[str, Any]]) -> dict[str, Any]:
    return await convert_file_local(tables_data, "word")
