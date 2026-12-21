# WhyBuy — SaaS for Wildberries and Ozon sellers

**A solo build from idea to production.** Product, code, infrastructure and support by one person, since March 2026.

[Русская версия →](README.md) · Live product: [whybuy.online](https://whybuy.online) · Author: [Valeriia Islamova](https://whybuy.online/cv/)

> This is the write-up: architecture, engineering decisions and a few annotated modules. The full source is open in [whybuy](https://github.com/islamovavaleriia-cpu/whybuy). The product UI and code comments are in Russian.

![App home screen](docs/screenshots/app-home.jpg)

## What it does

Marketplace sellers lose hours on routine work: pulling sales from the seller dashboard, answering reviews, writing product descriptions, watching competitors. WhyBuy puts it in one place:

- **Seller-dashboard analytics for Wildberries and Ozon**: revenue, profit, margin, ad spend, period comparison, Excel export, weekly report in Telegram.
- **Automatic review replies**: a Chrome extension (Manifest V3) reads new reviews and posts an AI reply according to the seller's settings; difficult reviews go to a human.
- **AI tools for product cards**: SEO copy, infographics, promo videos.
- **Competitor monitoring**: price, rating and review history with alerts.
- **AI support** in three channels (web, Telegram, MAX): answers strictly from a knowledge base and hands off to an operator when unsure.
- **Wallet** with pay-per-action pricing and a referral program.

| Analytics | Landing |
|---|---|
| ![Dashboard analytics](docs/screenshots/analytics.jpg) | ![Landing](docs/screenshots/landing.jpg) |

*Figures in the dashboard screenshot are blurred: it is a real store's data.*

## Scale

| | |
|---|---|
| Surfaces | Telegram bot, web app, Chrome extension, MAX messenger, admin panel |
| HTTP API | ~85 endpoints (FastAPI) |
| Codebase | ~27k lines of Python, ~15k lines of frontend, ~7k lines of extension |
| Extension releases | 100+ (current version 0.9.118) |
| Infrastructure | 2 VPS (production + EU relay), WireGuard, nginx, systemd |

## Stack

**Backend:** Python, FastAPI, aiogram 3, asyncio, SQLAlchemy, PostgreSQL, SQLite, APScheduler, Playwright
**Frontend:** framework-free JavaScript, Telegram Mini App, Chrome Extension (MV3)
**AI:** Gemini (replies, support, copy), Replicate (video), image generation; Claude Code as the main development tool
**Integrations:** Telegram Bot API, MAX, Bitrix24 REST, Wildberries and Ozon seller dashboards, SMTP
**Infrastructure:** Linux, nginx, systemd, WireGuard, Flask relay, git, backups before every deploy

## Architecture

See [docs/architecture.md](docs/architecture.md) (in Russian) for details.

```mermaid
flowchart LR
    subgraph Users
        TG[Telegram bot]
        WEB[Web app]
        EXT[Chrome extension]
        MAX[MAX]
    end
    subgraph Prod[VPS: production]
        NGINX[nginx]
        API[FastAPI: web API, wallet, analytics]
        BOT[aiogram bot]
        WORKER[background jobs]
        DB[(SQLite + PostgreSQL)]
    end
    subgraph Relay[VPS: EU relay]
        R[Flask relay]
    end
    LLM[LLM and generative APIs]
    TGAPI[Telegram Bot API]

    WEB --> NGINX --> API
    EXT --> NGINX
    TG --> BOT
    MAX --> API
    API --> DB
    BOT --> DB
    WORKER --> DB
    API -- WireGuard --> R
    BOT -- WireGuard --> R
    R --> LLM
    R --> TGAPI
```

## Engineering decisions, with code

| Problem | Solution | Code |
|---|---|---|
| Money must never be lost or double-charged | Balance in kopecks (int), debit as one atomic `UPDATE … WHERE balance >= amount RETURNING`, idempotency via `idem_key`, strict refunds of only what was actually charged | [backend/wallet.py](code/backend/wallet.py) |
| One person, several accounts (Telegram, email, MAX) | Wallet key resolved from any identity; bonuses granted once per verified identity, not per account | [wallet_bridge.py](code/wallet_bridge.py), [backend/wallet.py](code/backend/wallet.py) |
| Secure login without extra friction | Step-up 2FA: a code is requested only for a new device or a new country. Rolled out in `shadow` mode (log only) first, then `enforce`, without locking out known devices | [twofa.py](code/twofa.py) |
| AI support must not make things up | Grounded prompt built strictly from the knowledge base, an escalation marker for human handoff, a question log to grow the base | [shared/support_core.py](code/shared/support_core.py), [shared/support_kb.py](code/shared/support_kb.py) |
| Events must reach the seller where they work | One notification feed with dedup, mirrored to Bitrix24: urgent events become tasks with a deadline, the rest become targeted posts | [notify_feed.py](code/notify_feed.py) |

A principle across all modules: **secondary work is best-effort.** A failed notification, log write or integration is logged and never breaks the user's main flow.

## Operations: what broke and how I fixed it

Production is more than code. Real incidents are in [docs/engineering-log.md](docs/engineering-log.md) (in Russian):

- the marketplace silently changed its response format, so data quietly froze for a month → parser fix and a re-import of 245 weekly reports covering 2.5 years;
- the hosting provider rebooted the server unannounced → 40 minutes of downtime → a diagnostics checklist;
- direct requests from the main server to Telegram failed about half the time → all outgoing traffic moved to the relay;
- regular security audits of my own code (the first found 24 issues, 5 high) → prioritized fixes.

## What the project taught me

- Shipping to production and keeping it running, not just writing features.
- Designing for failure: external APIs, marketplaces and networks break regularly.
- Working with AI agents as a team: Claude Code is my daily tool for code, reviews, audits and operations.

---

**The full WhyBuy source is open under AGPL-3.0:** [github.com/islamovavaleriia-cpu/whybuy](https://github.com/islamovavaleriia-cpu/whybuy). The modules here are excerpts for the write-up. © Valeriia Islamova, 2026.
