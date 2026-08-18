"""Скоринг интервью кандидата — 4 оси, JSON Schema строго по чек-листу.

Перенесено из проверенного паттерна okk_bot/evaluate.py: ключи scores/notes
собираются из чек-листа вакансии, поэтому модель физически не может придумать
свой критерий или пропустить существующий (additionalProperties: False +
required). В отличие от okk_bot — score_total НЕ доверяем арифметике модели:
считаем его сами средневзвешенным по весам критериев (weighted_total), это
детерминированно и не может разъехаться со шкалой.
"""
from __future__ import annotations
import json

from config import ANTHROPIC_API_KEY, SCORING_MODEL
from db import conn
import vacancy


class NotConfigured(Exception):
    """ANTHROPIC_API_KEY не настроен — оценивать интервью нечем."""


class GenerationError(Exception):
    """Модель ответила, но результат нельзя использовать (не тот формат,
    нет ответов кандидата и т.п.)."""


SYSTEM = """Ты — старший рекрутёр, разбирающий асинхронное голосовое интервью кандидата.

Вакансия: {vacancy_title}
{vacancy_description}

Тебе доступны вопросы интервью с эталоном ответа (expected_answer — внутренний
ориентир для оценки, кандидат его не видел и не мог прочитать) и реальная
расшифровка того, что кандидат сказал голосом.

Как оценивать:
- Балл по каждому критерию чек-листа ставь по тому, что РЕАЛЬНО прозвучало в
  ответах, сверяя с эталоном каждого вопроса, а не по общему впечатлению.
- Если кандидат не ответил на вопрос по существу (ушёл от темы, дал общую
  фразу без конкретики, отделался шаблонной фразой) — это должно снижать
  балл, а не игнорироваться.
- Расшифровка получена автоматическим распознаванием речи и может содержать
  ошибки ASR (случайные слова не в тему, искажённые термины). Если по
  контексту очевидна ошибка распознавания — не штрафуй за неё кандидата,
  оценивай по смыслу остального ответа, но отметь это в notes.
- Красные флаги — только то, что реально произошло. Пустой список лучше
  выдуманного флага.
- Пропущенные вопросы (кандидат не дошёл) снижают охват оценки, но не
  считаются автоматически провалом — учти это в hire_recommendation.
- score_total ты НЕ считаешь — это поле игнорируется системой и вычисляется
  отдельно детерминированно по весам критериев.

Отвечай СТРОГО в JSON без пояснений вокруг."""


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def build_schema(checklist: dict) -> dict:
    keys = [c["key"] for c in checklist["criteria"]]
    scores_props = {k: {"type": "number", "description": f"0..10 по критерию «{k}»"} for k in keys}
    notes_props = {
        k: _s(f"1-2 предложения: за что снят балл по «{k}», со ссылкой на конкретный ответ")
        for k in keys
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["scores", "notes", "hire_recommendation", "risk_level", "red_flags"],
        "properties": {
            "scores": {"type": "object", "additionalProperties": False,
                       "required": keys, "properties": scores_props},
            "notes": {"type": "object", "additionalProperties": False,
                      "required": keys, "properties": notes_props},
            "hire_recommendation": _s(
                "2-4 предложения: общее впечатление от интервью, ключевой вывод и "
                "рекомендация руководителю — приглашать ли дальше и на что обратить внимание"),
            "risk_level": {"type": "string", "enum": ["low", "medium", "high"],
                           "description": "Риск найма по итогам интервью"},
            "red_flags": {"type": "array", "items": {"type": "string"},
                          "description": "Только реально прозвучавшее. Пустой массив — нормально."},
        },
    }


def format_qa(questions: list, answers: list) -> str:
    by_index = {a["question_index"]: a for a in answers}
    lines = []
    for i, q in enumerate(questions):
        a = by_index.get(i)
        lines.append(f"Вопрос {i + 1} [{q.get('block', '')}]: {q.get('title', '')}")
        if q.get("expected_answer"):
            lines.append(f"  Эталон (кандидат не видел): {q['expected_answer']}")
        if a:
            transcript = a["transcript"] or "(расшифровка пустая — тишина или нераспознанная речь)"
            lines.append(f"  Ответ кандидата ({a['duration_sec']:.0f} сек): {transcript}")
        else:
            lines.append("  Ответ кандидата: (вопрос пропущен — кандидат не дошёл до этого места)")
        lines.append("")
    return "\n".join(lines)


def weighted_total(scores: dict, checklist: dict) -> float:
    weights = {c["key"]: c["weight"] for c in checklist["criteria"]}
    total_w = sum(weights.values())
    if not total_w:
        return 0.0
    s = sum(float(scores[k]) * weights[k] for k in weights)
    return round(s / total_w, 1)


def get_checklist(vac: dict) -> dict:
    if vac["checklist_version_id"]:
        with conn() as c:
            row = c.execute("SELECT data_json FROM checklist_versions WHERE id=?",
                            (vac["checklist_version_id"],)).fetchone()
        if row:
            return json.loads(row["data_json"])
    return vacancy.build_default_checklist(json.loads(vac["brief_json"] or "{}"))


def _call_anthropic(system: str, user: str, schema: dict) -> dict:
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    output_config = {"format": {"type": "json_schema", "schema": schema}}
    if "haiku" not in SCORING_MODEL:
        # effort — только на моделях, где он поддерживается (Opus/Sonnet 5);
        # на Haiku 4.5 этот параметр падает с 400 Invalid request.
        output_config["effort"] = "low"
    resp = client.messages.create(
        model=SCORING_MODEL,
        max_tokens=3000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config=output_config,
    )
    if resp.stop_reason == "refusal":
        raise GenerationError("Модель отказалась оценивать это интервью")
    raw = resp.content[0].input if hasattr(resp.content[0], "input") else resp.content[0].text
    return json.loads(raw)


def evaluate_candidate(candidate_id: int) -> dict:
    """Оценивает интервью кандидата и сохраняет в evaluations. Идемпотентно —
    повторный вызов пересчитает и перезапишет (например, после правки
    чек-листа вакансии)."""
    if not ANTHROPIC_API_KEY:
        raise NotConfigured("Нет ключа ANTHROPIC_API_KEY в .env — оценивать интервью нечем.")

    with conn() as c:
        cand = c.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if not cand:
            raise ValueError(f"Кандидат {candidate_id} не найден")
        vac = c.execute("SELECT * FROM vacancies WHERE id=?", (cand["vacancy_id"],)).fetchone()
        answers = [dict(r) for r in c.execute(
            "SELECT * FROM interview_answers WHERE candidate_id=? ORDER BY question_index",
            (candidate_id,)).fetchall()]

    if not answers:
        raise GenerationError("У кандидата нет ни одного ответа — интервью не пройдено")

    questions = json.loads(vac["questions_json"] or "[]")
    checklist = get_checklist(dict(vac))
    keys = [c["key"] for c in checklist["criteria"]]

    weights_note = "\n".join(f"- {c['key']} (вес {c['weight']}) — {c['title']}: {c['must']}"
                             for c in checklist["criteria"])
    system = (SYSTEM.format(vacancy_title=vac["title"], vacancy_description=vac["description"] or "")
              + f"\n\nЧек-лист:\n{weights_note}")
    user = format_qa(questions, answers)
    schema = build_schema(checklist)

    data = _call_anthropic(system, user, schema)

    scores = data.get("scores") or {}
    missing = [k for k in keys if k not in scores]
    if missing:
        raise GenerationError(f"В ответе модели нет оценок по критериям: {', '.join(missing)}")

    score_total = weighted_total(scores, checklist)

    with conn(write=True) as c:
        c.execute(
            """INSERT INTO evaluations (candidate_id, scores_json, score_total, notes_json,
                                          red_flags, hire_recommendation, risk_level, evaluated_at)
               VALUES (?,?,?,?,?,?,?, datetime('now','localtime'))
               ON CONFLICT(candidate_id) DO UPDATE SET
                 scores_json=excluded.scores_json, score_total=excluded.score_total,
                 notes_json=excluded.notes_json, red_flags=excluded.red_flags,
                 hire_recommendation=excluded.hire_recommendation, risk_level=excluded.risk_level,
                 evaluated_at=excluded.evaluated_at""",
            (candidate_id, json.dumps(scores, ensure_ascii=False), score_total,
             json.dumps(data.get("notes") or {}, ensure_ascii=False),
             json.dumps(data.get("red_flags") or [], ensure_ascii=False),
             data.get("hire_recommendation") or "", data.get("risk_level") or ""),
        )

    # score_total последним — если data когда-либо содержит одноимённый ключ
    # (например, будущий провайдер вернёт его вопреки схеме), наш
    # детерминированный расчёт по весам обязан победить, а не наоборот.
    return {"candidate_id": candidate_id, **data, "score_total": score_total}
