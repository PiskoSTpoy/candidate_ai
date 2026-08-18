"""Биллинг: приветственный бонус, идемпотентность списаний, пакеты."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import auth
import billing
from db import conn


def _new_org(email="billing@test.local") -> int:
    user = auth.register("Компания", email, "password123")
    return user["org_id"]


def test_welcome_bonus_matches_free_interviews():
    org_id = _new_org()
    with conn() as c:
        balance = c.execute("SELECT balance FROM orgs WHERE id=?", (org_id,)).fetchone()["balance"]
    assert balance == billing.FREE_INTERVIEWS * billing.INTERVIEW_PRICE


def test_charge_interview_deducts_once():
    org_id = _new_org("charge1@test.local")
    cost = billing.charge_interview(org_id, candidate_id=1)
    assert cost == billing.INTERVIEW_PRICE
    with conn() as c:
        balance = c.execute("SELECT balance FROM orgs WHERE id=?", (org_id,)).fetchone()["balance"]
    assert balance == billing.WELCOME_BONUS - billing.INTERVIEW_PRICE


def test_charge_interview_idempotent_by_candidate_id():
    """Повторное списание за того же кандидата — не должно списывать деньги
    дважды. Это защита от повторной обработки одного и того же интервью
    (например, если вебхук или обработчик отработает дважды по ошибке)."""
    org_id = _new_org("charge2@test.local")
    first = billing.charge_interview(org_id, candidate_id=42)
    second = billing.charge_interview(org_id, candidate_id=42)
    assert first == billing.INTERVIEW_PRICE
    assert second is None, "повторное списание по тому же candidate_id должно быть no-op"
    with conn() as c:
        balance = c.execute("SELECT balance FROM orgs WHERE id=?", (org_id,)).fetchone()["balance"]
    assert balance == billing.WELCOME_BONUS - billing.INTERVIEW_PRICE


def test_charge_interview_skipped_on_contract_plan():
    org_id = _new_org("charge3@test.local")
    with conn(write=True) as c:
        c.execute("UPDATE orgs SET plan='pro' WHERE id=?", (org_id,))
    cost = billing.charge_interview(org_id, candidate_id=1)
    assert cost is None
    with conn() as c:
        balance = c.execute("SELECT balance FROM orgs WHERE id=?", (org_id,)).fetchone()["balance"]
    assert balance == billing.WELCOME_BONUS, "контрактный план не должен тарифицироваться"


def test_package_unit_price_cheaper_than_flat_rate():
    """Пакеты должны быть реально выгоднее разового пополнения, иначе смысла
    в них нет — если кто-то перепутает цифры при добавлении нового пакета,
    этот тест это поймает."""
    for pkg in billing.PACKAGES:
        unit = billing.package_unit_price(pkg)
        assert unit < billing.INTERVIEW_PRICE, \
            f"пакет «{pkg['name']}» дороже разового пополнения — это баг"


def test_ledger_never_diverges_from_balance():
    """orgs.balance — производная от суммы ledger. Любое расхождение — баг
    в коде, который правит баланс напрямую в обход _post()."""
    org_id = _new_org("ledger@test.local")
    billing.charge_interview(org_id, candidate_id=1)
    billing.charge_interview(org_id, candidate_id=2)
    with conn() as c:
        balance = c.execute("SELECT balance FROM orgs WHERE id=?", (org_id,)).fetchone()["balance"]
        ledger_sum = c.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE org_id=?",
                               (org_id,)).fetchone()[0]
    assert balance == ledger_sum
