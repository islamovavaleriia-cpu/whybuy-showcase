# -*- coding: utf-8 -*-
"""
Единое ядро ИИ-поддержки WhyBuy: строит grounded-промпт из shared.support_kb
и зовёт Gemini через relay. Используется всеми каналами (сайт/TG/MAX) —
база знаний одна, ответы одинаковые.

ask_support() принимает proxy_url/proxy_secret явно, чтобы каждый процесс
(bot: settings.proxy_url; web_chat: своя пара) передавал свои креды.
"""
import logging
import httpx

from shared import support_kb

logger = logging.getLogger(__name__)

_FALLBACK = "Не нашёл точного ответа на этот вопрос. Напишите, пожалуйста, в поддержку: @whybuy_bot"


def log_question(uid, channel: str, question: str, esc: bool = False):
    """Журнал вопросов к поддержке (tracker.db support_qlog) — питает вкладку
    «Частые вопросы» в админ-панели. Best-effort: сбой не ломает ответ."""
    try:
        import sqlite3
        from shared.paths import DB_PATH
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS support_qlog ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " uid INTEGER,"
                " channel TEXT,"          # bot | site | max
                " question TEXT,"
                " esc INTEGER DEFAULT 0,"  # ИИ не справился (маркер эскалации)
                " created_at TEXT DEFAULT (datetime('now')))")
            conn.execute(
                "INSERT INTO support_qlog(uid, channel, question, esc) VALUES(?,?,?,?)",
                (int(uid or 0), channel or "", (question or "")[:600], 1 if esc else 0))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.warning("support qlog failed: %s", e)


async def ask_support(question, history=None, *, proxy_url, proxy_secret, timeout=60,
                      log_uid=None, log_channel: str = "") -> str:
    q = (question or "").strip()
    if not q:
        return ""
    if len(q) > 1000:
        q = q[:1000]
    prompt = support_kb.build_prompt(q, history)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{proxy_url}/generate_text_gemini",
                json={"prompt": prompt, "secret": proxy_secret},
                timeout=timeout,
            )
        if resp.status_code != 200:
            logger.error("support proxy %s: %s", resp.status_code, resp.text[:200])
            return "Не получилось связаться с ассистентом. Попробуйте позже или напишите @whybuy_bot."
        text = (resp.json().get("text") or "").strip()
    except Exception as e:
        logger.error("support ask error: %s", e)
        return "Ошибка подключения к ассистенту. Попробуйте позже."
    if log_channel:
        log_question(log_uid, log_channel, q, esc=("[[ESCALATE]]" in text or not text))
    return text or _FALLBACK
