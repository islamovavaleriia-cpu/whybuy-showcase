"""Centralised filesystem and network paths for whybuy_bot/whybuy_app.

Q-M1/M2 fix (2026-04-30): replaces hardcoded DB paths
and relay-address literals scattered across handlers and services.
Importable from anywhere on PYTHONPATH=<project root> via
`from shared import DB_PATH, PROXY_URL`. Env vars override defaults so a
test/staging deploy can point at a different DB or relay without a code
change.
"""
import os

WHYBUY_ROOT = os.environ.get("WHYBUY_ROOT", "./data")
DB_PATH = os.environ.get("WHYBUY_DB_PATH", os.path.join(WHYBUY_ROOT, "tracker.db"))
PROXY_URL = os.environ.get("PROXY_URL", "http://relay.internal:8080")
TG_PROXY_URL = os.environ.get("TG_PROXY_URL", PROXY_URL.rstrip("/") + "/tg")

__all__ = ["WHYBUY_ROOT", "DB_PATH", "PROXY_URL", "TG_PROXY_URL"]
