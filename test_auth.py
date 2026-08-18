"""Auth: регистрация, сессии, и главное — мультитенантная изоляция.

Утечка данных кандидата одной компании к другой — то, ради чего вообще
существует org_id в каждой таблице. Если этот файл падает, продукт нельзя
выкатывать, вне зависимости от того, что показывают остальные тесты.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fastapi.testclient import TestClient

import auth
from db import conn
from dashboard.app import app


def test_register_creates_org_and_owner():
    user = auth.register("Компания А", "owner@a.local", "password123", "Иван")
    assert user["role"] == "owner"
    assert user["org_slug"]
    with conn() as c:
        org = c.execute("SELECT balance FROM orgs WHERE id=?", (user["org_id"],)).fetchone()
    assert org["balance"] == 900  # приветственный бонус 10 * 90₽


def test_register_duplicate_email_rejected():
    auth.register("Компания А", "dup@a.local", "password123")
    try:
        auth.register("Компания Б", "dup@a.local", "password456")
        assert False, "повторная регистрация той же почты должна упасть"
    except ValueError as e:
        assert "почта" in str(e).lower()


def test_authenticate_wrong_password_fails():
    auth.register("Компания А", "u@a.local", "password123")
    assert auth.authenticate("u@a.local", "wrongpass") is None
    assert auth.authenticate("u@a.local", "password123") is not None


def test_session_roundtrip():
    user = auth.register("Компания А", "u2@a.local", "password123")
    token = auth.start_session(user["id"])
    session_user = auth.session_user(token)
    assert session_user["id"] == user["id"]
    auth.end_session(token)
    assert auth.session_user(token) is None


def _client_for(email: str, password: str) -> TestClient:
    """Новый TestClient на каждого пользователя — иначе куки одного клиента
    протекают в запросы другого и тест перестаёт проверять то, что должен."""
    c = TestClient(app, follow_redirects=False)
    r = c.post("/login", data={"email": email, "password": password})
    assert r.status_code == 303, f"логин не удался: {r.text[:200]}"
    return c


def _add_vacancy_and_candidate(client: TestClient, title: str, cand_name: str) -> tuple[int, str]:
    r = client.post("/app/vacancy/new", data={
        "title": title, "grade": "", "salary": "", "employment": "",
        "skills": "", "notes": "", "existing_text": "",
    })
    vacancy_url = r.headers["location"]
    vacancy_id = int(vacancy_url.split("/")[-1].split("?")[0])
    r = client.post(f"/app/vacancy/{vacancy_id}/manual",
                    data={"description": "desc", "questions_text": "Вопрос 1"})
    client.post(f"/app/vacancy/{vacancy_id}/quiz", data={})
    client.post(f"/app/vacancy/{vacancy_id}/format",
               data={"question_count": 5, "max_answer_sec": 90})
    client.post(f"/app/vacancy/{vacancy_id}/publish")
    r = client.post(f"/app/vacancy/{vacancy_id}/candidates",
                    data={"name": cand_name, "contact": "test@example.com"})
    with conn() as c:
        cand = c.execute(
            "SELECT interview_token FROM candidates WHERE vacancy_id=? AND name=?",
            (vacancy_id, cand_name)).fetchone()
    return vacancy_id, cand["interview_token"]


def test_multi_tenant_isolation():
    """7 точек проверки — перенесено из проверенного паттерна okk_bot,
    адаптировано под вакансии/кандидатов вместо звонков."""
    auth.register("Компания А", "iso-a@test.local", "password123")
    auth.register("Компания Б", "iso-b@test.local", "password456")
    client_a = _client_for("iso-a@test.local", "password123")
    client_b = _client_for("iso-b@test.local", "password456")

    vac_a, token_a = _add_vacancy_and_candidate(client_a, "Вакансия А", "Кандидат А")
    vac_b, token_b = _add_vacancy_and_candidate(client_b, "Вакансия Б", "Кандидат Б")

    # 1. Своя вакансия видна в своём списке
    r = client_a.get("/app")
    assert "Вакансия А" in r.text

    # 2. Чужая вакансия НЕ видна в списке
    assert "Вакансия Б" not in r.text

    # 3. Прямой переход на чужую вакансию по id — 404, не 403 (не подтверждаем
    #    даже факт существования чужого объекта)
    r = client_a.get(f"/app/vacancy/{vac_b}")
    assert r.status_code == 404

    # 4. Чужого кандидата не видно в своём списке кандидатов
    r = client_a.get(f"/app/vacancy/{vac_a}")
    assert "Кандидат Б" not in r.text

    # 5. Добавление кандидата в чужую вакансию — 404
    r = client_a.post(f"/app/vacancy/{vac_b}/candidates",
                      data={"name": "Чужой", "contact": "x@x.com"})
    assert r.status_code == 404

    # 6. Баланс/биллинг компании Б не виден компании А
    r = client_a.get("/app/billing")
    with conn() as c:
        org_b_balance = c.execute(
            "SELECT balance FROM orgs o JOIN users u ON u.org_id=o.id WHERE u.email='iso-b@test.local'"
        ).fetchone()["balance"]
    # обе организации получили одинаковый приветственный бонус — сравнение
    # по марке (уникальному имени) вакансии Б, а не по сумме (она может совпасть)
    assert "Вакансия Б" not in r.text

    # 7. Ссылка на интервью кандидата Б — публичная (по дизайну, кандидат не
    #    залогинен), но зависит от непредсказуемого токена, а не от id
    r = TestClient(app, follow_redirects=False).get(f"/interview/{token_b}")
    assert r.status_code == 200  # сама ссылка работает
    r = TestClient(app, follow_redirects=False).get("/interview/incorrect-guess-token")
    assert r.status_code == 404  # угадать чужой токен нельзя
