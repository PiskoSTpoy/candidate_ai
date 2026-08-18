"""SQLite-хранилище «Кандидат.AI» (рабочее название, см. план).

Путь к базе переопределяется переменной окружения CAI_DB — тесты работают
во временном файле и не трогают рабочую базу. Схема и conn() перенесены из
проверенных в бою zvonotrek/okk_bot: BEGIN IMMEDIATE на запись, WAL на чтение,
org_id — обязательный первый фильтр в каждом запросе кабинета.
"""
from __future__ import annotations
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(os.environ.get("CAI_DB", Path(__file__).parent / "candidate_ai.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS orgs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  slug TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  plan TEXT NOT NULL DEFAULT 'trial',
  balance REAL NOT NULL DEFAULT 0,
  hh_client_id TEXT DEFAULT '',
  hh_client_secret TEXT DEFAULT '',
  hh_access_token TEXT DEFAULT '',
  hh_refresh_token TEXT DEFAULT '',
  hh_token_expires_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  email TEXT UNIQUE NOT NULL,
  pwd_hash TEXT NOT NULL,
  name TEXT DEFAULT '',
  role TEXT NOT NULL DEFAULT 'owner',   -- owner | recruiter
  is_active INTEGER NOT NULL DEFAULT 1,
  last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  expires_at TEXT NOT NULL
);

-- Единственный источник правды по деньгам организации — см. billing.py.
-- orgs.balance производная, чтобы кабинет не считал SUM() на каждый запрос.
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  kind TEXT NOT NULL,              -- topup | bonus | charge | grant
  amount REAL NOT NULL,            -- знаковая сумма, ₽
  comment TEXT DEFAULT '',
  candidate_id INTEGER,            -- заполнен для kind='charge' (списание за интервью)
  yk_id TEXT,                      -- заполнен для kind='topup' (id платежа ЮKassa)
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_ledger_org ON ledger(org_id);

CREATE TABLE IF NOT EXISTS payments (
  yk_id TEXT PRIMARY KEY,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  amount REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  idem_key TEXT NOT NULL,
  package_key TEXT DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  candidate_id INTEGER,
  kind TEXT NOT NULL,               -- stt | tts | scoring | prefilter | chatgpt_detect
  provider TEXT NOT NULL DEFAULT '',
  units REAL NOT NULL DEFAULT 0,
  cost_rub REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  UNIQUE(candidate_id, kind)
);

CREATE TABLE IF NOT EXISTS checklist_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  version TEXT NOT NULL,
  data_json TEXT NOT NULL,          -- {criteria:[{key,title,must,weight}], red_flags:[...]}
  is_active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS vacancies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  title TEXT NOT NULL,
  hh_vacancy_id TEXT DEFAULT '',
  brief_json TEXT DEFAULT '{}',      -- ответы формы-брифа (роль/грейд/скиллы/вилка)
  description TEXT DEFAULT '',       -- сгенерированное описание вакансии
  questions_json TEXT DEFAULT '[]',  -- [{key,title}] фиксированный список вопросов MVP
  checklist_version_id INTEGER REFERENCES checklist_versions(id),
  status TEXT NOT NULL DEFAULT 'draft',  -- draft | published | archived
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_vacancies_org ON vacancies(org_id);

CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  org_id INTEGER NOT NULL REFERENCES orgs(id),
  vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
  hh_negotiation_id TEXT DEFAULT '',
  name TEXT DEFAULT '',
  phone TEXT DEFAULT '',
  email TEXT DEFAULT '',
  resume_text TEXT DEFAULT '',
  chatgpt_score REAL,                -- 0..1 вероятность AI-генерации резюме, эвристика
  chatgpt_reasons TEXT DEFAULT '',
  qualified INTEGER,                 -- NULL пока не прогнан предфильтр; 0/1 после
  disqualify_reason TEXT DEFAULT '',
  quiz_passed INTEGER,               -- NULL пока не прошёл квиз-отсев; 0/1 после
  quiz_answers_json TEXT DEFAULT '', -- {question_index: option_index} — что ответил
  interview_token TEXT UNIQUE,       -- случайный токен для ссылки на интервью
  consent_at TEXT,                   -- когда кандидат дал согласие на запись голоса (152-ФЗ)
  status TEXT NOT NULL DEFAULT 'new', -- new|invited|quiz_failed|in_progress|completed|expired
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_candidates_org ON candidates(org_id);
CREATE INDEX IF NOT EXISTS idx_candidates_vacancy ON candidates(vacancy_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_hh
  ON candidates(vacancy_id, hh_negotiation_id) WHERE hh_negotiation_id != '';

CREATE TABLE IF NOT EXISTS interview_answers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id INTEGER NOT NULL REFERENCES candidates(id),
  question_index INTEGER NOT NULL,
  question_text TEXT NOT NULL,
  audio_path TEXT DEFAULT '',
  transcript TEXT DEFAULT '',
  duration_sec REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  UNIQUE(candidate_id, question_index)
);

CREATE TABLE IF NOT EXISTS evaluations (
  candidate_id INTEGER PRIMARY KEY REFERENCES candidates(id),
  scores_json TEXT NOT NULL,         -- {hard_skills:N, soft_skills:N, business_logic:N, responsibility_motivation:N}
  score_total REAL NOT NULL,
  notes_json TEXT DEFAULT '{}',
  red_flags TEXT DEFAULT '[]',
  hire_recommendation TEXT DEFAULT '',  -- рекомендация текстом
  risk_level TEXT DEFAULT '',           -- low|medium|high
  evaluated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""


def init_db():
    with sqlite3.connect(DB_PATH) as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)


@contextmanager
def conn(write: bool = False):
    """Соединение с базой. write=True берёт эксклюзивную блокировку СРАЗУ
    (BEGIN IMMEDIATE), чтобы два одновременных запроса не увидели одно и то же
    предварительное состояние и не сделали конфликтующую запись (например,
    двойное списание за одно и то же интервью)."""
    c = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("PRAGMA busy_timeout = 15000")
    c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield c
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


init_db()
