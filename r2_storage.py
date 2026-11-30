"""Окремий модуль для тестового сховища Cloudflare R2.

Модуль не змінює наявне зберігання фотографій у Telegram або базі даних.
Він лише надає функції для окремого тестового завантаження об'єктів у R2.
"""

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
    """Створює S3-сумісний клієнт Cloudflare R2 лише за викликом функції."""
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
    """Завантажує байти в R2 та повертає ключ, URL, розмір і SHA-256.

    object_key має бути заданий явно. Функція не перезаписує/не видаляє
    жодних інших об'єктів, але якщо ключ уже існує, R2 замінить його.
    Для тестів використовуйте унікальний ключ.
    """
    if not isinstance(data, bytes) or not data:
        raise ValueError("Для завантаження потрібно передати непорожні bytes.")

    key = (object_key or "").strip().lstrip("/")
    if not key:
        raise ValueError("Не задано object_key.")

    bucket = _required_env("R2_BUCKET_NAME")
    public_base = _required_env("R2_PUBLIC_URL").rstrip("/")

    client = _get_client()
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
        CacheControl="public, max-age=86400",
    )

    encoded_key = quote(key, safe="/")
    return {
        "bucket": bucket,
        "key": key,
        "url": f"{public_base}/{encoded_key}",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def check_connection() -> bool:
    """Перевіряє доступ до вказаного bucket без змін у його вмісті."""
    bucket = _required_env("R2_BUCKET_NAME")
    _get_client().head_bucket(Bucket=bucket)
    return True
