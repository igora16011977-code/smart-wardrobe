"""Одноразове заповнення pHash для наявних речей у таблиці clothes.

Запускати локально з кореня проєкту після оновлення database.py та
photo_processor.py. Потрібні DATABASE_URL і Telegram bot token у config.py.
Скрипт не додає/не видаляє речі та не змінює їх описи чи фото у R2.
"""
import json
import os
import time
import urllib.parse
import urllib.request

import config
import database
import photo_processor


def telegram_get_file(token: str, file_id: str) -> bytes:
    query = urllib.parse.urlencode({"file_id": file_id})
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/getFile?{query}",
        headers={"User-Agent": "smart-wardrobe-phash-backfill/1.0"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError("Telegram getFile не повернув файл.")
    file_path = payload["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def main():
    token = os.getenv("TELEGRAM_TOKEN") or getattr(config, "TELEGRAM_TOKEN", None)
    if not token:
        raise RuntimeError("У config.py не знайдено TELEGRAM_TOKEN.")

    database.init_db()
    rows = database.get_clothes_without_image_phash()
    print(f"Записів без pHash: {len(rows)}")
    updated = 0
    failed = 0

    for item_id, user_id, file_id in rows:
        try:
            original = telegram_get_file(token, file_id)
            image_phash = photo_processor.compute_image_phash(original)
            saved = database.update_clothing_image_phash(
                item_id, user_id, image_phash
            )
            if saved:
                updated += 1
                print(f"OK: item_id={item_id}")
            else:
                print(f"SKIP: item_id={item_id} (вже заповнено або запис змінено)")
        except Exception as exc:
            failed += 1
            # Не друкуємо file_id, токен або URL із секретами.
            print(f"ПОМИЛКА: item_id={item_id}: {type(exc).__name__}")
        time.sleep(0.15)

    print(f"Завершено. Заповнено: {updated}; помилок: {failed}.")


if __name__ == "__main__":
    main()
