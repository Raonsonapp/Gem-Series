---
title: GEM SERIES BOT
emoji: 🎬
colorFrom: purple
colorTo: blue
sdk: gradio
sdk_version: "5.49.1"
app_file: app.py
app_port: 7860
pinned: false
---

# GEM SERIES BOT

Independent film/series importer. It uses a persistent SQLite database on the Hugging Face Storage Bucket mounted at `/data`, plus an MTProto listener. It does not depend on Popular-Anime-Bot.

## Hugging Face Space secrets

Required:
- `BOT_TOKEN`
- `GEM_DB_PATH` (optional; default `/data/gem_series.db`, stored on the mounted Storage Bucket)
- `WEBHOOK_SECRET` — random long secret used only for Telegram webhook validation
- `PUBLIC_URL` — full HTTPS URL of this Space
- `TELEGRAM_API_ID`
- `TELEGRAM_API_HASH`

Optional:
- `BOT_USERNAME` (default `GEMSERIESTVBOT`)
- `SOURCE_CHANNEL` (default `GEM_SERIES_TJ`, username without @)
- `DATABASE_CHANNEL` (default `@database_gem_series`)
- `DESTINATION_CHANNEL` (default `@afsonaishab`)
- `SUBSCRIPTION_CHANNEL` (default `@tm_score`)
- `CHANNEL_URL`
- `SUBSCRIPTION_URL`
- `SPONSOR_BOT_URL` (empty by default; sponsor is optional)
- `GEM_DB_PATH` (optional; default `/data/gem_series.db` on the attached Storage Bucket)

## One-time MTProto session setup

The user-account listener is needed because the source channel is not owned by this bot and the bot cannot be added there. The encrypted session is stored in `/data/gem_series.db` on the attached Storage Bucket. After the first deployment, open `/owner` on the Space, enter the owner admin key and Telegram phone, then verify the Telegram login code there. The session is encrypted with `TELETHON_SESSION_ENCRYPTION_KEY`. Never paste login codes, admin keys, or session strings into chat or GitHub.

## Telegram permissions

- The Telegram account used for the MTProto listener must already be a member of the source channel.
- That account must be able to post in `@database_gem_series` (make it an administrator there with posting permission).
- `@GEMSERIESTVBOT` must be an administrator in `@database_gem_series` and `@afsonaishab`, with permission to post/copy.
- The bot must be able to check membership in `@tm_score` (make it an administrator there).
- The bot does not need to be an administrator in the source channel.
- Content must be authorized for redistribution.

## Runtime

On startup the app creates `gem_posts` and `gem_listener_sessions` in the persistent SQLite file at `/data/gem_series.db`. Check `/health` for database and listener status. A healthy web process does not mean the MTProto listener is active: `listener_connected` must be true. Existing video deep links use Telegram archive message IDs directly and do not require a database lookup at delivery time.

The attached Storage Bucket keeps the database across Space restarts. It does not keep the Python process running 24/7; Hugging Face sleep/compute limits and Telegram rate limits still apply. The previous Neon database is no longer used by the application.
