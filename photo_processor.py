"""Обробка фотографій гардероба через OpenAI Images API.

Зберігає сумісний інтерфейс process_clothing_photo(), який викликає bot.py:
- OpenAI Images Edit: вирівнювання/впорядкування речі та видалення фону;
- OpenCV: обрізання прозорих полів і центрування на полотні 1024x1024.

Gemini залишається окремо в ai_stylist.py для аналізу й опису речі.
"""
from __future__ import annotations

import base64
import logging
import os
from typing import Dict, Tuple

import cv2
import numpy as np
from PIL import Image

LOG = logging.getLogger(__name__)

MAX_INPUT_BYTES = 15 * 1024 * 1024
CANVAS_SIZE = 1024
CONTENT_FRACTION = 0.88

# Модель, яку користувач перевірив у Images Playground.
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2.6-sunburst").strip()

# Універсальний промпт v1.0, погоджений для всіх категорій гардероба.
UNIVERSAL_WARDROBE_PROMPT = """
Identify the primary wardrobe item in the input photograph and transform it
into a clean, high-quality catalog product image.

Preserve the exact identity and original design of the item. Naturally
straighten and arrange it into a neat, balanced, front-facing presentation
whenever physically appropriate. Improve its visual appearance by gently
reducing unwanted wrinkles, folds and distortions without changing its
natural shape, structure or material properties.

Preserve all original details exactly: colors, fabric texture, patterns,
stitching, seams, pockets, zippers, buttons, labels, text, logos, patches,
insignia, straps, buckles, accessories and construction features.

Remove all unrelated objects, people, furniture, hangers, supports and
environmental elements. Keep every component that belongs to the wardrobe
item itself.

Do not redesign, reconstruct, stylize, simplify, invent, replace or remove
any original product details. Do not change the item's proportions, color
or material.

Produce one realistic, complete product image with the entire item visible,
naturally centered, with clean edges and a transparent background.
No shadows or additional objects.
""".strip()


def detect_image_content_type(image_bytes: bytes) -> Tuple[str, str]:
    """Визначає підтримуваний MIME-тип і розширення вхідного фото."""
    if not image_bytes:
        raise ValueError("Отримано порожнє фото.")
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise ValueError("Формат фото не підтримується. Надішліть JPG, PNG або WEBP.")


def _get_openai_client():
    """Створює клієнт OpenAI, не виводячи API-ключ у журнали."""
    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            "Не налаштовано OPENAI_API_KEY у Render → Environment."
        )
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError(
            "Не встановлено пакет openai. Перевірте requirements.txt."
        ) from exc

    return OpenAI(api_key=api_key, timeout=180.0, max_retries=2)


def compute_image_phash(image_bytes: bytes) -> str:
    """Обчислює 64-бітний pHash оригінального фото до будь-якого редагування."""
    if not image_bytes:
        raise ValueError("Не отримано дані фотографії для pHash.")
    image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Не вдалося прочитати фото для обчислення pHash.")
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    dct = cv2.dct(resized)
    low = dct[:8, :8].flatten()
    median = float(np.median(low[1:]))
    bits = low > median
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return f"{value:016x}"


def edit_wardrobe_image(image_bytes: bytes) -> bytes:
    """Редагує фото одягу через OpenAI Images API та повертає PNG."""
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise ValueError("Не отримано дані фотографії.")
    image_bytes = bytes(image_bytes)
    if len(image_bytes) > MAX_INPUT_BYTES:
        raise ValueError("Фото завелике для обробки (максимум 15 МБ).")

    mime_type, extension = detect_image_content_type(image_bytes)
    client = _get_openai_client()

    try:
        response = client.images.edit(
            model=OPENAI_IMAGE_MODEL,
            image=(f"wardrobe-photo.{extension}", image_bytes, mime_type),
            prompt=UNIVERSAL_WARDROBE_PROMPT,
            background="transparent",
            quality="high",
            output_format="png",
            n=1,
        )
    except Exception as exc:
        # Не додаємо до журналу конфігурацію чи секрети.
        raise RuntimeError(f"Помилка OpenAI Images API: {exc}") from exc

    if not getattr(response, "data", None):
        raise RuntimeError("OpenAI Images API не повернув зображення.")

    encoded = getattr(response.data[0], "b64_json", None)
    if not encoded:
        raise RuntimeError("OpenAI Images API не повернув PNG у форматі base64.")

    try:
        result = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise RuntimeError("Не вдалося декодувати результат OpenAI Images API.") from exc

    if not result.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("OpenAI Images API повернув результат не у форматі PNG.")

    try:
        with Image.open(__import__("io").BytesIO(result)) as img:
            img.verify()
    except Exception as exc:
        raise RuntimeError("OpenAI повернув пошкоджене PNG-зображення.") from exc

    return result


def prepare_transparent_image(png_bytes: bytes) -> bytes:
    """Обрізає прозорі поля та центрує предмет без деформації."""
    if not png_bytes or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Для підготовки потрібне PNG-зображення.")

    image = cv2.imdecode(
        np.frombuffer(png_bytes, dtype=np.uint8),
        cv2.IMREAD_UNCHANGED,
    )
    if image is None:
        raise ValueError("OpenCV не зміг прочитати PNG.")

    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGRA)
    elif image.shape[2] == 3:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2BGRA)
    elif image.shape[2] != 4:
        raise ValueError("Непідтримувана кількість каналів PNG.")

    alpha = image[:, :, 3]
    points = cv2.findNonZero((alpha > 8).astype(np.uint8))
    if points is None:
        raise ValueError("Після обробки не залишилося видимого предмета.")

    x, y, width, height = cv2.boundingRect(points)
    cropped = image[y:y + height, x:x + width]

    available = int(CANVAS_SIZE * CONTENT_FRACTION)
    scale = min(available / max(width, 1), available / max(height, 1))
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    resized = cv2.resize(
        cropped, (new_width, new_height), interpolation=interpolation
    )

    canvas = np.zeros((CANVAS_SIZE, CANVAS_SIZE, 4), dtype=np.uint8)
    offset_x = (CANVAS_SIZE - new_width) // 2
    offset_y = (CANVAS_SIZE - new_height) // 2
    canvas[offset_y:offset_y + new_height,
           offset_x:offset_x + new_width] = resized

    success, encoded = cv2.imencode(
        ".png", canvas, [cv2.IMWRITE_PNG_COMPRESSION, 6]
    )
    if not success:
        raise RuntimeError("Не вдалося сформувати підготовлене PNG-зображення.")
    return encoded.tobytes()


def process_clothing_photo(original_bytes: bytes) -> Dict[str, object]:
    """Сумісна з bot.py функція: повертає оброблене PNG або fallback."""
    result: Dict[str, object] = {
        "processed_bytes": None,
        "status": "fallback",
        "mime_type": "image/png",
        "error": None,
    }
    try:
        edited_png = edit_wardrobe_image(original_bytes)
        processed_png = prepare_transparent_image(edited_png)
        result["processed_bytes"] = processed_png
        result["status"] = "completed"
        LOG.info(
            "Фото оброблено OpenAI Images API: input=%s bytes, output=%s bytes, model=%s",
            len(original_bytes), len(processed_png), OPENAI_IMAGE_MODEL,
        )
    except Exception as exc:
        result["error"] = str(exc)
        LOG.exception(
            "OpenAI-обробка фото не вдалася; буде використано Telegram fallback."
        )
    return result
