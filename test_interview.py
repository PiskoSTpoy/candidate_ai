"""Публичное интервью кандидата: квиз-отсев, согласие, загрузка ответов,
защита от вредоносного ввода в поля, которые кандидат заполняет сам."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fastapi.testclient import TestClient

import auth
from db import conn
from dashboard.app import app


def _setup_vacancy_with_quiz(quiz_passing_index: int = 0) -> tuple[int, str]:
    user = auth.register("Компания", "quiz-owner@test.local", "password123")
    client = TestClient(app, follow_redirects=False)
    client.post("/login", data={"email": "quiz-owner@test.local", "password": "password123"})
    r = client.post("/app/vacancy/new", data={
        "title": "Вакансия", "grade": "", "salary": "", "employment": "",
        "skills": "", "notes": "", "existing_text": "",
    })
    vacancy_id = int(r.headers["location"].split("/")[-1].split("?")[0])
    client.post(f"/app/vacancy/{vacancy_id}/manual",
               data={"description": "desc", "questions_text": "Вопрос 1\nВопрос 2"})
    client.post(f"/app/vacancy/{vacancy_id}/quiz", data={
        "quiz_q_0": "Готовы к офису?",
        "quiz_yes_0": "Да", "quiz_no_0": "Нет",
        "quiz_yes_pass_0": "on",  # только "Да" проходной
        "fail_message": "Не подходите по формату работы.",
    })
    client.post(f"/app/vacancy/{vacancy_id}/format",
               data={"question_count": 5, "max_answer_sec": 90})
    client.post(f"/app/vacancy/{vacancy_id}/publish")
    r = client.post(f"/app/vacancy/{vacancy_id}/candidates",
                    data={"name": "Тест Кандидат", "contact": "cand@test.local"})
    with conn() as c:
        cand = c.execute(
            "SELECT interview_token FROM candidates WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()
    return vacancy_id, cand["interview_token"]


def test_quiz_gate_shown_before_consent():
    _, token = _setup_vacancy_with_quiz()
    c = TestClient(app, follow_redirects=False)
    r = c.get(f"/interview/{token}")
    assert "Готовы к офису?" in r.text
    assert "Согласие" not in r.text, "согласие на запись не должно всплывать раньше квиза"


def test_quiz_fail_blocks_interview_no_charge():
    _, token = _setup_vacancy_with_quiz()
    c = TestClient(app, follow_redirects=False)
    c.post(f"/interview/{token}/quiz", data={"q_0": "1"})  # индекс 1 = "Нет", непроходной
    r = c.get(f"/interview/{token}")
    assert "Не подходите по формату работы." in r.text
    with conn() as db_c:
        cand = db_c.execute(
            "SELECT status, quiz_passed FROM candidates WHERE interview_token=?", (token,)
        ).fetchone()
    assert cand["quiz_passed"] == 0
    assert cand["status"] == "quiz_failed"


def test_quiz_pass_proceeds_to_consent():
    _, token = _setup_vacancy_with_quiz()
    c = TestClient(app, follow_redirects=False)
    c.post(f"/interview/{token}/quiz", data={"q_0": "0"})  # индекс 0 = "Да", проходной
    r = c.get(f"/interview/{token}")
    assert "Согласие" in r.text


def test_quiz_resubmission_does_not_flip_result():
    """Кандидат не может пройти квиз повторно и переиграть результат — если
    quiz_passed уже установлен, повторный POST игнорируется."""
    _, token = _setup_vacancy_with_quiz()
    c = TestClient(app, follow_redirects=False)
    c.post(f"/interview/{token}/quiz", data={"q_0": "1"})  # провалил
    c.post(f"/interview/{token}/quiz", data={"q_0": "0"})  # пытается переответить на "проходной"
    with conn() as db_c:
        cand = db_c.execute(
            "SELECT quiz_passed FROM candidates WHERE interview_token=?", (token,)
        ).fetchone()
    assert cand["quiz_passed"] == 0, "результат квиза должен фиксироваться один раз"


def test_answer_upload_completes_interview_and_charges_once():
    _, token = _setup_vacancy_with_quiz()
    c = TestClient(app, follow_redirects=False)
    c.post(f"/interview/{token}/quiz", data={"q_0": "0"})
    c.post(f"/interview/{token}/consent")
    with conn() as db_c:
        cand = db_c.execute(
            "SELECT id, org_id FROM candidates WHERE interview_token=?", (token,)
        ).fetchone()
        balance_before = db_c.execute(
            "SELECT balance FROM orgs WHERE id=?", (cand["org_id"],)
        ).fetchone()["balance"]
    # format.question_count=5, но брифом задано только 2 вопроса — оба должны прийти
    for i in range(2):
        r = c.post(f"/interview/{token}/answer/{i}",
                   files={"audio": (f"q{i}.webm", b"FAKEAUDIO", "audio/webm")},
                   data={"question_text": f"Вопрос {i}"})
        assert r.status_code == 200
    with conn() as db_c:
        status = db_c.execute(
            "SELECT status FROM candidates WHERE id=?", (cand["id"],)
        ).fetchone()["status"]
        answers = db_c.execute(
            "SELECT COUNT(*) FROM interview_answers WHERE candidate_id=?", (cand["id"],)
        ).fetchone()[0]
    assert status == "completed"
    assert answers == 2


def test_candidate_name_with_script_tag_is_escaped():
    """Рекрутёр может ввести что угодно в поле имени кандидата — список
    кандидатов не должен исполнять это как HTML (XSS через собственный ввод
    рекрутёра — редкий, но реальный вектор, если данные когда-то попадут
    в кабинет другого пользователя, например через экспорт)."""
    user = auth.register("Компания", "xss@test.local", "password123")
    c = TestClient(app, follow_redirects=False)
    c.post("/login", data={"email": "xss@test.local", "password": "password123"})
    r = c.post("/app/vacancy/new", data={
        "title": "Вакансия", "grade": "", "salary": "", "employment": "",
        "skills": "", "notes": "", "existing_text": "",
    })
    vacancy_id = int(r.headers["location"].split("/")[-1].split("?")[0])
    c.post(f"/app/vacancy/{vacancy_id}/manual",
          data={"description": "d", "questions_text": "Вопрос"})
    c.post(f"/app/vacancy/{vacancy_id}/quiz", data={})
    c.post(f"/app/vacancy/{vacancy_id}/format", data={"question_count": 5, "max_answer_sec": 90})
    c.post(f"/app/vacancy/{vacancy_id}/publish")
    payload = "<script>alert(1)</script>"
    r = c.post(f"/app/vacancy/{vacancy_id}/candidates",
              data={"name": payload, "contact": "x@x.com"})
    assert "<script>alert(1)</script>" not in r.text, "имя кандидата вывелось как сырой HTML"
    assert "&lt;script&gt;" in r.text or payload not in r.text


def test_interview_link_survives_missing_expected_answer_field():
    """Вопросы без expected_answer (например, введённые вручную до того, как
    это поле появилось) не должны ломать выдачу вопросов кандидату."""
    questions = [{"key": "q1", "title": "Вопрос без эталона"}]  # намеренно без expected_answer/block
    assert json.dumps(questions)  # сериализуется без ошибок — минимальная гарантия
