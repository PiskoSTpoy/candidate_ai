"""Организации, пользователи, сессии кабинета «Кандидат.AI».

Пароли — только PBKDF2-хеш со случайной солью, в открытом виде не хранятся.
Модуль перенесён из проверенных в бою zvonotrek/okk_bot, роли заменены на
owner/recruiter (рекрутинговый домен вместо продаж/коллтрекинга).
"""
from __future__ import annotations
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from db import conn  # noqa: E402

ITERATIONS = 240_000
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ROLES = ("owner", "recruiter")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"pbkdf2${ITERATIONS}${b64(salt)}${b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 base64.b64decode(salt_b64), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except Exception:
        return False


_TRANSLIT = str.maketrans(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя ",
    "abvgdeejzijklmnoprstufhccss_y_eua-")


def _slugify(name: str) -> str:
    s = name.strip().lower().translate(_TRANSLIT)
    s = re.sub(r"[^a-z0-9-]+", "", s).strip("-")[:24]
    return s or "org"


def register(company: str, email: str, password: str, name: str = "") -> dict:
    """Регистрация с сайта: организация + владелец одним махом."""
    company = company.strip()
    email = email.strip().lower()
    if len(company) < 2:
        raise ValueError("Название компании — хотя бы два символа")
    if not EMAIL_RE.match(email):
        raise ValueError(f"«{email}» не похоже на адрес почты")
    if len(password) < 8:
        raise ValueError("Пароль — минимум 8 символов")
    with conn(write=True) as c:
        if c.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ValueError("Эта почта уже зарегистрирована — попробуйте войти")
        base = _slugify(company)
        slug, n = base, 2
        while c.execute("SELECT 1 FROM orgs WHERE slug = ?", (slug,)).fetchone():
            slug, n = f"{base}-{n}", n + 1
        cur = c.execute("INSERT INTO orgs (slug, name, plan) VALUES (?,?, 'trial')",
                        (slug, company))
        org_id = cur.lastrowid
        c.execute(
            "INSERT INTO users (org_id, email, pwd_hash, name, role) VALUES (?,?,?,?, 'owner')",
            (org_id, email, hash_password(password), name.strip() or email))
    import billing
    billing.grant_welcome_bonus(org_id)
    user = authenticate(email, password)
    assert user, "register: только что созданный пользователь не аутентифицировался"
    return user


def create_user(org_id: int, email: str, name: str, role: str, password: str | None = None) -> dict:
    """Добавление второго пользователя (рекрутёра) в уже существующую организацию."""
    if role not in ROLES:
        raise ValueError(f"роль должна быть одной из {ROLES}")
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError(f"«{email}» не похоже на адрес почты")
    password = password or secrets.token_urlsafe(9)
    with conn(write=True) as c:
        if c.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ValueError("Эта почта уже зарегистрирована")
        c.execute(
            "INSERT INTO users (org_id, email, pwd_hash, name, role) VALUES (?,?,?,?,?)",
            (org_id, email, hash_password(password), name.strip() or email, role))
    return {"email": email, "password": password}


def authenticate(email: str, password: str) -> dict | None:
    """Пользователь или None. Причину не сообщаем: разные ответы на «нет адреса»
    и «неверный пароль» позволяют перебирать заведённые почты."""
    with conn(write=True) as c:
        row = c.execute("""SELECT u.*, o.slug AS org_slug, o.name AS org_name, o.plan
                           FROM users u JOIN orgs o ON o.id = u.org_id
                           WHERE u.email = ? AND u.is_active = 1""",
                        (email.strip().lower(),)).fetchone()
        if not row or not verify_password(password, row["pwd_hash"]):
            return None
        c.execute("UPDATE users SET last_login_at = datetime('now','localtime') WHERE id = ?",
                  (row["id"],))
        return dict(row)


def set_password(email: str, password: str) -> None:
    if len(password) < 8:
        raise ValueError("Пароль — минимум 8 символов")
    with conn(write=True) as c:
        cur = c.execute("UPDATE users SET pwd_hash = ? WHERE email = ?",
                        (hash_password(password), email.strip().lower()))
        if not cur.rowcount:
            raise ValueError("Пользователь не найден")
        c.execute("""DELETE FROM sessions WHERE user_id IN
                     (SELECT id FROM users WHERE email = ?)""",
                  (email.strip().lower(),))


_RESET: dict[str, tuple[str, datetime]] = {}
RESET_TTL_MIN = 30


def make_reset_token(email: str) -> str | None:
    email = email.strip().lower()
    with conn() as c:
        row = c.execute("SELECT 1 FROM users WHERE email = ? AND is_active = 1",
                        (email,)).fetchone()
    if not row:
        return None
    for tok, (mail, exp) in list(_RESET.items()):
        if exp < datetime.now() or mail == email:
            _RESET.pop(tok, None)
    token = secrets.token_urlsafe(32)
    _RESET[token] = (email, datetime.now() + timedelta(minutes=RESET_TTL_MIN))
    return token


def reset_email(token: str) -> str | None:
    pair = _RESET.get(token)
    if not pair or pair[1] < datetime.now():
        _RESET.pop(token, None)
        return None
    return pair[0]


def consume_reset(token: str, password: str) -> str:
    email = reset_email(token)
    if not email:
        raise ValueError("Ссылка восстановления устарела — запросите новую")
    set_password(email, password)
    _RESET.pop(token, None)
    return email


def start_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = (datetime.now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with conn(write=True) as c:
        c.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (?,?,?)",
                  (token, user_id, expires))
        c.execute("DELETE FROM sessions WHERE expires_at < datetime('now','localtime')")
    return token


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    with conn() as c:
        row = c.execute("""SELECT u.id, u.email, u.name, u.role, u.org_id,
                                  o.slug AS org_slug, o.name AS org_name, o.plan
                           FROM sessions s
                           JOIN users u ON u.id = s.user_id
                           JOIN orgs  o ON o.id = u.org_id
                           WHERE s.token = ? AND s.expires_at > datetime('now','localtime')
                             AND u.is_active = 1""", (token,)).fetchone()
        return dict(row) if row else None


def end_session(token: str | None):
    if token:
        with conn(write=True) as c:
            c.execute("DELETE FROM sessions WHERE token = ?", (token,))
