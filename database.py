"""Робота з PostgreSQL для Telegram-бота «Шо одіти?».

Функції та формат результатів збережені сумісними з bot.py та ai_stylist.py.
Ініціалізація схеми не видаляє і не очищує користувацькі дані.
"""

import os
from contextlib import contextmanager
from typing import Iterator, Optional

import psycopg2


def get_db_connection():
    """Створює з'єднання з PostgreSQL через DATABASE_URL."""
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise ValueError(
            "Змінна DATABASE_URL порожня. Налаштуйте підключення до PostgreSQL "
            "у змінних середовища Render або локального середовища."
        )

    # psycopg2/libpq самостійно розбирає postgres:// та postgresql:// URI,
    # включно з URL-кодуванням пароля і параметрами на кшталт sslmode=require.
    return psycopg2.connect(db_url)


@contextmanager
def _db_session() -> Iterator[object]:
    """Гарантує commit/rollback і закриття з'єднання."""
    conn = get_db_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Створює відсутні таблиці; наявні записи не змінює і не видаляє."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id BIGINT PRIMARY KEY,
                    city TEXT NOT NULL DEFAULT 'Lviv'
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS clothes (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    file_id TEXT NOT NULL,
                    description TEXT NOT NULL,
                    category TEXT DEFAULT 'верх',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            # Зберігаємо стабільний Telegram ID фотографії. Для старих рядків
            # значення залишиться NULL; нові записи захищені від повторів.
            cursor.execute(
                "ALTER TABLE clothes ADD COLUMN IF NOT EXISTS file_unique_id TEXT"
            )
            # Додаткові поля для картки речі у вебгардеробі.
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS title TEXT NOT NULL DEFAULT ''")
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS color TEXT NOT NULL DEFAULT ''")
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS material TEXT NOT NULL DEFAULT ''")
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS style TEXT NOT NULL DEFAULT ''")
            # Ключ обробленої фотографії у Cloudflare R2.
            # Для старих записів залишається NULL.
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS r2_key TEXT")

            # Окремий ключ оригіналу: оригінал не перезаписуємо обробленим фото.
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS original_r2_key TEXT")

            # Старі записи позначаємо як legacy; лише нові записи отримують pending.
            cursor.execute(
                """ALTER TABLE clothes
                   ADD COLUMN IF NOT EXISTS processing_status TEXT NOT NULL DEFAULT 'legacy'"""
            )
            cursor.execute(
                """ALTER TABLE clothes
                   ALTER COLUMN processing_status SET DEFAULT 'pending'"""
            )
            cursor.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    uq_clothes_user_file_unique_id
                ON clothes (user_id, file_unique_id)
                WHERE file_unique_id IS NOT NULL
                """
            )
            # Перцептивний відбиток ОРИГІНАЛЬНОГО фото для пошуку повторів.
            cursor.execute("ALTER TABLE clothes ADD COLUMN IF NOT EXISTS image_phash TEXT")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS ix_clothes_user_image_phash "
                "ON clothes (user_id, image_phash) WHERE image_phash IS NOT NULL"
            )


def _detect_category(description: str) -> str:
    """Визначає категорію речі за її описом."""
    desc = (description or "").casefold()

    if any(
        word in desc
        for word in (
            "худі", "футболка", "кофта", "олімпійка", "зіпка",
            "лонгслів", "светр", "топ", "куртка", "пуховик",
            "бомбер", "толстовка", "піджак", "жакет", "кардиган",
            "сорочка", "блуза", "жилет",
        )
    ):
        return "верх"

    if any(
        word in desc
        for word in (
            "джинси", "штани", "брюки", "карго", "джоггери",
            "шорти", "спідниця", "легінси", "лосини",
        )
    ):
        return "низ"

    if any(
        word in desc
        for word in (
            "кросівки", "взуття", "кеди", "черевики", "чоботи",
            "туфлі", "босоніжки", "уггі", "сандалі",
        )
    ):
        return "взуття"

    if any(
        word in desc
        for word in (
            "ланцюжок", "кулон", "підвіска", "кільце", "перстень",
            "браслет", "намисто", "прикрас", "аксесуар", "сумка",
            "капелюх", "шапка", "шарф", "окуляри", "ремінь", "годинник",
        )
    ):
        return "аксесуари"

    # Зберігаємо попередню поведінку для сумісності: невизначена категорія —
    # «верх». На наступному етапі можна буде вдосконалити класифікацію.
    return "верх"


def _phash_distance(hash_a: str, hash_b: str) -> int:
    """Кількість різних бітів у двох 64-бітних перцептивних хешах."""
    try:
        return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()
    except (TypeError, ValueError):
        return 64


def is_duplicate_clothing_photo(
    user_id: int, file_id: str, file_unique_id: Optional[str],
    image_phash: Optional[str], threshold: int = 6,
) -> bool:
    """Перевіряє повтор за Telegram ID або близьким pHash оригіналу.

    pHash виявляє однакове/майже однакове фото після зміни розміру чи
    перекодування. Він не гарантує розпізнавання того самого предмета
    на зовсім іншому ракурсі.
    """
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM clothes WHERE user_id = %s AND "
                "(file_id = %s OR (%s::text IS NOT NULL AND file_unique_id = %s)) LIMIT 1",
                (int(user_id), file_id, file_unique_id, file_unique_id),
            )
            if cursor.fetchone():
                return True
            if not image_phash:
                return False
            cursor.execute(
                "SELECT image_phash FROM clothes "
                "WHERE user_id = %s AND image_phash IS NOT NULL",
                (int(user_id),),
            )
            return any(
                _phash_distance(image_phash, row[0]) <= threshold
                for row in cursor.fetchall()
            )


def get_clothes_without_image_phash(user_id: Optional[int] = None):
    """Повертає записи без pHash для одноразового безпечного заповнення."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            if user_id is None:
                cursor.execute(
                    "SELECT id, user_id, file_id FROM clothes "
                    "WHERE image_phash IS NULL ORDER BY id"
                )
            else:
                cursor.execute(
                    "SELECT id, user_id, file_id FROM clothes "
                    "WHERE image_phash IS NULL AND user_id = %s ORDER BY id",
                    (int(user_id),),
                )
            return cursor.fetchall()


def update_clothing_image_phash(item_id: int, user_id: int, image_phash: str) -> bool:
    """Зберігає pHash оригінального фото, не змінюючи інші поля речі."""
    image_phash = (image_phash or "").strip().lower()
    if len(image_phash) != 16 or any(c not in "0123456789abcdef" for c in image_phash):
        raise ValueError("Некоректний pHash: очікується 16 шістнадцяткових символів.")
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE clothes SET image_phash = %s "
                "WHERE id = %s AND user_id = %s AND image_phash IS NULL",
                (image_phash, int(item_id), int(user_id)),
            )
            return cursor.rowcount > 0


def add_clothing(
    user_id: int,
    file_id: str,
    description: str,
    file_unique_id: Optional[str] = None,
    title: str = "",
    category: str = "",
    color: str = "",
    material: str = "",
    style: str = "",
    image_phash: Optional[str] = None,
) -> bool:
    """Додає річ з характеристиками Gemini.

    Повертає False, якщо фото вже є в гардеробі користувача.
    Перші чотири параметри збережені в попередньому порядку для
    сумісності зі старими викликами add_clothing().
    """
    if not file_id:
        raise ValueError("Не передано Telegram file_id фотографії.")

    description = (description or "").strip()
    if not description:
        raise ValueError("Опис речі не може бути порожнім.")

    title = (title or "").strip() or description[:120]
    category = (category or "").strip().casefold()
    if category not in {"верх", "низ", "взуття", "аксесуари"}:
        # Для старих викликів без категорії зберігаємо попередню логіку.
        category = _detect_category(description)

    color = (color or "").strip()
    material = (material or "").strip()
    style = (style or "").strip()

    with _db_session() as conn:
        with conn.cursor() as cursor:
            # file_unique_id стабільний між повторними надсиланнями фото.
            if file_unique_id:
                cursor.execute(
                    """SELECT 1 FROM clothes
                       WHERE user_id = %s AND file_unique_id = %s LIMIT 1""",
                    (int(user_id), file_unique_id),
                )
                if cursor.fetchone():
                    return False

            # Додаткова сумісна перевірка за Telegram file_id.
            cursor.execute(
                """SELECT 1 FROM clothes
                   WHERE user_id = %s AND file_id = %s LIMIT 1""",
                (int(user_id), file_id),
            )
            if cursor.fetchone():
                return False

            # Додатковий захист: порівняння оригінального фото, а не PNG після OpenAI.
            if image_phash:
                cursor.execute(
                    "SELECT image_phash FROM clothes "
                    "WHERE user_id = %s AND image_phash IS NOT NULL",
                    (int(user_id),),
                )
                if any(_phash_distance(image_phash, row[0]) <= 6 for row in cursor.fetchall()):
                    return False

            cursor.execute(
                """
                INSERT INTO clothes
                    (user_id, file_id, file_unique_id, title, description,
                     category, color, material, style, image_phash)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (int(user_id), file_id, file_unique_id, title, description,
                 category, color, material, style, image_phash),
            )
            return cursor.fetchone() is not None


def get_user_wardrobe(user_id: int, category: str = "все"):
    """Повертає речі у форматі (file_id, description, id, category)."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            if (category or "все").strip().casefold() == "все":
                cursor.execute(
                    """
                    SELECT file_id, description, id, category
                    FROM clothes
                    WHERE user_id = %s
                    ORDER BY id
                    """,
                    (int(user_id),),
                )
            else:
                cursor.execute(
                    """
                    SELECT file_id, description, id, category
                    FROM clothes
                    WHERE user_id = %s AND category = %s
                    ORDER BY id
                    """,
                    (int(user_id), category.strip().casefold()),
                )
            return cursor.fetchall()


def delete_clothing(item_id: int, user_id: int) -> bool:
    """Видаляє лише річ, яка належить зазначеному користувачу."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM clothes WHERE id = %s AND user_id = %s",
                (int(item_id), int(user_id)),
            )
            return cursor.rowcount > 0


def update_clothing_description(
    item_id: int, user_id: int, new_desc: str
) -> bool:
    """Оновлює опис і категорію речі; повертає True, якщо запис знайдено."""
    new_desc = (new_desc or "").strip()
    if not new_desc:
        raise ValueError("Новий опис речі не може бути порожнім.")

    new_category = _detect_category(new_desc)
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE clothes
                SET description = %s, category = %s
                WHERE id = %s AND user_id = %s
                """,
                (new_desc, new_category, int(item_id), int(user_id)),
            )
            return cursor.rowcount > 0


def get_user_city(user_id: int) -> str:
    """Повертає місто користувача або Lviv, якщо налаштування ще немає."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT city FROM user_settings WHERE user_id = %s",
                (int(user_id),),
            )
            row = cursor.fetchone()
            return row[0] if row and row[0] else "Lviv"


def save_user_city(user_id: int, city: str) -> None:
    """Зберігає або оновлює місто користувача."""
    city = (city or "").strip()
    if not city:
        raise ValueError("Назва міста не може бути порожньою.")

    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO user_settings (user_id, city)
                VALUES (%s, %s)
                ON CONFLICT (user_id)
                DO UPDATE SET city = EXCLUDED.city
                """,
                (int(user_id), city),
            )


def get_user_wardrobe_details(user_id: int, category: str = "все"):
    """Повертає розширені дані речей для вебінтерфейсу."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            if (category or "все").strip().casefold() == "все":
                cursor.execute(
                    """SELECT id, title, description, category, color, material, style
                       FROM clothes WHERE user_id = %s ORDER BY id""",
                    (int(user_id),),
                )
            else:
                cursor.execute(
                    """SELECT id, title, description, category, color, material, style
                       FROM clothes WHERE user_id = %s AND category = %s ORDER BY id""",
                    (int(user_id), category.strip().casefold()),
                )
            return cursor.fetchall()


def update_clothing_details(
    item_id: int, user_id: int, title: str, description: str,
    category: str, color: str = "", material: str = "", style: str = "",
) -> bool:
    """Оновлює поля картки лише для речі, що належить користувачу."""
    title = (title or "").strip()
    description = (description or "").strip()
    category = (category or "").strip().casefold()
    color = (color or "").strip()
    material = (material or "").strip()
    style = (style or "").strip()
    if not title:
        raise ValueError("Назва речі не може бути порожньою.")
    if not description:
        raise ValueError("Опис речі не може бути порожнім.")
    if category not in {"верх", "низ", "взуття", "аксесуари"}:
        raise ValueError("Невідома категорія речі.")
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """UPDATE clothes
                   SET title = %s, description = %s, category = %s,
                       color = %s, material = %s, style = %s
                   WHERE id = %s AND user_id = %s""",
                (title, description, category, color, material, style,
                 int(item_id), int(user_id)),
            )
            return cursor.rowcount > 0


def update_missing_clothing_attributes(
    item_id: int, user_id: int, category: str = "",
    color: str = "", material: str = "", style: str = "",
) -> bool:
    """Заповнює лише порожні характеристики; наявні значення не перезаписує."""
    category = (category or "").strip().casefold()
    color = (color or "").strip()
    material = (material or "").strip()
    style = (style or "").strip()
    if category not in {"", "верх", "низ", "взуття", "аксесуари"}:
        category = ""

    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """UPDATE clothes
                   SET category = CASE
                           WHEN COALESCE(BTRIM(category), '') = '' AND %s <> ''
                           THEN %s ELSE category END,
                       color = CASE
                           WHEN COALESCE(BTRIM(color), '') = '' AND %s <> ''
                           THEN %s ELSE color END,
                       material = CASE
                           WHEN COALESCE(BTRIM(material), '') = '' AND %s <> ''
                           THEN %s ELSE material END,
                       style = CASE
                           WHEN COALESCE(BTRIM(style), '') = '' AND %s <> ''
                           THEN %s ELSE style END
                   WHERE id = %s AND user_id = %s
                   RETURNING id""",
                (category, category, color, color, material, material,
                 style, style, int(item_id), int(user_id)),
            )
            return cursor.fetchone() is not None


def get_clothing_r2_key(item_id: int, user_id: int) -> Optional[str]:
    """Повертає ключ фотографії R2 лише для речі зазначеного користувача."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT r2_key FROM clothes WHERE id = %s AND user_id = %s",
                (int(item_id), int(user_id)),
            )
            row = cursor.fetchone()
            return row[0] if row and row[0] else None


def update_clothing_r2_key(item_id: int, user_id: int, r2_key: str) -> bool:
    """Зберігає ключ фотографії R2 лише для речі зазначеного користувача."""
    r2_key = (r2_key or "").strip()
    if not r2_key:
        raise ValueError("Ключ фотографії R2 не може бути порожнім.")

    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """UPDATE clothes
                   SET r2_key = %s
                   WHERE id = %s AND user_id = %s""",
                (r2_key, int(item_id), int(user_id)),
            )
            return cursor.rowcount > 0

def get_clothing_photo_storage(item_id: int, user_id: int) -> Optional[dict]:
    """Повертає ключі фото та стан обробки для речі конкретного користувача."""
    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """SELECT r2_key, original_r2_key, processing_status
                   FROM clothes
                   WHERE id = %s AND user_id = %s""",
                (int(item_id), int(user_id)),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {
                "processed_r2_key": row[0],
                "original_r2_key": row[1],
                "processing_status": row[2],
            }


def update_clothing_photo_storage(
    item_id: int,
    user_id: int,
    original_r2_key: str,
    processed_r2_key: Optional[str],
    processing_status: str,
) -> bool:
    """Атомарно зберігає ключі оригіналу/обробленого фото та стан обробки."""
    original_r2_key = (original_r2_key or "").strip()
    processed_r2_key = (processed_r2_key or "").strip() or None
    processing_status = (processing_status or "").strip().casefold()

    allowed_statuses = {"completed", "fallback", "failed"}
    if not original_r2_key:
        raise ValueError("Ключ оригінальної фотографії R2 не може бути порожнім.")
    if processing_status not in allowed_statuses:
        raise ValueError(
            "Невідомий стан обробки фотографії. "
            "Дозволено: completed, fallback або failed."
        )
    if processing_status == "completed" and not processed_r2_key:
        raise ValueError("Для успішної обробки потрібен ключ обробленої фотографії R2.")

    with _db_session() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """UPDATE clothes
                   SET original_r2_key = %s,
                       r2_key = %s,
                       processing_status = %s
                   WHERE id = %s AND user_id = %s""",
                (
                    original_r2_key,
                    processed_r2_key,
                    processing_status,
                    int(item_id),
                    int(user_id),
                ),
            )
            return cursor.rowcount > 0

