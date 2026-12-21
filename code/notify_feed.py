"""Запись событий в колокольчик (лента app_notifications) — 27.07.2026.

Лента читается /api/notifications (:8020, notifications_router) под uid из
get_uid: telegram id для TG-аккаунтов. Хуки же оперируют web-uid (web_users.id)
— здесь маппим: web id → telegram_id; уже-telegram id проходит как есть;
email-only web id → отрицательный (конвенция кошелька).

Виды событий (kind):
- data_stale        — данные кабинета давно не обновлялись (health-алерт)
- weekly_report     — появился новый недельный финотчёт WB
- balance_low       — баланс кошелька ниже порога
- security_login    — подтверждён вход с нового устройства (двухфазка)
- review_escalation — отзывы ждут ответа человека

Все записи best-effort: никакая ошибка ленты не должна ломать основной поток.
Дедуп: kind не чаще, чем раз в dedup_hours на юзера.
"""

import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
import urllib.request

logger = logging.getLogger("notify_feed")

try:
    from shared.paths import DB_PATH
except Exception:  # standalone-запуск вне сервисов
    DB_PATH = os.environ.get("WHYBUY_DB_PATH", "./data/tracker.db")

_STORE_ROOT = os.environ.get("WB_REPORT_STORE", "./data/wb_report_store")


def _feed_uid(uid) -> int:
    """web id → id-пространство ленты (telegram_id / as-is / -web_id)."""
    uid = int(uid)
    conn = sqlite3.connect(DB_PATH)
    try:
        r = conn.execute(
            "SELECT telegram_id FROM web_users WHERE id=?", (uid,)
        ).fetchone()
        if r and r[0]:
            return int(r[0])
        if r:  # web-аккаунт без TG (email-only) — конвенция кошелька
            return -uid
        return uid  # видимо, уже telegram id
    finally:
        conn.close()


def notify(uid, kind: str, title: str, body_html: str = "", link: str = "",
           dedup_hours: int = 0) -> int:
    try:
        fid = _feed_uid(uid)
        conn = sqlite3.connect(DB_PATH)
        try:
            if dedup_hours:
                r = conn.execute(
                    "SELECT 1 FROM app_notifications WHERE user_id=? AND kind=? "
                    "AND created_at > datetime('now', ?)",
                    (fid, kind, f"-{int(dedup_hours)} hours"),
                ).fetchone()
                if r:
                    return 0
            cur = conn.execute(
                "INSERT INTO app_notifications (user_id, kind, title, body_html, link) "
                "VALUES (?,?,?,?,?)",
                (fid, kind or "", title or "", body_html or "", link or ""),
            )
            conn.commit()
            nid = cur.lastrowid or 0
        finally:
            conn.close()
        # Дубль события в Bitrix24 селлера, если подключён вебхук. Best-effort.
        try:
            _bitrix_push(fid, title, body_html, kind)
        except Exception:
            pass
        return nid
    except Exception as e:
        logger.warning("notify_feed failed uid=%s kind=%s: %s", uid, kind, e)
        return 0


# ── Bitrix24: дубль событий во входящий вебхук портала селлера ─────────
# Юзер создаёт на своём портале «входящий вебхук» (права: «Задачи (task)» +
# «Живая лента (log)») и вставляет URL в настройках WhyBuy.
# Actionable-события (отзывы на разбор, данные встали, баланс) → ЗАДАЧА на
# создателя вебхука с дедлайном; информационные → пост в живую ленту.
# Нет права на задачи → тихий фолбэк в ленту.
_BITRIX_URL_RE = re.compile(r"^https://[a-z0-9.-]+/rest/\d+/[A-Za-z0-9]+/?$")

# kind → срок задачи в часах; отсутствие в словаре = событие идёт в ленту.
_TASK_KINDS = {"review_escalation": 24, "data_stale": 24, "balance_low": 48}


def _ensure_bitrix_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS bitrix_links ("
        " user_id INTEGER PRIMARY KEY,"
        " webhook_url TEXT NOT NULL,"
        " enabled INTEGER DEFAULT 1,"
        " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    # dest — адресаты постов ленты (JSON-список ID сотрудников Bitrix);
    # пусто = только создатель вебхука (приватно, НЕ вся компания).
    try:
        conn.execute("ALTER TABLE bitrix_links ADD COLUMN dest TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # колонка уже есть


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _bitrix_call(url_base: str, method: str, params: dict) -> dict:
    req = urllib.request.Request(
        url_base.rstrip("/") + "/" + method + ".json",
        data=urllib.parse.urlencode(params).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def _webhook_owner(url: str) -> int:
    """ID создателя вебхука из URL /rest/{id}/{token}/ — он же ответственный задач."""
    m = re.search(r"/rest/(\d+)/", url or "")
    return int(m.group(1)) if m else 1


def _bitrix_task(url_base: str, title: str, body: str, deadline_h: int) -> bool:
    deadline = time.strftime("%Y-%m-%dT%H:%M:%S+03:00",
                             time.localtime(time.time() + deadline_h * 3600))
    out = _bitrix_call(url_base, "tasks.task.add", {
        "fields[TITLE]": f"WhyBuy: {title}",
        "fields[DESCRIPTION]": body + "\n\n(задача создана автоматически WhyBuy)",
        "fields[RESPONSIBLE_ID]": _webhook_owner(url_base),
        "fields[DEADLINE]": deadline,
    })
    return bool(out.get("result"))


def _bitrix_feed(url_base: str, title: str, body: str, dest=None) -> bool:
    """Пост в живую ленту АДРЕСНО: dest = список ID сотрудников; пусто —
    только создатель вебхука. Всей компании (UA) не шлём никогда."""
    ids = list(dest or []) or [_webhook_owner(url_base)]
    params = {
        "POST_TITLE": f"WhyBuy: {title}",
        "POST_MESSAGE": body or title,
    }
    for i, u in enumerate(ids):
        params[f"DEST[{i}]"] = f"U{int(u)}"
    out = _bitrix_call(url_base, "log.blogpost.add", params)
    return bool(out.get("result"))


def _bitrix_push(fid: int, title: str, body_html: str, kind: str = "") -> bool:
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_bitrix_table(conn)
        row = conn.execute(
            "SELECT webhook_url, dest FROM bitrix_links WHERE user_id=? AND enabled=1",
            (int(fid),),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return False
    url, body = row[0], _strip_html(body_html) or title
    try:
        dest = json.loads(row[1] or "[]")
    except ValueError:
        dest = []
    ok = False
    if kind in _TASK_KINDS:
        try:
            ok = _bitrix_task(url, title, body, _TASK_KINDS[kind])
        except Exception as e:
            logger.info("bitrix task failed fid=%s (%s) — фолбэк в ленту", fid, e)
    if not ok:
        try:
            ok = _bitrix_feed(url, title, body, dest)
        except Exception as e:
            logger.warning("bitrix push failed fid=%s: %s", fid, e)
    return ok


def set_bitrix(uid, url: str, enabled: bool = True, dest: str = "") -> str:
    """Сохранить/выключить вебхук. dest — ID сотрудников через запятую
    (адресаты постов ленты; пусто = только создатель вебхука).
    Возвращает '' или код ошибки."""
    fid = _feed_uid(uid)
    url = (url or "").strip()
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_bitrix_table(conn)
        if not url:
            conn.execute("DELETE FROM bitrix_links WHERE user_id=?", (fid,))
            conn.commit()
            return ""
        if not _BITRIX_URL_RE.match(url):
            return "bad_url"
        try:
            dest_ids = [int(x) for x in re.split(r"[,\s]+", dest or "") if x.strip()]
        except ValueError:
            return "bad_dest"
        conn.execute(
            "INSERT INTO bitrix_links (user_id, webhook_url, enabled, dest) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET webhook_url=excluded.webhook_url, "
            "enabled=excluded.enabled, dest=excluded.dest",
            (fid, url, 1 if enabled else 0, json.dumps(dest_ids)),
        )
        conn.commit()
        return ""
    finally:
        conn.close()


def get_bitrix(uid) -> dict:
    fid = _feed_uid(uid)
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_bitrix_table(conn)
        row = conn.execute(
            "SELECT webhook_url, enabled, dest FROM bitrix_links WHERE user_id=?", (fid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {"connected": False}
    u = row[0]
    # токен не отдаём назад целиком — маскируем хвост
    masked = re.sub(r"(/rest/\d+/)[A-Za-z0-9]+", r"\1•••", u)
    try:
        dest = ",".join(str(x) for x in json.loads(row[2] or "[]"))
    except ValueError:
        dest = ""
    return {"connected": True, "url_masked": masked, "enabled": bool(row[1]), "dest": dest}


def wire(app, extract_token, verify_token):
    """Ручки настроек Bitrix24 на web_chat (:8030)."""
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    def _uid_of(request):
        tok = extract_token(request)
        payload = verify_token(tok) if tok else None
        if not payload:
            return None
        uid = payload.get("uid") or payload.get("id")
        return int(uid) if uid is not None else None

    @app.get("/api/v1/settings/bitrix")
    def bitrix_get(request: Request):
        uid = _uid_of(request)
        if uid is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return get_bitrix(uid)

    @app.post("/api/v1/settings/bitrix")
    async def bitrix_set(request: Request):
        uid = _uid_of(request)
        if uid is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            body = {}
        err = set_bitrix(uid, str(body.get("url") or ""), bool(body.get("enabled", True)),
                         str(body.get("dest") or ""))
        if err:
            return JSONResponse({"error": err}, status_code=400)
        return {"ok": True, **get_bitrix(uid)}

    @app.post("/api/v1/settings/bitrix/test")
    def bitrix_test(request: Request):
        """Проверяем ОБА права вебхука: лента (log) и задачи (task)."""
        uid = _uid_of(request)
        if uid is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        fid = _feed_uid(uid)
        conn = sqlite3.connect(DB_PATH)
        try:
            _ensure_bitrix_table(conn)
            row = conn.execute(
                "SELECT webhook_url, dest FROM bitrix_links WHERE user_id=? AND enabled=1", (fid,)
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return JSONResponse({"error": "not_connected"}, status_code=400)
        url = row[0]
        try:
            _dest = json.loads(row[1] or "[]")
        except ValueError:
            _dest = []
        feed_ok = tasks_ok = False
        try:
            feed_ok = _bitrix_feed(url, "Проверка связи",
                                   "WhyBuy подключён: сюда будут приходить отчёты и события.",
                                   _dest)
        except Exception:
            pass
        try:
            tasks_ok = _bitrix_task(url, "Проверка связи (задачу можно закрыть)",
                                    "WhyBuy умеет ставить задачи по алертам: отзывы на разбор, "
                                    "остановка сбора данных, низкий баланс.", 2)
        except Exception:
            pass
        if not (feed_ok or tasks_ok):
            return JSONResponse({"error": "bitrix_rejected"}, status_code=502)
        return {"ok": True, "feed": feed_ok, "tasks": tasks_ok}


def check_data_stale(uid, days: int = 4) -> None:
    """Health-алерт: weeks.json юзера не обновлялся `days` дней. Дёргается из
    /api/analytics/data (дешёвый os.stat), дедуп 72ч."""
    try:
        fn = os.path.join(_STORE_ROOT, str(int(uid)), "weeks.json")
        if not os.path.exists(fn):
            return  # кабинет ещё не подключён — не про здоровье
        age_d = (time.time() - os.path.getmtime(fn)) / 86400
        if age_d < days:
            return
        notify(
            uid, "data_stale",
            "Данные кабинета давно не обновлялись",
            f"Последний сбор из WB-кабинета был {int(age_d)} дн. назад. "
            f"Откройте Chrome с расширением WhyBuy (или нажмите «Загрузить данные» "
            f"в аналитике) — данные подтянутся автоматически.",
            "/web/", dedup_hours=72,
        )
    except Exception:
        pass
