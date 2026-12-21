# -*- coding: utf-8 -*-
"""
Кошелёк WhyBuy (₽-баланс). Пользователь пополняет счёт и тратит на любые действия.

Принципы (финансовая корректность):
  • Деньги хранятся в КОПЕЙКАХ (int) — никаких float.
  • Списание/пополнение — атомарным UPDATE ... WHERE (race-safe на Postgres),
    без read-modify-write, поэтому баланс нельзя «уронить» гонкой и нельзя уйти в минус.
  • Идемпотентность по idem_key: повторный вызов той же операции не двоит баланс.

Фаза 1: баланс + лог + стартовый бонус + чтение. Реальное пополнение (платёжка) — позже.
"""
import json
import logging
import sqlite3
import time
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger("wallet")

# Стартовый бонус новым пользователям (замена «7 дней бесплатно»).
STARTER_BONUS_KOP = 15000   # 150 ₽

# Партнёрская программа (2026-07-07). Награды — на ₽-баланс WhyBuy (не вывод денег).
REFERRAL_SIGNUP_BONUS_KOP = 15000  # +150 ₽ приглашённому сверх стартовых 150 ₽ (итого 300)
REFERRAL_PCT = 10                  # % с каждого пополнения приглашённого → рефереру (дормант до ЮKassa)


# ── Идентичность (анти-мультиаккаунт, 2026-07-22) ──
# Бонусы (стартовый и реферальный) выдаются один раз на ПОДТВЕРЖДЁННУЮ ЛИЧНОСТЬ
# (phone / telegram_id / max_user_id), а не на аккаунт: новый аккаунт с тем же
# телефоном/TG/MAX бонуса не получает. Прошлые выдачи ищем в wallet_tx по
# кошелькам всех аккаунтов той же личности; аккаунт без единого подтверждённого
# идентификатора (email-only) бонусов не получает.

def _identity_wallet_keys(wkey):
    """Все wallet-ключи аккаунтов, разделяющих личность с ключом wkey
    (telegram_id > 0 либо -web_users.id). None — личности нет (email-only).
    Для каждой записи добавляем И telegram_id, И -id: бонус мог быть выдан в
    -id-неймспейсе до привязки TG (закрывает двойной бонус после merge_wallets)."""
    import sqlite3
    from shared.paths import DB_PATH
    wkey = int(wkey)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    try:
        if wkey < 0:
            row = conn.execute(
                "SELECT id, phone, telegram_id, max_user_id FROM web_users WHERE id = ?",
                (-wkey,)).fetchone()
            if row is None:
                return None
        else:
            row = conn.execute(
                "SELECT id, phone, telegram_id, max_user_id FROM web_users "
                "WHERE telegram_id = ?", (wkey,)).fetchone()
            if row is None:
                # сырой web_users.id мог просочиться как ключ (подписанный uid
                # мини-аппы, ключи до resolve_wallet_key) — усыновляем личность
                # того аккаунта, а не считаем это «голым telegram_id»
                row = conn.execute(
                    "SELECT id, phone, telegram_id, max_user_id FROM web_users "
                    "WHERE id = ?", (wkey,)).fetchone()
            if row is None:
                # подписанный uid из мини-аппы: telegram_id без записи web_users
                return {wkey}
        _wid, phone, tg, mx = row
        if not (phone or tg or mx):
            return None
        clauses, params = [], []
        if phone:
            clauses.append("(phone IS NOT NULL AND phone = ?)"); params.append(phone)
        if tg:
            clauses.append("telegram_id = ?"); params.append(tg)
        if mx:
            clauses.append("max_user_id = ?"); params.append(mx)
        keys = set()
        for rid, rtg in conn.execute(
                "SELECT id, telegram_id FROM web_users WHERE " + " OR ".join(clauses),
                params).fetchall():
            keys.add(-int(rid))
            if rtg:
                keys.add(int(rtg))
        if wkey > 0:
            keys.add(wkey)
        return keys
    finally:
        conn.close()


def _bonus_allowed(db, wkey, reason) -> bool:
    """True, если бонус reason ещё не выдавался ни одному кошельку той же
    личности. Сбой резолва личности → ведём себя как раньше (fail-open, лог)."""
    try:
        keys = _identity_wallet_keys(wkey)
    except Exception as e:
        logger.error("identity resolve failed wkey=%s: %s — bonus fail-open", wkey, e)
        return True
    if keys is None:
        logger.info("bonus %s denied wkey=%s: no verified identity", reason, wkey)
        return False
    others = {int(k) for k in keys if int(k) != int(wkey)}
    if not others:
        return True
    in_list = ",".join(str(k) for k in others)
    row = db.execute(text(
        "SELECT 1 FROM wallet_tx WHERE user_id IN (" + in_list + ") "
        "AND reason = :r LIMIT 1"), {"r": reason}).fetchone()
    if row is not None:
        logger.info("bonus %s denied wkey=%s: identity already claimed (siblings=%s)",
                    reason, wkey, in_list)
        return False
    return True


def resolve_wallet_key(uid):
    """uid (web_users.id ЛИБО telegram_id) → канонический ключ кошелька:
    telegram_id, иначе -web_users.id; записи нет — uid как есть (голый tg из
    мини-аппы). Обязателен для поверхностей, куда uid приходит сырым
    (backend/wallet_router) — иначе плодятся кошельки-фантомы в id-неймспейсе
   . Зеркало wallet_bridge.wallet_key."""
    import sqlite3
    from shared.paths import DB_PATH
    uid = int(uid)
    conn = sqlite3.connect(DB_PATH, timeout=5)
    try:
        row = conn.execute(
            "SELECT id, telegram_id FROM web_users WHERE id = ? OR telegram_id = ?",
            (uid, uid)).fetchone()
    finally:
        conn.close()
    if row:
        wid, tg = row
        return int(tg) if tg else -int(wid)
    return uid


def referral_signup_bonus(db, referred_uid):
    """Доп-бонус приглашённому новичку. Один раз на ЛИЧНОСТЬ (телефон/TG/MAX);
    идемпотентно на кошелёк."""
    ikey = f"ref_signup:{int(referred_uid)}"
    dup = _existing_idem(db, ikey)
    if dup is not None:
        return {"ok": True, "balance_kop": dup, "duplicate": True}
    if not _bonus_allowed(db, referred_uid, "referral_signup"):
        return {"ok": True, "skipped": "identity",
                "balance_kop": get_balance(db, referred_uid)}
    return credit(db, referred_uid, REFERRAL_SIGNUP_BONUS_KOP, kind="bonus",
                  reason="referral_signup", idem_key=ikey)


def referral_reward(db, referrer_uid, topup_kop, referred_uid, topup_idem):
    """Начислить рефереру REFERRAL_PCT% с пополнения приглашённого (kind=referral).
    idem_key завязан на конкретное пополнение → повтор вебхука не двоит награду.
    Вызывать из точки зачисления реального пополнения (ЮKassa webhook, Фаза 3)."""
    reward = int(int(topup_kop) * REFERRAL_PCT // 100)
    if reward <= 0:
        return {"ok": True, "skipped": True, "balance_kop": get_balance(db, referrer_uid)}
    return credit(db, referrer_uid, reward, kind="referral",
                  reason=f"ref:{int(referred_uid)}", idem_key=f"referral:{topup_idem}")

# Прайс действий в копейках (конфиг — правится здесь). Цены — в копейках.
PRICES_KOP = {
    "review_answer": 100,    # 1 ₽  — ответ на отзыв
    "seo_text":      800,    # 8 ₽  — SEO-текст / карточка
    "infographic":  1500,    # 15 ₽ — инфографика
    "competitor":   1000,    # 10 ₽ — анализ конкурента
    "video":        9900,    # 99 ₽ — генерация видео
}


# ── Переопределение прайса из админ-панели (2026-08-13) ──────────────
# Владелец правит цены в Настройках панели; они хранятся в sqlite
# bot_settings (key='wallet_prices', JSON {action: копейки}) и применяются
# без рестарта. Кэш 30 с. Сбой чтения -> работаем по последней удачной
# карте (на старте — по базовому прайсу): биллинг не должен зависеть от
# доступности файла настроек.
# ВАЖНО: charge() зовётся в т.ч. из async-хендлера (/wallet/internal/charge),
# поэтому чтение короткое (timeout 0.5 с; sqlite в WAL — читатель не ждёт
# писателя) и не чаще раза в 30 с, плюс прогрев кэша при импорте, чтобы
# первое списание после рестарта не платило за поход в базу.
try:
    from shared.paths import DB_PATH as _SETTINGS_DB
except Exception:
    _SETTINGS_DB = "./data/tracker.db"

_PRICE_TTL_SEC = 30
_price_cache = {"ts": 0.0, "map": {}}


def _price_overrides() -> dict:
    now = time.monotonic()
    if _price_cache["ts"] > 0 and now - _price_cache["ts"] < _PRICE_TTL_SEC:
        return _price_cache["map"]
    try:
        conn = sqlite3.connect(_SETTINGS_DB, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT value FROM bot_settings WHERE key='wallet_prices'"
            ).fetchone()
        finally:
            conn.close()
        m = {}
        if row and row[0]:
            for k, v in json.loads(row[0]).items():
                if (k in PRICES_KOP and isinstance(v, int)
                        and not isinstance(v, bool) and 0 <= v <= 10_000_000):
                    m[k] = v
        _price_cache["map"] = m
    except Exception as e:
        logger.warning("прайс-переопределения не прочитались (%s) — беру прежние", e)
    _price_cache["ts"] = now
    return _price_cache["map"]


def price_kop(action: str) -> int:
    ovr = _price_overrides().get(action)
    return int(ovr) if ovr is not None else int(PRICES_KOP.get(action, 0))


_price_overrides()   # прогрев на импорте (сам не бросает — всё внутри try)


def get_balance(db, user_id) -> int:
    row = db.execute(text("SELECT balance_kop FROM wallet WHERE user_id = :u"),
                     {"u": int(user_id)}).fetchone()
    return int(row[0]) if row else 0


def _ensure_wallet(db, user_id) -> None:
    db.execute(text(
        "INSERT INTO wallet (user_id, balance_kop) VALUES (:u, 0) "
        "ON CONFLICT (user_id) DO NOTHING"
    ), {"u": int(user_id)})


def _existing_idem(db, idem_key):
    """Если операция с таким idem_key уже была — вернуть её итоговый баланс."""
    if not idem_key:
        return None
    row = db.execute(text("SELECT balance_after_kop FROM wallet_tx WHERE idem_key = :k"),
                     {"k": idem_key}).fetchone()
    return int(row[0]) if row else None


def _record_tx(db, user_id, amount_kop, kind, reason, idem_key, balance_after) -> None:
    db.execute(text(
        "INSERT INTO wallet_tx (user_id, amount_kop, kind, reason, idem_key, balance_after_kop) "
        "VALUES (:u, :a, :k, :r, :i, :b)"
    ), {"u": int(user_id), "a": int(amount_kop), "k": kind, "r": reason,
        "i": idem_key, "b": int(balance_after)})


def credit(db, user_id, amount_kop, kind="topup", reason=None, idem_key=None) -> dict:
    """Пополнение баланса. Возвращает {ok, balance_kop[, duplicate]}."""
    amount_kop = int(amount_kop)
    if amount_kop <= 0:
        return {"ok": False, "error": "bad_amount", "balance_kop": get_balance(db, user_id)}
    dup = _existing_idem(db, idem_key)
    if dup is not None:
        return {"ok": True, "balance_kop": dup, "duplicate": True}
    try:
        _ensure_wallet(db, user_id)
        row = db.execute(text(
            "UPDATE wallet SET balance_kop = balance_kop + :a, updated_at = now() "
            "WHERE user_id = :u RETURNING balance_kop"
        ), {"a": amount_kop, "u": int(user_id)}).fetchone()
        bal = int(row[0])
        _record_tx(db, user_id, amount_kop, kind, reason, idem_key, bal)
        db.commit()
        return {"ok": True, "balance_kop": bal}
    except IntegrityError:
        # Гонка по одинаковому idem_key — откатываем и возвращаем уже начисленное.
        db.rollback()
        dup = _existing_idem(db, idem_key)
        return {"ok": True, "balance_kop": dup if dup is not None else get_balance(db, user_id),
                "duplicate": True}


def debit(db, user_id, amount_kop, reason=None, idem_key=None, kind="debit") -> dict:
    """Списание. Только если хватает средств (атомарно). {ok, balance_kop} или
    {ok:False, error:'insufficient_funds', balance_kop}."""
    amount_kop = int(amount_kop)
    if amount_kop <= 0:
        return {"ok": False, "error": "bad_amount", "balance_kop": get_balance(db, user_id)}
    dup = _existing_idem(db, idem_key)
    if dup is not None:
        return {"ok": True, "balance_kop": dup, "duplicate": True}
    try:
        _ensure_wallet(db, user_id)
        row = db.execute(text(
            "UPDATE wallet SET balance_kop = balance_kop - :a, updated_at = now() "
            "WHERE user_id = :u AND balance_kop >= :a RETURNING balance_kop"
        ), {"a": amount_kop, "u": int(user_id)}).fetchone()
        if row is None:                       # не хватило средств — UPDATE ничего не задел
            db.rollback()
            return {"ok": False, "error": "insufficient_funds", "balance_kop": get_balance(db, user_id)}
        bal = int(row[0])
        _record_tx(db, user_id, -amount_kop, kind, reason, idem_key, bal)
        db.commit()
        return {"ok": True, "balance_kop": bal}
    except IntegrityError:
        db.rollback()
        dup = _existing_idem(db, idem_key)
        return {"ok": True, "balance_kop": dup if dup is not None else get_balance(db, user_id),
                "duplicate": True}


def ensure_starter(db, user_id) -> dict:
    """Стартовый бонус — один раз на ЛИЧНОСТЬ (телефон/TG/MAX), идемпотентно на
    кошелёк. Вызывать при первом обращении к кошельку, чтобы не зависеть от
    точки регистрации. Аккаунту без подтверждённой личности не начисляется."""
    ikey = f"starter:{int(user_id)}"
    dup = _existing_idem(db, ikey)
    if dup is not None:
        return {"ok": True, "balance_kop": dup, "duplicate": True}
    if not _bonus_allowed(db, user_id, "starter"):
        return {"ok": True, "skipped": "identity", "balance_kop": get_balance(db, user_id)}
    return credit(db, user_id, STARTER_BONUS_KOP, kind="bonus", reason="starter",
                  idem_key=ikey)


def recent_tx(db, user_id, limit=20):
    rows = db.execute(text(
        "SELECT amount_kop, kind, reason, balance_after_kop, created_at "
        "FROM wallet_tx WHERE user_id = :u ORDER BY id DESC LIMIT :l"
    ), {"u": int(user_id), "l": int(limit)}).fetchall()
    return [{
        "amount_kop": int(r[0]), "kind": r[1], "reason": r[2],
        "balance_after_kop": int(r[3]),
        "created_at": (r[4].isoformat() if r[4] else None),
    } for r in rows]


def charge(db, user_id, action, idem_key, reason=None):
    """Списать цену действия по прайсу PRICES_KOP (Фаза 2).

    Начисляет стартовый бонус, если юзер ещё не открывал кошелёк (идемпотентно) —
    иначе первый заход через платное действие упирался бы в balance=0.
    Действие с ценой 0 (нет в прайсе) — бесплатно, {ok, free:True}.
    """
    amount = price_kop(action)
    if amount <= 0:
        return {"ok": True, "free": True, "balance_kop": get_balance(db, user_id)}
    ensure_starter(db, user_id)
    return debit(db, user_id, amount, reason=reason or action, idem_key=idem_key)


def refund_action(db, user_id, action, orig_idem_key):
    """Возврат за неудавшееся действие по idem-ключу ИСХОДНОГО списания.

    Строгий: возвращаем только если списание с этим ключом реально было,
    и ровно списанную сумму (не текущий прайс). Повторный refund не двоится
    (idem_key = refund:<orig>). Вызов «наугад» (charge не случился) — no-op,
    поэтому refund безопасно звать из любых except-веток.
    """
    row = db.execute(text(
        "SELECT user_id, amount_kop FROM wallet_tx WHERE idem_key = :k AND amount_kop < 0"
    ), {"k": orig_idem_key}).fetchone()
    if row is None:
        return {"ok": True, "noop": True, "balance_kop": get_balance(db, user_id)}
    orig_uid, amount = int(row[0]), -int(row[1])
    return credit(db, orig_uid, amount, kind="refund", reason=action,
                  idem_key=f"refund:{orig_idem_key}")


def merge_wallets(db, from_id, to_id):
    """Перенос баланса кошелька from_id → to_id (привязка TG: -web_users.id → telegram_id).

    Идемпотентно по idem_key merge:{from}->{to}. Пустой/несуществующий источник — no-op.
    """
    from_id, to_id = int(from_id), int(to_id)
    if from_id == to_id:
        return {"ok": True, "balance_kop": get_balance(db, to_id), "noop": True}
    mkey = f"merge:{from_id}->{to_id}"
    dup = _existing_idem(db, mkey)
    if dup is not None:
        return {"ok": True, "balance_kop": dup, "duplicate": True}
    bal = get_balance(db, from_id)
    if bal <= 0:
        return {"ok": True, "balance_kop": get_balance(db, to_id), "noop": True}
    # Снимаем всё с источника и зачисляем получателю; обе записи в лог.
    out = debit(db, from_id, bal, reason=f"merge_to:{to_id}", idem_key=f"{mkey}:out", kind="adjust")
    if not out.get("ok"):
        return out
    return credit(db, to_id, bal, kind="adjust", reason=f"merge_from:{from_id}", idem_key=mkey)
