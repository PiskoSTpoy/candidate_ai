"""Расшифровка голосовых ответов кандидата — Deepgram (Nova-3, русский).

Без ключа честно поднимает NotConfigured, а не подделывает транскрипт —
тот же принцип, что и в vacancy.py: скоринг не может работать на выдуманном
тексте ответа."""
from __future__ import annotations

from config import DEEPGRAM_API_KEY


class NotConfigured(Exception):
    """DEEPGRAM_API_KEY не настроен — расшифровывать нечем."""


def stt_available() -> bool:
    return bool(DEEPGRAM_API_KEY)


def transcribe(audio_bytes: bytes) -> str:
    """Расшифровывает аудио-ответ кандидата в текст. Пустая строка, если
    в записи не распознано ни слова (тишина, шум) — это не ошибка."""
    if not DEEPGRAM_API_KEY:
        raise NotConfigured(
            "Нет ключа DEEPGRAM_API_KEY в .env — расшифровывать ответы кандидата нечем."
        )
    from deepgram import DeepgramClient
    client = DeepgramClient(api_key=DEEPGRAM_API_KEY)
    resp = client.listen.v1.media.transcribe_file(
        request=audio_bytes,
        model="nova-3",
        language="ru",
        punctuate=True,
        smart_format=True,
    )
    channels = resp.results.channels
    if not channels or not channels[0].alternatives:
        return ""
    return channels[0].alternatives[0].transcript
