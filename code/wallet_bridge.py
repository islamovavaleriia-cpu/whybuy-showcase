# -*- coding: utf-8 -*-
"""
Мост кошелька для сервисов :8030 (web_chat, reviews_chat_addon) и cloud_worker.

Кошелёк живёт в Postgres (таблицы wallet/wallet_tx, см. backend/wallet.py),
ключ = telegram_id (BigInteger, >0). Web-личность из JWT (`uid`) может быть
web_users.id ЛИБО telegram_id — резолвим через sqlite web_users:
  • есть telegram_id → он и есть ключ кошелька;
  • email-only юзер (telegram_id IS NULL) → ключ = -web_users.id
    (отрицательный неймспейс, коллизий с telegram_id нет; при привязке TG
    балансы мержатся — backend/wallet.merge_wallets);
  • записи нет вовсе → uid пришёл по подписи uid/ts/sig из мини-аппы,
    значит это уже telegram_id.

Деньги — копейки (int); списание атомарно и идемпотентно (backend/wallet.py).
"""
import logging
import os
import sqlite3

from fastapi import HTTPException
from sqlalchemy import create_engine, text as _sa_text

from shared.paths import DB_PATH
from backend import wallet as _wallet

logger = logging.getLogger("wallet_bridge")

# Отдельный маленький пул: не делим коннекты с recommendation-engine web_chat.
_ENGINE = create_engine(
    os.environ["DATABASE_URL"],
    pool_pre_ping=True,
    pool_size=3,
    max_overflow=3,
)

PRICES_KOP = _wallet.PRICES_KOP


def wallet_key(uid) -> int:
    """uid из JWT/подписи → ключ кошелька (telegram_id или -web_users.id)."""
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="unauthorized")
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT id, telegram_id FROM web_users WHERE id = ? OR telegram_id = ?",
            (uid, uid),
        ).fetchone()
    finally:
        conn.close()
    if row:
        wid, tg = row
        if tg:
            return int(tg)
        return -int(wid)
    return uid


def charge(uid, action: str, idem_key: str) -> int:
    """Списать цену действия. 402 при нехватке средств, 503 при недоступном
    кошельке (генерацию НЕ запускаем, если не смогли списать).
    Возвращает ключ кошелька — он нужен для refund()."""
    wkey = wallet_key(uid)
    try:
        with _ENGINE.connect() as db:
            res = _wallet.charge(db, wkey, action, idem_key=idem_key)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("wallet charge failed uid=%s key=%s action=%s: %s", uid, wkey, action, e)
        raise HTTPException(status_code=503, detail="wallet_unavailable")
    if not res.get("ok"):
        if res.get("error") == "insufficient_funds":
            raise HTTPException(
                status_code=402,
                detail={
                    "error": "insufficient_funds",
                    "balance_kop": res.get("balance_kop", 0),
                    "price_kop": _wallet.price_kop(action),
                    "message": "Недостаточно средств. Пополните баланс.",
                },
            )
        logger.error("wallet charge not ok uid=%s key=%s action=%s res=%s", uid, wkey, action, res)
        raise HTTPException(status_code=503, detail="wallet_error")
    # Колокольчик: баланс на исходе (порог 100 ₽, дедуп 48ч). Best-effort.
    try:
        with _ENGINE.connect() as db:
            _bal = _wallet.get_balance(db, wkey)
        if isinstance(_bal, int) and _bal < 10000:
            import notify_feed
            notify_feed.notify(
                uid, "balance_low", "Баланс скоро закончится",
                f"На кошельке осталось {_bal / 100:.0f} ₽ — авто-ответы и генерации "
                f"могут остановиться. Пополните баланс в кошельке.",
                "/web/", dedup_hours=48)
    except Exception:
        pass
    return wkey


def refund(wkey: int, action: str, idem_key: str) -> None:
    """Best-effort возврат за неудавшуюся генерацию (idem_key — тот же, что у charge;
    refund строгий: no-op, если списания не было). Ошибки только логируем —
    ответ юзеру уже определён самой ошибкой генерации."""
    try:
        with _ENGINE.connect() as db:
            _wallet.refund_action(db, wkey, action, orig_idem_key=idem_key)
        logger.info("wallet refund key=%s action=%s idem=%s", wkey, action, idem_key)
    except Exception as e:
        logger.error("wallet refund FAILED key=%s action=%s idem=%s: %s — вернуть вручную!",
                     wkey, action, idem_key, e)


def balance_for_uid(uid) -> dict:
    """Баланс + прайс + последние операции для веб-поверхностей (Фаза 4).
    Первый заход открывает кошелёк со стартовым бонусом (идемпотентно)."""
    wkey = wallet_key(uid)
    with _ENGINE.connect() as db:
        _wallet.ensure_starter(db, wkey)
        bal = _wallet.get_balance(db, wkey)
        tx = _wallet.recent_tx(db, wkey, 20)
    return {
        "balance_kop": bal,
        "balance_rub": round(bal / 100, 2),
        "prices_rub": {k: round(v / 100, 2) for k, v in PRICES_KOP.items()},
        "tx": tx,
    }


# ── Партнёрская программа ──

def referral_signup_bonus(referred_web_id) -> None:
    """Начислить приглашённому новичку доп-бонус (идемпотентно). referred_web_id —
    web_users.id; ключ кошелька резолвим через wallet_key (email-only → -id)."""
    try:
        wkey = wallet_key(referred_web_id)
        with _ENGINE.connect() as db:
            _wallet.referral_signup_bonus(db, wkey)
        logger.info("referral signup bonus → web_id=%s (key=%s)", referred_web_id, wkey)
    except Exception as e:
        logger.error("referral signup bonus FAILED web_id=%s: %s", referred_web_id, e)


def reward_referrer_on_topup(referred_web_id, topup_kop, topup_idem) -> None:
    """Вызывать при зачислении РЕАЛЬНОГО пополнения приглашённого (ЮKassa webhook).
    Если у приглашённого есть реферер — начислить ему REFERRAL_PCT% (идемпотентно
    по topup_idem). Пока реальных пополнений нет — не вызывается (дормант)."""
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT referrer_id FROM referrals WHERE referred_id = ?",
                (int(referred_web_id),),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return
        referrer_id = int(row[0])
        with _ENGINE.connect() as db:
            _wallet.referral_reward(db, wallet_key(referrer_id), topup_kop,
                                    referred_web_id, topup_idem)
        logger.info("referral reward: referrer web_id=%s +%d%% of %s", referrer_id,
                    _wallet.REFERRAL_PCT, topup_kop)
    except Exception as e:
        logger.error("referral reward FAILED referred=%s: %s", referred_web_id, e)


def referral_stats(uid) -> dict:
    """Статистика партнёра: сколько приглашено + сколько заработано (из wallet_tx)."""
    wkey = wallet_key(uid)
    # web_users.id пригласившего = uid, если это web-личность; для tg — резолвим.
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT id, ref_code FROM web_users WHERE id = ? OR telegram_id = ?",
                           (int(uid), int(uid))).fetchone()
        web_id = int(row[0]) if row else int(uid)
        code = row[1] if row and len(row) > 1 else None
        invited = conn.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?",
                               (web_id,)).fetchone()[0]
    finally:
        conn.close()
    with _ENGINE.connect() as db:
        earned_row = db.execute(_sa_text(
            "SELECT COALESCE(SUM(amount_kop),0) FROM wallet_tx "
            "WHERE user_id = :u AND kind = 'referral'"), {"u": wkey}).fetchone()
    earned_kop = int(earned_row[0]) if earned_row else 0
    return {
        "code": code,
        "invited": int(invited),
        "earned_kop": earned_kop,
        "earned_rub": round(earned_kop / 100, 2),
        "pct": _wallet.REFERRAL_PCT,
        "signup_bonus_rub": round(_wallet.REFERRAL_SIGNUP_BONUS_KOP / 100, 2),
    }
