"""Загрузка конфигурации бота из переменных окружения (.env поддерживается).

Переменные окружения:
  BOT_TOKEN             — токен Telegram-бота;
  GENAPI_KEY            — API-ключ GenAPI;
  MAIN_ADMIN_ID         — числовой Telegram ID главного администратора (int);
  INVITE_CODE           — секретный код пригласительной ссылки
                          (https://t.me/<bot_username>?start=<INVITE_CODE>);
  DEFAULT_MONTHLY_LIMIT — базовый лимит для нового пользователя (по умолчанию 3).
"""
import os

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GENAPI_KEY = os.getenv("GENAPI_KEY", "").strip()
INVITE_CODE = os.getenv("INVITE_CODE", "").strip()


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


MAIN_ADMIN_ID = _parse_int("MAIN_ADMIN_ID", 0)
DEFAULT_MONTHLY_LIMIT = max(0, _parse_int("DEFAULT_MONTHLY_LIMIT", 3))

DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "bot.db")
