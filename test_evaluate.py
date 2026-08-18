"""Скоринг-движок: детерминированный weighted_total, JSON-схема по чек-листу,
идемпотентная запись оценки, честные отказы без ключа/без ответов.

Реальный вызов Anthropic не мокается через фейковый SDK-ответ — вместо этого
подменяется evaluate._call_anthropic (тонкая обёртка над SDK), чтобы не
дублировать внутреннюю структуру ответа anthropic и тестировать именно нашу
логику: чтение из БД, расчёт итога по весам, запись, обработка ошибок."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import evaluate
from db import conn

CHECKLIST = {
    "version": "test-v1",
    "criteria": [
        {"key": "hard_skills", "title": "Хард-скиллы", "must": "…", "weight": 3},
        {"key": "soft_skills", "title": "Софт-скиллы", "must": "…", "weight": 1},
    ],
    "red_flags": [],
}


def _setup_candidate(with_answers: bool = True) -> int:
    with conn(write=True) as c:
        c.execute("INSERT INTO orgs (slug, name, balance) VALUES ('eval-org','Eval Org', 1000)")
        org_id = c.execute("SELECT id FROM orgs WHERE slug='eval-org'").fetchone()[0]
        c.execute(
            """INSERT INTO vacancies (org_id, title, description, questions_json, brief_json)
               VALUES (?,?,?,?,?)""",
            (org_id, "Менеджер по продажам", "Описание вакансии",
             json.dumps([
                 {"key": "q1", "title": "Расскажите об опыте продаж", "block": "hard_skills",
                  "expected_answer": "Конкретные цифры и кейсы"},
                 {"key": "q2", "title": "Как работаете с возражениями", "block": "soft_skills",
                  "expected_answer": "Структурный подход"},
             ], ensure_ascii=False),
             json.dumps({"skills": "продажи"}, ensure_ascii=False)))
        vacancy_id = c.execute("SELECT id FROM vacancies WHERE org_id=?", (org_id,)).fetchone()[0]
        c.execute(
            """INSERT INTO candidates (org_id, vacancy_id, name, interview_token, status)
               VALUES (?,?,?,?,'completed')""",
            (org_id, vacancy_id, "Тест Кандидат", f"tok-{vacancy_id}"))
        candidate_id = c.execute(
            "SELECT id FROM candidates WHERE vacancy_id=?", (vacancy_id,)).fetchone()[0]
        if with_answers:
            c.execute(
                """INSERT INTO interview_answers
                     (candidate_id, question_index, question_text, transcript, duration_sec)
                   VALUES (?,0,?,?,45)""",
                (candidate_id, "Расскажите об опыте продаж",
                 "Пять лет продавал спецтехнику, закрывал крупные сделки"))
            c.execute(
                """INSERT INTO interview_answers
                     (candidate_id, question_index, question_text, transcript, duration_sec)
                   VALUES (?,1,?,?,30)""",
                (candidate_id, "Как работаете с возражениями",
                 "Сначала выясняю причину, потом привожу аргумент"))
    return candidate_id


def test_weighted_total_respects_criteria_weights():
    scores = {"hard_skills": 8, "soft_skills": 4}
    # (8*3 + 4*1) / 4 = 7.0
    assert evaluate.weighted_total(scores, CHECKLIST) == 7.0


def test_build_schema_requires_all_checklist_keys():
    schema = evaluate.build_schema(CHECKLIST)
    assert schema["properties"]["scores"]["required"] == ["hard_skills", "soft_skills"]
    assert schema["properties"]["scores"]["additionalProperties"] is False


def test_evaluate_candidate_without_key_raises_not_configured(monkeypatch):
    monkeypatch.setattr(evaluate, "ANTHROPIC_API_KEY", "")
    candidate_id = _setup_candidate()
    try:
        evaluate.evaluate_candidate(candidate_id)
        assert False, "должно упасть без ключа"
    except evaluate.NotConfigured:
        pass


def test_evaluate_candidate_without_answers_raises_generation_error(monkeypatch):
    monkeypatch.setattr(evaluate, "ANTHROPIC_API_KEY", "dummy")
    candidate_id = _setup_candidate(with_answers=False)
    try:
        evaluate.evaluate_candidate(candidate_id)
        assert False, "должно упасть без ответов кандидата"
    except evaluate.GenerationError:
        pass


def test_evaluate_candidate_computes_total_itself_not_from_model(monkeypatch):
    """score_total из модели должен ИГНОРИРОВАТЬСЯ — считаем сами по весам,
    иначе итог мог бы разъехаться со шкалой (тот же принцип, что в okk_bot)."""
    monkeypatch.setattr(evaluate, "ANTHROPIC_API_KEY", "dummy")
    candidate_id = _setup_candidate()

    def fake_call(system, user, schema):
        assert "Расскажите об опыте продаж" in user  # реальный Q&A попал в промпт
        return {
            "scores": {"hard_skills": 9, "soft_skills": 3},
            "notes": {"hard_skills": "сильно", "soft_skills": "слабо"},
            "hire_recommendation": "Пригласить на следующий этап.",
            "risk_level": "low",
            "red_flags": [],
            "score_total": 0.1,  # заведомо неверное значение от "модели" — должно быть проигнорировано
        }
    monkeypatch.setattr(evaluate, "_call_anthropic", fake_call)
    monkeypatch.setattr(evaluate, "get_checklist", lambda vac: CHECKLIST)

    result = evaluate.evaluate_candidate(candidate_id)
    assert result["score_total"] == 7.5  # (9*3 + 3*1) / 4

    with conn() as c:
        row = c.execute("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,)).fetchone()
    assert row["score_total"] == 7.5
    assert json.loads(row["scores_json"]) == {"hard_skills": 9, "soft_skills": 3}
    assert row["risk_level"] == "low"


def test_evaluate_candidate_rejects_missing_criterion(monkeypatch):
    monkeypatch.setattr(evaluate, "ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setattr(evaluate, "get_checklist", lambda vac: CHECKLIST)
    candidate_id = _setup_candidate()

    def fake_call(system, user, schema):
        return {"scores": {"hard_skills": 9}, "notes": {}, "hire_recommendation": "",
                "risk_level": "low", "red_flags": []}  # нет soft_skills
    monkeypatch.setattr(evaluate, "_call_anthropic", fake_call)

    try:
        evaluate.evaluate_candidate(candidate_id)
        assert False, "должно упасть — не хватает критерия в ответе модели"
    except evaluate.GenerationError:
        pass


def test_evaluate_candidate_is_idempotent_overwrite(monkeypatch):
    monkeypatch.setattr(evaluate, "ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setattr(evaluate, "get_checklist", lambda vac: CHECKLIST)
    candidate_id = _setup_candidate()

    calls = {"n": 0}

    def fake_call(system, user, schema):
        calls["n"] += 1
        score = 5 if calls["n"] == 1 else 9
        return {"scores": {"hard_skills": score, "soft_skills": score}, "notes": {},
                "hire_recommendation": f"попытка {calls['n']}", "risk_level": "medium", "red_flags": []}
    monkeypatch.setattr(evaluate, "_call_anthropic", fake_call)

    evaluate.evaluate_candidate(candidate_id)
    evaluate.evaluate_candidate(candidate_id)  # переоценка — должна перезаписать, не задублировать

    with conn() as c:
        rows = c.execute("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["score_total"] == 9.0
    assert rows[0]["hire_recommendation"] == "попытка 2"
