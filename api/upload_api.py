"""
Generic File Upload API — supports images, PDFs, voice notes, videos.
Used by: Leave proof attachments, Chat media, Homework attachments.
"""
from __future__ import annotations
import io
import os
from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Response

from PIL import Image
from auth.dependencies import get_current_user
from models.user_db import UserDB
from services.storage_service import upload_bytes, fetch_asset_bytes

router = APIRouter(prefix="/upload", tags=["File Upload"])

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ALLOWED_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS | {
    ".pdf", ".doc", ".docx",
    ".mp3", ".ogg", ".webm", ".m4a", ".wav",
    ".mp4", ".mov", ".avi",
}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB


def _validate_image_bytes(contents: bytes, ext: str) -> None:
    if len(contents) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=400, detail="Image too large. Max size is 5MB.")
    try:
        img = Image.open(io.BytesIO(contents))
        img.verify()
        fmt = (img.format or "").upper()
        allowed_formats = {"PNG", "JPEG", "JPG", "WEBP", "GIF"}
        if fmt not in allowed_formats:
            raise HTTPException(status_code=400, detail=f"Unsupported image format '{fmt}'.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid or corrupted image file.")


@router.post("/file")
async def upload_file(
    file: UploadFile = File(...),
    user: UserDB = Depends(get_current_user),
):
    """Upload a validated file and return its URL (R2/S3 or school-scoped local storage)."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{ext}' not allowed. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
        )

    contents = await file.read()
    if len(contents) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail=f"File too large. Max size: {MAX_FILE_SIZE // (1024*1024)}MB")

    if ext in ALLOWED_IMAGE_EXTENSIONS:
        _validate_image_bytes(contents, ext)

    school_scope = str(user.school_id) if user.school_id else "global"
    subfolder = f"school_assets/{school_scope}" if ext in ALLOWED_IMAGE_EXTENSIONS else f"uploads/{school_scope}"

    result = upload_bytes(
        data=contents,
        original_filename=file.filename,
        content_type=file.content_type,
        subfolder=subfolder,
    )

    return result


@router.get("/asset/{asset_key:path}")
def get_uploaded_asset(asset_key: str):
    """Serve uploaded R2/S3 or local assets reliably through the backend."""
    data, content_type = fetch_asset_bytes(asset_key)
    if data is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=86400"},
    )
