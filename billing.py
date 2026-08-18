"""Баланс организации и оплата через ЮKassa (pay-as-you-go, по интервью).

В отличие от okk_bot (₽/минута разговора), здесь фиксированная цена за ОДНО
завершённое интервью с кандидатом — так честнее считать конкуренту (GetProfi
берёт именно за завершённое интервью, а не за длительность).

Деньги двигаются только через таблицу ledger, orgs.balance — производная от
неё сумма. Оплата: кнопка «Пополнить» → платёж в ЮKassa → webhook или возврат
клиента → статус перечитываем ИЗ API (телу уведомления не верим — его может
прислать кто угодно) → зачисление на баланс.
"""
from __future__ import annotations
import json
import sys
import uuid

import requests

from config import YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY
from db import conn

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

API = "https://api.yookassa.ru/v3"

INTERVIEW_PRICE = 90.0     # ₽ за одно завершённое интервью при разовом пополнении без пакета
FREE_INTERVIEWS = 10       # первые N интервью новой организации бесплатны
WELCOME_BONUS = INTERVIEW_PRICE * FREE_INTERVIEWS
MIN_TOPUP = 500
MAX_TOPUP = 300_000

# Пакеты интервью — платишь сразу за объём, эффективная цена за штуку падает.
# Зачисление всегда идёт ДВУМЯ строками в ledger: topup = реально уплаченная
# сумма, bonus = разница до полной стоимости по базовой цене — так в истории
# операций видно и что заплатили, и какую скидку дали, а не одна смешанная сумма.
PACKAGES = [
    {"key": "start", "name": "Старт", "price_rub": 5_000, "interviews": 60,
     "badge": "", "perks": []},
    {"key": "growth", "name": "Рост", "price_rub": 15_000, "interviews": 200,
     "badge": "Популярно", "perks": ["На 17% дешевле разового пополнения"]},
    {"key": "scale", "name": "Масштаб", "price_rub": 40_000, "interviews": 600,
     "badge": "", "perks": ["На 26% дешевле разового пополнения", "Приоритетная поддержка"]},
]


def package_by_key(key: str) -> dict | None:
    return next((p for p in PACKAGES if p["key"] == key), None)


def package_unit_price(pkg: dict) -> float:
    return round(pkg["price_rub"] / pkg["interviews"], 2)

# Организации на договоре (первые клиенты до появления самостоятельного
# биллинга) — им интервью не тарифицируются.
NO_CHARGE_PLANS = ("pro", "enterprise", "trial_unlimited")


class BillingNotConfigured(Exception):
    """Ключей магазина ЮKassa нет в .env — платёж создавать не из чего."""
    def __init__(self, message: str = "Оплата не настроена — нет ключей ЮKassa в .env"):
        super().__init__(message)


class PaymentError(Exception):
    """ЮKassa ответила ошибкой. В тексте — что именно."""


def configured() -> bool:
    return bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY)


def _post(c, org_id: int, kind: str, amount: float, comment: str,
          candidate_id: int | None = None, yk_id: str | None = None):
    """Единственное место, где меняется баланс. kind: topup|bonus|charge|grant."""
    c.execute("""INSERT INTO ledger (org_id, kind, amount, comment, candidate_id, yk_id)
                 VALUES (?,?,?,?,?,?)""",
              (org_id, kind, round(amount, 2), comment, candidate_id, yk_id))
    c.execute("UPDATE orgs SET balance = ROUND(COALESCE(balance,0) + ?, 2) WHERE id = ?",
              (round(amount, 2), org_id))


def grant_welcome_bonus(org_id: int):
    with conn(write=True) as c:
        _post(c, org_id, "bonus", WELCOME_BONUS,
              f"Приветственный бонус — {FREE_INTERVIEWS} бесплатных интервью")


def charge_interview(org_id: int, candidate_id: int) -> float | None:
    """Списывает за одно завершённое интервью. None — если не тарифицируется
    (contract-план) или уже списано (идемпотентность по candidate_id: ledger
    хранит candidate_id, повторное списание по нему не проходит)."""
    with conn(write=True) as c:
        org = c.execute("SELECT plan FROM orgs WHERE id = ?", (org_id,)).fetchone()
        if not org or org["plan"] in NO_CHARGE_PLANS:
            return None
        dup = c.execute("SELECT 1 FROM ledger WHERE kind='charge' AND candidate_id = ?",
                        (candidate_id,)).fetchone()
        if dup:
            return None
        _post(c, org_id, "charge", -INTERVIEW_PRICE,
              f"Интервью с кандидатом #{candidate_id}", candidate_id=candidate_id)
        return INTERVIEW_PRICE


def grant(org_slug: str, amount: float, comment: str):
    with conn(write=True) as c:
        org = c.execute("SELECT id FROM orgs WHERE slug = ?", (org_slug,)).fetchone()
        if not org:
            raise ValueError(f"организация «{org_slug}» не найдена")
        _post(c, org["id"], "grant", amount, comment)


# ── ЮKassa ──────────────────────────────────────────────────────────────────

def _api(method: str, path: str, body: dict | None = None,
         idem_key: str | None = None) -> dict:
    if not configured():
        raise BillingNotConfigured()
    headers = {"Content-Type": "application/json"}
    if idem_key:
        headers["Idempotence-Key"] = idem_key
    r = requests.request(
        method, f"{API}{path}",
        auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
        headers=headers,
        data=json.dumps(body) if body is not None else None,
        timeout=30,
    )
    data = r.json() if r.content else {}
    if r.status_code >= 400:
        raise PaymentError(data.get("description") or f"HTTP {r.status_code}")
    return data


def create_topup(org_id: int, amount: int, return_url: str,
                 customer_email: str = "") -> str:
    amount = int(amount)
    if not MIN_TOPUP <= amount <= MAX_TOPUP:
        raise ValueError(f"Сумма пополнения — от {MIN_TOPUP} до {MAX_TOPUP} ₽")
    idem = str(uuid.uuid4())
    body = {
        "amount": {"value": f"{amount}.00", "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": f"Пополнение баланса на {amount} ₽",
        "metadata": {"org_id": org_id},
    }
    if customer_email:
        body["receipt"] = {
            "customer": {"email": customer_email},
            "items": [{
                "description": body["description"][:128],
                "quantity": "1",
                "amount": {"value": f"{amount}.00", "currency": "RUB"},
                "vat_code": 1,
                "payment_subject": "service",
                "payment_mode": "full_payment",
            }],
        }
    p = _api("POST", "/payments", body, idem_key=idem)
    with conn(write=True) as c:
        c.execute(
            "INSERT INTO payments (yk_id, org_id, amount, status, idem_key) VALUES (?,?,?,?,?)",
            (p["id"], org_id, amount, p.get("status", "pending"), idem))
    url = (p.get("confirmation") or {}).get("confirmation_url")
    if not url:
        raise PaymentError("ЮKassa не вернула ссылку на оплату")
    return url


def purchase_package(org_id: int, package_key: str, return_url: str,
                     customer_email: str = "") -> str:
    """Как create_topup, но платёж помечен пакетом — при зачислении
    (см. refresh_payment) баланс пополнится на полную стоимость пакета
    по базовой цене, а не только на уплаченную сумму."""
    pkg = package_by_key(package_key)
    if not pkg:
        raise ValueError(f"Пакет «{package_key}» не найден")
    idem = str(uuid.uuid4())
    body = {
        "amount": {"value": f"{pkg['price_rub']}.00", "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": f"Пакет «{pkg['name']}» — {pkg['interviews']} интервью",
        "metadata": {"org_id": org_id, "package_key": package_key},
    }
    if customer_email:
        body["receipt"] = {
            "customer": {"email": customer_email},
            "items": [{
                "description": body["description"][:128],
                "quantity": "1",
                "amount": {"value": f"{pkg['price_rub']}.00", "currency": "RUB"},
                "vat_code": 1,
                "payment_subject": "service",
                "payment_mode": "full_payment",
            }],
        }
    p = _api("POST", "/payments", body, idem_key=idem)
    with conn(write=True) as c:
        c.execute(
            """INSERT INTO payments (yk_id, org_id, amount, status, idem_key, package_key)
               VALUES (?,?,?,?,?,?)""",
            (p["id"], org_id, pkg["price_rub"], p.get("status", "pending"), idem, package_key))
    url = (p.get("confirmation") or {}).get("confirmation_url")
    if not url:
        raise PaymentError("ЮKassa не вернула ссылку на оплату")
    return url


def refresh_payment(yk_id: str) -> str:
    """Перечитывает платёж из API и применяет результат. Зачисление строго
    один раз: повторный вызов по уже применённому платежу баланс не трогает."""
    p = _api("GET", f"/payments/{yk_id}")
    status = p.get("status", "pending")
    with conn(write=True) as c:
        row = c.execute("SELECT * FROM payments WHERE yk_id = ?", (yk_id,)).fetchone()
        if not row:
            return status
        if row["status"] == "succeeded":
            return "succeeded"
        c.execute("UPDATE payments SET status = ? WHERE yk_id = ?", (status, yk_id))
        if status == "succeeded":
            pkg = package_by_key(row["package_key"]) if row["package_key"] else None
            if pkg:
                _post(c, row["org_id"], "topup", row["amount"],
                      f"Оплата пакета «{pkg['name']}»", yk_id=yk_id)
                full_value = pkg["interviews"] * INTERVIEW_PRICE
                bonus = round(full_value - row["amount"], 2)
                if bonus > 0:
                    _post(c, row["org_id"], "bonus", bonus,
                          f"Скидка пакета «{pkg['name']}» — {pkg['interviews']} интервью "
                          f"по цене {package_unit_price(pkg):.0f} ₽/шт")
            else:
                _post(c, row["org_id"], "topup", row["amount"],
                      f"Пополнение через ЮKassa на {row['amount']:.0f} ₽", yk_id=yk_id)
    return status


def org_billing(org_id: int) -> dict:
    with conn() as c:
        org = dict(c.execute("SELECT * FROM orgs WHERE id = ?", (org_id,)).fetchone())
        ops = [dict(r) for r in c.execute(
            """SELECT *, datetime(created_at, 'localtime') AS created_local
               FROM ledger WHERE org_id = ? ORDER BY id DESC LIMIT 100""",
            (org_id,)).fetchall()]
        month_spent = c.execute(
            """SELECT COALESCE(-SUM(amount), 0) FROM ledger
               WHERE org_id = ? AND kind='charge'
                 AND created_at >= datetime('now', 'start of month')""",
            (org_id,)).fetchone()[0]
    balance = org.get("balance") or 0
    return {
        "org": org,
        "balance": balance,
        "interviews_left": int(balance // INTERVIEW_PRICE) if balance > 0 else 0,
        "month_spent": month_spent,
        "operations": ops,
        "interview_price": INTERVIEW_PRICE,
        "configured": configured(),
        "packages": [{**p, "unit_price": package_unit_price(p)} for p in PACKAGES],
    }
