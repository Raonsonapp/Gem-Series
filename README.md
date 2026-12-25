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
The VIP price is 20 TJS for 30 days. Payment is manual: the VIP bot creates a separate payment request and offers the existing verified Dushanbe City and Alif Mobi deep-link patterns used by the Diamond-bot project. The amount is fixed at 20.00 TJS and the request reference is unique. The user sends a receipt to the VIP bot; only Telegram user ID `6822119590` can approve or reject it. No payment gateway callback or automatic approval is claimed.

Payment configuration (set on this Space; use the same receiving account values that the account owner has authorized for this bot):
- `RECEIVING_CARD_NUMBER` — receiving card used in the DC payment link.
- `DC_PAY_BASE_URL` — optional, default `https://pay.dc.tj/`.
- `DC_PAY_F1` — optional, default `133`.
- `ALIF_DC_RECEIVING_ACCOUNT` — receiving account/phone used in the Alif Mobi deep link.
- `ALIF_DC_PROVIDER_ID` — optional, default `124`.

The DC and Alif URLs are deep links to the bank payment apps/pages; they are not payment confirmations. The admin must inspect the receipt and confirm the actual incoming transfer before approving a subscription.

### Separate VIP archive channel
Set `VIP_DATABASE_CHANNEL_ID` to the numeric Telegram channel ID for the private VIP archive channel (format usually starts with `-100`). The invite URL is not a valid channel ID and must not be put into this variable. First join the private archive channel with the Telegram account used for the MTProto session, add the VIP bot as an administrator with permission to read/copy posts, and make sure the MTProto account can forward source media into it. In the VIP bot, forward a normal post from that private archive and run `/vip_db_id`; use the returned numeric ID as `VIP_DATABASE_CHANNEL_ID` in Hugging Face Secrets. Free-bot archive remains configured separately through `DATABASE_CHANNEL_ID`.

### VIP source ingestion and publishing
The MTProto listener resolves all seven configured VIP source channels and listens for new posts. It also performs a bounded backfill of recent source history after startup. Direct video posts are archived immediately when their captions contain a recognizable series title and episode number. If a source post includes a Telegram bot deep link with a `start` payload, the importer can attempt the source bot's public start flow using the already-authorized MTProto account and the post's own watch/download buttons. It does not join sponsor channels, bypass subscription gates, or retrieve content that the account is not authorized to access. Unsupported bot flows and gated posts are logged and skipped.

For admin-managed series, send `/series` to the VIP bot, then forward the source banner/post with its title and episode range (for example, `Номи сериал — қисмҳои 1–20`). The bot searches all seven VIP sources, imports the matching episodes, and reports missing numbers. Use `/vip_series`, `/vip_sources`, and `/vip_missing ID` to review the import. After checking the complete episode range, use `/vip_complete ID` to publish one poster/card into the existing destination channel. The card links to the VIP bot, where active subscribers can open the episode list and select any episode.

The VIP bot must be an administrator in the archive and destination channels. The existing free bot and its webhook remain separate. Check `/health` and Space logs after deployment; a GitHub commit does not itself confirm that the Space build or Telegram webhook succeeded.
