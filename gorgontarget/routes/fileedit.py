"""Episode file metadata editing (PUT) routes for the v3 proxy.

Medusa's v2 API only exposes GET/PATCH/DELETE for episodes (see medusa_episodes.py);
there is no file metadata editing endpoint, so every PUT on episodefile is
explicitly rejected with HTTP 501. Episode status is never touched to fake
file quality.
"""

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v3")


@router.put("/episodefile/bulk")
async def edit_files_bulk():
    raise HTTPException(501, "Medusa does not provide episode file metadata editing")


@router.put("/episodefile/editor")
async def edit_files_editor():
    raise HTTPException(501, "Medusa does not provide episode file metadata editing")


@router.put("/episodefile/{id}")
async def edit_file(id: str):
    raise HTTPException(501, "Medusa does not provide episode file metadata editing")
