"""Cloudflare R2 storage helpers (S3-compatible API)."""

import hashlib
import os
from urllib.parse import quote

import boto3
from botocore.config import Config


def _required_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise RuntimeError(f"Не задано змінну середовища {name}.")
    return value


def _get_client():
    """Створює S3-сумісний клієнт Cloudflare R2."""
    account_id = _required_env("R2_ACCOUNT_ID")
    access_key_id = _required_env("R2_ACCESS_KEY_ID")
    secret_access_key = _required_env("R2_SECRET_ACCESS_KEY")
    endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"

    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=10,
            read_timeout=30,
        ),
    )


def upload_bytes(
    data: bytes,
    object_key: str,
    content_type: str = "application/octet-stream",
) -> dict:
    """Завантажує байти в R2; повертає метадані та публічну URL-адресу."""
    if not isinstance(data, bytes) or not data:
        raise ValueError("Для завантаження потрібно передати непорожні bytes.")

    key = (object_key or "").strip().lstrip("/")
    if not key:
        raise ValueError("Не задано object_key.")

    bucket = _required_env("R2_BUCKET_NAME")
    public_base = _required_env("R2_PUBLIC_URL").rstrip("/")
    _get_client().put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
        CacheControl="public, max-age=86400",
    )

    return {
        "bucket": bucket,
        "key": key,
        "url": f"{public_base}/{quote(key, safe='/')}",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def download_bytes(object_key: str) -> dict:
    """Отримує об'єкт з R2 через авторизований S3 API, а не через r2.dev."""
    key = (object_key or "").strip().lstrip("/")
    if not key:
        raise ValueError("Не задано object_key.")

    response = _get_client().get_object(
        Bucket=_required_env("R2_BUCKET_NAME"),
        Key=key,
    )
    body = response.get("Body")
    if body is None:
        raise RuntimeError("R2 не повернув тіло об'єкта.")

    try:
        data = body.read()
    finally:
        body.close()

    if not data:
        raise RuntimeError("R2 повернув порожній об'єкт.")

    content_type = (response.get("ContentType") or "").split(";", 1)[0].strip().lower()
    return {
        "data": data,
        "content_type": content_type or "application/octet-stream",
        "size": len(data),
    }


def check_connection() -> bool:
    """Перевіряє доступ до bucket без змін у його вмісті."""
    _get_client().head_bucket(Bucket=_required_env("R2_BUCKET_NAME"))
    return True
