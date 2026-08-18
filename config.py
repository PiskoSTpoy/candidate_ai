"""Настройки из .env — единственное место, где читаются переменные окружения."""
from __future__ import annotations
import os
from pathlib import Path
from dotenv import load_dotenv

# Явный путь, а не поиск от cwd вверх по дереву: load_dotenv() без аргумента
# ищет .env только в cwd процесса и его РОДИТЕЛЯХ, никогда в подпапках. Если
# процесс запущен не из папки candidate_ai (например, uvicorn с --app-dir из
# родительской директории, как в launch.json), .env молча не находился и все
# ключи читались как пустые строки без единой ошибки.
load_dotenv(Path(__file__).parent / ".env")

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
SCORING_MODEL = os.environ.get("SCORING_MODEL", "claude-haiku-4-5")

# Голос интервью — не OpenAI (бюджет только на Anthropic + дешёвые голосовые
# провайдеры): озвучка вопросов на Yandex SpeechKit, расшифровка ответов
# кандидата на Deepgram (оба поддерживают русский и на порядок дешевле
# OpenAI TTS/Whisper).
YANDEX_TTS_API_KEY = os.environ.get("YANDEX_TTS_API_KEY", "")
YANDEX_TTS_FOLDER_ID = os.environ.get("YANDEX_TTS_FOLDER_ID", "")
DEEPGRAM_API_KEY = os.environ.get("DEEPGRAM_API_KEY", "")

YOOKASSA_SHOP_ID = os.environ.get("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.environ.get("YOOKASSA_SECRET_KEY", "")

HH_CLIENT_ID = os.environ.get("HH_CLIENT_ID", "")
HH_CLIENT_SECRET = os.environ.get("HH_CLIENT_SECRET", "")
HH_REDIRECT_URI = os.environ.get("HH_REDIRECT_URI", "http://localhost:8000/hh/callback")

APP_URL = os.environ.get("APP_URL", "http://localhost:8000")
SESSION_COOKIE = "cai_session"
