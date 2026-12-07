"""
Storage Service — Unified file storage provider.
Supports Cloudflare R2 and AWS S3 object storage with automatic fallback to local disk storage.
"""
from __future__ import annotations
import os
import hmac
import hashlib
import uuid
import logging
from pathlib import Path
from typing import Optional, Dict, Any

from core.config import settings

logger = logging.getLogger("service.storage")

LOCAL_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def sign_asset_key(asset_key: str) -> str:
    clean_key = (asset_key or "").lstrip("/")
    return hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        f"asset:{clean_key}".encode(),
        hashlib.sha256,
    ).hexdigest()[:24]


def verify_asset_sig(asset_key: str, sig: Optional[str]) -> bool:
    if not sig:
        return False
    return hmac.compare_digest(sig, sign_asset_key(asset_key))


def is_s3_configured() -> bool:
    return bool(
        settings.effective_s3_bucket
        and settings.effective_s3_access_key
        and settings.effective_s3_secret_key
    )


def get_s3_client():
    if not is_s3_configured():
        return None
    try:
        import boto3
        from botocore.config import Config

        endpoint = settings.effective_s3_endpoint_url
        is_r2 = endpoint and "r2.cloudflarestorage.com" in endpoint

        session = boto3.session.Session()
        client = session.client(
            service_name="s3",
            aws_access_key_id=settings.effective_s3_access_key,
            aws_secret_access_key=settings.effective_s3_secret_key,
            region_name="auto" if is_r2 else (settings.AWS_REGION or "us-east-1"),
            endpoint_url=endpoint or None,
            config=Config(
                s3={"addressing_style": "path" if is_r2 else "virtual"},
                connect_timeout=10,
                read_timeout=15,
                retries={"max_attempts": 3},
            ),
        )
        return client
    except Exception as e:
        logger.warning(f"[Storage] Failed to initialize S3/R2 client: {e}")
        return None


def upload_bytes(
    data: bytes,
    original_filename: str,
    content_type: Optional[str] = None,
    subfolder: str = "uploads",
) -> Dict[str, Any]:
    """
    Upload file bytes to Cloudflare R2 / AWS S3 if configured.
    Falls back gracefully to local static storage on error or when S3 is unconfigured.
    """
    ext = os.path.splitext(original_filename)[1].lower()
    unique_key = f"{subfolder}/{uuid.uuid4().hex}{ext}"
    bucket = settings.effective_s3_bucket

    # Try Cloudflare R2 / S3 first
    if is_s3_configured() and bucket:
        try:
            s3 = get_s3_client()
            if s3:
                extra_args = {}
                if content_type:
                    extra_args["ContentType"] = content_type

                s3.put_object(
                    Bucket=bucket,
                    Key=unique_key,
                    Body=data,
                    **extra_args,
                )

                logger.info(f"[Storage] Successfully uploaded to R2/S3: {unique_key}")
                return {
                    "url": f"/upload/asset/{unique_key}?sig={sign_asset_key(unique_key)}",
                    "storage": "r2" if (settings.effective_s3_endpoint_url and "r2.cloudflarestorage.com" in settings.effective_s3_endpoint_url) else "s3",
                    "filename": original_filename,
                    "size": len(data),
                    "content_type": content_type,
                    "key": unique_key,
                }
        except Exception as e:
            logger.error(f"[Storage] R2/S3 upload failed, falling back to local storage: {e}")

    # Fallback to local static storage
    target_dir = LOCAL_STATIC_DIR / subfolder
    target_dir.mkdir(parents=True, exist_ok=True)
    local_filename = f"{uuid.uuid4().hex}{ext}"
    local_path = target_dir / local_filename

    with open(local_path, "wb") as f:
        f.write(data)

    local_key = f"{subfolder}/{local_filename}"
    local_url = f"/upload/asset/{local_key}?sig={sign_asset_key(local_key)}"
    logger.info(f"[Storage] Saved locally: {local_url}")
    return {
        "url": local_url,
        "storage": "local",
        "filename": original_filename,
        "size": len(data),
        "content_type": content_type,
        "key": local_key,
    }


def fetch_asset_bytes(asset_key: str) -> tuple[Optional[bytes], Optional[str]]:
    """Retrieve asset bytes and content-type from R2/S3 or local static storage."""
    raw_key = (asset_key or "").lstrip("/")
    if not raw_key or ".." in raw_key.split("/") or "\\" in raw_key:
        return None, None
    clean_key = raw_key

    if is_s3_configured() and settings.effective_s3_bucket:
        try:
            s3 = get_s3_client()
            if s3:
                obj = s3.get_object(Bucket=settings.effective_s3_bucket, Key=clean_key)
                return obj["Body"].read(), obj.get("ContentType")
        except Exception as e:
            logger.warning(f"[Storage] R2/S3 fetch failed for {clean_key}: {e}")

    base_dir = LOCAL_STATIC_DIR.resolve()
    local_path = (base_dir / clean_key).resolve()
    if local_path.is_relative_to(base_dir) and local_path.is_file():
        import mimetypes
        mime, _ = mimetypes.guess_type(str(local_path))
        return local_path.read_bytes(), mime

    return None, None


def test_storage_connection() -> Dict[str, Any]:
    """Test Cloudflare R2 / S3 connectivity and return diagnostic info."""
    configured = is_s3_configured()
    if not configured:
        return {
            "status": "unconfigured",
            "message": "S3/R2 credentials not set in environment",
            "storage": "local",
        }
    try:
        s3 = get_s3_client()
        if not s3:
            return {"status": "error", "message": "Failed to create S3 client"}
        
        bucket = settings.effective_s3_bucket
        s3.head_bucket(Bucket=bucket)
        
        # Test a lightweight write and delete
        probe_key = f"diagnostics/probe_{uuid.uuid4().hex[:8]}.txt"
        s3.put_object(
            Bucket=bucket,
            Key=probe_key,
            Body=b"ok",
            ContentType="text/plain",
        )
        s3.delete_object(Bucket=bucket, Key=probe_key)

        return {
            "status": "connected",
            "storage_type": "cloudflare_r2" if (settings.effective_s3_endpoint_url and "r2.cloudflarestorage.com" in settings.effective_s3_endpoint_url) else "aws_s3",
            "bucket": bucket,
            "endpoint": settings.effective_s3_endpoint_url,
            "public_url_prefix": settings.R2_PUBLIC_URL_PREFIX,
            "read_write_verified": True,
        }
    except Exception as e:
        return {
            "status": "error",
            "message": str(e),
            "bucket": settings.effective_s3_bucket,
        }
