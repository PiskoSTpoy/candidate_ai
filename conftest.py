"""Общий fixture для всех тестов — временная БД вместо боевой.

CAI_DB выставляется ДО импорта db/config в любом тестовом модуле — иначе
модуль на импорте прочитает боевой путь и тесты начнут писать в реальную
базу. pytest импортирует conftest.py раньше тестовых файлов, поэтому этого
достаточно.
"""
import os
import tempfile
from pathlib import Path

import pytest

TEST_DB = Path(tempfile.gettempdir()) / "candidate_ai_test.sqlite"
if TEST_DB.exists():
    TEST_DB.unlink()
os.environ["CAI_DB"] = str(TEST_DB)

# Тесты не должны бить по реальным платным API — config.py читает .env через
# load_dotenv(), который НЕ перезаписывает уже выставленные переменные
# (override=False по умолчанию), поэтому пустые значения здесь выигрывают
# у настоящих ключей в .env, даже если .env лежит рядом при запуске pytest.
for _key in ("DEEPGRAM_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
             "YANDEX_TTS_API_KEY", "YANDEX_TTS_FOLDER_ID"):
    os.environ[_key] = ""

import db  # noqa: E402

_TABLES = ["interview_answers", "evaluations", "candidates", "vacancies",
           "checklist_versions", "usage", "payments", "ledger",
           "sessions", "users", "orgs"]


@pytest.fixture(autouse=True)
def clean_db():
    """Каждый тест — с чистой базой, чтобы тесты не влияли друг на друга
    порядком выполнения (иначе изоляция и идемпотентность легко дают ложный
    зелёный результат из-за состояния, оставшегося от предыдущего теста).

    Чистим DELETE-ом строк, а не unlink()-ом файла: на Windows SQLite в
    WAL-режиме держит -wal/-shm рядом с файлом, и попытка удалить сам файл
    между тестами того же процесса регулярно падает с PermissionError —
    файл ещё "занят", даже если соединение уже закрыто штатно."""
    db.init_db()
    with db.conn(write=True) as c:
        for t in _TABLES:
            c.execute(f"DELETE FROM {t}")
    yield
