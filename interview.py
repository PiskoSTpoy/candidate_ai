"""Публичная часть — асинхронное интервью кандидата.

Ссылка на интервью — непредсказуемый токен (не autoincrement id), чтобы
кандидат B не мог подобрать ссылку кандидата A перебором. Аудио озвучки
вопросов (TTS, Yandex SpeechKit) — необязательное улучшение: если ключи не
настроены, кандидат просто читает вопрос текстом, интервью не ломается.
"""
from __future__ import annotations
import secrets
from pathlib import Path

import requests

from config import YANDEX_TTS_API_KEY, YANDEX_TTS_FOLDER_ID

UPLOAD_DIR = Path(__file__).parent / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

_TTS_URL = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
TTS_MEDIA_TYPE = "audio/ogg"  # формат по умолчанию Yandex SpeechKit — OggOpus


def new_token() -> str:
    return secrets.token_urlsafe(24)


def tts_available() -> bool:
    return bool(YANDEX_TTS_API_KEY and YANDEX_TTS_FOLDER_ID)


def synthesize(text: str) -> bytes | None:
    """Озвучка вопроса через Yandex SpeechKit. None, если ключи не настроены
    или сервис ответил ошибкой — вызывающий код должен показать вопрос
    текстом и не пытаться проигрывать звук."""
    if not tts_available():
        return None
    resp = requests.post(
        _TTS_URL,
        headers={"Authorization": f"Api-Key {YANDEX_TTS_API_KEY}"},
        data={
            "text": text,
            "lang": "ru-RU",
            "voice": "alena",
            "folderId": YANDEX_TTS_FOLDER_ID,
        },
        timeout=15,
    )
    if resp.status_code != 200:
        return None
    return resp.content


def answer_path(candidate_id: int, question_index: int, ext: str = "webm") -> Path:
    d = UPLOAD_DIR / str(candidate_id)
    d.mkdir(exist_ok=True)
    return d / f"q{question_index}.{ext}"
