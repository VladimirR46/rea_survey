"""Опрос предпочтений врачей в отношении медицинских ИИ-решений.
РЭУ им. Г.В. Плеханова.

Поток: согласие -> анкета -> инструкция -> задания выбора -> благодарность.
Состояние респондента хранится в БД (stage и step), в куке только UUID.
"""

import csv
import hashlib
import hmac
import io
import json
import os
import random
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

from flask import (Flask, Response, abort, flash, redirect, render_template,
                   request, session, url_for)

import admin

from db import DB_PATH, get_db, init_db
from design.generator import generate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)


# ─────────────────────────────  конфигурация  ─────────────────────────────

# Ключ подписи кук сессий, задаётся в docker-compose.yml
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-not-for-production")

# Кука должна пережить закрытие вкладки: телефон выгружает вкладки из памяти,
# и без этого респондент теряет прогресс и начинает опрос заново.
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=int(os.environ.get("SESSION_DAYS", "14"))),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SEND_FILE_MAX_AGE_DEFAULT=0,
    TEMPLATES_AUTO_RELOAD=True,
)

# Правите текст согласия — увеличивайте версию, чтобы знать,
# какую редакцию читал каждый респондент.
CONSENT_VERSION = "v1"

with open(os.path.join(BASE_DIR, "design/questions.json"), encoding="utf-8") as f:
    _ALL_QUESTIONS = json.load(f)["questions"]

# Анкета до заданий и вопросы после них ("after_tasks": true в questions.json)
QUESTIONS = [q for q in _ALL_QUESTIONS if not q.get("after_tasks")]
POST_QUESTIONS = [q for q in _ALL_QUESTIONS if q.get("after_tasks")]

with open(os.path.join(BASE_DIR, "design/attributes.json"), encoding="utf-8") as f:
    ATTRIBUTES = json.load(f)["attributes"]

# Свободный ввод («другая специальность») хранится отдельной строкой
# survey_answer с кодом «<вопрос>_other». Так основной ответ остаётся
# категориальным и пригодным для подсчётов, а текст лежит рядом.
OTHER_SUFFIX = "_other"
OTHER_MAX_LEN = 100

# 'shared' — один набор заданий на всех, 'individual' — свой каждому
DESIGN_MODE = os.environ.get("DESIGN_MODE", "individual")
N_TASKS = int(os.environ.get("N_TASKS", "10"))
DESIGN_SEED = int(os.environ.get("DESIGN_SEED", "20260901"))
# Сколько уже показанных ситуаций повторить в конце с переставленными
# колонками — проверка устойчивости ответов. Добавляются сверх N_TASKS.
N_REPEATS = int(os.environ.get("N_REPEATS", "2"))

# Ключ для панели исследователя /results. Пустой — панель выключена.
RESULTS_KEY = os.environ.get("RESULTS_KEY", "")
# Сколько часов действует вход в панель
ADMIN_HOURS = 12

# Пара для экрана-примера перед заданиями. Коды уровней из attributes.json.
# Сюда, а не в attributes.json: правка того файла создала бы новый design_id.
EXAMPLE_PAIR = (
    {"function": "support", "time_saving": "t10",
     "explainability": "brief", "training_time": "h8"},
    {"function": "draft", "time_saving": "t30",
     "explainability": "brief", "training_time": "h8"},
)


# ─────────────────────────────  утилиты  ─────────────────────────────

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def is_mobile(user_agent):
    """Полный user-agent не сохраняем — он слишком уникален
    и по сути является отпечатком устройства."""
    ua = (user_agent or "").lower()
    return int(any(k in ua for k in ("mobile", "android", "iphone", "ipad")))


def current_respondent():
    rid = session.get("rid")
    if not rid:
        return None
    return get_db().execute(
        "SELECT * FROM respondent WHERE id = ?", (rid,)
    ).fetchone()


def _set_step(rid, step, stage=None):
    db = get_db()
    if stage:
        db.execute("UPDATE respondent SET step = ?, stage = ? WHERE id = ?",
                   (step, stage, rid))
    else:
        db.execute("UPDATE respondent SET step = ? WHERE id = ?", (step, rid))
    db.commit()


# ─────────────────────────────  дизайн заданий  ─────────────────────────────

def ensure_design():
    """Находит или создаёт строку design под текущие настройки.

    Вызывается при импорте, до появления контекста Flask, поэтому работает
    с отдельным соединением. Воркеров может быть несколько и стартуют они
    одновременно, поэтому вставка идёт через ON CONFLICT: победит первый,
    остальные прочитают уже существующую строку."""
    raw = json.dumps(ATTRIBUTES, ensure_ascii=False, sort_keys=True)
    attrs_hash = hashlib.sha256(raw.encode()).hexdigest()[:16]

    # Снимок характеристик кладём внутрь дизайна: коды уровней в таблице task
    # останутся расшифровываемыми даже после правок attributes.json
    spec = {"attributes": ATTRIBUTES}
    if DESIGN_MODE == "shared":
        spec["tasks"] = generate(ATTRIBUTES, DESIGN_SEED, N_TASKS)

    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            """INSERT INTO design (mode, seed, attributes_hash, spec_json, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (mode, seed, attributes_hash) DO NOTHING""",
            (DESIGN_MODE, DESIGN_SEED, attrs_hash,
             json.dumps(spec, ensure_ascii=False), now()),
        )
        conn.commit()
        row = conn.execute(
            """SELECT id, spec_json FROM design
               WHERE mode = ? AND seed = ? AND attributes_hash = ?""",
            (DESIGN_MODE, DESIGN_SEED, attrs_hash),
        ).fetchone()
        return row["id"], json.loads(row["spec_json"])
    finally:
        conn.close()


def seed_for(rid):
    """Личный seed, выведенный из UUID: зная ID, набор всегда можно
    воспроизвести."""
    return int(hashlib.sha256(rid.encode()).hexdigest()[:8], 16)


def materialize_tasks(rid):
    """Записывает все задания респондента в таблицу task.

    Генерация происходит здесь один раз, а не при показе каждой страницы.
    Иначе обновление страницы меняло бы пару, и мы бы не знали,
    что человек видел в момент выбора."""
    db = get_db()

    exists = db.execute(
        "SELECT 1 FROM task WHERE respondent_id = ? LIMIT 1", (rid,)
    ).fetchone()
    if exists:
        return

    seed = seed_for(rid)
    rng = random.Random(seed)

    if DESIGN_MODE == "shared":
        pairs = list(DESIGN_SPEC["tasks"])
    else:
        pairs = generate(DESIGN_SPEC["attributes"], seed, N_TASKS)

    # Порядок заданий индивидуален даже в общем режиме: иначе эффект
    # усталости ляжет на одни и те же пары у всех респондентов
    rng.shuffle(pairs)

    def insert(i, pair, swapped, repeat_of=None):
        db.execute(
            """INSERT INTO task
                   (respondent_id, idx, profile_a_json, profile_b_json,
                    swapped, repeat_of)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (rid, i,
             json.dumps(pair["A"], ensure_ascii=False),
             json.dumps(pair["B"], ensure_ascii=False),
             swapped, repeat_of),
        )

    swaps = [rng.randint(0, 1) for _ in pairs]   # какой профиль окажется слева
    for i, pair in enumerate(pairs):
        insert(i, pair, swaps[i])

    # Повторы: те же пары, но колонки переставлены местами. Последнюю
    # ситуацию не берём, чтобы повтор не шёл сразу за оригиналом.
    n = len(pairs)
    pool = list(range(n - 1))
    for j, orig in enumerate(rng.sample(pool, min(N_REPEATS, len(pool)))):
        insert(n + j, pairs[orig], 1 - swaps[orig], repeat_of=orig)

    db.execute("UPDATE respondent SET design_id = ?, seed = ? WHERE id = ?",
               (DESIGN_ID, seed, rid))
    db.commit()


def build_rows(profile_left, profile_right):
    """Строки таблицы сравнения: название характеристики и два её значения.

    Расшифровка берётся из снимка дизайна, а не из текущего attributes.json,
    иначе старые задания перестанут читаться после правки файла."""
    rows = []
    for attr in DESIGN_SPEC["attributes"]:
        code = attr["code"]
        rows.append({
            "name": attr["name"],
            "left": LEVELS.get((code, profile_left[code]), {"label": profile_left[code]}),
            "right": LEVELS.get((code, profile_right[code]), {"label": profile_right[code]}),
        })
    return rows


# ─────────────────────────────  логика анкеты  ─────────────────────────────

def get_answers(rid):
    rows = get_db().execute(
        "SELECT question_code, value FROM survey_answer WHERE respondent_id = ?",
        (rid,),
    ).fetchall()
    return {r["question_code"]: r["value"] for r in rows}


def is_skipped(question, answers):
    cond = question.get("skip_if")
    if not cond:
        return False
    return answers.get(cond["question"]) == cond["value"]


def next_visible(idx, answers):
    """Индекс ближайшего показываемого вопроса начиная с idx.
    None — вопросы кончились."""
    while idx < len(QUESTIONS):
        if not is_skipped(QUESTIONS[idx], answers):
            return idx
        idx += 1
    return None


def prev_visible(idx, answers):
    """То же назад. None — это был первый вопрос."""
    idx -= 1
    while idx >= 0:
        if not is_skipped(QUESTIONS[idx], answers):
            return idx
        idx -= 1
    return None


def other_option(question):
    """Вариант этого вопроса, требующий текстового ответа, или None."""
    for opt in question.get("options", ()):
        if opt.get("other"):
            return opt
    return None


def parse_number_answer(question, raw):
    """Проверяет целый числовой ответ в заданных границах.
    Возвращает (str_value, None) или (None, error_message)."""
    text = (raw or "").strip()
    q_min = question.get("min")
    q_max = question.get("max")
    if not (text.isascii() and text.isdigit()):
        return None, f"Укажите целое число от {q_min} до {q_max}"
    val = int(text)
    if (q_min is not None and val < q_min) or (q_max is not None and val > q_max):
        return None, f"Укажите число от {q_min} до {q_max}"
    return str(val), None


def clean_other_text(raw):
    """Приводит свободный ввод к виду, пригодному для анализа:
    схлопывает пробелы и обрезает по длине."""
    text = " ".join((raw or "").split())
    return text[:OTHER_MAX_LEN]


def prune_hidden_answers(rid):
    """Удаляет ответы на вопросы, ставшие ненужными.

    Человек мог вернуться назад и сменить ветвящий ответ: был
    «практикующий врач» — стал «руководитель», и вопрос про формат помощи
    больше не задаётся. Без очистки в данных остаётся формат помощи
    у руководителя, которого о нём не спрашивали.

    Заодно убирает текст свободного ввода, если вопрос скрылся или
    человек передумал и выбрал обычный вариант.

    Цикл — на случай цепочки условий. Удаление может только открывать
    вопросы, но не скрывать, поэтому он всегда сходится."""
    db = get_db()
    while True:
        answers = get_answers(rid)
        drop = set()

        for q in QUESTIONS:
            code = q["code"]
            if code in answers and is_skipped(q, answers):
                drop.add(code)

            # текст имеет смысл, только пока выбран сам вариант «другое»
            other_code = code + OTHER_SUFFIX
            if other_code in answers:
                opt = other_option(q)
                if code in drop or opt is None or answers.get(code) != opt["value"]:
                    drop.add(other_code)

        if not drop:
            return answers

        db.executemany(
            "DELETE FROM survey_answer WHERE respondent_id = ? AND question_code = ?",
            [(rid, code) for code in sorted(drop)],
        )
        db.commit()


def finish_tasks(rid):
    """Задания пройдены: дальше заключительные вопросы, если они есть."""
    if POST_QUESTIONS:
        _set_step(rid, 0, stage="post")
        return redirect(url_for("post_question", idx=0))
    return finish_all(rid)


def finish_all(rid):
    """Завершение опроса: этап done и отметка времени."""
    db = get_db()
    db.execute("UPDATE respondent SET finished_at = ? WHERE id = ? "
               "AND finished_at IS NULL", (now(), rid))
    db.commit()
    _set_step(rid, 0, stage="done")
    return redirect(url_for("thanks"))


def redirect_to_stage(r):
    """Единственное место, которое решает, где респонденту сейчас место.

    Этап определяет доступный раздел: survey — только вопросы, tasks —
    только задания, done и withdrawn — только финальная страница. Любой
    маршрут не своего этапа возвращает человека сюда, а не обрабатывает
    запрос: иначе шаг одного раздела трактуется как шаг другого."""
    stage = r["stage"]
    if stage == "survey":
        return redirect(url_for("survey", idx=r["step"]))
    if stage == "intro":
        # в инструкции два экрана: step 0 — текст, step 1 — пример таблицы
        if r["step"] == 1:
            return redirect(url_for("tasks_example"))
        return redirect(url_for("tasks_intro"))
    if stage == "tasks":
        return redirect(url_for("task", idx=r["step"]))
    if stage == "post":
        return redirect(url_for("post_question", idx=r["step"]))
    return redirect(url_for("thanks"))


def finish_survey(rid):
    """Переход от анкеты к инструкции перед заданиями. Один и тот же переход
    нужен и после последнего ответа, и когда шаг почему-то оказался
    за пределами анкеты."""
    materialize_tasks(rid)
    _set_step(rid, 0, stage="intro")
    return redirect(url_for("tasks_intro"))


def plural_ru(n, one, few, many):
    """Согласование существительного с числом: 1 ситуация, 3 ситуации,
    10 ситуаций."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def progress(idx, answers):
    """Позиция и общее число вопросов с учётом пропусков. Число может
    измениться после ответа на первый вопрос — это нормально.

    Считаем через сравнение, а не через index(): вопрос мог стать
    пропускаемым, и тогда его нет в списке видимых."""
    visible = [i for i, q in enumerate(QUESTIONS) if not is_skipped(q, answers)]
    pos = sum(1 for i in visible if i <= idx) or 1
    return pos, len(visible)


def gaia6_mean(ans, codes):
    """Среднее по шкале GAIA-6, если даны ответы на все 6 вопросов; иначе None."""
    if not codes:
        return None
    vals = []
    for c in codes:
        raw = ans.get(c)
        if raw is None:
            return None
        try:
            vals.append(int(raw))
        except ValueError:
            return None
    return round(sum(vals) / len(vals), 2)


def export_csv():
    """Все данные одной таблицей: строка на ситуацию выбора.

    Ответы анкеты повторяются в каждой строке респондента. Кто не дошёл
    до заданий, попадает одной строкой с пустыми полями заданий.
    Значения — коды из json (support, t30, ...), а не подписи."""
    db = get_db()

    all_q = QUESTIONS + POST_QUESTIONS
    gaia_codes = [q["code"] for q in all_q if q.get("scale_group") == "gaia6"]

    q_cols = []
    for q in all_q:
        q_cols.append(q["code"])
        if other_option(q):
            q_cols.append(q["code"] + OTHER_SUFFIX)
        if gaia_codes and q["code"] == gaia_codes[-1]:
            q_cols.append("gaia6_mean")

    answers = {}
    for a in db.execute("SELECT respondent_id, question_code, value FROM survey_answer"):
        answers.setdefault(a["respondent_id"], {})[a["question_code"]] = a["value"]

    rows = db.execute(
        """SELECT r.id, r.stage, r.created_at, r.consent_at, r.consent_version,
                  r.finished_at, r.is_mobile, r.design_id,
                  t.idx, t.profile_a_json, t.profile_b_json, t.swapped,
                  t.repeat_of, t.choice, t.shown_at, t.answered_at, t.dwell_ms
           FROM respondent r LEFT JOIN task t ON t.respondent_id = r.id
           ORDER BY r.created_at, r.id, t.idx"""
    ).fetchall()

    # характеристики: текущие плюс те, что встретились в старых дизайнах
    attr_codes = [a["code"] for a in DESIGN_SPEC["attributes"]]
    parsed = []
    for r in rows:
        pa = json.loads(r["profile_a_json"]) if r["profile_a_json"] else {}
        pb = json.loads(r["profile_b_json"]) if r["profile_b_json"] else {}
        attr_codes += [c for c in list(pa) + list(pb) if c not in attr_codes]
        parsed.append((r, pa, pb))

    choice_of = {(r["id"], r["idx"]): r["choice"] for r in rows if r["idx"] is not None}

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(
        ["respondent_id", "stage", "created_at", "consent_at", "consent_version",
         "finished_at", "is_mobile", "design_id"]
        + q_cols
        + ["task", "repeat_of_task", "repeat_consistent"]
        + ["A_" + c for c in attr_codes] + ["B_" + c for c in attr_codes]
        + ["left", "choice", "choice_position", "shown_at", "answered_at", "dwell_ms"]
    )

    for r, pa, pb in parsed:
        ans = answers.get(r["id"], {})
        mean = gaia6_mean(ans, gaia_codes)
        base = [r["id"], r["stage"], r["created_at"], r["consent_at"],
                r["consent_version"], r["finished_at"], r["is_mobile"],
                r["design_id"]] + [
                    ("" if mean is None else mean) if c == "gaia6_mean" else ans.get(c, "")
                    for c in q_cols
                ]

        if r["idx"] is None:
            w.writerow(base)
            continue

        choice = r["choice"]
        left = "B" if r["swapped"] else "A"
        # 1 / 2 — номер колонки на экране, как видел респондент
        if choice in ("A", "B"):
            position = 1 if choice == left else 2
        else:
            position = choice or ""

        consistent = ""
        if r["repeat_of"] is not None:
            orig = choice_of.get((r["id"], r["repeat_of"]))
            if choice and orig:
                consistent = int(choice == orig)

        w.writerow(
            base
            + [r["idx"] + 1,
               "" if r["repeat_of"] is None else r["repeat_of"] + 1,
               consistent]
            + [pa.get(c, "") for c in attr_codes] + [pb.get(c, "") for c in attr_codes]
            + [left, choice or "", position, r["shown_at"] or "",
               r["answered_at"] or "", r["dwell_ms"] if r["dwell_ms"] is not None else ""]
        )

    # BOM — чтобы Excel правильно открыл кириллицу
    return "\ufeff" + out.getvalue()


# ─────────────────────────────  инициализация  ─────────────────────────────

init_db(app)
DESIGN_ID, DESIGN_SPEC = ensure_design()

# Плоский справочник уровней: (код характеристики, значение) -> описание уровня.
# Собирается один раз, чтобы не перебирать список на каждой ячейке таблицы.
LEVELS = {
    (attr["code"], lvl["value"]): lvl
    for attr in DESIGN_SPEC["attributes"]
    for lvl in attr["levels"]
}


@app.context_processor
def template_globals():
    """Ограничение длины свободного ввода задаётся в одном месте
    и попадает в атрибут maxlength."""
    return {"other_max": OTHER_MAX_LEN, "plural_ru": plural_ru}


# ─────────────────────────────  маршруты  ─────────────────────────────

@app.get("/")
def index():
    """Начатое прохождение продолжается с того места, где человек его бросил."""
    r = current_respondent()
    if r is not None:
        return redirect_to_stage(r)
    return render_template("welcome.html")


@app.post("/start")
def start():
    """Согласие получено: создаём респондента и фиксируем факт согласия."""
    # повторная отправка формы не должна создавать второго респондента
    r = current_respondent()
    if r is not None:
        return redirect_to_stage(r)

    rid = str(uuid.uuid4())
    db = get_db()

    db.execute(
        """INSERT INTO respondent
               (id, stage, step, created_at, consent_at, consent_version, is_mobile)
           VALUES (?, 'survey', 0, ?, ?, ?, ?)""",
        (rid, now(), now(), CONSENT_VERSION,
         is_mobile(request.headers.get("User-Agent"))),
    )
    db.commit()

    session["rid"] = rid
    session.permanent = True

    return redirect(url_for("survey", idx=0))


@app.get("/survey/<int:idx>")
def survey(idx):
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))

    if r["stage"] != "survey":
        return redirect_to_stage(r)

    # Промотать вперёд по URL нельзя: сверяем с сохранённым шагом
    if idx != r["step"]:
        return redirect(url_for("survey", idx=r["step"]))

    answers = get_answers(r["id"])

    # Вопрос мог стать пропускаемым — перескакиваем на следующий видимый.
    # None значит, что вопросы кончились. Сравнивать idx с len(QUESTIONS)
    # здесь нельзя: редирект на тот же самый idx уходил в цикл.
    target = next_visible(idx, answers)
    if target is None:
        return finish_survey(r["id"])
    if target != idx:
        _set_step(r["id"], target)
        return redirect(url_for("survey", idx=target))

    pos, total = progress(idx, answers)
    return render_template(
        "question.html",
        question=QUESTIONS[idx],
        idx=idx,
        pos=pos,
        total=total,
        selected=answers.get(QUESTIONS[idx]["code"]),
        other_value=answers.get(QUESTIONS[idx]["code"] + OTHER_SUFFIX),
        has_prev=prev_visible(idx, answers) is not None,
    )


@app.post("/survey/<int:idx>")
def survey_submit(idx):
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))

    if r["stage"] != "survey":
        return redirect_to_stage(r)

    # Форма из устаревшей вкладки или прямой запрос мимо текущего шага.
    # Ответ не принимаем и возвращаем человека туда, где он на самом деле.
    if idx != r["step"] or idx >= len(QUESTIONS):
        return redirect(url_for("survey", idx=r["step"]))

    question = QUESTIONS[idx]
    db = get_db()

    # Кнопка «назад» — просто перемещаемся, ничего не записывая
    if request.form.get("action") == "back":
        target = prev_visible(idx, get_answers(r["id"]))
        if target is not None:
            _set_step(r["id"], target)
            return redirect(url_for("survey", idx=target))
        return redirect(url_for("survey", idx=idx))

    value = request.form.get("value")
    other_text = clean_other_text(request.form.get("other_text"))

    def invalid(message, keep_selected=None):
        """Показать вопрос заново с сообщением, не потеряв введённое."""
        answers = get_answers(r["id"])
        pos, total = progress(idx, answers)
        return render_template(
            "question.html", question=question, idx=idx, pos=pos, total=total,
            selected=keep_selected, other_value=other_text,
            has_prev=prev_visible(idx, answers) is not None,
            error=message,
        ), 400

    # Проверка на сервере обязательна: атрибут required обходится
    # отключением JS или прямым POST-запросом
    valid = {o["value"] for o in question["options"]}
    if value not in valid:
        return invalid("Выберите один из вариантов")

    chosen = next(o for o in question["options"] if o["value"] == value)
    wants_text = bool(chosen.get("other"))
    if wants_text and not other_text:
        return invalid("Укажите вашу специальность", keep_selected=value)

    db.execute(
        """INSERT OR REPLACE INTO survey_answer
               (respondent_id, question_code, value, answered_at)
           VALUES (?, ?, ?, ?)""",
        (r["id"], question["code"], value, now()),
    )
    other_code = question["code"] + OTHER_SUFFIX
    if wants_text:
        db.execute(
            """INSERT OR REPLACE INTO survey_answer
                   (respondent_id, question_code, value, answered_at)
               VALUES (?, ?, ?, ?)""",
            (r["id"], other_code, other_text, now()),
        )
    else:
        # человек мог сначала выбрать «другое», а потом передумать
        db.execute(
            "DELETE FROM survey_answer WHERE respondent_id = ? AND question_code = ?",
            (r["id"], other_code),
        )
    db.commit()

    # Ответ мог включить пропуск — убираем осиротевшие ответы
    # и пересчитываем на свежих данных
    answers = prune_hidden_answers(r["id"])
    target = next_visible(idx + 1, answers)
    if target is None:
        return finish_survey(r["id"])

    _set_step(r["id"], target)
    return redirect(url_for("survey", idx=target))


@app.route("/tasks/intro", methods=["GET", "POST"])
def tasks_intro():
    """Инструкция перед заданиями выбора. Вынесена на отдельную страницу,
    чтобы не повторять её над каждой таблицей сравнения."""
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))
    if r["stage"] != "intro" or r["step"] != 0:
        return redirect_to_stage(r)

    if request.method == "POST":
        # Назад — к последнему показанному вопросу анкеты
        if request.form.get("action") == "back":
            target = prev_visible(len(QUESTIONS), get_answers(r["id"]))
            if target is not None:
                _set_step(r["id"], target, stage="survey")
                return redirect(url_for("survey", idx=target))
            return redirect(url_for("tasks_intro"))

        _set_step(r["id"], 1)
        return redirect(url_for("tasks_example"))

    total = get_db().execute(
        "SELECT COUNT(*) c FROM task WHERE respondent_id = ?", (r["id"],)
    ).fetchone()["c"]
    return render_template("task_intro.html", total=total,
                           attributes=DESIGN_SPEC["attributes"])


def example_rows():
    """Строки таблицы-примера. Если кода нет в текущих характеристиках,
    берётся первый уровень, чтобы пример не ломался после правок json."""
    left, right = ({}, {})
    for attr in DESIGN_SPEC["attributes"]:
        codes = [l["value"] for l in attr["levels"]]
        for src, dst in zip(EXAMPLE_PAIR, (left, right)):
            value = src.get(attr["code"])
            dst[attr["code"]] = value if value in codes else codes[0]
    return build_rows(left, right)


@app.route("/tasks/example", methods=["GET", "POST"])
def tasks_example():
    """Пример таблицы: где какие характеристики. Второй экран инструкции."""
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))
    if r["stage"] != "intro" or r["step"] != 1:
        return redirect_to_stage(r)

    if request.method == "POST":
        if request.form.get("action") == "back":
            _set_step(r["id"], 0)
            return redirect(url_for("tasks_intro"))
        # step обнуляется: теперь это номер задания
        _set_step(r["id"], 0, stage="tasks")
        return redirect(url_for("task", idx=0))

    return render_template("task_example.html", rows=example_rows())


@app.get("/tasks")
def tasks_entry():
    """Вход в блок заданий — перенаправляет на текущее."""
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))
    return redirect_to_stage(r)


@app.get("/task/<int:idx>")
def task(idx):
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))

    if r["stage"] != "tasks":
        return redirect_to_stage(r)

    if idx != r["step"]:
        return redirect(url_for("task", idx=r["step"]))

    db = get_db()
    row = db.execute(
        "SELECT * FROM task WHERE respondent_id = ? AND idx = ?", (r["id"], idx)
    ).fetchone()

    # Заданий больше нет: доводим состояние до конца, а не показываем
    # благодарность человеку, который так и остался на этапе tasks
    if row is None:
        return finish_tasks(r["id"])

    # Время только первого показа: иначе обновление страницы обнулило бы отсчёт
    if row["shown_at"] is None:
        db.execute("UPDATE task SET shown_at = ? WHERE id = ?", (now(), row["id"]))
        db.commit()

    profile_a = json.loads(row["profile_a_json"])
    profile_b = json.loads(row["profile_b_json"])
    left, right = ((profile_b, profile_a) if row["swapped"]
                   else (profile_a, profile_b))

    total = db.execute(
        "SELECT COUNT(*) c FROM task WHERE respondent_id = ?", (r["id"],)
    ).fetchone()["c"]

    return render_template(
        "task.html",
        rows=build_rows(left, right),
        idx=idx, pos=idx + 1, total=total, selected=None,
    )


@app.post("/task/<int:idx>")
def task_submit(idx):
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))

    if r["stage"] != "tasks":
        return redirect_to_stage(r)

    if idx != r["step"]:
        return redirect(url_for("task", idx=r["step"]))

    db = get_db()
    row = db.execute(
        "SELECT * FROM task WHERE respondent_id = ? AND idx = ?", (r["id"], idx)
    ).fetchone()
    if row is None:
        return finish_tasks(r["id"])

    total = db.execute(
        "SELECT COUNT(*) c FROM task WHERE respondent_id = ?", (r["id"],)
    ).fetchone()["c"]

    side = request.form.get("choice")   # 'left' | 'right' | 'none'
    if side not in ("left", "right", "none"):
        profile_a = json.loads(row["profile_a_json"])
        profile_b = json.loads(row["profile_b_json"])
        left, right = ((profile_b, profile_a) if row["swapped"]
                       else (profile_a, profile_b))
        return render_template(
            "task.html", rows=build_rows(left, right),
            idx=idx, pos=idx + 1, total=total, selected=None,
            error="Выберите один из вариантов",
        ), 400

    # Форма присылает сторону экрана, в БД пишем логический профиль:
    # при swapped=1 левая колонка — это профиль B
    if side == "none":
        choice = "none"
    elif row["swapped"]:
        choice = "B" if side == "left" else "A"
    else:
        choice = "A" if side == "left" else "B"

    # Время из браузера считает только активные секунды: если вкладка
    # ушла в фон, отсчёт останавливается
    try:
        dwell = int(request.form.get("dwell_ms", "0"))
        dwell = dwell if 0 < dwell < 3_600_000 else None
    except ValueError:
        dwell = None

    db.execute(
        "UPDATE task SET choice = ?, answered_at = ?, dwell_ms = ? WHERE id = ?",
        (choice, now(), dwell, row["id"]),
    )
    db.commit()

    if idx + 1 >= total:
        return finish_tasks(r["id"])

    _set_step(r["id"], idx + 1)
    return redirect(url_for("task", idx=idx + 1))


@app.route("/post/<int:idx>", methods=["GET", "POST"])
def post_question(idx):
    """Заключительные вопросы после заданий. Без ветвления и без «Другое»,
    поэтому обработка проще, чем у анкеты. Назад в задания не пускаем:
    выбор там уже сделан."""
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))
    if r["stage"] != "post":
        return redirect_to_stage(r)
    if idx != r["step"]:
        return redirect(url_for("post_question", idx=r["step"]))
    if idx >= len(POST_QUESTIONS):
        return finish_all(r["id"])

    question = POST_QUESTIONS[idx]

    def page(selected=None, error=None, status=200):
        return render_template(
            "question.html", question=question, idx=idx,
            pos=idx + 1, total=len(POST_QUESTIONS),
            progress_label="Заключительные вопросы",
            selected=selected, other_value=None, has_prev=idx > 0,
            action=url_for("post_question", idx=idx), error=error,
        ), status

    if request.method == "GET":
        return page(selected=get_answers(r["id"]).get(question["code"]))

    if request.form.get("action") == "back":
        target = max(idx - 1, 0)
        _set_step(r["id"], target)
        return redirect(url_for("post_question", idx=target))

    if question.get("type") == "number":
        raw = request.form.get("value", "")
        value, err = parse_number_answer(question, raw)
        if err:
            return page(selected=raw.strip(), error=err, status=400)
    else:
        value = request.form.get("value")
        if value not in {o["value"] for o in question["options"]}:
            return page(error="Выберите один из вариантов", status=400)

    db = get_db()
    db.execute(
        """INSERT OR REPLACE INTO survey_answer
               (respondent_id, question_code, value, answered_at)
           VALUES (?, ?, ?, ?)""",
        (r["id"], question["code"], value, now()),
    )
    db.commit()

    if idx + 1 >= len(POST_QUESTIONS):
        return finish_all(r["id"])
    _set_step(r["id"], idx + 1)
    return redirect(url_for("post_question", idx=idx + 1))


@app.get("/thanks")
def thanks():
    """Финальная страница. Сессия очищается только здесь и только у того,
    кто действительно закончил: иначе случайный заход на этот адрес
    посреди опроса стирал куку и обнулял всё прохождение."""
    r = current_respondent()
    if r is None:
        return redirect(url_for("index"))
    if r["stage"] not in ("done", "withdrawn"):
        return redirect_to_stage(r)

    withdrawn = r["stage"] == "withdrawn"
    # убираем только респондента: вход в панель исследователя остаётся
    session.pop("rid", None)
    return render_template("thanks.html", withdrawn=withdrawn)


# ─────────────────────────────  панель исследователя  ─────────────────────────────

def is_admin():
    return session.get("admin_until", 0) > time.time()


def admin_only():
    """None — можно продолжать; иначе ответ, который нужно вернуть."""
    if not RESULTS_KEY:
        abort(404)
    if not is_admin():
        return redirect(url_for("results"))
    return None


@app.get("/results")
def results():
    """Вход по ключу, после входа — сводка, выгрузка и управление данными."""
    if not RESULTS_KEY:
        abort(404)
    if not is_admin():
        return render_template("admin_login.html")
    stats = admin.compute(get_db(), QUESTIONS + POST_QUESTIONS, DESIGN_SPEC["attributes"])
    return render_template("admin.html", s=stats)


@app.post("/results/login")
def results_login():
    """Ключ передаётся в теле POST, а не в адресе, чтобы не оседать в логах."""
    if not RESULTS_KEY:
        abort(404)
    key = request.form.get("key", "")
    if not hmac.compare_digest(key.encode(), RESULTS_KEY.encode()):
        time.sleep(1)   # замедляет перебор
        return render_template("admin_login.html", error="Неверный ключ"), 403
    session["admin_until"] = time.time() + ADMIN_HOURS * 3600
    session.permanent = True
    return redirect(url_for("results"))


@app.post("/results/logout")
def results_logout():
    session.pop("admin_until", None)
    return redirect(url_for("results"))


@app.get("/results/csv")
def results_csv():
    denied = admin_only()
    if denied:
        return denied
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    return Response(
        export_csv(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="survey_results_{stamp}.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/results/delete")
def results_delete():
    denied = admin_only()
    if denied:
        return denied
    rid = (request.form.get("rid") or "").strip()
    if admin.delete_respondent(get_db(), rid):
        flash(f"Респондент {rid[:8]} удалён", "ok")
    else:
        flash("Такого респондента нет", "error")
    return redirect(url_for("results") + "#respondents")


@app.post("/results/clear")
def results_clear():
    denied = admin_only()
    if denied:
        return denied
    if (request.form.get("confirm") or "").strip().upper() != "УДАЛИТЬ":
        flash("База не очищена: нужно ввести слово УДАЛИТЬ", "error")
        return redirect(url_for("results") + "#danger")
    name = admin.clear_all(get_db(), DB_PATH)
    flash(f"База очищена. Резервная копия: data/backups/{name}", "ok")
    return redirect(url_for("results"))
