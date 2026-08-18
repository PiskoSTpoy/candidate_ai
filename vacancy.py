"""Генерация описания вакансии и вопросов интервью по брифу рекрутёра.

Функция генерации требует настоящий API-ключ (OpenAI или Anthropic) — без
ключа честно поднимает NotConfigured, а не подделывает результат заглушкой.
Чек-лист для скоринга (4 оси) на MVP фиксированный — build_default_checklist()
собирает его из ключевых навыков брифа, чтобы веса были осмысленными, а не
одинаковыми для любой вакансии.
"""
from __future__ import annotations
import json

from config import ANTHROPIC_API_KEY, OPENAI_API_KEY, SCORING_MODEL

QUESTION_COUNT = 12


class NotConfigured(Exception):
    """Ни один LLM-ключ не настроен — генерировать нечем."""


class GenerationError(Exception):
    """LLM ответил, но результат нельзя использовать (не тот формат и т.п.)."""


SYSTEM = """Ты — ассистент рекрутёра. По брифу вакансии составляешь:
1) короткое, конкретное описание вакансии для публикации на hh.ru (без воды,
   без канцелярита, 150-300 слов);
2) список из {n} вопросов для асинхронного голосового интервью с кандидатом.
   Вопросы должны проверять РЕАЛЬНЫЕ навыки и опыт из брифа, а не общие фразы
   в духе "расскажите о себе". Каждый вопрос — то, что кандидат может ответить
   голосом за 30-90 секунд.
Для КАЖДОГО вопроса дополнительно составь expected_answer — эталон для
скоринга (2-4 предложения): что должен сказать сильный кандидат, на какие
конкретные детали ответа обращать внимание. Кандидат этот эталон не увидит —
это внутренний ориентир для последующей AI-оценки ответа именно на данный
вопрос, а не общий чек-лист на всё интервью сразу.
Также отнеси каждый вопрос к одному из трёх блоков интервью — поле block:
"hard_skills" (проверка конкретных профессиональных навыков и опыта),
"soft_skills" (коммуникация, работа с людьми, гибкие навыки),
"behavioral" (поведенческие вопросы и кейсы — как кандидат действовал/будет
действовать в конкретной рабочей ситуации). Распредели вопросы по всем трём
блокам примерно поровну, а не сваливай всё в один.
Отвечай СТРОГО в JSON без пояснений вокруг."""

BLOCKS = [
    {"key": "hard_skills", "label": "Hard skills", "note": "технические вопросы"},
    {"key": "soft_skills", "label": "Soft skills", "note": "гибкие навыки"},
    {"key": "behavioral", "label": "Behavioral", "note": "поведенческие / кейсы"},
]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["description", "questions"],
    "properties": {
        "description": {"type": "string"},
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "title", "expected_answer", "block"],
                "properties": {
                    "key": {"type": "string", "description": "короткий латинский идентификатор"},
                    "title": {"type": "string"},
                    "expected_answer": {"type": "string",
                        "description": "эталон для оценки ответа, кандидат не видит"},
                    "block": {"type": "string", "enum": ["hard_skills", "soft_skills", "behavioral"]},
                },
            },
        },
    },
}


def _brief_to_prompt(brief: dict) -> str:
    lines = [
        f"Должность: {brief.get('title', '')}",
        f"Грейд/уровень: {brief.get('grade', '')}",
        f"Зарплатная вилка: {brief.get('salary', '')}",
        f"Формат занятости: {brief.get('employment', '')}",
        f"Ключевые навыки/требования: {brief.get('skills', '')}",
        f"Доп. заметки рекрутёра: {brief.get('notes', '')}",
    ]
    if brief.get("existing_text"):
        lines.append(f"\nГотовое описание вакансии (использовать как основу):\n{brief['existing_text']}")
    return "\n".join(lines)


def generate_description_and_questions(brief: dict) -> dict:
    if ANTHROPIC_API_KEY:
        return _generate_anthropic(brief)
    if OPENAI_API_KEY:
        return _generate_openai(brief)
    raise NotConfigured(
        "Нет ключа ANTHROPIC_API_KEY или OPENAI_API_KEY в .env — "
        "генерировать описание и вопросы нечем."
    )


def _generate_anthropic(brief: dict) -> dict:
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    output_config = {"format": {"type": "json_schema", "schema": SCHEMA}}
    if "haiku" not in SCORING_MODEL:
        # effort — только на моделях, где он поддерживается (Opus/Sonnet 5);
        # на Haiku 4.5 этот параметр падает с 400 Invalid request.
        output_config["effort"] = "low"
    resp = client.messages.create(
        model=SCORING_MODEL,
        max_tokens=2000,
        system=SYSTEM.format(n=QUESTION_COUNT),
        messages=[{"role": "user", "content": _brief_to_prompt(brief)}],
        output_config=output_config,
    )
    if resp.stop_reason == "refusal":
        raise GenerationError("Модель отказалась генерировать по этому брифу")
    return json.loads(resp.content[0].input if hasattr(resp.content[0], "input")
                      else resp.content[0].text)


def _generate_openai(brief: dict) -> dict:
    from openai import OpenAI
    client = OpenAI(api_key=OPENAI_API_KEY)
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": SYSTEM.format(n=QUESTION_COUNT) +
             f"\n\nJSON-схема ответа: {json.dumps(SCHEMA, ensure_ascii=False)}"},
            {"role": "user", "content": _brief_to_prompt(brief)},
        ],
    )
    data = json.loads(resp.choices[0].message.content)
    if "description" not in data or "questions" not in data:
        raise GenerationError("Ответ модели не содержит description/questions")
    return data


def build_default_checklist(brief: dict) -> dict:
    """Чек-лист для скоринга — 4 оси, веса чуть смещены к hard_skills для
    технических вакансий (если в скиллах есть явные технологии/языки)."""
    tech_hint = any(w in (brief.get("skills", "") or "").lower()
                    for w in ("python", "java", "sql", "react", "excel", "1с", "продаж"))
    return {
        "version": "default-4axis-v1",
        "description": "Стартовый чек-лист скрининга кандидатов. Веса можно "
                       "поправить под конкретную вакансию после первых интервью.",
        "criteria": [
            {"key": "hard_skills", "title": "Хард-скиллы",
             "must": "Кандидат подтверждает конкретный опыт и навыки из требований вакансии, "
                     "а не общие фразы.", "weight": 3 if tech_hint else 2},
            {"key": "soft_skills", "title": "Софт-скиллы",
             "must": "Ясно и структурно излагает мысли, отвечает по существу вопроса.",
             "weight": 2},
            {"key": "business_logic", "title": "Практическая логика",
             "must": "Рассуждение о рабочей ситуации логично и учитывает ограничения "
                     "(сроки, ресурсы, приоритеты).", "weight": 2},
            {"key": "responsibility_motivation", "title": "Ответственность и мотивация",
             "must": "Понятно, почему кандидат ищет эту роль и что готов делать "
                     "для результата.", "weight": 2},
        ],
        "red_flags": [
            "Ответы не по теме вопроса на протяжении всего интервью.",
            "Явные признаки чтения по бумажке/скрипту без понимания сути.",
            "Противоречия между резюме и ответами в интервью.",
            "Отказ отвечать на прямые вопросы о релевантном опыте.",
        ],
    }
