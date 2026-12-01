"""
Backend API для вебверсії / Telegram Mini App проєкту «Шо одіти?».

Поточний етап: автономний тест модуля.
- Не змінює bot.py.
- Локальний запуск за замовчуванням: http://127.0.0.1:8765
- GET /health — перевірка працездатності без звернення до БД.
- GET /api/wardrobe — захищений список речей користувача.
- GET /api/photo/<id> — захищене отримання фото через Telegram Bot API.

Для інтеграції на Render модуль потрібно буде під'єднати до вже наявного
HTTP-сервера bot.py, а не запускати другий сервер на тому самому PORT.
"""

import hashlib
from collections import OrderedDict
from io import BytesIO
import hmac
import json
import logging
import os
import time
import uuid
from threading import Lock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, quote, urlparse

import requests
from PIL import Image, UnidentifiedImageError

import config
import database
import ai_stylist
import weather


LOG = logging.getLogger("wardrobe_web")
TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_FILE_API = "https://api.telegram.org/file"
DEFAULT_PORT = 8765
MAX_INIT_DATA_AGE = 24 * 60 * 60  # 24 години
OUTFIT_CUTOUT_CACHE = {}
OUTFIT_CUTOUT_CACHE_LIMIT = 160

# Кеш оригінальних фото гардероба: обмеження за кількістю, обсягом і часом.
WARDROBE_PHOTO_CACHE = OrderedDict()
WARDROBE_PHOTO_CACHE_LOCK = Lock()
WARDROBE_PHOTO_CACHE_MAX_ENTRIES = 256
WARDROBE_PHOTO_CACHE_MAX_BYTES = 64 * 1024 * 1024
WARDROBE_PHOTO_CACHE_TTL = 6 * 60 * 60
WARDROBE_PHOTO_CACHE_BYTES = 0


def _wardrobe_photo_cache_get(user_id, item_id, file_id):
    """Повертає кешоване фото лише для пари користувач/річ/Telegram file_id."""
    key = (int(user_id), int(item_id), str(file_id))
    now = time.time()
    with WARDROBE_PHOTO_CACHE_LOCK:
        entry = WARDROBE_PHOTO_CACHE.get(key)
        if entry is None:
            return None
        created_at, photo_bytes, content_type = entry
        if now - created_at > WARDROBE_PHOTO_CACHE_TTL:
            WARDROBE_PHOTO_CACHE.pop(key, None)
            global WARDROBE_PHOTO_CACHE_BYTES
            WARDROBE_PHOTO_CACHE_BYTES -= len(photo_bytes)
            return None
        WARDROBE_PHOTO_CACHE.move_to_end(key)
        return photo_bytes, content_type


def _wardrobe_photo_cache_set(user_id, item_id, file_id, photo_bytes, content_type):
    """Додає фото до кешу; надто великі файли не кешуються."""
    global WARDROBE_PHOTO_CACHE_BYTES
    if len(photo_bytes) > WARDROBE_PHOTO_CACHE_MAX_BYTES:
        return
    key = (int(user_id), int(item_id), str(file_id))
    with WARDROBE_PHOTO_CACHE_LOCK:
        previous = WARDROBE_PHOTO_CACHE.pop(key, None)
        if previous:
            WARDROBE_PHOTO_CACHE_BYTES -= len(previous[1])
        WARDROBE_PHOTO_CACHE[key] = (time.time(), photo_bytes, content_type)
        WARDROBE_PHOTO_CACHE_BYTES += len(photo_bytes)
        while (
            len(WARDROBE_PHOTO_CACHE) > WARDROBE_PHOTO_CACHE_MAX_ENTRIES
            or WARDROBE_PHOTO_CACHE_BYTES > WARDROBE_PHOTO_CACHE_MAX_BYTES
        ):
            _, removed = WARDROBE_PHOTO_CACHE.popitem(last=False)
            WARDROBE_PHOTO_CACHE_BYTES -= len(removed[1])


def _wardrobe_photo_cache_invalidate(user_id, item_id):
    """Видаляє всі кешовані версії фото конкретної речі користувача."""
    global WARDROBE_PHOTO_CACHE_BYTES
    user_id, item_id = int(user_id), int(item_id)
    with WARDROBE_PHOTO_CACHE_LOCK:
        for key in list(WARDROBE_PHOTO_CACHE):
            if key[0] == user_id and key[1] == item_id:
                removed = WARDROBE_PHOTO_CACHE.pop(key)
                WARDROBE_PHOTO_CACHE_BYTES -= len(removed[1])


def _json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _detect_image_content_type(data):
    """Визначає MIME-тип за сигнатурою байтів, а не лише HTTP-заголовком."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    return None


def validate_telegram_init_data(init_data, bot_token):
    """
    Перевіряє підпис Telegram Mini App initData.
    Повертає словник параметрів або None, якщо підпис/час некоректні.
    """
    if not init_data or not bot_token:
        return None

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        received_hash = data.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(data.items())
        )

        secret_key = hmac.new(
            key=b"WebAppData",
            msg=bot_token.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()

        calculated_hash = hmac.new(
            key=secret_key,
            msg=data_check_string.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(data.get("auth_date", "0"))
        now = int(time.time())
        if auth_date <= 0 or auth_date > now + 60:
            return None
        if now - auth_date > MAX_INIT_DATA_AGE:
            return None

        user = json.loads(data.get("user", "{}"))
        if not isinstance(user, dict) or not user.get("id"):
            return None

        data["user"] = user
        return data
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _allowed_origin():
    return (os.getenv("WEB_APP_URL") or "").strip().rstrip("/")


class WardrobeWebHandler(BaseHTTPRequestHandler):
    """HTTP handler для Mini App API."""

    server_version = "WardrobeWeb/0.1"

    def _cors_headers(self, extra_vary=()):
        origin = self.headers.get("Origin", "")
        allowed = _allowed_origin()
        vary_values = list(extra_vary)
        if allowed and origin == allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            vary_values.append("Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Max-Age", "600")
        if vary_values:
            # Один Vary із переліком полів, без перезапису Origin.
            unique_values = list(dict.fromkeys(vary_values))
            self.send_header("Vary", ", ".join(unique_values))

    def _send_bytes(
        self, status, body, content_type="application/json; charset=utf-8",
        cache_control="no-store", extra_vary=(),
    ):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._cors_headers(extra_vary=extra_vary)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status, payload):
        self._send_bytes(status, _json_bytes(payload))

    def _send_photo_bytes(self, body, content_type):
        # Лише авторизовані фото кешуються приватно у браузері; API JSON лишається no-store.
        self._send_bytes(
            200, body, content_type,
            cache_control="private, max-age=3600",
            extra_vary=("Authorization",),
        )

    def _get_authenticated_user(self):
        authorization = self.headers.get("Authorization", "")
        if not authorization.startswith("tma "):
            return None

        init_data = authorization[4:].strip()
        verified = validate_telegram_init_data(init_data, config.TELEGRAM_TOKEN)
        if not verified:
            return None

        return int(verified["user"]["id"])

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        # Зберігаємо стару поведінку кореневого URL для Render/UptimeRobot.
        if path in ("/", "/health"):
            self._send_bytes(200, b"OK", "text/plain; charset=utf-8")
            return

        if path == "/api/wardrobe":
            self._handle_wardrobe(parsed)
            return

        if path.startswith("/api/photo/"):
            self._handle_photo(path.rsplit("/", 1)[-1])
            return

        if path.startswith("/api/outfit-photo/"):
            self._handle_outfit_photo(path.rsplit("/", 1)[-1])
            return

        self._send_json(404, {"error": "not_found"})

    def do_PUT(self):
        parsed = urlparse(self.path)
        match = __import__("re").fullmatch(r"/api/wardrobe/(\d+)", parsed.path.rstrip("/"))
        if not match:
            self._send_json(404, {"error": "not_found"})
            return
        self._handle_update_item(int(match.group(1)))

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.rstrip("/") == "/api/wardrobe/refresh":
            self._handle_refresh_wardrobe()
            return
        if parsed.path.rstrip("/") == "/api/outfits/generate":
            self._handle_generate_outfits()
            return
        if parsed.path.rstrip("/") == "/api/r2-test":
            self._handle_r2_test()
            return
        self._send_json(404, {"error": "not_found"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        match = __import__("re").fullmatch(r"/api/wardrobe/(\d+)", parsed.path.rstrip("/"))
        if not match:
            self._send_json(404, {"error": "not_found"})
            return
        self._handle_delete_item(int(match.group(1)))

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path.rstrip("/") in ("", "/health"):
            self._send_bytes(200, b"OK", "text/plain; charset=utf-8")
        else:
            self._send_json(404, {"error": "not_found"})

    def _handle_r2_test(self):
        """Тимчасова діагностика R2; не читає і не змінює дані гардероба."""
        expected_key = (os.getenv("R2_TEST_KEY") or "").strip()
        supplied_key = (self.headers.get("X-R2-Test-Key") or "").strip()
        if not expected_key or not supplied_key or not hmac.compare_digest(
            supplied_key, expected_key
        ):
            self._send_json(404, {"error": "not_found"})
            return

        try:
            import r2_storage

            # Перевіряємо доступ до bucket без змін, перш ніж завантажувати тестовий файл.
            r2_storage.check_connection()

            test_buffer = BytesIO()
            Image.new("RGB", (2, 2), (37, 112, 168)).save(test_buffer, format="PNG")
            test_bytes = test_buffer.getvalue()
            object_key = f"connectivity-test/{uuid.uuid4().hex}.png"
            uploaded = r2_storage.upload_bytes(
                test_bytes, object_key, content_type="image/png"
            )

            response = requests.get(uploaded["url"], timeout=20)
            response.raise_for_status()
            downloaded_bytes = response.content
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            if downloaded_bytes != test_bytes or content_type != "image/png":
                raise RuntimeError("Публічне читання не пройшло перевірку цілісності/MIME")

            self._send_json(200, {
                "ok": True,
                "bucket_access": "ok",
                "upload": "ok",
                "public_read": "ok",
                "content_type": content_type,
                "size_bytes": len(downloaded_bytes),
                "sha256_match": True,
                "object_key": uploaded["key"],
                "public_url": uploaded["url"],
            })
        except Exception:
            LOG.exception("Тестове підключення Cloudflare R2 завершилося помилкою")
            self._send_json(502, {"ok": False, "error": "r2_test_failed"})

    def _handle_wardrobe(self, parsed):
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return

        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        category = (query.get("category") or "все").strip().casefold()
        allowed_categories = {"все", "верх", "низ", "взуття", "аксесуари"}
        if category not in allowed_categories:
            self._send_json(400, {"error": "invalid_category"})
            return

        try:
            rows = database.get_user_wardrobe_details(user_id, category)
            items = [
                {
                    "id": int(row[0]),
                    "title": row[1] or row[2] or "",
                    "description": row[2] or "",
                    "category": row[3] or "",
                    "color": row[4] or "",
                    "material": row[5] or "",
                    "style": row[6] or "",
                    "photo_url": f"/api/photo/{int(row[0])}",
                }
                for row in rows
            ]
            self._send_json(200, {"items": items, "count": len(items)})
        except Exception:
            LOG.exception("Помилка отримання гардероба")
            self._send_json(500, {"error": "server_error"})

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16_384:
                return None
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _handle_update_item(self, item_id):
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        payload = self._read_json_body()
        if payload is None:
            self._send_json(400, {"error": "invalid_json"})
            return
        try:
            updated = database.update_clothing_details(
                item_id=item_id,
                user_id=user_id,
                title=payload.get("title", ""),
                description=payload.get("description", ""),
                category=payload.get("category", ""),
                color=payload.get("color", ""),
                material=payload.get("material", ""),
                style=payload.get("style", ""),
            )
            if not updated:
                self._send_json(404, {"error": "item_not_found"})
                return
            self._send_json(200, {"ok": True})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception:
            LOG.exception("Помилка оновлення речі")
            self._send_json(500, {"error": "server_error"})

    def _handle_refresh_wardrobe(self):
        """Перевіряє весь гардероб і доповнює лише порожні характеристики."""
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return

        checked = updated = failed = 0
        try:
            details = database.get_user_wardrobe_details(user_id, "все")
            photo_rows = database.get_user_wardrobe(user_id, "все")
            photos_by_id = {int(row[2]): row[0] for row in photo_rows}

            for row in details:
                item_id = int(row[0])
                old = {
                    "category": row[3] or "",
                    "color": row[4] or "",
                    "material": row[5] or "",
                    "style": row[6] or "",
                }
                missing = [key for key, value in old.items() if not str(value).strip()]
                if not missing:
                    continue

                checked += 1
                file_id = photos_by_id.get(item_id)
                if not file_id:
                    failed += 1
                    LOG.warning("Немає фото для повторного аналізу item_id=%s", item_id)
                    continue

                try:
                    api_response = requests.get(
                        f"{TELEGRAM_API}/bot{config.TELEGRAM_TOKEN}/getFile",
                        params={"file_id": file_id}, timeout=20,
                    )
                    api_response.raise_for_status()
                    telegram_result = api_response.json()
                    file_path = telegram_result.get("result", {}).get("file_path")
                    if not telegram_result.get("ok") or not file_path:
                        raise RuntimeError("Telegram не повернув шлях до фото")

                    photo_response = requests.get(
                        f"{TELEGRAM_FILE_API}/bot{config.TELEGRAM_TOKEN}/{file_path}",
                        timeout=30,
                    )
                    photo_response.raise_for_status()
                    photo_bytes = photo_response.content
                    if not photo_bytes or not _detect_image_content_type(photo_bytes):
                        raise RuntimeError("Фото порожнє або має невідомий формат")

                    analyzed = ai_stylist.analyze_clothing_image_structured(photo_bytes)
                    values = {
                        key: str(analyzed.get(key) or "").strip()
                        for key in ("category", "color", "material", "style")
                    }
                    # Gemini повертає лише дозволені категорії; решту полів
                    # передаємо в SQL, де запис відбудеться тільки в порожні поля.
                    if values["category"].casefold() not in {"верх", "низ", "взуття", "аксесуари"}:
                        values["category"] = ""

                    saved = database.update_missing_clothing_attributes(
                        item_id=item_id,
                        user_id=user_id,
                        category=values["category"],
                        color=values["color"],
                        material=values["material"],
                        style=values["style"],
                    )
                    if saved:
                        updated += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
                    LOG.exception("Не вдалося доповнити характеристики item_id=%s", item_id)

            LOG.info(
                "Масове оновлення гардероба завершено: user_id=%s, "
                "перевірено=%s, доповнено=%s, помилок=%s",
                user_id, checked, updated, failed,
            )
            self._send_json(200, {"ok": True, "partial_failure": failed > 0})
        except Exception:
            LOG.exception("Помилка масового оновлення гардероба user_id=%s", user_id)
            self._send_json(
                500,
                {"error": "refresh_failed", "message": "Не вдалося оновити гардероб. Спробуй пізніше."},
            )

    def _handle_generate_outfits(self):
        """Генерує образи з речей лише авторизованого користувача."""
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return

        try:
            details = database.get_user_wardrobe_details(user_id, "все")
            photo_rows = database.get_user_wardrobe(user_id, "все")
            if not details or len(details) < 2:
                self._send_json(400, {
                    "error": "not_enough_items",
                    "message": "Додай щонайменше дві речі, щоб я могла скласти образ."
                })
                return

            photos_by_id = {int(row[2]): row[0] for row in photo_rows}
            wardrobe = [
                {
                    "id": int(row[0]), "title": row[1] or row[2] or "",
                    "description": row[2] or "", "category": row[3] or "",
                    "color": row[4] or "", "material": row[5] or "",
                    "style": row[6] or "",
                }
                for row in details if int(row[0]) in photos_by_id
            ]
            if len(wardrobe) < 2:
                self._send_json(400, {
                    "error": "not_enough_items",
                    "message": "Не знайшлося достатньо доступних фото речей для підбору."
                })
                return

            # Погода береться з того самого джерела, що й рекомендація "Що вдягнути сьогодні?".
            city = database.get_user_city(user_id)
            weather_info = weather.get_weather(city)
            if not isinstance(weather_info, dict) or weather_info.get("temp", weather_info.get("temperature")) is None:
                self._send_json(503, {
                    "error": "weather_unavailable",
                    "message": "Не вдалося отримати актуальну погоду. Спробуй трохи пізніше."
                })
                return
            result = ai_stylist.generate_wardrobe_outfits(
                wardrobe, outfit_count=3, weather_info=weather_info
            )
            items_by_id = {item["id"]: item for item in wardrobe}
            safe_outfits = []
            for outfit in result.get("outfits", []):
                selected = []
                for item_id in outfit.get("item_ids", []):
                    item = items_by_id.get(int(item_id))
                    if not item:
                        continue
                    selected.append({
                        "id": item["id"], "title": item["title"] or item["description"] or "Річ",
                        "category": item["category"], "photo_url": f"/api/outfit-photo/{item['id']}",
                    })
                if len(selected) >= 2:
                    safe_outfits.append({
                        "title": outfit.get("title", "Образ"),
                        "items": selected,
                    })

            if not safe_outfits:
                self._send_json(502, {"error": "no_outfits", "message": "Не вдалося підібрати образи. Спробуй ще раз."})
                return
            self._send_json(200, {"outfits": safe_outfits})
        except Exception:
            LOG.exception("Помилка генерації образів user_id=%s", user_id)
            self._send_json(502, {
                "error": "outfit_generation_failed",
                "message": "Не вдалося підібрати образи зараз. Спробуй трохи пізніше."
            })

    def _handle_outfit_photo(self, item_id_text):
        """
        Повертає фото речі для картки образу через той самий перевірений
        механізм, що й звичайна шафа.

        Важливо: не запускає повторне видалення фону через ClearBackdrop.
        Це усуває зайві зовнішні запити та помилки HTTP 429. Перевірка
        авторизації, належності речі користувачу, формату зображення й
        кешування виконуються у _handle_photo.
        """
        self._handle_photo(item_id_text)

    def _handle_delete_item(self, item_id):
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        try:
            deleted = database.delete_clothing(item_id, user_id)
            if not deleted:
                self._send_json(404, {"error": "item_not_found"})
                return
            _wardrobe_photo_cache_invalidate(user_id, item_id)
            self._send_json(200, {"ok": True})
        except Exception:
            LOG.exception("Помилка видалення речі")
            self._send_json(500, {"error": "server_error"})

    def _handle_photo(self, item_id_text):
        user_id = self._get_authenticated_user()
        if user_id is None:
            self._send_json(401, {"error": "unauthorized"})
            return

        try:
            item_id = int(item_id_text)
            if item_id <= 0:
                raise ValueError
        except ValueError:
            self._send_json(400, {"error": "invalid_item_id"})
            return

        try:
            # get_user_wardrobe повертає тільки записи цього користувача.
            rows = database.get_user_wardrobe(user_id, "все")
            matching = next((row for row in rows if int(row[2]) == item_id), None)
            if matching is None:
                self._send_json(404, {"error": "photo_not_found"})
                return

            file_id = matching[0]

            # Перевірка належності речі вже виконана через БД.
            # Лише після неї дозволяємо повернути кешовані байти.
            cached_photo = _wardrobe_photo_cache_get(user_id, item_id, file_id)
            if cached_photo is not None:
                cached_bytes, cached_type = cached_photo
                self._send_photo_bytes(cached_bytes, cached_type)
                return

            # Основне джерело — Cloudflare R2. Ключ отримуємо лише після
            # перевірки належності запису поточному користувачу.
            # Для старих речей без r2_key або при збоях R2 нижче спрацює Telegram.
            try:
                r2_key = database.get_clothing_r2_key(item_id, user_id)
                r2_public_url = (os.getenv("R2_PUBLIC_URL") or "").strip().rstrip("/")
                if r2_key and r2_public_url:
                    r2_url = f"{r2_public_url}/{quote(str(r2_key).lstrip('/'), safe='/')}"
                    r2_response = requests.get(r2_url, timeout=20)
                    if not r2_response.ok:
                        # Діагностика Cloudflare: не записуємо URL із параметрами,
                        # токени чи вміст фото; лише статус, безпечні заголовки та
                        # короткий текст відповіді сервера.
                        diagnostic_headers = {
                            name: r2_response.headers.get(name)
                            for name in ("Server", "Content-Type", "CF-Ray", "Cache-Control")
                            if r2_response.headers.get(name)
                        }
                        diagnostic_body = (r2_response.text or "")[:500]
                        LOG.error(
                            "Cloudflare R2 GET відхилено: item_id=%s, status=%s, "
                            "headers=%r, response_body=%r",
                            item_id,
                            r2_response.status_code,
                            diagnostic_headers,
                            diagnostic_body,
                        )
                    r2_response.raise_for_status()
                    r2_bytes = r2_response.content
                    r2_type = _detect_image_content_type(r2_bytes)

                    if not r2_bytes or not r2_type:
                        raise ValueError("R2 повернув порожній файл або невідомий формат")

                    # Перевіряємо, що це повноцінне зображення, а не лише файл
                    # із відповідною сигнатурою.
                    with Image.open(BytesIO(r2_bytes)) as image:
                        image.verify()
                    with Image.open(BytesIO(r2_bytes)) as image:
                        image.load()
                        r2_format = image.format
                        r2_size = image.size

                    LOG.info(
                        "Фото успішно отримано з R2: item_id=%s, format=%s, "
                        "size=%s, bytes=%s",
                        item_id, r2_format, r2_size, len(r2_bytes),
                    )
                    _wardrobe_photo_cache_set(
                        user_id, item_id, file_id, r2_bytes, r2_type
                    )
                    self._send_photo_bytes(r2_bytes, r2_type)
                    return
            except Exception:
                # R2 не повинен блокувати доступ до гардероба: Telegram лишається
                # резервним джерелом для старих фото та тимчасових збоїв сховища.
                LOG.warning(
                    "Не вдалося отримати фото з R2; використовую Telegram: "
                    "user_id=%s, item_id=%s",
                    user_id, item_id, exc_info=True,
                )

            api_response = requests.get(
                f"{TELEGRAM_API}/bot{config.TELEGRAM_TOKEN}/getFile",
                params={"file_id": file_id},
                timeout=20,
            )
            api_response.raise_for_status()
            result = api_response.json()
            if not result.get("ok") or not result.get("result", {}).get("file_path"):
                self._send_json(502, {"error": "telegram_file_unavailable"})
                return

            file_path = result["result"]["file_path"]
            photo_response = requests.get(
                f"{TELEGRAM_FILE_API}/bot{config.TELEGRAM_TOKEN}/{file_path}",
                timeout=30,
            )
            photo_response.raise_for_status()
            photo_bytes = photo_response.content
            header_type = (
                photo_response.headers.get("Content-Type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            detected_type = _detect_image_content_type(photo_bytes)

            # Діагностика: фіксуємо метадані та сигнатуру, але не самі фото
            # і не Telegram file_id / токени.
            LOG.info(
                "Фото від Telegram: item_id=%s, status=%s, bytes=%s, "
                "header_type=%r, detected_type=%r, first_bytes_hex=%s",
                item_id,
                photo_response.status_code,
                len(photo_bytes),
                header_type,
                detected_type,
                photo_bytes[:16].hex(),
            )

            if not photo_bytes:
                LOG.error("Telegram повернув порожній файл для item_id=%s", item_id)
                self._send_json(502, {"error": "empty_photo_file"})
                return

            # Спочатку перевіряємо сигнатуру, а потім повністю декодуємо
            # зображення через Pillow. Це відрізняє справний JPEG від даних,
            # які лише починаються з JPEG-сигнатури.
            if not detected_type:
                LOG.error(
                    "Невідома сигнатура фото: item_id=%s, header_type=%r, "
                    "first_bytes_hex=%s",
                    item_id,
                    header_type,
                    photo_bytes[:32].hex(),
                )
                self._send_json(502, {"error": "invalid_photo_signature"})
                return

            try:
                with Image.open(BytesIO(photo_bytes)) as image:
                    image_format = image.format
                    image_size = image.size
                    image.verify()
                # verify() перевіряє структуру, але не декодує всі пікселі;
                # тому повторно відкриваємо файл і виконуємо повне завантаження.
                with Image.open(BytesIO(photo_bytes)) as image:
                    image.load()
                    image_format = image.format
                    image_size = image.size
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                LOG.exception(
                    "Pillow не зміг декодувати фото: item_id=%s, "
                    "detected_type=%s, bytes=%s, error=%s",
                    item_id,
                    detected_type,
                    len(photo_bytes),
                    exc,
                )
                self._send_json(502, {"error": "image_decode_failed"})
                return

            LOG.info(
                "Фото успішно декодовано: item_id=%s, format=%s, size=%s, bytes=%s",
                item_id,
                image_format,
                image_size,
                len(photo_bytes),
            )
            _wardrobe_photo_cache_set(
                user_id, item_id, file_id, photo_bytes, detected_type
            )
            self._send_photo_bytes(photo_bytes, detected_type)
        except requests.RequestException:
            LOG.exception("Помилка отримання фото з Telegram")
            self._send_json(502, {"error": "photo_service_error"})
        except Exception:
            LOG.exception("Помилка обробки фото")
            self._send_json(500, {"error": "server_error"})

    def log_message(self, fmt, *args):
        # Не записуємо заголовок Authorization/initData до журналу.
        LOG.info("HTTP %s - %s", self.address_string(), fmt % args)


def run_local_test_server():
    """Запуск лише для локальної перевірки; не для паралельного запуску на Render."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    port = int(os.getenv("WEB_TEST_PORT", str(DEFAULT_PORT)))
    server = ThreadingHTTPServer(("127.0.0.1", port), WardrobeWebHandler)
    LOG.info("Локальний тестовий сервер: http://127.0.0.1:%s", port)
    LOG.info("Перевірка: http://127.0.0.1:%s/health", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Зупинка локального тестового сервера")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_local_test_server()
