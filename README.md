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


## GEM SERIES VIP bot

Optional secrets for the second bot:
- `VIP_BOT_TOKEN` — token from BotFather for `@VIP_Gem_Series_Bot`.
- `VIP_WEBHOOK_SECRET` — a separate random webhook secret (do not reuse `WEBHOOK_SECRET`).
- `VIP_BOT_USERNAME` — optional; the bot username is read from Telegram at startup.

The VIP bot uses the same SQLite database, archive channel and public destination channel as the free bot. Make the VIP bot an administrator with permission to post in the archive channel and destination channel. The MTProto account must already have legitimate access to each of the seven configured VIP source channels and permission to forward/archive the material. The VIP bot itself does not join source channels.

### VIP payments and moderation
The VIP price is 20 TJS for 30 days. Payment is manual: users contact `@ehson_o9` for payment instructions and submit a receipt to the VIP bot. Only Telegram user ID `6822119590` can approve or reject receipts. No card details, PINs or CVVs are collected by the bot.

### VIP source ingestion and publishing
The MTProto listener monitors the seven configured VIP channels for direct video posts whose captions contain a recognizable series title and episode number. Videos are archived in the configured database channel and episode metadata is stored in `vip_series` and `vip_episodes`. The importer does not scrape gated source bots or bypass membership checks; posts that only contain a bot deep-link, or captions that cannot be parsed, are skipped and must be handled manually.

Use `/vip_series` in the VIP bot as admin to list collecting series. After verifying that the complete series is present and episodes are sequential from 1, use `/vip_complete ID` to publish its VIP episode links into the existing destination channel. The command intentionally requires manual completion approval because an absent later episode cannot be inferred safely from an incomplete feed.

The VIP bot must be an administrator in the archive and destination channels. The existing free bot and its webhook remain separate. Check `/health` and Space logs after deployment; a GitHub commit does not itself confirm that the Space build or Telegram webhook succeeded.
