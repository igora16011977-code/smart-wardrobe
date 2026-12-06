
import os
from dotenv import load_dotenv

# Завантаження локальних змінних із .env
load_dotenv()

# Telegram
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_TOKEN") or "").strip()

# Google Gemini
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()

# OpenAI — поки залишаємо для сумісності зі старим кодом
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()

# Погода
WEATHER_API_KEY = (os.getenv("WEATHER_API_KEY") or "").strip()

# Адміністратор
try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "1902059714"))
except (TypeError, ValueError):
    ADMIN_ID = 1902059714

# Перевірка обов'язкового налаштування
if not TELEGRAM_TOKEN:
    raise RuntimeError("Не задано TELEGRAM_TOKEN у налаштуваннях.")
