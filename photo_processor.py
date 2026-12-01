"""Обробка нових фото одягу для Telegram-бота «Шо одіти?».

Етапи:
1. ClearBackdrop — видалення фону (PNG із прозорістю).
2. OpenCV — обрізання порожніх прозорих полів і підготовка композиції.

Оригінальні байти не змінюються. AI-реконструкція/покращення навмисно
не виконується в цьому модулі, щоб не змінювати фактичний вигляд речі.
"""

from __future__ import annotations

import logging
import os
from io import BytesIO
from typing import Dict, Tuple

import cv2
import numpy as np
import requests
from PIL import Image

LOG = logging.getLogger(__name__)

CLEARBACKDROP_URL = "https://clearbackdrop.com/api/v1/remove-background"
MAX_INPUT_BYTES = 15 * 1024 * 1024
CANVAS_SIZE = 1024
CONTENT_FRACTION = 0.88


def detect_image_content_type(image_bytes: bytes) -> Tuple[str, str]:
    """Повертає MIME та розширення за сигнатурою зображення."""
    if not image_bytes:
        raise ValueError("Отримано порожнє фото.")
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp", "webp"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    raise ValueError("Формат фото не підтримується. Надішліть JPG, PNG або WEBP.")


def remove_background(image_bytes: bytes) -> bytes:
    """Видаляє фон через вже використаний у проєкті ClearBackdrop API."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise ValueError("Не отримано дані фотографії.")
    if len(image_bytes) > MAX_INPUT_BYTES:
        raise ValueError("Фото завелике для обробки (максимум 15 МБ).")

    api_key = (os.getenv("CLEARBACKDROP_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Не налаштовано CLEARBACKDROP_API_KEY у Render Environment.")

    mime, extension = detect_image_content_type(bytes(image_bytes))
    response = requests.post(
        CLEARBACKDROP_URL,
        headers={"X-API-Key": api_key},
        files={"image": (f"wardrobe-photo.{extension}", bytes(image_bytes), mime)},
        timeout=(15, 90),
    )

    if response.status_code == 429:
        raise RuntimeError("ClearBackdrop: вичерпано доступний ліміт обробки фото (HTTP 429).")
    if response.status_code in (401, 403):
        raise RuntimeError("ClearBackdrop: сервіс не прийняв API-ключ.")
    response.raise_for_status()

    result = response.content
    if not result.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("ClearBackdrop не повернув коректне PNG-зображення.")

    # Перевіряємо, що PNG дійсно читається, а не лише має правильну сигнатуру.
    try:
        with Image.open(BytesIO(result)) as img:
            img.verify()
    except Exception as exc:
        raise RuntimeError("ClearBackdrop повернув пошкоджене PNG-зображення.") from exc
    return result


def prepare_transparent_image(png_bytes: bytes) -> bytes:
    """Обрізає прозорі поля та центрує річ на квадратному прозорому полотні.

    Геометрію самої речі не деформує: зберігає пропорції, не розтягує,
    не змінює колір і не застосовує генеративну реконструкцію.
    """
    if not png_bytes or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Для підготовки потрібне PNG із прозорим фоном.")

    image = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None:
        raise ValueError("OpenCV не зміг прочитати PNG.")

    # Забезпечуємо 4 канали, щоб мати маску прозорості.
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGRA)
    elif image.shape[2] == 3:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA)
    elif image.shape[2] != 4:
        raise ValueError("Непідтримувана кількість каналів PNG.")

    alpha = image[:, :, 3]
    # Поріг 8 відсікає лише майже непомітні артефакти прозорості.
    mask = (alpha > 8).astype(np.uint8)
    points = cv2.findNonZero(mask)
    if points is None:
        raise ValueError("Після видалення фону не залишилося видимого об'єкта.")

    x, y, width, height = cv2.boundingRect(points)
    cropped = image[y:y + height, x:x + width]

    # Масштабуємо тільки пропорційно, залишаючи повітря навколо речі.
    available = int(CANVAS_SIZE * CONTENT_FRACTION)
    scale = min(available / max(width, 1), available / max(height, 1))
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    resized = cv2.resize(cropped, (new_width, new_height), interpolation=interpolation)

    canvas = np.zeros((CANVAS_SIZE, CANVAS_SIZE, 4), dtype=np.uint8)
    offset_x = (CANVAS_SIZE - new_width) // 2
    offset_y = (CANVAS_SIZE - new_height) // 2
    canvas[offset_y:offset_y + new_height, offset_x:offset_x + new_width] = resized

    success, encoded = cv2.imencode(".png", canvas, [cv2.IMWRITE_PNG_COMPRESSION, 6])
    if not success:
        raise RuntimeError("Не вдалося сформувати підготовлене PNG-зображення.")
    return encoded.tobytes()


def process_clothing_photo(original_bytes: bytes) -> Dict[str, object]:
    """Повертає лише оброблене фото; оригінал не зберігається цим модулем."""
    result: Dict[str, object] = {
        "processed_bytes": None,
        "status": "fallback",
        "mime_type": "image/png",
        "error": None,
    }
    try:
        cutout_png = remove_background(original_bytes)
        processed_png = prepare_transparent_image(cutout_png)
        result["processed_bytes"] = processed_png
        result["status"] = "completed"
        LOG.info(
            "Фото одягу оброблено: input=%s bytes, processed=%s bytes",
            len(original_bytes), len(processed_png),
        )
    except Exception as exc:
        result["error"] = str(exc)
        LOG.warning("Обробка фото не вдалася; буде використано Telegram fallback: %s", exc)
    return result
