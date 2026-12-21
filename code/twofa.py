"""Динамичная двухфазка (step-up 2FA) для WhyBuy web — 27.07.2026.

Идея: второй фактор спрашивается НЕ всегда, а по сигналам: вход с нового
устройства или из новой для этого устройства страны. Подтверждённое
устройство/страна запоминаются — дальше вход как обычно.

Режимы (env TWOFA_MODE): off | shadow (дефолт) | enforce
- shadow: только журнал twofa_signals («тут бы спросили код»), никого не
  блокируем; новые устройства пишутся сразу confirmed=1 (авто-доверие периода
  наблюдения) — переход в enforce не заблокирует накопленные устройства.
- enforce: неподтверждённое устройство получает 428 stepup_required на /api/*
  (кроме /api/v1/auth/*), фронт показывает ввод кода.

Устройство = HttpOnly-кука whybuy_device (random id, ~400 дней), выдаётся
middleware'ом любому ответу, где её нет. Гео = страна по IP (geoip2fast,
офлайн-датасет); нет библиотеки/приватный IP → гео-сигналы просто выключены.

Код: 6 цифр, TTL 10 мин, 5 попыток, ≤3 отправок за 15 мин. Канал: Telegram
через relay (TG_PROXY_URL + X-Proxy-Secret, как у бота) для аккаунтов с
telegram_id, иначе email (шаблон purpose="login" из web_chat).

Подключение (web_chat.py, после ensure_web_tables()):
    import twofa
    twofa.wire(app, _extract_token, verify_token, get_db, _send_code_email_common)
"""

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
import urllib.request

logger = logging.getLogger("twofa")

DEVICE_COOKIE = "whybuy_device"
_DEVICE_TTL = 400 * 86400
_CODE_TTL = 600            # 10 мин
_CODE_MAX_ATTEMPTS = 5
_SEND_WINDOW = 900         # 15 мин
_SEND_MAX = 3
_OBSERVE_THROTTLE = 600    # сек между записями last_seen одного устройства

_mode_env = lambda: (os.environ.get("TWOFA_MODE") or "shadow").strip().lower()

# ── GeoIP (опционально) ────────────────────────────────────────────────
_geo = None
_geo_tried = False


def _country(ip: str) -> str:
    """Код страны по IP; '' если гео недоступно/приватный адрес."""
    global _geo, _geo_tried
    if not ip:
        return ""
    if ip.startswith(("10.", "127.", "192.168.", "172.")) or ip == "::1":
        return ""
    if not _geo_tried:
        _geo_tried = True
        try:
            from geoip2fast import GeoIP2Fast
            _geo = GeoIP2Fast()
        except Exception as e:  # библиотека не встала — работаем без гео
            logger.warning("twofa: geoip unavailable (%s) — country signals off", e)
    if _geo is None:
        return ""
    try:
        r = _geo.lookup(ip)
        cc = (getattr(r, "country_code", "") or "").strip()
        return "" if cc in ("--", "ZZ") else cc
    except Exception:
        return ""


# ── Таблицы ────────────────────────────────────────────────────────────

def _ensure_tables(get_db):
    conn = get_db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS web_devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                device_id TEXT NOT NULL,
                ua TEXT DEFAULT '',
                countries TEXT DEFAULT '[]',
                first_ip TEXT DEFAULT '',
                last_ip TEXT DEFAULT '',
                first_seen INTEGER,
                last_seen INTEGER,
                confirmed INTEGER DEFAULT 0,
                UNIQUE(user_id, device_id)
            );
            CREATE TABLE IF NOT EXISTS twofa_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER,
                user_id INTEGER,
                device_id TEXT,
                ip TEXT,
                cc TEXT,
                ua TEXT,
                signal TEXT,
                mode TEXT
            );
            CREATE TABLE IF NOT EXISTS twofa_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER,
                user_id INTEGER,
                device_id TEXT,
                code_hash TEXT,
                channel TEXT,
                attempts INTEGER DEFAULT 0,
                expires INTEGER
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


# ── Наблюдение ─────────────────────────────────────────────────────────
_seen_cache = {}  # (uid, device_id) -> (ts, cc) — не бить sqlite каждым запросом


def _observe(get_db, uid: int, device_id: str, ip: str, ua: str):
    """Обновить учёт устройства; вернуть (signal|None, confirmed:bool)."""
    now = int(time.time())
    cc = _country(ip)
    key = (uid, device_id)
    cached = _seen_cache.get(key)
    if cached and now - cached[0] < _OBSERVE_THROTTLE and cached[1] == cc:
        # Кэш хранит и confirmed: иначе в enforce повторный запрос
        # неподтверждённого устройства проскакивал бы мимо блокировки.
        return None, cached[2]
    mode = _mode_env()
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, countries, confirmed FROM web_devices "
            "WHERE user_id=? AND device_id=?",
            (uid, device_id),
        ).fetchone()
        signal = None
        confirmed = True
        if row is None:
            signal = "new_device"
            confirmed = mode != "enforce"
            conn.execute(
                "INSERT OR IGNORE INTO web_devices "
                "(user_id, device_id, ua, countries, first_ip, last_ip, "
                " first_seen, last_seen, confirmed) VALUES (?,?,?,?,?,?,?,?,?)",
                (uid, device_id, (ua or "")[:200], json.dumps([cc] if cc else []),
                 ip, ip, now, now, 0 if mode == "enforce" else 1),
            )
        else:
            rid, countries_js, conf = row[0], row[1], int(row[2] or 0)
            try:
                countries = json.loads(countries_js or "[]")
            except ValueError:
                countries = []
            if cc and cc not in countries:
                signal = "new_country"
                if mode != "enforce":
                    countries.append(cc)  # shadow: авто-доверие
            confirmed = bool(conf) and not (signal == "new_country" and mode == "enforce")
            conn.execute(
                "UPDATE web_devices SET last_ip=?, last_seen=?, countries=? WHERE id=?",
                (ip, now, json.dumps(countries), rid),
            )
        if signal:
            conn.execute(
                "INSERT INTO twofa_signals (ts, user_id, device_id, ip, cc, ua, signal, mode) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (now, uid, device_id, ip, cc, (ua or "")[:200], signal, mode),
            )
            logger.info("twofa signal=%s uid=%s dev=%s ip=%s cc=%s mode=%s",
                        signal, uid, device_id[:8], ip, cc, mode)
        conn.commit()
        _seen_cache[key] = (now, cc, confirmed)
        if len(_seen_cache) > 5000:
            _seen_cache.clear()
        return signal, confirmed
    finally:
        conn.close()


# ── Отправка кода ──────────────────────────────────────────────────────

def _tg_send(chat_id: int, text: str) -> bool:
    token = os.environ.get("BOT_TOKEN", "")
    base = (os.environ.get("TG_PROXY_URL") or "https://api.telegram.org").rstrip("/")
    secret = os.environ.get("TG_PROXY_SECRET") or os.environ.get("PROXY_SECRET", "")
    if not token:
        return False
    try:
        req = urllib.request.Request(
            f"{base}/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat_id, "text": text}).encode(),
            headers={"Content-Type": "application/json",
                     **({"X-Proxy-Secret": secret} if secret else {})},
        )
        with urllib.request.urlopen(req, timeout=12) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception as e:
        logger.warning("twofa: tg send failed: %s", e)
        return False


def _send_code(get_db, send_email, uid: int, device_id: str):
    """Создать и отправить код. Возвращает (ok, channel|err)."""
    now = int(time.time())
    conn = get_db()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM twofa_codes WHERE user_id=? AND ts>?",
            (uid, now - _SEND_WINDOW),
        ).fetchone()[0]
        if n >= _SEND_MAX:
            return False, "rate_limited"
        u = conn.execute(
            "SELECT telegram_id, email FROM web_users WHERE id=?", (uid,)
        ).fetchone()
        if not u:
            return False, "no_user"
        tg_id, email = u[0], (u[1] or "").strip()
        code = f"{secrets.randbelow(1000000):06d}"
        channel = None
        if tg_id:
            if _tg_send(int(tg_id),
                        f"Код подтверждения входа WhyBuy: {code}\n"
                        f"Вход с нового устройства или из новой страны. "
                        f"Если это не вы — просто не вводите код."):
                channel = "tg"
        if channel is None and email:
            if send_email(email, code, "login"):
                channel = "email"
        if channel is None:
            return False, "no_channel"
        conn.execute("DELETE FROM twofa_codes WHERE user_id=?", (uid,))
        conn.execute(
            "INSERT INTO twofa_codes (ts, user_id, device_id, code_hash, channel, expires) "
            "VALUES (?,?,?,?,?,?)",
            (now, uid, device_id, hashlib.sha256(code.encode()).hexdigest(),
             channel, now + _CODE_TTL),
        )
        conn.commit()
        return True, channel
    finally:
        conn.close()


def _verify_code(get_db, uid: int, device_id: str, code: str) -> str:
    """'' при успехе (устройство подтверждено), иначе код ошибки."""
    now = int(time.time())
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, code_hash, attempts, expires FROM twofa_codes WHERE user_id=?",
            (uid,),
        ).fetchone()
        if not row:
            return "no_code"
        rid, chash, attempts, expires = row
        if now > expires:
            conn.execute("DELETE FROM twofa_codes WHERE id=?", (rid,)); conn.commit()
            return "expired"
        if attempts >= _CODE_MAX_ATTEMPTS:
            return "too_many_attempts"
        if hashlib.sha256((code or "").strip().encode()).hexdigest() != chash:
            conn.execute("UPDATE twofa_codes SET attempts=attempts+1 WHERE id=?", (rid,))
            conn.commit()
            return "wrong_code"
        conn.execute("DELETE FROM twofa_codes WHERE id=?", (rid,))
        # подтверждаем устройство + фиксируем текущую страну как доверенную
        drow = conn.execute(
            "SELECT id, countries, last_ip FROM web_devices WHERE user_id=? AND device_id=?",
            (uid, device_id),
        ).fetchone()
        if drow:
            try:
                countries = json.loads(drow[1] or "[]")
            except ValueError:
                countries = []
            cc = _country(drow[2] or "")
            if cc and cc not in countries:
                countries.append(cc)
            conn.execute(
                "UPDATE web_devices SET confirmed=1, countries=? WHERE id=?",
                (json.dumps(countries), drow[0]),
            )
        conn.commit()
        _seen_cache.pop((uid, device_id), None)
        # Колокольчик: след безопасности — видно, если код ввёл не владелец.
        try:
            import notify_feed
            notify_feed.notify(
                uid, "security_login", "Подтверждён вход с нового устройства",
                "Введён код подтверждения (новое устройство или страна). "
                "Если это были не вы — напишите в поддержку.", "/web/")
        except Exception:
            pass
        return ""
    finally:
        conn.close()


# ── Подключение к FastAPI ──────────────────────────────────────────────

def _client_ip(request) -> str:
    h = request.headers
    return (h.get("x-real-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip()
            or (request.client.host if request.client else ""))


def wire(app, extract_token, verify_token, get_db, send_email):
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    _ensure_tables(get_db)
    logger.info("twofa wired, mode=%s", _mode_env())

    def _uid_of(request):
        tok = extract_token(request)
        if not tok:
            return None
        payload = verify_token(tok)
        if not payload:
            return None
        uid = payload.get("uid") or payload.get("id")
        return int(uid) if uid is not None else None

    @app.middleware("http")
    async def _twofa_mw(request, call_next):
        mode = _mode_env()
        path = request.url.path
        device_id = request.cookies.get(DEVICE_COOKIE) or ""
        new_cookie = False
        if not device_id:
            device_id = secrets.token_hex(16)
            new_cookie = True
        blocked = None
        if mode != "off" and path.startswith("/api/") \
                and not path.startswith("/api/v1/auth/"):
            uid = None
            try:
                uid = _uid_of(request)
            except Exception:
                uid = None
            if uid is not None:
                try:
                    signal, confirmed = _observe(
                        get_db, uid, device_id, _client_ip(request),
                        request.headers.get("user-agent", ""))
                    if mode == "enforce" and not confirmed:
                        blocked = JSONResponse(
                            {"error": "stepup_required",
                             "detail": "Подтвердите вход кодом — новое устройство или страна."},
                            status_code=428)
                except Exception:
                    logger.exception("twofa observe failed")
        response = blocked if blocked is not None else await call_next(request)
        if new_cookie:
            response.set_cookie(DEVICE_COOKIE, device_id, max_age=_DEVICE_TTL,
                                httponly=True, secure=True, samesite="lax", path="/")
        return response

    @app.post("/api/v1/auth/stepup/send")
    def stepup_send(request: Request):
        uid = _uid_of(request)
        if uid is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        device_id = request.cookies.get(DEVICE_COOKIE) or ""
        if not device_id:
            return JSONResponse({"error": "no_device_cookie"}, status_code=400)
        ok, ch = _send_code(get_db, send_email, uid, device_id)
        if not ok:
            code = 429 if ch == "rate_limited" else 400
            return JSONResponse({"error": ch}, status_code=code)
        return {"ok": True, "channel": ch}

    @app.post("/api/v1/auth/stepup/verify")
    async def stepup_verify(request: Request):
        uid = _uid_of(request)
        if uid is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        device_id = request.cookies.get(DEVICE_COOKIE) or ""
        try:
            body = await request.json()
        except Exception:
            body = {}
        err = _verify_code(get_db, uid, device_id, str(body.get("code") or ""))
        if err:
            code = 429 if err == "too_many_attempts" else 400
            return JSONResponse({"error": err}, status_code=code)
        return {"ok": True}
