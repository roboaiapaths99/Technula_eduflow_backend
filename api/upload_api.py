"""
Generic File Upload API — supports images, PDFs, voice notes, videos.
Used by: Leave proof attachments, Chat media, Homework attachments.
"""
from __future__ import annotations
import io
import os
from typing import Optional
from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Query, Response

from PIL import Image
from auth.dependencies import get_current_user, get_current_user_optional
from models.user_db import UserDB
from services.storage_service import upload_bytes, fetch_asset_bytes, verify_asset_sig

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
def get_uploaded_asset(
    asset_key: str,
    sig: Optional[str] = Query(None),
    user: Optional[UserDB] = Depends(get_current_user_optional),
):
    """Serve uploaded R2/S3 or local assets via HMAC signature or authenticated school-scoped user."""
    if not verify_asset_sig(asset_key, sig):
        if user is None:
            raise HTTPException(status_code=401, detail="Authentication or valid signature required")
        parts = [p for p in (asset_key or "").lstrip("/").split("/") if p]
        is_super = (user.role or "").strip().lower() == "superadmin"
        if len(parts) >= 2 and parts[0] in {"uploads", "school_assets"}:
            key_scope = parts[1]
            if (
                key_scope != "global"
                and not is_super
                and str(user.school_id or "") != key_scope
            ):
                raise HTTPException(status_code=403, detail="Access denied for this school's asset")
        elif not is_super:
            raise HTTPException(status_code=403, detail="Access denied for this asset")

    data, content_type = fetch_asset_bytes(asset_key)
    if data is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return Response(
        content=data,
        media_type=content_type or "application/octet-stream",
        headers={"Cache-Control": "private, max-age=3600"},
    )
