"""FastAPI-кабинет «Кандидат.AI». Скелет: регистрация/логин/вакансии-заглушка.

Паттерн auth-gate и org-scoped запросов — перенесён из okk_bot/dashboard/app.py:
require_user редиректит на /login через кастомный exception_handler, а не
ветвление в каждом роуте.
"""
from __future__ import annotations
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, Request, Depends, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

import json

import auth
import billing
import evaluate as evaluate_mod
import transcribe as transcribe_mod
import vacancy as vacancy_mod
import interview as interview_mod
from db import conn
from config import SESSION_COOKIE, APP_URL

app = FastAPI(title="Кандидат.AI")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class _Redirect(HTTPException):
    def __init__(self, url: str):
        super().__init__(status_code=307, detail=url)


@app.exception_handler(_Redirect)
async def _redirect_handler(request: Request, exc: _Redirect):
    return RedirectResponse(exc.detail, status_code=307)


def require_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    user = auth.session_user(token)
    if not user:
        raise _Redirect("/login")
    return user


def require_owner(user: dict = Depends(require_user)) -> dict:
    if user["role"] != "owner":
        raise HTTPException(403, "Только владелец организации")
    return user


# ── публичные страницы ──────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if auth.session_user(token):
        return RedirectResponse("/app")
    return RedirectResponse("/register")


@app.get("/register", response_class=HTMLResponse)
def register_form(request: Request):
    return templates.TemplateResponse(request, "register.html",
                                       {"free_interviews": billing.FREE_INTERVIEWS})


@app.post("/register", response_class=HTMLResponse)
def register_submit(request: Request, company: str = Form(...), name: str = Form(""),
                    email: str = Form(...), password: str = Form(...)):
    try:
        user = auth.register(company, email, password, name)
    except ValueError as e:
        return templates.TemplateResponse(request, "register.html", {
            "error": str(e), "company": company, "name": name, "email": email,
            "free_interviews": billing.FREE_INTERVIEWS,
        })
    token = auth.start_session(user["id"])
    resp = RedirectResponse("/app", status_code=303)
    resp.set_cookie(SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {})


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    user = auth.authenticate(email, password)
    if not user:
        return templates.TemplateResponse(request, "login.html", {
            "error": "Неверная почта или пароль", "email": email,
        })
    token = auth.start_session(user["id"])
    resp = RedirectResponse("/app", status_code=303)
    resp.set_cookie(SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    return resp


@app.get("/logout")
def logout(request: Request):
    auth.end_session(request.cookies.get(SESSION_COOKIE))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ── кабинет (за логином) ────────────────────────────────────────────────────

@app.get("/app", response_class=HTMLResponse)
def dashboard_home(request: Request, user: dict = Depends(require_user)):
    with conn() as c:
        vacancies = [dict(r) for r in c.execute(
            """SELECT v.*, (SELECT COUNT(*) FROM candidates ca WHERE ca.vacancy_id = v.id) AS candidate_count
               FROM vacancies v WHERE v.org_id = ? ORDER BY v.id DESC""",
            (user["org_id"],)).fetchall()]
    return templates.TemplateResponse(request, "index.html", {
        "user": user, "vacancies": vacancies, "billing": billing.org_billing(user["org_id"]),
    })


@app.get("/app/billing", response_class=HTMLResponse)
def billing_page(request: Request, user: dict = Depends(require_user), msg: str = ""):
    return templates.TemplateResponse(request, "billing.html", {
        "user": user, "billing": billing.org_billing(user["org_id"]), "msg": msg,
    })


@app.post("/app/billing/topup", response_class=HTMLResponse)
def billing_topup(request: Request, user: dict = Depends(require_user), amount: int = Form(...)):
    return_url = f"{str(request.base_url).rstrip('/')}/app/billing/return"
    try:
        url = billing.create_topup(user["org_id"], amount, return_url, user["email"])
    except (billing.BillingNotConfigured, billing.PaymentError, ValueError) as e:
        return templates.TemplateResponse(request, "billing.html", {
            "user": user, "billing": billing.org_billing(user["org_id"]), "error": str(e),
        })
    return RedirectResponse(url, status_code=303)


@app.post("/app/billing/package/{package_key}", response_class=HTMLResponse)
def billing_buy_package(request: Request, package_key: str, user: dict = Depends(require_user)):
    return_url = f"{str(request.base_url).rstrip('/')}/app/billing/return"
    try:
        url = billing.purchase_package(user["org_id"], package_key, return_url, user["email"])
    except (billing.BillingNotConfigured, billing.PaymentError, ValueError) as e:
        return templates.TemplateResponse(request, "billing.html", {
            "user": user, "billing": billing.org_billing(user["org_id"]), "error": str(e),
        })
    return RedirectResponse(url, status_code=303)


@app.get("/app/billing/return", response_class=HTMLResponse)
def billing_return(request: Request, user: dict = Depends(require_user)):
    with conn() as c:
        last = c.execute(
            "SELECT yk_id FROM payments WHERE org_id=? ORDER BY created_at DESC LIMIT 1",
            (user["org_id"],)).fetchone()
    msg = ""
    if last:
        status = billing.refresh_payment(last["yk_id"])
        msg = "Оплата прошла, баланс пополнен" if status == "succeeded" else \
              "Платёж пока не подтверждён — если деньги списались, обновите страницу через минуту"
    return RedirectResponse(f"/app/billing?msg={msg}", status_code=303)


@app.post("/api/yookassa/webhook")
async def yookassa_webhook(request: Request):
    body = await request.json()
    yk_id = (body.get("object") or {}).get("id")
    if yk_id:
        billing.refresh_payment(yk_id)
    return {"ok": True}


def _get_vacancy(org_id: int, vacancy_id: int) -> dict | None:
    """org-scoped lookup — чужую вакансию не увидеть даже прямой ссылкой (404, не 403)."""
    with conn() as c:
        row = c.execute("SELECT * FROM vacancies WHERE id = ? AND org_id = ?",
                        (vacancy_id, org_id)).fetchone()
    return dict(row) if row else None


@app.get("/app/vacancy/new", response_class=HTMLResponse)
def vacancy_new_form(request: Request, user: dict = Depends(require_user)):
    return templates.TemplateResponse(request, "vacancy_new.html", {"user": user})


@app.post("/app/vacancy/new", response_class=HTMLResponse)
def vacancy_new_submit(request: Request, user: dict = Depends(require_user),
                       title: str = Form(...), grade: str = Form(""), salary: str = Form(""),
                       employment: str = Form(""), skills: str = Form(""), notes: str = Form(""),
                       existing_text: str = Form("")):
    if len(title.strip()) < 2:
        return templates.TemplateResponse(request, "vacancy_new.html", {
            "user": user, "error": "Название должности — хотя бы два символа",
            "title": title, "grade": grade, "salary": salary, "employment": employment,
            "skills": skills, "notes": notes, "existing_text": existing_text,
        })
    brief = {"title": title, "grade": grade, "salary": salary, "employment": employment,
             "skills": skills, "notes": notes, "existing_text": existing_text}
    with conn(write=True) as c:
        cur = c.execute(
            "INSERT INTO vacancies (org_id, title, brief_json) VALUES (?,?,?)",
            (user["org_id"], title.strip(), json.dumps(brief, ensure_ascii=False)))
        vid = cur.lastrowid
    return RedirectResponse(f"/app/vacancy/{vid}?step=2", status_code=303)


def _wizard_context(v: dict) -> dict:
    brief = json.loads(v["brief_json"] or "{}")
    fmt = brief.get("format") or {}
    fmt.setdefault("question_count", 10)
    fmt.setdefault("max_answer_sec", 90)
    fmt.setdefault("blocks", {b["key"]: True for b in vacancy_mod.BLOCKS})
    return {
        "questions": json.loads(v["questions_json"] or "[]"),
        "quiz": brief.get("quiz") or {"questions": [], "fail_message": ""},
        "fmt": fmt,
        "blocks": vacancy_mod.BLOCKS,
    }


@app.get("/app/vacancy/{vacancy_id}", response_class=HTMLResponse)
def vacancy_wizard(request: Request, vacancy_id: int, step: int = 2,
                   user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    if v["status"] == "published":
        with conn() as c:
            candidates = [dict(r) for r in c.execute(
                """SELECT ca.*, ev.score_total FROM candidates ca
                   LEFT JOIN evaluations ev ON ev.candidate_id = ca.id
                   WHERE ca.vacancy_id = ? ORDER BY ca.id DESC""",
                (vacancy_id,)).fetchall()]
        return templates.TemplateResponse(request, "vacancy_detail.html", {
            "user": user, "v": v, "candidates": candidates,
        })
    ctx = {"user": user, "v": v, "step": step, "q_count": vacancy_mod.QUESTION_COUNT}
    ctx.update(_wizard_context(v))
    return templates.TemplateResponse(request, "vacancy_wizard.html", ctx)


def _candidate_detail_ctx(user: dict, v: dict, candidate_id: int) -> dict:
    with conn() as c:
        cand = c.execute(
            "SELECT * FROM candidates WHERE id=? AND vacancy_id=?",
            (candidate_id, v["id"])).fetchone()
        if not cand:
            raise HTTPException(404)
        ev_row = c.execute("SELECT * FROM evaluations WHERE candidate_id=?", (candidate_id,)).fetchone()
        answers = {a["question_index"]: dict(a) for a in c.execute(
            "SELECT * FROM interview_answers WHERE candidate_id=? ORDER BY question_index",
            (candidate_id,)).fetchall()}
        vac_row = c.execute("SELECT * FROM vacancies WHERE id=?", (v["id"],)).fetchone()
    cand = dict(cand)
    questions = json.loads(v["questions_json"] or "[]")
    qa = []
    for i, q in enumerate(questions):
        a = answers.get(i)
        qa.append({
            "title": q.get("title", ""), "block": q.get("block", ""),
            "transcript": a["transcript"] if a else "", "duration_sec": a["duration_sec"] if a else None,
            "answered": a is not None,
        })
    ev = None
    if ev_row:
        ev = dict(ev_row)
        ev["scores"] = json.loads(ev["scores_json"] or "{}")
        ev["notes"] = json.loads(ev["notes_json"] or "{}")
        ev["red_flags"] = json.loads(ev["red_flags"] or "[]")
    checklist = evaluate_mod.get_checklist(dict(vac_row))
    return {
        "user": user, "v": v, "c": cand, "qa": qa, "ev": ev, "checklist": checklist,
        "scoring_configured": bool(evaluate_mod.ANTHROPIC_API_KEY),
    }


@app.get("/app/vacancy/{vacancy_id}/candidate/{candidate_id}", response_class=HTMLResponse)
def candidate_detail(request: Request, vacancy_id: int, candidate_id: int,
                     user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    ctx = _candidate_detail_ctx(user, v, candidate_id)
    return templates.TemplateResponse(request, "candidate_detail.html", ctx)


@app.post("/app/vacancy/{vacancy_id}/candidate/{candidate_id}/rescore", response_class=HTMLResponse)
def candidate_rescore(request: Request, vacancy_id: int, candidate_id: int,
                      user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    with conn() as c:
        cand = c.execute("SELECT id FROM candidates WHERE id=? AND vacancy_id=?",
                         (candidate_id, vacancy_id)).fetchone()
    if not cand:
        raise HTTPException(404)
    rescore_error = None
    try:
        evaluate_mod.evaluate_candidate(candidate_id)
    except (evaluate_mod.NotConfigured, evaluate_mod.GenerationError) as e:
        rescore_error = str(e)
    ctx = _candidate_detail_ctx(user, v, candidate_id)
    ctx["rescore_error"] = rescore_error
    return templates.TemplateResponse(request, "candidate_detail.html", ctx)


@app.post("/app/vacancy/{vacancy_id}/candidates", response_class=HTMLResponse)
def vacancy_add_candidate(request: Request, vacancy_id: int, user: dict = Depends(require_user),
                          name: str = Form(...), contact: str = Form(...)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    contact = contact.strip()
    is_email = "@" in contact
    token = interview_mod.new_token()
    with conn(write=True) as c:
        c.execute(
            """INSERT INTO candidates (org_id, vacancy_id, name, phone, email, interview_token, status)
               VALUES (?,?,?,?,?,?, 'invited')""",
            (user["org_id"], vacancy_id, name.strip(),
             "" if is_email else contact, contact if is_email else "", token))
    link = f"{str(request.base_url).rstrip('/')}/interview/{token}"
    with conn() as c:
        candidates = [dict(r) for r in c.execute(
            """SELECT ca.*, ev.score_total FROM candidates ca
               LEFT JOIN evaluations ev ON ev.candidate_id = ca.id
               WHERE ca.vacancy_id = ? ORDER BY ca.id DESC""",
            (vacancy_id,)).fetchall()]
    return templates.TemplateResponse(request, "vacancy_detail.html", {
        "user": user, "v": v, "candidates": candidates, "added_link": link,
    })


# ── публичное интервью кандидата (без логина) ──────────────────────────────

def _get_candidate_by_token(token: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            """SELECT ca.*, v.title AS vacancy_title, v.questions_json, v.brief_json
               FROM candidates ca JOIN vacancies v ON v.id = ca.vacancy_id
               WHERE ca.interview_token = ?""", (token,)).fetchone()
    return dict(row) if row else None


def _vacancy_quiz(c: dict) -> dict:
    brief = json.loads(c["brief_json"] or "{}")
    return brief.get("quiz") or {"questions": [], "fail_message": ""}


def _candidate_questions(c: dict) -> list:
    """Вопросы интервью для конкретного кандидата: сначала отфильтрованы по
    включённым блокам (вопрос без поля block — из ручного ввода — попадает
    всегда, чтобы не терялись вопросы, заведённые без AI-генерации), потом
    обрезаны до question_count."""
    questions = json.loads(c["questions_json"] or "[]")
    brief = json.loads(c["brief_json"] or "{}")
    fmt = brief.get("format") or {}
    blocks = fmt.get("blocks") or {b["key"]: True for b in vacancy_mod.BLOCKS}
    questions = [q for q in questions if not q.get("block") or blocks.get(q["block"], True)]
    n = fmt.get("question_count", len(questions))
    return questions[:n]


@app.get("/interview/{token}", response_class=HTMLResponse)
def interview_landing(request: Request, token: str):
    c = _get_candidate_by_token(token)
    if not c:
        raise HTTPException(404, "Ссылка недействительна")
    if c["status"] == "completed":
        return HTMLResponse("<h1>Интервью уже пройдено</h1><p>Спасибо, мы уже получили ваши ответы.</p>")
    quiz = _vacancy_quiz(c)
    if quiz["questions"] and c["quiz_passed"] is None:
        return templates.TemplateResponse(request, "interview_quiz.html", {
            "c": c, "v": {"title": c["vacancy_title"]}, "quiz": quiz,
        })
    if quiz["questions"] and not c["quiz_passed"]:
        return HTMLResponse(f"<h1>Спасибо за отклик</h1><p>{quiz['fail_message']}</p>")
    if c["consent_at"]:
        return RedirectResponse(f"/interview/{token}/session")
    questions = _candidate_questions(c)
    brief = json.loads(c["brief_json"] or "{}")
    fmt = brief.get("format") or {}
    tts_note = None if interview_mod.tts_available() else \
        "Голосовая озвучка вопросов пока недоступна — вопросы будут показаны текстом."
    return templates.TemplateResponse(request, "interview_consent.html", {
        "c": c, "v": {"title": c["vacancy_title"]},
        "q_total": len(questions),
        "max_sec": fmt.get("max_answer_sec", 90), "tts_note": tts_note,
    })


@app.post("/interview/{token}/quiz")
async def interview_quiz_submit(request: Request, token: str):
    c = _get_candidate_by_token(token)
    if not c:
        raise HTTPException(404)
    quiz = _vacancy_quiz(c)
    if not quiz["questions"] or c["quiz_passed"] is not None:
        return RedirectResponse(f"/interview/{token}", status_code=303)
    form = await request.form()
    answers, passed = {}, True
    for i, q in enumerate(quiz["questions"]):
        choice = form.get(f"q_{i}")
        if choice is None:
            passed = False
            continue
        idx = int(choice)
        answers[str(i)] = idx
        if not q["options"][idx]["passing"]:
            passed = False
    with conn(write=True) as conn_c:
        conn_c.execute(
            """UPDATE candidates SET quiz_passed=?, quiz_answers_json=?,
                                     status=? WHERE id=?""",
            (1 if passed else 0, json.dumps(answers, ensure_ascii=False),
             "invited" if passed else "quiz_failed", c["id"]))
    return RedirectResponse(f"/interview/{token}", status_code=303)


@app.post("/interview/{token}/consent")
def interview_consent(token: str):
    c = _get_candidate_by_token(token)
    if not c:
        raise HTTPException(404)
    with conn(write=True) as conn_c:
        conn_c.execute(
            "UPDATE candidates SET consent_at = datetime('now','localtime'), status='in_progress' WHERE id=?",
            (c["id"],))
    return RedirectResponse(f"/interview/{token}/session", status_code=303)


@app.get("/interview/{token}/session", response_class=HTMLResponse)
def interview_session(request: Request, token: str):
    c = _get_candidate_by_token(token)
    if not c or not c["consent_at"]:
        raise HTTPException(404)
    if c["status"] == "completed":
        return HTMLResponse("<h1>Интервью уже пройдено</h1><p>Спасибо, мы уже получили ваши ответы.</p>")
    questions = _candidate_questions(c)
    brief = json.loads(c["brief_json"] or "{}")
    fmt = brief.get("format") or {}
    if not questions:
        return HTMLResponse(
            "<h1>Интервью пока не готово</h1><p>Работодатель ещё не составил вопросы. "
            "Мы напишем вам, когда всё будет готово.</p>")
    return templates.TemplateResponse(request, "interview_session.html", {
        "token": token, "questions": questions, "max_sec": fmt.get("max_answer_sec", 90), "v": c,
    })


@app.get("/interview/{token}/tts/{index}")
def interview_tts(token: str, index: int):
    c = _get_candidate_by_token(token)
    if not c:
        raise HTTPException(404)
    questions = json.loads(c["questions_json"] or "[]")
    if index >= len(questions):
        raise HTTPException(404)
    audio = interview_mod.synthesize(questions[index]["title"])
    if not audio:
        raise HTTPException(204)
    from fastapi.responses import Response
    return Response(content=audio, media_type=interview_mod.TTS_MEDIA_TYPE)


@app.post("/interview/{token}/answer/{index}")
async def interview_answer(token: str, index: int, request: Request):
    c = _get_candidate_by_token(token)
    if not c or not c["consent_at"]:
        raise HTTPException(404)
    form = await request.form()
    audio = form.get("audio")
    question_text = form.get("question_text", "")
    try:
        duration_sec = float(form.get("duration_sec") or 0)
    except ValueError:
        duration_sec = 0.0
    if not audio:
        raise HTTPException(400, "Аудио не получено")
    data = await audio.read()
    path = interview_mod.answer_path(c["id"], index)
    path.write_bytes(data)

    # Расшифровка — лучшее из возможного: если Deepgram не настроен или упал,
    # ответ всё равно сохраняется с пустым transcript, кандидат не должен
    # увидеть ошибку из-за сбоя STT-провайдера.
    transcript = ""
    if transcribe_mod.stt_available():
        try:
            transcript = transcribe_mod.transcribe(data)
        except Exception:
            transcript = ""

    questions = json.loads(c["questions_json"] or "[]")
    brief = json.loads(c["brief_json"] or "{}")
    fmt = brief.get("format", {"question_count": 10})
    total = min(len(questions), fmt.get("question_count", len(questions)))
    completed = index + 1 >= total
    with conn(write=True) as conn_c:
        conn_c.execute(
            """INSERT INTO interview_answers
                 (candidate_id, question_index, question_text, audio_path, transcript, duration_sec)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(candidate_id, question_index) DO UPDATE SET
                 audio_path=excluded.audio_path, transcript=excluded.transcript,
                 duration_sec=excluded.duration_sec""",
            (c["id"], index, question_text, str(path), transcript, duration_sec))
        if completed:
            conn_c.execute("UPDATE candidates SET status='completed' WHERE id=?", (c["id"],))

    if completed:
        # Скоринг запускаем только если оценки ещё нет — иначе повторная
        # отправка последнего ответа (сетевой ретрай браузера, лишний клик)
        # оплачивала бы LLM-вызов заново на каждый повтор. Пересчёт — только
        # через явную кнопку «Пересчитать оценку» в кабинете (см. /rescore).
        with conn() as conn_c:
            already_scored = conn_c.execute(
                "SELECT 1 FROM evaluations WHERE candidate_id=?", (c["id"],)).fetchone()
        if not already_scored:
            # Скоринг — тоже лучшее из возможного: если ANTHROPIC_API_KEY не
            # настроен или модель упала, интервью всё равно засчитано
            # завершённым, оценку можно будет пересчитать позже вручную.
            try:
                evaluate_mod.evaluate_candidate(c["id"])
            except Exception:
                pass

    return {"ok": True}


@app.post("/app/vacancy/{vacancy_id}/generate", response_class=HTMLResponse)
def vacancy_generate(request: Request, vacancy_id: int, user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    brief = json.loads(v["brief_json"] or "{}")
    try:
        result = vacancy_mod.generate_description_and_questions(brief)
    except (vacancy_mod.NotConfigured, vacancy_mod.GenerationError) as e:
        ctx = {"user": user, "v": v, "step": 2, "gen_error": str(e)}
        ctx.update(_wizard_context(v))
        return templates.TemplateResponse(request, "vacancy_wizard.html", ctx)
    with conn(write=True) as c:
        c.execute("UPDATE vacancies SET description=?, questions_json=? WHERE id=?",
                  (result["description"], json.dumps(result["questions"], ensure_ascii=False), vacancy_id))
    return RedirectResponse(f"/app/vacancy/{vacancy_id}?step=2", status_code=303)


@app.post("/app/vacancy/{vacancy_id}/manual", response_class=HTMLResponse)
async def vacancy_save_manual(request: Request, vacancy_id: int, user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    form = await request.form()
    lines = [l.strip() for l in (form.get("questions_text") or "").splitlines() if l.strip()]
    questions = [{"key": f"q{i+1}", "title": t} for i, t in enumerate(lines)]
    with conn(write=True) as c:
        c.execute("UPDATE vacancies SET description=?, questions_json=? WHERE id=?",
                  (form.get("description", ""), json.dumps(questions, ensure_ascii=False), vacancy_id))
    return RedirectResponse(f"/app/vacancy/{vacancy_id}?step=3", status_code=303)


@app.post("/app/vacancy/{vacancy_id}/description", response_class=HTMLResponse)
async def vacancy_save_description(request: Request, vacancy_id: int,
                                   user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    form = await request.form()
    questions = json.loads(v["questions_json"] or "[]")
    for q in questions:
        val = form.get(f"q_{q['key']}")
        if val:
            q["title"] = val
        exp = form.get(f"exp_{q['key']}")
        if exp is not None:
            q["expected_answer"] = exp
        block = form.get(f"block_{q['key']}")
        if block in [b["key"] for b in vacancy_mod.BLOCKS]:
            q["block"] = block
    with conn(write=True) as c:
        c.execute("UPDATE vacancies SET description=?, questions_json=? WHERE id=?",
                  (form.get("description", v["description"]),
                   json.dumps(questions, ensure_ascii=False), vacancy_id))
    return RedirectResponse(f"/app/vacancy/{vacancy_id}?step=3", status_code=303)


@app.post("/app/vacancy/{vacancy_id}/quiz", response_class=HTMLResponse)
async def vacancy_save_quiz(request: Request, vacancy_id: int, user: dict = Depends(require_user)):
    """Квиз-отсев: 2 варианта ответа на да/нет-вопрос, каждый помечен
    проходной/непроходной. Пустые вопросы (без текста) отбрасываются, чтобы
    у кандидата не всплывал квиз из пустых строк, если рекрутёр оставил поле."""
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    form = await request.form()
    questions = []
    for i in range(3):
        text = (form.get(f"quiz_q_{i}") or "").strip()
        if not text:
            continue
        yes_text = (form.get(f"quiz_yes_{i}") or "Да").strip() or "Да"
        no_text = (form.get(f"quiz_no_{i}") or "Нет").strip() or "Нет"
        questions.append({
            "text": text,
            "options": [
                {"text": yes_text, "passing": bool(form.get(f"quiz_yes_pass_{i}"))},
                {"text": no_text, "passing": bool(form.get(f"quiz_no_pass_{i}"))},
            ],
        })
    quiz = {
        "questions": questions,
        "fail_message": (form.get("fail_message") or "").strip() or
                        "К сожалению, по базовым требованиям вакансии вы не подходите.",
    }
    brief = json.loads(v["brief_json"] or "{}")
    brief["quiz"] = quiz
    with conn(write=True) as c:
        c.execute("UPDATE vacancies SET brief_json=? WHERE id=?",
                  (json.dumps(brief, ensure_ascii=False), vacancy_id))
    return RedirectResponse(f"/app/vacancy/{vacancy_id}?step=4", status_code=303)


@app.post("/app/vacancy/{vacancy_id}/format", response_class=HTMLResponse)
async def vacancy_save_format(request: Request, vacancy_id: int, user: dict = Depends(require_user),
                        question_count: int = Form(10), max_answer_sec: int = Form(90)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    form = await request.form()
    blocks = {b["key"]: bool(form.get(f"block_{b['key']}")) for b in vacancy_mod.BLOCKS}
    brief = json.loads(v["brief_json"] or "{}")
    brief["format"] = {"question_count": question_count, "max_answer_sec": max_answer_sec,
                       "blocks": blocks}
    with conn(write=True) as c:
        c.execute("UPDATE vacancies SET brief_json=? WHERE id=?",
                  (json.dumps(brief, ensure_ascii=False), vacancy_id))
    return RedirectResponse(f"/app/vacancy/{vacancy_id}?step=5", status_code=303)


@app.post("/app/vacancy/{vacancy_id}/publish", response_class=HTMLResponse)
def vacancy_publish(request: Request, vacancy_id: int, user: dict = Depends(require_user)):
    v = _get_vacancy(user["org_id"], vacancy_id)
    if not v:
        raise HTTPException(404)
    brief = json.loads(v["brief_json"] or "{}")
    checklist = vacancy_mod.build_default_checklist(brief)
    with conn(write=True) as c:
        cur = c.execute(
            "INSERT INTO checklist_versions (org_id, version, data_json) VALUES (?,?,?)",
            (user["org_id"], checklist["version"], json.dumps(checklist, ensure_ascii=False)))
        c.execute("UPDATE vacancies SET status='published', checklist_version_id=? WHERE id=?",
                  (cur.lastrowid, vacancy_id))
    return RedirectResponse("/app", status_code=303)
