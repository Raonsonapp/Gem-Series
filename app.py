import spaces
import asyncio
import base64
import hashlib
import html
import logging
import time
import os
import httpx
from datetime import datetime, timezone, timedelta
import re
from contextlib import asynccontextmanager

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.enums import ChatMemberStatus
from aiogram.filters import CommandStart, Command
from aiogram.types import BufferedInputFile, BotCommand, BotCommandScopeChat, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon import utils
from telethon.errors import SessionPasswordNeededError, FloodWaitError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from cryptography.fernet import Fernet

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log=logging.getLogger("gem-series")

BOT_TOKEN=os.environ["BOT_TOKEN"]
DB_PATH=os.getenv("GEM_DB_PATH","/data/gem_series.db")
WEBHOOK_SECRET=os.environ["WEBHOOK_SECRET"]
# Hugging Face provides the canonical hostname at runtime. Prefer it over a stale
# manually configured PUBLIC_URL, which can make Telegram receive HTTP 404.
SPACE_HOST=os.getenv("SPACE_HOST","").strip()
_configured_public_url=os.getenv("PUBLIC_URL","").strip().rstrip("/")
PUBLIC_URL=("https://"+SPACE_HOST if SPACE_HOST else _configured_public_url)
if not PUBLIC_URL:
    raise RuntimeError("Set PUBLIC_URL or let Hugging Face provide SPACE_HOST")

API_ID=int(os.environ["TELEGRAM_API_ID"])
API_HASH=os.environ["TELEGRAM_API_HASH"]
BOT_USERNAME=os.getenv("BOT_USERNAME","GEMSERIESTVBOT").lstrip("@")
VIP_BOT_TOKEN=os.getenv("VIP_BOT_TOKEN","").strip()
VIP_WEBHOOK_SECRET=os.getenv("VIP_WEBHOOK_SECRET","").strip()
VIP_BOT_USERNAME=os.getenv("VIP_BOT_USERNAME","VIP_Gem_Series_Bot").lstrip("@")
VIP_ADMIN_ID=6822119590
VIP_SOURCE_CHANNELS=["@HOPECITYFA","@GEMTVmovi24","@GEMSerialseries","@HOPE_CITYFA_PLUS","@uz_j1","@AltiUstuIstanbulICY","@AltiUstuIstanbulDizi_ir"]
vip_bot=Bot(VIP_BOT_TOKEN) if VIP_BOT_TOKEN else None
vip_dp=Dispatcher()
def channel_value(*names, default):
    for name in names:
        value=os.getenv(name,"").strip()
        if value:
            if value.lstrip("-").isdigit():
                return int(value)
            return value if value.startswith("@") else "@"+value
    return default

def channel_id_list(value):
    result=[]
    for part in str(value).replace(";",",").split(","):
        part=part.strip().strip("'").strip('"')
        if not part:
            continue
        if part.startswith("@"):
            part=part[1:].strip()
        if part.lstrip("-").isdigit():
            result.append(int(part))
        else:
            result.append("@"+part)
    return result

SOURCE_CHANNEL=channel_value("SOURCE_CHANNEL_ID","AUTHORIZED_SOURCE_CHANNEL_ID","SOURCE_CHANNEL",default="@GEM_SERIES_TJ")
DATABASE_CHANNEL=channel_value("DATABASE_CHANNEL_ID","DATABASE_CHANNEL",default="@database_gem_series")
VIP_DATABASE_CHANNEL=channel_value("VIP_DATABASE_CHANNEL_ID","VIP_DATABASE_CHANNEL",default="@vip_database_gem_series")
DESTINATION_CHANNEL=channel_value("TARGET_CHANNEL_ID","DESTINATION_CHANNEL_ID","DESTINATION_CHANNEL",default="@afsonaishab")
# GEM SERIES requires only TM SCORE membership; ignore stale extra channel IDs from old Space secrets.
SUBSCRIPTION_CHANNELS=["@tm_score"]
SUBSCRIPTION_CHANNEL=SUBSCRIPTION_CHANNELS[0] if SUBSCRIPTION_CHANNELS else "@tm_score"
DESTINATION_URL=os.getenv("CHANNEL_URL","https://t.me/afsonaishab")
# Public GEM SERIES channel shown to users; never expose the source channel in welcome text.
OWN_CHANNEL_USERNAME=os.getenv("OWN_CHANNEL_USERNAME","afsonaishab").lstrip("@")
OWN_CHANNEL_URL=os.getenv("OWN_CHANNEL_URL",DESTINATION_URL)
SUBSCRIPTION_URL=os.getenv("SUBSCRIPTION_URL","https://t.me/tm_score")
SPONSOR_BOT_URL=os.getenv("SPONSOR_BOT_URL","").strip()
pool=None
user_client=None
pending_login={}
# Telegram may temporarily rate-limit requests to the external free source bot.
source_bot_cooldown_until=0.0
source_bot_cooldown_seconds=0
# Telegram webhook requests are acknowledged quickly; updates are processed by one worker.
update_queue=asyncio.Queue(maxsize=1000)
update_worker_task=None
heartbeat_task=None
update_tasks=set()
processed_update_ids=set()
update_semaphore=asyncio.Semaphore(20)
bot=Bot(BOT_TOKEN)
dp=Dispatcher()

SCHEMA="""
CREATE TABLE IF NOT EXISTS gem_posts(
 source_chat_id INTEGER NOT NULL,
 source_message_id INTEGER NOT NULL,
 source_date TEXT,
 caption TEXT NOT NULL DEFAULT '',
 database_message_id INTEGER,
 published_message_id INTEGER,
 poster_message_id INTEGER,
 status TEXT NOT NULL DEFAULT 'received',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(source_chat_id,source_message_id)
);
CREATE TABLE IF NOT EXISTS gem_listener_sessions(
 session_name TEXT PRIMARY KEY,
 session_data TEXT NOT NULL,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS gem_posts_status_idx ON gem_posts(status);
CREATE TABLE IF NOT EXISTS vip_series(id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT NOT NULL,normalized_title TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'collecting',poster_archive_id INTEGER,expected_count INTEGER,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS vip_episodes(id INTEGER PRIMARY KEY AUTOINCREMENT,series_id INTEGER NOT NULL,source_chat_id INTEGER NOT NULL,source_message_id INTEGER NOT NULL,episode_number INTEGER NOT NULL,duration INTEGER DEFAULT 0,file_size INTEGER DEFAULT 0,fingerprint TEXT,archive_message_id INTEGER,source_date TEXT,status TEXT DEFAULT 'stored',UNIQUE(source_chat_id,source_message_id));
CREATE INDEX IF NOT EXISTS vip_episode_order_idx ON vip_episodes(series_id,episode_number);
CREATE TABLE IF NOT EXISTS vip_payment_requests(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,receipt_file_id TEXT,receipt_type TEXT,payment_method TEXT,amount REAL NOT NULL DEFAULT 20.0,status TEXT DEFAULT 'pending',created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS vip_subscriptions(user_id INTEGER PRIMARY KEY,starts_at TEXT NOT NULL,expires_at TEXT NOT NULL,status TEXT DEFAULT 'active',approved_by INTEGER);
CREATE TABLE IF NOT EXISTS vip_sources(username TEXT PRIMARY KEY,chat_id INTEGER,enabled INTEGER DEFAULT 1);
"""

class SQLitePool:
    """Small asyncpg-compatible surface backed by one persistent SQLite connection."""
    def __init__(self, connection):
        self.connection=connection
        self.lock=asyncio.Lock()
        self.closed=False

    def _sql(self, query, args):
        order=[]
        def sub(match):
            order.append(int(match.group(1))-1)
            return "?"
        sql=re.sub(r"\$(\d+)",sub,query)
        sql=re.sub(r"\bNOW\(\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
        values=tuple(args[i] for i in order) if order else tuple(args)
        values=tuple(v.isoformat() if isinstance(v,datetime) else v for v in values)
        return sql,values

    async def execute(self, query, *args):
        sql,values=self._sql(query,args)
        async with self.lock:
            cursor=await self.connection.execute(sql,values)
            await self.connection.commit()
            return cursor.rowcount

    async def fetchrow(self, query, *args):
        sql,values=self._sql(query,args)
        async with self.lock:
            cursor=await self.connection.execute(sql,values)
            row=await cursor.fetchone()
            return dict(row) if row is not None else None

    async def fetchval(self, query, *args):
        sql,values=self._sql(query,args)
        async with self.lock:
            cursor=await self.connection.execute(sql,values)
            row=await cursor.fetchone()
            return row[0] if row is not None else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def acquire(self):
        return self

    async def close(self):
        if not self.closed:
            await self.connection.close()
            self.closed=True

async def open_database():
    directory=os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory,exist_ok=True)
    connection=await aiosqlite.connect(DB_PATH,timeout=30)
    connection.row_factory=aiosqlite.Row
    await connection.execute("PRAGMA journal_mode=DELETE")
    await connection.execute("PRAGMA synchronous=FULL")
    await connection.execute("PRAGMA busy_timeout=30000")
    await connection.executescript(SCHEMA)
    # Safe in-place migration for databases created before VIP payment options.
    cur=await connection.execute("PRAGMA table_info(vip_payment_requests)")
    columns={row[1] for row in await cur.fetchall()}
    if "payment_method" not in columns:
        await connection.execute("ALTER TABLE vip_payment_requests ADD COLUMN payment_method TEXT")
    cur=await connection.execute("PRAGMA table_info(vip_series)")
    series_columns={row[1] for row in await cur.fetchall()}
    if "poster_archive_id" not in series_columns:
        await connection.execute("ALTER TABLE vip_series ADD COLUMN poster_archive_id INTEGER")
    if "expected_count" not in series_columns:
        await connection.execute("ALTER TABLE vip_series ADD COLUMN expected_count INTEGER")
    if "amount" not in columns:
        await connection.execute("ALTER TABLE vip_payment_requests ADD COLUMN amount REAL NOT NULL DEFAULT 20.0")
    await connection.commit()
    log.info("Persistent SQLite database opened: path=%s",DB_PATH)
    return SQLitePool(connection)

def extract_source_bot_start(msg):
    """Read the free-video deep link from the source post's actual watch button."""
    candidates=[]
    try:
        # Prefer the URL attached to the button labelled "watch".
        for row in (getattr(msg,"buttons",None) or []):
            for button in row:
                label=(getattr(button,"text","") or "").strip().lower()
                url=getattr(button,"url",None) or ""
                if url:
                    priority=0 if any(x in label for x in ("тамошо","смотреть","watch","▶")) else 1
                    candidates.append((priority,url))
        for entity in (getattr(msg,"entities",None) or []):
            url=getattr(entity,"url",None) or ""
            if url:
                candidates.append((2,url))
        candidates.extend((3,url) for url in re.findall(
            r"https?://t\.me/GEMSERIES_ROBOT\?start=[A-Za-z0-9_-]+",
            getattr(msg,"message","") or "",re.I))
    except Exception:
        log.exception("Could not inspect source post watch button")
    for _,url in sorted(candidates,key=lambda item:item[0]):
        match=re.search(
            r"(?:https?://)?t\.me/GEMSERIES_ROBOT\?start=([A-Za-z0-9_-]+)",
            url,re.I)
        if match:
            return match.group(1)
    return None


async def join_sponsor_channel_from_response(response):
    """Join only a Telegram channel explicitly linked in the source bot's sponsor gate."""
    buttons=getattr(response,"buttons",None) or []
    links=[]
    for row in buttons:
        for button in row:
            url=(getattr(button,"url",None) or "").strip()
            label=(getattr(button,"text","") or "").strip().lower()
            if url and "t.me/" in url.lower() and any(x in label for x in (
                "обуна","подпис","subscribe","канал","channel","join"
            )):
                links.append((label,url))
    for label,url in links:
        match=re.search(r"(?:https?://)?t\.me/(?:joinchat/|\+)([A-Za-z0-9_-]+)",url,re.I)
        if match:
            invite_hash=match.group(1)
            try:
                await user_client(ImportChatInviteRequest(invite_hash))
                log.info("SPONSOR AUTO JOIN SUCCESS: private invite joined")
                return True
            except Exception as exc:
                # Already a member is a successful state; other errors are logged.
                if "already" in str(exc).lower() or "participant" in str(exc).lower():
                    return True
                log.warning("SPONSOR AUTO JOIN FAILED: private invite: %s",type(exc).__name__)
                continue
        match=re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{5,})",url,re.I)
        if match and not match.group(1).lower().endswith("bot"):
            username=match.group(1)
            try:
                entity=await user_client.get_entity("@"+username)
                await user_client(JoinChannelRequest(entity))
                log.info("SPONSOR AUTO JOIN SUCCESS: @%s",username)
                return True
            except Exception as exc:
                if "already" in str(exc).lower() or "participant" in str(exc).lower():
                    return True
                log.warning("SPONSOR AUTO JOIN FAILED: @%s: %s",username,type(exc).__name__)
    return False


def source_bot_cooldown_remaining():
    return max(0, int(source_bot_cooldown_until-time.monotonic()))


async def fetch_video_from_source_bot(source_msg):
    """Fetch a free episode, respecting Telegram FloodWait without retry storms."""
    global source_bot_cooldown_until, source_bot_cooldown_seconds
    remaining=source_bot_cooldown_remaining()
    if remaining:
        log.warning("SOURCE BOT COOLDOWN ACTIVE: @GEMSERIES_ROBOT wait_seconds=%s; skipping request",
                    remaining)
        return None, None
    payload=extract_source_bot_start(source_msg)
    if not payload:
        log.warning("Source post %s has no free-bot watch button/link to @GEMSERIES_ROBOT",
                    getattr(source_msg,"id",None))
        return None, None
    source_bot=await user_client.get_entity("@GEMSERIES_ROBOT")
    post_id=getattr(source_msg,"id",None)
    log.info("WATCH FLOW START: bot=@GEMSERIES_ROBOT post=%s payload_present=True",post_id)
    try:
        async with user_client.conversation(source_bot, timeout=25, exclusive=True) as conv:
            await conv.send_message("/start "+payload)
            log.info("WATCH FLOW START COMMAND SENT: post=%s",post_id)
            for attempt in range(1,9):
                try:
                    response=await conv.get_response()
                except asyncio.TimeoutError:
                    log.warning("WATCH FLOW TIMEOUT: post=%s step=%s",post_id,attempt)
                    break
                if is_actual_video(response):
                    log.info("WATCH BUTTON SUCCESS: source post=%s; video_message=%s",
                             post_id,response.id)
                    return response, source_bot
                body=(getattr(response,"message","") or "").strip()
                log.info("WATCH FLOW RESPONSE: post=%s step=%s message_id=%s text=%r",
                         post_id,attempt,getattr(response,"id",None),body[:240])
                buttons=getattr(response,"buttons",None) or []
                # If the free source bot gates the episode behind its sponsor channel,
                # join that explicitly linked channel from the connected Telegram account,
                # then press the source bot's membership-check button.
                body_low=body.lower()
                sponsor_gate=any(word in body_low for word in (
                    "обуна шавед","обуна шав","подпишитесь","подписаться",
                    "subscribe to","join the channel","каналро обуна"
                ))
                if sponsor_gate and buttons:
                    joined=await join_sponsor_channel_from_response(response)
                    if joined:
                        verified=False
                        for ri,row in enumerate(buttons):
                            for ci,button in enumerate(row):
                                label=(getattr(button,"text","") or "").lower()
                                if any(word in label for word in (
                                    "санҷ","провер","check","обуна шудам","подписался"
                                )):
                                    try:
                                        await response.click(ri,ci)
                                        log.info("SPONSOR MEMBERSHIP CHECK CLICKED: post=%s",post_id)
                                        verified=True
                                        break
                                    except Exception:
                                        log.exception("SPONSOR MEMBERSHIP CHECK FAILED: post=%s",post_id)
                            if verified:
                                break
                        if verified:
                            continue
                clicked=False
                for row_index,row in enumerate(buttons):
                    for col_index,button in enumerate(row):
                        label=(getattr(button,"text","") or "").strip()
                        low=label.lower()
                        if any(word in low for word in (
                            "тамошо","смотреть","watch","видео","video","скачать",
                            "download","получить","гирифтан","360","480","720","1080"
                        )):
                            try:
                                log.info("WATCH FLOW CLICK: post=%s step=%s button=%r",
                                         post_id,attempt,label[:100])
                                await response.click(row_index,col_index)
                                clicked=True
                                break
                            except FloodWaitError:
                                raise
                            except Exception:
                                log.exception("WATCH FLOW BUTTON CLICK FAILED: post=%s button=%r",
                                              post_id,label[:100])
                    if clicked:
                        break
                if clicked:
                    continue
                if buttons:
                    labels=[[getattr(button,"text","") for button in row] for row in buttons]
                    log.info("WATCH FLOW BUTTONS NOT MATCHED: post=%s buttons=%r",post_id,labels)
                elif not body:
                    log.info("WATCH FLOW EMPTY NON-VIDEO RESPONSE: post=%s step=%s",post_id,attempt)
    except FloodWaitError as exc:
        wait_seconds=max(1,int(getattr(exc,"seconds",60)))
        source_bot_cooldown_seconds=wait_seconds
        source_bot_cooldown_until=time.monotonic()+wait_seconds
        log.error("SOURCE BOT FLOOD WAIT: @GEMSERIES_ROBOT requires %s seconds; pausing all source-bot requests",
                  wait_seconds)
        return None, source_bot
    except Exception:
        log.exception("Watch-button retrieval failed for source post %s",post_id)
    log.error("WATCH FLOW NO VIDEO: post=%s after up to 8 bot responses",post_id)
    return None, source_bot

def tg_text(value):
    """Normalize escaped line breaks accidentally stored as literal text."""
    return str(value or "").replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", " ")


def published_caption(msg):
    """Render every imported film post in GEM SERIES house style with its own bot deep-link."""
    raw=tg_text(getattr(msg,"message","")).strip()
    source_id=int(utils.get_peer_id(getattr(msg,"chat",None))) if getattr(msg,"chat",None) else int(getattr(msg,"peer_id",0) or 0)
    post_id=int(getattr(msg,"id",0) or 0)
    bot_url=f"https://t.me/{BOT_USERNAME}?start=post_{source_id}_{post_id}"

    # Remove source-channel promotional buttons/links and competitor branding.
    cleaned=[]
    for line in raw.splitlines():
        low=line.lower()
        if any(word in low for word in ("тамошо кардан","тамошо дар gem series","тамошо /","watch","смотреть","гирифтани кисм","гирифтани қисм")):
            continue
        if "╔" in line or "╚" in line or "════" in line or "────" in line:
            continue
        if "истехсоли:" in low or "истеҳсоли:" in low or "t.me/" in low or "https://" in low:
            continue
        # Remove source emoji prefixes: this formatter adds one consistent icon per detail.
        line=re.sub(r"^\s*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*","",line).strip()
        if line:
            cleaned.append(line)

    title=""
    details=[]
    tags=[]
    for line in cleaned:
        if line.startswith("#"):
            tags.append(line)
        elif not title and any(ch.isalpha() for ch in line) and not re.search(r"(қисми?|кисми?|серия)\s*\d+",line,re.I):
            title=line
        else:
            details.append(line)

    out=["🎬 <b>GEM SERIES</b>","━━━━━━━━━━━━━━━━"]
    if title:
        out.append("🍿 <b>"+html.escape(title[:100])+"</b>")
    for line in details[:5]:
        low=line.lower()
        if "қисм" in low or "кисм" in low or "серия" in low:
            icon="🎞"
        elif "дубляж" in low or "озвуч" in low or "забон" in low:
            icon="🎙"
        elif "сифат" in low or "quality" in low:
            icon="💎"
        else:
            icon="📌"
        out.append(icon+" "+html.escape(line[:150]))
    if tags:
        out.append(html.escape(" ".join(tags[:3])))
    out.extend([
        "━━━━━━━━━━━━━━━━",
        "▶️ Тугмаи «ТАМОШО КАРДАН»-ро пахш кунед — видео дар ҳамин бот ба шумо фиристода мешавад."
    ])
    return "\n".join(out)[:1024]

def archive_start_signature(archive_message_id):
    return hashlib.sha256((WEBHOOK_SECRET+"|archive|"+str(int(archive_message_id))).encode()).hexdigest()[:12]

def published_keyboard(msg, archive_message_id):
    archive_id=int(archive_message_id)
    signature=archive_start_signature(archive_id)
    deep_link=f"https://t.me/{BOT_USERNAME}?start=video_{archive_id}_{signature}"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="▶️ ТАМОШО КАРДАН",url=deep_link)
    ]])

def join_archive_keyboard(archive_message_id, signature):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Обуна шудан ба TM SCORE",url=SUBSCRIPTION_URL)],
        [InlineKeyboardButton(text="✅ Санҷидани обуна",
            callback_data=f"watch_archive:{int(archive_message_id)}:{signature}")]
    ])

def join_keyboard(key=None):
    rows=[[InlineKeyboardButton(text="📢 Обуна шудан ба TM SCORE",url=SUBSCRIPTION_URL)]]
    if key:
        rows.append([InlineKeyboardButton(
            text="✅ Санҷидани обуна",
            callback_data=f"check_post:{key[0]}:{key[1]}"
        )])
    else:
        rows.append([InlineKeyboardButton(text="✅ Санҷидани обуна",callback_data="check_subscription")])
    if SPONSOR_BOT_URL:
        rows.append([InlineKeyboardButton(text="🎁 Боти шарик (ихтиёрӣ)",url=SPONSOR_BOT_URL)])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def welcome_keyboard():
    # Keep users inside this bot; the channel is not the video-delivery destination.
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 КАНАЛИ GEM SERIES",url=OWN_CHANNEL_URL)],
        [InlineKeyboardButton(text="📢 Обуна ба TM SCORE",url=SUBSCRIPTION_URL)],
        [InlineKeyboardButton(text="✅ Санҷидани обуна",callback_data="check_subscription")],
        [InlineKeyboardButton(text="📚 КАТАЛОГИ СЕРИАЛҲО",callback_data="catalog_page:0")],
        [InlineKeyboardButton(text="🎬 Сериали охирин",callback_data="latest_series")]
    ])

async def send_latest_video(chat_id):
    if pool is None:
        await bot.send_message(chat_id,
            "🎬 Барои дидани қисмҳои сериал ба канали GEM SERIES гузаред. "
            "Тугмаи «ТАМОШО КАРДАН»-и пости нав видеоро мустақим аз архив мефиристад.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎬 КАНАЛИ GEM SERIES",url=OWN_CHANNEL_URL)]
            ]))
        return False
    row=await pool.fetchrow("""
      SELECT database_message_id,caption FROM gem_posts
      WHERE status='published' AND database_message_id IS NOT NULL
      ORDER BY source_date DESC NULLS LAST, source_message_id DESC LIMIT 1
    """)
    if not row:
        await bot.send_message(chat_id,"🎬 Ҳоло сериал дастрас нест. Қисмҳои нави ройгон пас аз ворид шудан дар ҳамин ҷо пайдо мешаванд.")
        return False
    await bot.copy_message(chat_id=chat_id,from_chat_id=DATABASE_CHANNEL,
        message_id=row["database_message_id"],caption=row["caption"] or None,parse_mode="HTML")
    return True


def catalog_title(caption):
    raw=tg_text(caption)
    for line in raw.splitlines():
        line=line.strip()
        low=line.lower()
        if not line or line.startswith("#") or "gem series" in low:
            continue
        if re.search(r"(қисми?|кисми?|серия)\\s*\\d+",low):
            continue
        if any(x in low for x in ("дубляж","сифат","quality","t.me/","https://","тамошо кардан")):
            continue
        line=re.sub(r"^\s*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*","",line).strip()
        if line:
            return line[:100]
    return "Сериали бе ном"

async def show_series_catalog(chat_id, page=0, edit_message=None):
    rows=await pool.fetch("""
      SELECT source_chat_id,source_message_id,caption,database_message_id,source_date
      FROM gem_posts WHERE status='published' AND database_message_id IS NOT NULL
      ORDER BY source_date DESC NULLS LAST, source_message_id DESC
    """)
    groups={}
    for row in rows:
        title=catalog_title(row["caption"] or "")
        key=normalize_series_name(title) or str(row["source_message_id"])
        groups.setdefault(key,{"title":title,"episodes":[]})
        groups[key]["episodes"].append(row)
    items=sorted(groups.values(),key=lambda x:max(int(e["source_message_id"]) for e in x["episodes"]),reverse=True)
    per_page=8
    total_pages=max(1,(len(items)+per_page-1)//per_page)
    page=max(0,min(int(page),total_pages-1))
    chunk=items[page*per_page:(page+1)*per_page]
    lines=["📚 <b>КАТАЛОГИ GEM SERIES</b>","━━━━━━━━━━━━━━━━"]
    markup=[]
    for item in chunk:
        count=len(item["episodes"])
        lines.append(f"🎬 <b>{html.escape(item['title'])}</b> — {count} қисм")
        latest=item["episodes"][0]
        markup.append([InlineKeyboardButton(text=f"▶️ {item['title'][:42]} ({count})",
            callback_data=f"catalog_series:{latest['source_chat_id']}:{latest['source_message_id']}")])
    if not chunk:
        lines.append("Ҳоло ягон сериал дастрас нест.")
    nav=[]
    if page>0: nav.append(InlineKeyboardButton(text="⬅️ Пеш",callback_data=f"catalog_page:{page-1}"))
    nav.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}",callback_data="catalog_noop"))
    if page+1<total_pages: nav.append(InlineKeyboardButton(text="Баъдӣ ➡️",callback_data=f"catalog_page:{page+1}"))
    if nav: markup.append(nav)
    markup.append([InlineKeyboardButton(text="🎬 Канали GEM SERIES",url=OWN_CHANNEL_URL)])
    keyboard=InlineKeyboardMarkup(inline_keyboard=markup)
    body="\\n".join(lines)
    if edit_message:
        await edit_message.edit_text(body,parse_mode="HTML",reply_markup=keyboard)
    else:
        await bot.send_message(chat_id,body,parse_mode="HTML",reply_markup=keyboard)

@dp.callback_query(lambda q: (q.data or "").startswith(("catalog_page:","catalog_series:")) or q.data=="catalog_noop")
async def catalog_callback(query:CallbackQuery):
    if query.data=="catalog_noop":
        await query.answer()
        return
    await query.answer()
    try:
        if query.data.startswith("catalog_page:"):
            await show_series_catalog(query.message.chat.id,int(query.data.split(":",1)[1]),query.message)
            return
        _,chat_id,message_id=query.data.split(":")
        rows=await pool.fetch("""
          SELECT source_message_id,caption,database_message_id FROM gem_posts
          WHERE source_chat_id=$1 AND status='published' AND database_message_id IS NOT NULL
          ORDER BY source_date DESC NULLS LAST, source_message_id DESC
        """,int(chat_id))
        chosen=None
        for row in rows:
            if int(row["source_message_id"])==int(message_id):
                chosen=normalize_series_name(catalog_title(row["caption"] or ""))
                break
        episodes=[r for r in rows if chosen and normalize_series_name(catalog_title(r["caption"] or ""))==chosen]
        if not episodes:
            await query.message.answer("⚠️ Қисмҳои ин сериал ҳоло дастрас нестанд.")
            return
        title=catalog_title(episodes[0]["caption"] or "")
        lines=[f"🎬 <b>{html.escape(title)}</b>","━━━━━━━━━━━━━━━━","Қисмро интихоб кунед:"]
        buttons=[]
        for row in episodes[:30]:
            match=re.search(r"(?:қисми?|кисми?|серия)\\s*(\\d+)",row["caption"] or "",re.I)
            ep=match.group(1) if match else str(len(buttons)+1)
            aid=int(row["database_message_id"])
            buttons.append([InlineKeyboardButton(text=f"▶️ Қисми {ep}",
                url=f"https://t.me/{BOT_USERNAME}?start=video_{aid}_{archive_start_signature(aid)}")])
        buttons.append([InlineKeyboardButton(text="⬅️ Бозгашт ба каталог",callback_data="catalog_page:0")])
        await query.message.answer("\\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    except Exception:
        log.exception("Series catalog callback failed")
        await query.message.answer("❌ Каталог ҳоло кушода нашуд. Каме пас такрор кунед.")

@dp.callback_query(lambda query: query.data in {"check_subscription","latest_series"} or (query.data or "").startswith(("check_post:","watch_archive:")))
async def check_subscription_callback(query: CallbackQuery):
    # Acknowledge the button immediately so Telegram does not keep it spinning.
    post_key = None
    archive_watch = None
    wants_latest = query.data == "latest_series"
    if (query.data or "").startswith("watch_archive:"):
        try:
            _, archive_id, signature = query.data.split(":", 2)
            archive_id=int(archive_id)
            if not __import__("hmac").compare_digest(signature,archive_start_signature(archive_id)):
                await query.answer("Истиноди видео нодуруст аст.",show_alert=True)
                return
            archive_watch=archive_id
        except (TypeError,ValueError):
            await query.answer("Дархост нодуруст аст.",show_alert=True)
            return
    if (query.data or "").startswith("check_post:"):
        try:
            _, chat_id, message_id = query.data.split(":", 2)
            post_key = (int(chat_id), int(message_id))
        except (TypeError, ValueError):
            await query.answer("Дархост нодуруст аст.", show_alert=True)
            return

    await query.answer("Санҷида мешавад...")
    is_subscribed = await subscription_ok(query.from_user.id)
    if not query.message:
        return

    if not is_subscribed:
        keyboard=join_archive_keyboard(archive_watch,archive_start_signature(archive_watch)) if archive_watch else join_keyboard(post_key)
        await query.message.edit_text(
            tg_text("🔒 Барои гирифтани сериал аввал ба канали TM SCORE обуна шавед.\n\nПас аз обуна тугмаи «Санҷидани обуна»-ро пахш кунед."),
            reply_markup=keyboard)
        return

    if archive_watch is not None:
        await query.message.edit_text(tg_text("✅ Обуна тасдиқ шуд!\n\n🎬 Видео ба шумо фиристода мешавад."),reply_markup=None)
        try:
            await bot.copy_message(chat_id=query.message.chat.id,from_chat_id=DATABASE_CHANNEL,
                message_id=archive_watch)
        except Exception:
            log.exception("Direct archive delivery after subscription failed: user=%s archive=%s",
                          query.from_user.id,archive_watch)
            await query.message.answer("❌ Видео ҳоло фиристода нашуд. Лутфан каме пас кӯшиш кунед.")
        return

    if post_key:
        row = await pool.fetchrow(
            "SELECT database_message_id,caption FROM gem_posts WHERE source_chat_id=$1 AND source_message_id=$2 AND status='published'",
            *post_key
        )
        if not row or not row["database_message_id"]:
            await query.message.answer(
                "✅ Обуна тасдиқ шуд, аммо ин видео ҳоло дар база дастрас нест. Лутфан баъдтар кӯшиш кунед."
            )
            return
        await query.message.edit_text(tg_text("✅ Обуна тасдиқ шуд!\\n\\n🎬 Сериал ба шумо фиристода мешавад."),reply_markup=None)
        await bot.copy_message(
            chat_id=query.message.chat.id,
            from_chat_id=DATABASE_CHANNEL,
            message_id=row["database_message_id"],caption=row["caption"] or None,parse_mode="HTML"
        )
        return

    await query.message.edit_text(
        tg_text("✅ Обунаи шумо тасдиқ шуд!\\n\\n🎬 Акнун метавонед сериалҳоро аз GEM SERIES гиред."),
        reply_markup=None)
    if wants_latest:
        try:
            await send_latest_video(query.message.chat.id)
        except Exception:
            log.exception("Could not send latest series: user=%s",query.from_user.id)
            await query.message.answer("❌ Сериал ҳоло фиристода нашуд. Баъдтар аз нав кӯшиш кунед.")
        return

def is_actual_video(msg):
    """Accept only a playable video file, not poster photos or ordinary documents."""
    if not msg or not getattr(msg, "media", None):
        return False
    try:
        if getattr(msg, "video", None):
            return True
        file_obj=getattr(msg, "file", None)
        mime=(getattr(file_obj, "mime_type", "") or "").lower()
        if mime.startswith("video/"):
            return True
        document=getattr(msg, "document", None)
        if document:
            from telethon.tl.types import DocumentAttributeVideo
            return any(isinstance(attr, DocumentAttributeVideo)
                       for attr in (getattr(document, "attributes", None) or []))
    except Exception:
        log.exception("Could not inspect source media type")
    return False


def source_bot_usernames(msg):
    """Collect Telegram bot usernames linked by the source post, including inline buttons."""
    found=set()
    text=(getattr(msg, "message", "") or "")
    candidates=[text]
    try:
        for row in (getattr(msg, "buttons", None) or []):
            for button in row:
                candidates.extend([
                    getattr(button, "url", "") or "",
                    getattr(button, "text", "") or ""
                ])
        for entity in (getattr(msg, "entities", None) or []):
            candidates.extend([
                getattr(entity, "url", "") or "",
                getattr(entity, "text", "") or ""
            ])
    except Exception:
        log.exception("Could not inspect source bot links")
    joined=" ".join(candidates).lower()
    for username in ("gemseries_robot", "gemseriesvip_bot"):
        if re.search(r"(?<![a-z0-9_])"+re.escape(username)+r"(?![a-z0-9_])", joined):
            found.add(username)
    return found


def is_free_source_post(msg):
    """Accept playable source posts unless they are explicitly VIP/paid."""
    users=source_bot_usernames(msg)
    if "gemseriesvip_bot" in users:
        return False
    text=(getattr(msg, "message", "") or "").lower()
    paid_markers=(
        "пулаки", "пулӣ", "платный", "платная", "платное",
        "paid", "premium", "vip", "vip only", "обунаи пулак",
        "танҳо пулак", "только платно"
    )
    if any(marker in text for marker in paid_markers):
        return False
    # Some source posts do not contain a free-bot button or username.
    # Do not reject those by default; only explicit VIP/paid posts are excluded.
    return True

def extract_series_title(msg):
    """Extract the series name from the source post for TMDB poster lookup."""
    raw=vip_message_text(msg).strip()
    raw=raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩","01234567890123456789"))
    for line in raw.splitlines():
        line=re.sub(r"^\s*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*","",line).strip()
        low=line.lower()
        if not line or line.startswith("#") or "t.me/" in low or "https://" in low:
            continue
        if re.search(r"(қисми?|кисми?|серия|قسمت(?:ها|های)?|اپیزود)\s*[0-9۰-۹٠-٩]+",low):
            continue
        if any(word in low for word in ("дубляж","دوبله","زیرنویس","کیفیت","کارگردان","قسمت","اپیزود","فصل","استودیو","دانلود","تماشا","تولید","истехсол","истеҳсол","сифат","quality","тамошо кардан")):
            continue
        return line[:120]
    return ""

async def fetch_tmdb_poster(msg):
    """Find the TV series poster on TMDB using the configured private API key."""
    api_key=os.getenv("TMDB_API_KEY","").strip()
    if not api_key:
        log.warning("TMDB_API_KEY is not configured; falling back to source poster")
        return None
    title=extract_series_title(msg)
    if not title:
        log.warning("Could not extract series title for TMDB poster lookup")
        return None
    try:
        async with httpx.AsyncClient(timeout=20.0,follow_redirects=True) as client:
            response=await client.get(
                "https://api.themoviedb.org/3/search/tv",
                params={"api_key":api_key,"query":title,"language":"en-US","include_adult":"false"}
            )
            response.raise_for_status()
            results=response.json().get("results") or []
            if not results:
                response=await client.get(
                    "https://api.themoviedb.org/3/search/movie",
                    params={"api_key":api_key,"query":title,"language":"en-US","include_adult":"false"}
                )
                response.raise_for_status()
                results=response.json().get("results") or []
            if not results or not results[0].get("poster_path"):
                log.warning("TMDB has no poster for title=%r",title)
                return None
            poster_url="https://image.tmdb.org/t/p/w780"+results[0]["poster_path"]
            image_response=await client.get(poster_url)
            image_response.raise_for_status()
            image_bytes=image_response.content
            if not image_bytes:
                return None
            log.info("TMDB poster downloaded for title=%r tmdb_id=%s",title,results[0].get("id"))
            return image_bytes
    except Exception:
        log.exception("TMDB poster lookup failed for title=%r; using source poster",title)
        return None


async def process_source_message(msg, source_entity, source_id):
    if not msg or getattr(msg,"out",False):
        return False
    if not is_free_source_post(msg):
        log.info("Skipped explicitly paid/VIP source post: %s/%s",source_id,getattr(msg,"id",None))
        return False

    source_mid=int(msg.id)
    exists=await pool.fetchrow(
      "SELECT status,published_message_id,poster_message_id FROM gem_posts WHERE source_chat_id=$1 AND source_message_id=$2",
      source_id,source_mid)
    existing_archive_id=None
    if exists and exists["status"]=="published":
        # A DB row is not proof that the public post still exists: admins may delete
        # it manually. Check Telegram itself, then republish if the post is gone.
        public_post=None
        public_id=exists["published_message_id"] or exists["poster_message_id"]
        if public_id:
            try:
                public_post=await user_client.get_messages(DESTINATION_CHANNEL,ids=int(public_id))
            except Exception:
                log.exception("Could not verify existing public post %s/%s",source_id,source_mid)
                return False
        if public_post:
            log.info("PUBLIC POST STILL EXISTS: source=%s/%s published_message_id=%s",
                     source_id,source_mid,public_id)
            return False
        existing_archive_id=await pool.fetchval(
            "SELECT database_message_id FROM gem_posts WHERE source_chat_id=$1 AND source_message_id=$2",
            source_id,source_mid)
        log.info("PUBLIC POST WAS DELETED: source=%s/%s; checking archive=%s",
                 source_id,source_mid,existing_archive_id)
        # The archive copy may also have been deleted. Verify it now; if missing,
        # clear the stale DB pointer and fetch the episode again from the source.
        if existing_archive_id:
            try:
                archived_existing=await user_client.get_messages(
                    DATABASE_CHANNEL,ids=int(existing_archive_id))
                if not is_actual_video(archived_existing):
                    log.warning("ARCHIVE COPY MISSING/INVALID: source=%s/%s archive_id=%s; refetching from source",
                                source_id,source_mid,existing_archive_id)
                    existing_archive_id=None
            except Exception:
                log.exception("Could not verify archive copy; will refetch source episode: source=%s/%s",
                              source_id,source_mid)
                existing_archive_id=None
        await pool.execute("""
          UPDATE gem_posts SET status='received',published_message_id=NULL,
          poster_message_id=NULL,database_message_id=$3
          WHERE source_chat_id=$1 AND source_message_id=$2
        """,source_id,source_mid,existing_archive_id)

    # Prefer a playable video attached to the channel post. If it is only a
    # poster/announcement, request the linked free episode from GEMSERIES_ROBOT.
    media_msg=msg
    media_entity=source_entity
    direct_video=is_actual_video(msg)
    watch_payload=extract_source_bot_start(msg)
    log.info("IMPORT CANDIDATE: source=%s/%s direct_video=%s watch_button_payload=%s reuse_archive=%s",
             source_id,source_mid,direct_video,bool(watch_payload),bool(existing_archive_id))
    if not existing_archive_id and not direct_video:
        media_msg,media_entity=await fetch_video_from_source_bot(msg)
        if not media_msg or not media_entity:
            log.error("IMPORT STOP: no playable video obtained for source=%s/%s; direct_video=%s watch_button_payload=%s",
                      source_id,source_mid,direct_video,bool(watch_payload))
            return False

    await pool.execute("""
      INSERT INTO gem_posts(source_chat_id,source_message_id,source_date,caption,status)
      VALUES($1,$2,$3,$4,'processing')
      ON CONFLICT(source_chat_id,source_message_id) DO UPDATE
      SET status='processing', caption=EXCLUDED.caption
      WHERE gem_posts.status <> 'published'
    """,source_id,source_mid,msg.date,published_caption(msg))
    try:
        if existing_archive_id:
            archive_id=int(existing_archive_id)
            archived_check=await user_client.get_messages(DATABASE_CHANNEL,ids=archive_id)
            if not is_actual_video(archived_check):
                raise RuntimeError(f"Previously archived video {archive_id} is missing or invalid")
            log.info("Reusing existing archive video: source=%s/%s archive_message_id=%s",
                     source_id,source_mid,archive_id)
        else:
            archived=await user_client.forward_messages(
                entity=DATABASE_CHANNEL, messages=media_msg, from_peer=media_entity
            )
            if isinstance(archived,list):
                archived=archived[0]
            archive_id=int(archived.id)
            archived_check=await user_client.get_messages(DATABASE_CHANNEL,ids=archive_id)
        # Verify that the archive message is a real playable video before publishing its poster.
        if not is_actual_video(archived_check):
            raise RuntimeError(
                f"Archive message {archive_id} is not a playable video; refusing to publish a broken watch button"
            )
        log.info("Verified archived video: source=%s/%s archive_message_id=%s mime=%s",
                 source_id,source_mid,archive_id,
                 getattr(getattr(archived_check,"file",None),"mime_type",None))
        # Public channel gets poster + metadata only; the video stays in the private archive.
        # Preserve the source channel's own banner/poster as the primary artwork.
        poster_bytes=None
        try:
            if getattr(msg,"photo",None):
                poster_bytes=await user_client.download_media(msg.photo,file=bytes)
            if not poster_bytes and getattr(media_msg,"photo",None):
                poster_bytes=await user_client.download_media(media_msg.photo,file=bytes)
            if not poster_bytes:
                poster_bytes=await user_client.download_media(media_msg,file=bytes,thumb=-1)
        except Exception:
            log.exception("Source poster extraction failed for %s/%s",source_id,source_mid)
        # TMDB is only a fallback when the original source post has no usable image.
        if not poster_bytes:
            poster_bytes=await fetch_tmdb_poster(msg)
        caption=published_caption(msg)
        if poster_bytes:
            sent=await bot.send_photo(chat_id=DESTINATION_CHANNEL,
                photo=BufferedInputFile(poster_bytes,filename=f"gem-{source_mid}.jpg"),
                caption=caption,parse_mode="HTML",reply_markup=published_keyboard(msg,archive_id))
        else:
            log.warning("No poster available; publishing metadata-only card for %s/%s",source_id,source_mid)
            sent=await bot.send_message(chat_id=DESTINATION_CHANNEL,text=caption,
                parse_mode="HTML",reply_markup=published_keyboard(msg,archive_id))
        await pool.execute("""
          UPDATE gem_posts SET database_message_id=$3,published_message_id=$4,
          poster_message_id=$4,status='published'
          WHERE source_chat_id=$1 AND source_message_id=$2
        """,source_id,source_mid,archive_id,sent.message_id)
        log.info("Published source post %s/%s using media from %s",
                 source_id,source_mid,getattr(media_entity,"username",None) or str(media_entity))
        return True
    except Exception:
        await pool.execute("""
          UPDATE gem_posts SET status='error'
          WHERE source_chat_id=$1 AND source_message_id=$2 AND status <> 'published'
        """,source_id,source_mid)
        log.exception("Import failed for %s/%s",source_id,source_mid)
        return False

async def import_source_message(event):
    try:
        source_entity=await user_client.get_entity(SOURCE_CHANNEL)
        source_id=int(event.chat_id)
        await process_source_message(event.message,source_entity,source_id)
    except Exception:
        log.exception("Could not process incoming source post")

async def import_free_since_start(source_entity):
    """Backfill eligible free episodes published from 2026-11-10 onward."""
    source_id=int(utils.get_peer_id(source_entity))
    cutoff=datetime(2026,11,10,0,tzinfo=timezone(timedelta(hours=5)))
    scanned=published=skipped=duplicates=failed=0
    log.info("Starting free-series backfill from %s UTC",cutoff.isoformat())
    async for msg in user_client.iter_messages(source_entity,reverse=True,offset_date=cutoff):
        scanned += 1
        if getattr(msg,"out",False) or not (is_actual_video(msg) or extract_source_bot_start(msg)):
            continue
        if not is_free_source_post(msg):
            skipped += 1
            continue
        try:
            log.info("BACKFILL ITEM: source=%s message=%s direct_video=%s watch_button=%s",
                     source_id,msg.id,is_actual_video(msg),bool(extract_source_bot_start(msg)))
            existing=await pool.fetchrow(
                "SELECT status,poster_message_id FROM gem_posts WHERE source_chat_id=$1 AND source_message_id=$2",
                source_id,int(msg.id))
            if existing and existing["status"]=="published" and existing["poster_message_id"]:
                duplicates += 1
                log.info("BACKFILL DUPLICATE SKIPPED: source=%s message=%s",source_id,msg.id)
                continue
            if await process_source_message(msg,source_entity,source_id):
                published += 1
            else:
                failed += 1
                log.warning("BACKFILL IMPORT FAILED: source=%s message=%s",
                            source_id,msg.id)
                remaining=source_bot_cooldown_remaining()
                if remaining:
                    log.error("BACKFILL PAUSED: Telegram FloodWait active for %s seconds; stopping scan to prevent repeated requests",
                              remaining)
                    break
        except Exception:
            failed += 1
            log.exception("Backfill item failed: source=%s message=%s",source_id,msg.id)
        if scanned % 25 == 0:
            log.info("Backfill progress: scanned=%s published=%s duplicates=%s skipped_paid=%s failed=%s",
                     scanned,published,duplicates,skipped,failed)
    log.info("BACKFILL FINISHED: scanned=%s published=%s duplicates=%s skipped_paid=%s failed=%s",
             scanned,published,duplicates,skipped,failed)


async def mtproto_connection_supervisor(client):
    """Keep one authorized MTProto client alive across transient network failures."""
    fatal_auth_errors={
        "AuthKeyDuplicatedError","AuthKeyUnregisteredError","SessionRevokedError",
        "UserDeactivatedError","UserDeactivatedBanError"
    }
    retry_delay=5
    while client is user_client:
        try:
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                log.error("MTProto session is not authorized; owner must reconnect once at /owner.")
                return
            retry_delay=5
            log.info("MTProto supervisor: listener connected; waiting for disconnect.")
            await client.run_until_disconnected()
            if client is not user_client:
                return
            log.warning("MTProto connection ended; reconnecting after a short delay.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_name=type(exc).__name__
            if error_name in fatal_auth_errors:
                log.exception("MTProto authorization is invalid/revoked (%s). Stop other clients and re-authorize once at /owner.",error_name)
                return
            log.exception("Temporary MTProto connection error (%s); retrying in %s seconds.",error_name,retry_delay)
        await asyncio.sleep(retry_delay)
        retry_delay=min(retry_delay*2,120)
        if client is not user_client:
            return


async def start_mtproto_listener():
    global user_client
    if user_client and user_client.is_connected():
        await user_client.disconnect()
    user_client=None
    row=await pool.fetchrow(
      "SELECT session_data FROM gem_listener_sessions WHERE session_name='gem-series-user'")
    if not row:
        log.error("No MTProto session in persistent SQLite. Complete Telegram setup once at /owner.")
        return
    try:
        session_data=session_cipher().decrypt(row["session_data"].encode("ascii")).decode("utf-8")
    except Exception:
        log.exception("Stored MTProto session could not be decrypted; check TELETHON_SESSION_ENCRYPTION_KEY.")
        return
    user_client=TelegramClient(StringSession(session_data),API_ID,API_HASH)
    try:
        await user_client.connect()
    except Exception as exc:
        log.exception("MTProto listener connection failed (%s). Listener disabled; bot services will continue. Re-authorize from /owner only after stopping every other process using this session.",type(exc).__name__)
        try:
            await user_client.disconnect()
        except Exception:
            pass
        user_client=None
        return
    if not await user_client.is_user_authorized():
        log.error("Stored Telegram session is no longer authorized; reconnect once at /owner.")
        await user_client.disconnect()
        user_client=None
        return
    source_entity=await user_client.get_entity(SOURCE_CHANNEL)
    user_client.add_event_handler(import_source_message,events.NewMessage(chats=source_entity))
    vip_entities=[]
    for username in VIP_SOURCE_CHANNELS:
        try:
            ent=await user_client.get_entity(username); vip_entities.append(ent)
            await pool.execute("INSERT INTO vip_sources(username,chat_id,enabled) VALUES($1,$2,1) ON CONFLICT(username) DO UPDATE SET chat_id=excluded.chat_id,enabled=1",username,int(utils.get_peer_id(ent)))
        except Exception as exc: log.warning("VIP source unavailable %s: %s",username,type(exc).__name__)
    if vip_entities: user_client.add_event_handler(import_vip_source_message,events.NewMessage(chats=vip_entities))
    log.info("VIP source listener ready: %s/%s",len(vip_entities),len(VIP_SOURCE_CHANNELS))
    if vip_entities: asyncio.create_task(vip_backfill_sources(),name="gem-vip-source-backfill")
    log.info("MTProto listener connected for source @%s",str(SOURCE_CHANNEL).lstrip("@"))
    asyncio.create_task(mtproto_connection_supervisor(user_client),name="mtproto-connection-supervisor")
    if os.getenv("BACKFILL_FROM_2026_11_10","true").lower() in {"1","true","yes"}:
        asyncio.create_task(import_free_since_start(source_entity),name="gem-series-backfill")

async def subscription_ok(user_id):
    """Check membership in the required public channel, including restricted-but-still-member users."""
    for channel in SUBSCRIPTION_CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            status = member.status
            is_member = (
                status in {
                    ChatMemberStatus.MEMBER,
                    ChatMemberStatus.ADMINISTRATOR,
                    ChatMemberStatus.CREATOR,
                }
                or (
                    status == ChatMemberStatus.RESTRICTED
                    and bool(getattr(member, "is_member", False))
                )
            )
            log.info(
                "Membership result: user=%s channel=%r status=%s is_member=%s",
                user_id, channel, status, getattr(member, "is_member", None)
            )
            if not is_member:
                return False
        except Exception as exc:
            log.exception(
                "Membership API check failed: user=%s channel=%r",
                user_id, channel
            )
            return False
    return True


# Owner-only manual import: /series, then forward the exact series announcement post.
series_import_waiting=set()

def extract_episode_numbers(text):
    """Return every episode number expressed in a banner/caption, including ranges."""
    raw=tg_text(text).lower()
    raw=raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩","01234567890123456789"))
    episodes=set()
    # Tajik channel captions commonly use both ҚИСМИ and КИСМИ.
    # Accept Cyrillic К/Қ, Russian СЕРИЯ, and Persian episode labels.
    label=r"(?:[қк](?:и|ы)см(?:и|ҳо|хо)?|قسمت(?:ها|های)?|اپیزод(?:ها)?|قسم(?:ت)?|серия(?:ҳо)?)"
    # Forms: "қисмҳои 1-5", "серия 1, 2 ва 3", and repeated labels.
    for match in re.finditer(label+r"\s*(?:№|#)?\s*(\d+)(?:\s*(?:-|–|—|то)\s*(\d+))?",raw,re.I):
        first=int(match.group(1))
        last=int(match.group(2)) if match.group(2) else first
        if 0 < first <= 500 and 0 < last <= 500:
            episodes.update(range(min(first,last),max(first,last)+1))
        # Also accept a list immediately after the first number.
        tail=raw[match.end():]
        list_match=re.match(r"\s*[,;/ ва&]+\s*(\d+(?:\s*[,;/ ва&]+\s*\d+)*)",tail,re.I)
        if list_match:
            episodes.update(int(n) for n in re.findall(r"\d+",list_match.group(1)) if 0 < int(n) <= 500)
    # Reverse form: "1-5 қисм" / "1, 2, 3 серия".
    for match in re.finditer(r"(\d+)\s*(?:-|–|—|то)\s*(\d+)\s*"+label,raw,re.I):
        first,last=map(int,match.groups())
        if 0 < first <= 500 and 0 < last <= 500:
            episodes.update(range(min(first,last),max(first,last)+1))
    return episodes

def parse_series_request(text):
    raw=tg_text(text).strip()
    if not raw:
        return None, None
    episodes=extract_episode_numbers(raw)
    if not episodes:
        return None,None
    lines=[]
    for line in raw.splitlines():
        line=re.sub(r"^\s*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*","",line).strip()
        low=line.lower()
        if not line or line.startswith("#") or extract_episode_numbers(line):
            continue
        if any(x in low for x in ("дубляж","сифат","качество","истеҳсол","истехсол","t.me/","https://")):
            continue
        lines.append(line)
    return (lines[0][:120] if lines else None),episodes

def normalize_series_name(value):
    return re.sub(r"[^a-zа-яёғқҳҷӯӣўءاآبتثجحخدذرزسشصضطظعغفقکلمنوهیپچژگک0-9]+","",str(value or "").lower())

@dp.message(lambda message: (message.text or "").strip().split("@",1)[0] == "/series")
async def series_command(message:Message):
    if not user_client or not user_client.is_connected():
        await message.answer("❌ Пайвасти канали манбаъ фаъол нест.")
        return
    owner=await user_client.get_me()
    if not owner or message.from_user.id != owner.id:
        await message.answer("⛔ Ин фармон танҳо барои соҳиби бот аст.")
        return
    series_import_waiting.add(message.from_user.id)
    await message.answer("🎬 Баннер ё пости аслии сериалро аз канал ба ман Forward кун. Ном ва рақами қисмҳо бояд дар caption бошанд.")

@dp.message(lambda message: bool(message.from_user and message.from_user.id in series_import_waiting))
async def series_import_request(message:Message):
    owner=await user_client.get_me() if user_client and user_client.is_connected() else None
    if not owner or message.from_user.id != owner.id:
        return
    raw=message.caption or message.text or ""
    # Resolve the original forwarded channel post when Telegram supplies its origin.
    origin=getattr(message,"forward_origin",None)
    origin_mid=getattr(origin,"message_id",None)
    origin_chat=getattr(origin,"chat",None)
    if origin_chat and origin_mid:
        try:
            source_post=await user_client.get_messages(SOURCE_CHANNEL,ids=int(origin_mid))
            if source_post and getattr(source_post,"message",None):
                raw=source_post.message
        except Exception:
            log.exception("Could not resolve forwarded source post: origin_message_id=%s",origin_mid)
    title,episodes=parse_series_request(raw)
    log.info("MANUAL SERIES INPUT: user=%s caption_present=%s origin_message_id=%s parsed_title=%r parsed_episodes=%r raw=%r",
             message.from_user.id if message.from_user else None,bool(message.caption),origin_mid,title,
             sorted(episodes) if episodes else None,raw[:500])
    if not title or not episodes:
        await message.answer("⚠️ Матни пости фиристода хонда нашуд. Пости аслиро аз @GEM_SERIES_TJ бо caption-и пурра Forward кун.")
        return
    series_import_waiting.discard(message.from_user.id)
    await message.answer("🔎 Ҷустуҷӯ: <b>"+html.escape(title)+"</b> | қисмҳои "+", ".join(map(str,sorted(episodes)))+"\nЛутфан интизор шав...",parse_mode="HTML")
    try:
        source=await user_client.get_entity(SOURCE_CHANNEL)
        source_id=int(utils.get_peer_id(source))
        wanted=normalize_series_name(title)
        found={}
        scanned=0
        async for candidate in user_client.iter_messages(source,limit=10000):
            scanned += 1
            body=tg_text(getattr(candidate,"message",""))
            if getattr(candidate,"out",False):
                continue
            # Only import a real episode post, not the announcement/banner itself.
            if not (is_actual_video(candidate) or extract_source_bot_start(candidate)):
                continue
            candidate_title=extract_series_title(candidate)
            candidate_norm=normalize_series_name(candidate_title)
            body_norm=normalize_series_name(body)
            title_matches=(
                bool(candidate_norm)
                and (candidate_norm == wanted or wanted in candidate_norm or candidate_norm in wanted)
            ) or (len(wanted) >= 8 and wanted in body_norm)
            if not title_matches:
                continue
            candidate_episodes=extract_episode_numbers(body)
            for number in episodes.intersection(candidate_episodes):
                if number not in found:
                    found[number]=candidate
                    log.info("MANUAL SERIES MATCH: title=%r episode=%s source_message=%s direct_video=%s watch_button=%s",
                             title,number,candidate.id,is_actual_video(candidate),bool(extract_source_bot_start(candidate)))
            if episodes.issubset(found):
                break
        log.info("MANUAL SERIES SCAN FINISHED: title=%r scanned=%s requested=%s found=%s",
                 title,scanned,sorted(episodes),sorted(found))
        missing=sorted(episodes-set(found))
        imported=[]
        for number in sorted(found):
            ok=await process_source_message(found[number],source,source_id)
            if ok:
                imported.append(number)
            else:
                row=await pool.fetchrow("SELECT status FROM gem_posts WHERE source_chat_id=$1 AND source_message_id=$2",source_id,int(found[number].id))
                if row and row["status"]=="published":
                    imported.append(number)
        result="✅ Ворид шуд: "+(", ".join(map(str,imported)) if imported else "ҳеҷ кадом")
        if missing:
            result+="\n⚠️ Дар канал ёфт нашуд: "+", ".join(map(str,missing))
        await message.answer(result)
    except Exception:
        log.exception("Manual /series import failed")
        await message.answer("❌ Воридкунии сериал ноком шуд. Хатогӣ дар лог сабт шуд.")
        
@dp.message(CommandStart())
async def start_handler(message:Message):
    args=(message.text or "").split(maxsplit=1)
    payload=args[1] if len(args)>1 else ""
    video_match=re.fullmatch(r"video_([0-9]+)_([a-f0-9]{12})",payload)
    legacy_match=re.fullmatch(r"post_(-?\d+)_([0-9]+)",payload)
    if not video_match and not legacy_match:
        greeting=(
            "👋 Асалому алайкум!\\n\\n"
            "🎬 <b>Хуш омадед ба GEM SERIES!</b>\\n\\n"
            "Барои гирифтани филм ё қисми сериал, аз канали GEM SERIES тугмаи «ТАМОШО КАРДАН»-ро пахш кунед.\\n\\n"
            "▶️ Видео мустақиман дар ҳамин бот фиристода мешавад."
        )
        await message.answer(tg_text(greeting),parse_mode="HTML",reply_markup=welcome_keyboard())
        log.info("Handled /start: user=%s chat=%s",message.from_user.id,message.chat.id)
        return

    archive_message_id=None
    delivery_caption=None
    legacy_key=None
    if video_match:
        archive_message_id=int(video_match.group(1))
        expected=archive_start_signature(archive_message_id)
        if not __import__("hmac").compare_digest(video_match.group(2),expected):
            await message.answer("⚠️ Истиноди видео нодуруст аст.")
            return
        log.info("Direct archive link: user=%s archive_message_id=%s",
                 message.from_user.id,archive_message_id)
    else:
        legacy_key=(int(legacy_match.group(1)),int(legacy_match.group(2)))
        log.info("Legacy watch link: user=%s source=%s/%s",
                 message.from_user.id,legacy_key[0],legacy_key[1])

    if not await subscription_ok(message.from_user.id):
        await message.answer(
            "🔒 Барои гирифтани видео аввал ба канали TM SCORE обуна шавед.\\n\\nПас аз обуна тугмаи санҷишро пахш кунед.",
            reply_markup=join_archive_keyboard(archive_message_id,archive_start_signature(archive_message_id)) if archive_message_id is not None else join_keyboard(legacy_key))
        return

    if archive_message_id is None:
        row=await pool.fetchrow("""
          SELECT database_message_id,caption FROM gem_posts
          WHERE source_chat_id=$1 AND source_message_id=$2 AND status='published'
        """,*legacy_key)
        if not row or not row["database_message_id"]:
            await message.answer("⚠️ Видеои ин сериал ҳоло дар бойгонӣ дастрас нест. Лутфан баъдтар кӯшиш кунед.")
            return
        archive_message_id=int(row["database_message_id"])
        delivery_caption=row["caption"] or None

    log.info("Delivering archived video: user=%s archive_message_id=%s",
             message.from_user.id,archive_message_id)
    try:
        sent=await bot.copy_message(chat_id=message.chat.id,from_chat_id=DATABASE_CHANNEL,
            message_id=archive_message_id,caption=delivery_caption,
            parse_mode="HTML" if delivery_caption else None)
        log.info("Video delivered successfully: user=%s archive_message_id=%s delivered_message_id=%s",
                 message.from_user.id,archive_message_id,sent.message_id)
    except Exception:
        log.exception("Video delivery failed: user=%s archive_message_id=%s",
                      message.from_user.id,archive_message_id)
        await message.answer("❌ Видео ҳоло фиристода нашуд. Лутфан каме пас кӯшиш кунед.")




# GEM SERIES VIP EXTENSION
vip_receipt_waiting=set()
vip_series_import_waiting=set()
vip_import_context={}
# Admin-only manual poster + multi-episode publishing wizard.
vip_manual_import_state={}
vip_admin_title_waiting=set()

def vip_admin_panel_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Илова кардани сериал",callback_data="vip_admin_add")],
        [InlineKeyboardButton(text="📚 Рӯйхати сериалҳо",callback_data="vip_admin_list")],
        [InlineKeyboardButton(text="❌ Бекор кардан",callback_data="vip_admin_cancel")],
    ])

def vip_active(row):
    if not row or row.get("status")!="active": return False
    try:
        expiry=datetime.fromisoformat(row["expires_at"])
        if expiry.tzinfo is None: expiry=expiry.replace(tzinfo=timezone.utc)
        return expiry > datetime.now(timezone.utc)
    except Exception: return False

async def vip_is_active(uid):
    return vip_active(await pool.fetchrow("SELECT * FROM vip_subscriptions WHERE user_id=$1",int(uid)))

def vip_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
      [InlineKeyboardButton(text="💎 Харидани VIP — 20 сомонӣ / 30 рӯз",callback_data="vip_buy")],
      [InlineKeyboardButton(text="📅 Вазъи обуна",callback_data="vip_status")]])

def vip_source_bot_payload(msg):
    candidates=[getattr(msg,"message","") or ""]
    for row in (getattr(msg,"buttons",None) or []):
        for button in row:
            candidates.extend([getattr(button,"url","") or "",getattr(button,"text","") or ""])
    for ent in (getattr(msg,"entities",None) or []):
        candidates.extend([getattr(ent,"url","") or "",getattr(ent,"text","") or ""])
    for value in candidates:
        match=re.search(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{4,})\?start=([A-Za-z0-9_-]+)",value,re.I)
        if match and match.group(1).lower().endswith("bot"):
            username=match.group(1)
            if username.lower() not in {"gemseriestvbot","vip_gem_series_bot"}:
                return username,match.group(2)
    return None

async def vip_fetch_from_source_bot(post):
    """Fetch only public media explicitly offered by the source bot to the connected account."""
    link=vip_source_bot_payload(post)
    if not link: return None,None
    username,payload=link
    try:
        entity=await user_client.get_entity("@"+username)
        async with user_client.conversation(entity,timeout=35,exclusive=True) as conv:
            await conv.send_message("/start "+payload)
            for _ in range(10):
                try: response=await conv.get_response()
                except asyncio.TimeoutError: break
                if is_actual_video(response): return response,entity
                buttons=getattr(response,"buttons",None) or []
                clicked=False
                for ri,row in enumerate(buttons):
                    for ci,button in enumerate(row):
                        label=(getattr(button,"text","") or "").lower()
                        if any(x in label for x in ("тамош","смотреть","watch","видео","download","загруз","▶")):
                            try:
                                await response.click(ri,ci); clicked=True; break
                            except Exception: log.exception("VIP source bot button click failed: @%s",username)
                    if clicked: break
                if not clicked: break
    except FloodWaitError as exc:
        log.warning("VIP source bot flood wait @%s: %s",username,getattr(exc,"seconds",0))
    except Exception:
        log.exception("VIP source bot fetch failed: @%s",username)
    return None,None

def vip_message_text(msg):
    f=getattr(msg,"file",None)
    name=getattr(f,"name",None) or ""
    return "\n".join(x for x in [tg_text(getattr(msg,"message","")),str(name)] if x)

def vip_parse_series_request(text_value):
    raw=tg_text(text_value or "").strip()
    raw=raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩","01234567890123456789"))
    nums=extract_episode_numbers(raw)
    title=None
    for line in raw.splitlines():
        line=re.sub(r"^\s*[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+\s*","",line).strip()
        line=re.sub(r"(?:قسمت(?:ها|های)?|اپیزود(?:ها)?|فصل|قسم|ق(?:ی|ы)سم(?:ی|ها|хо)?|серия(?:ҳо)?)\s*(?:№|#)?\s*\d+(?:\s*(?:-|–|—|تا|то)\s*\d+)?"," ",line,flags=re.I)
        line=re.sub(r"\s+"," ",line).strip(" -–—:|،,؛;")
        low=line.lower()
        if not line or line.startswith("#") or "t.me/" in low or "https://" in low: continue
        if any(x in low for x in ("دوبله","زیرنویس","کیفیت","کارگردان","استودیو","دانلود","تماشا","تولید","دوبляж","дубляж","истеҳсол","сифат","quality")): continue
        title=line[:120]
        break
    if not title:
        title=extract_series_title(type("Msg",(),{"message":raw})())
    return title,nums

def vip_parse_episode(text_value):
    title,nums=vip_parse_series_request(text_value)
    if not title or len(nums)!=1: return None
    return title,next(iter(nums))

async def vip_store_episode(series_id,source_entity,source_msg,media_msg,media_entity,episode_no):
    src_id=int(utils.get_peer_id(source_entity))
    exists=await pool.fetchrow("SELECT id FROM vip_episodes WHERE source_chat_id=$1 AND source_message_id=$2",src_id,int(source_msg.id))
    if exists: return False
    f=getattr(media_msg,"file",None)
    fingerprint=":".join([str(getattr(getattr(media_msg,"document",None),"id","")),
        str(getattr(f,"size",0) or 0),str(getattr(f,"duration",0) or 0)])
    archived=await user_client.forward_messages(entity=VIP_DATABASE_CHANNEL,messages=media_msg,from_peer=media_entity)
    if isinstance(archived,list): archived=archived[0]
    await pool.execute("""INSERT OR IGNORE INTO vip_episodes
      (series_id,source_chat_id,source_message_id,episode_number,duration,file_size,fingerprint,archive_message_id,source_date,status)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,'stored')""",
      series_id,src_id,int(source_msg.id),int(episode_no),int(getattr(f,"duration",0) or 0),
      int(getattr(f,"size",0) or 0),fingerprint,int(archived.id),
      source_msg.date.isoformat() if source_msg.date else None)
    return True

async def vip_import_series(title,requested,poster_message=None,reply_target=None,series_id=None):
    norm=normalize_series_name(title)
    if series_id is not None:
        series=await pool.fetchrow("SELECT * FROM vip_series WHERE id=$1 AND status IN ('collecting','complete')",int(series_id))
    else:
        series=await pool.fetchrow("SELECT * FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete') ORDER BY id DESC LIMIT 1",norm)
    # A source title must already be on the administrator's VIP allow-list.
    if not series:
        log.info("VIP import blocked: title is not on the admin allow-list: %r",title)
        return 0,[],sorted(set(requested)),0
    sid=int(series["id"])
    await pool.execute("UPDATE vip_series SET expected_count=$2 WHERE id=$1 AND (expected_count IS NULL OR expected_count<$2)",sid,max(requested))
    if poster_message:
        try:
            copied=await vip_bot.copy_message(VIP_DATABASE_CHANNEL,poster_message.chat.id,poster_message.message_id)
            await pool.execute("UPDATE vip_series SET poster_archive_id=$2 WHERE id=$1",sid,int(copied.message_id))
        except Exception: log.exception("VIP poster archive failed for series=%s",sid)
    wanted=normalize_series_name(title)
    found=set()
    scanned=0
    for username in VIP_SOURCE_CHANNELS:
        try:
            entity=await user_client.get_entity(username)
            src_id=int(utils.get_peer_id(entity))
            async for candidate in user_client.iter_messages(entity,limit=5000):
                scanned+=1
                if getattr(candidate,"out",False): continue
                body=vip_message_text(candidate)
                candidate_title=extract_series_title(candidate)
                c_norm=normalize_series_name(candidate_title)
                # Exact normalized title match only; avoid mixing similarly named series.
                title_match=bool(c_norm and c_norm==wanted)
                if not title_match: continue
                candidate_nums=extract_episode_numbers(body)
                if not candidate_nums: 
                    parsed=vip_parse_episode(body)
                    if parsed: candidate_nums={parsed[1]}
                for number in sorted(set(requested).intersection(candidate_nums)-found):
                    media_msg,media_entity=candidate,None
                    if not is_actual_video(candidate):
                        media_msg,media_entity=await vip_fetch_from_source_bot(candidate)
                    if not media_msg or not media_entity:
                        log.info("VIP candidate lacks accessible video: source=%s msg=%s ep=%s",username,candidate.id,number)
                        continue
                    if await vip_store_episode(sid,entity,candidate,media_msg,media_entity,number):
                        found.add(number)
                if set(requested).issubset(found): break
            if set(requested).issubset(found): break
        except Exception:
            log.exception("VIP source scan failed: %s",username)
    missing=sorted(set(requested)-found)
    return sid,sorted(found),missing,scanned

async def import_vip_source_message(event):
    try:
        msg=event.message
        if not msg or getattr(msg,"out",False): return
        parsed=vip_parse_episode(vip_message_text(msg))
        if not parsed: return
        title,num=parsed
        entity=await user_client.get_entity(event.chat_id)
        media_msg,media_entity=msg,entity
        if not is_actual_video(msg):
            media_msg,media_entity=await vip_fetch_from_source_bot(msg)
        if not media_msg or not media_entity:
            log.info("VIP source post has no accessible direct media: %s/%s",event.chat_id,msg.id); return
        norm=normalize_series_name(title)
        series=await pool.fetchrow("SELECT * FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
        if not series:
            log.info("VIP source ignored; title is not on the admin VIP list: %r",title)
            return
        await vip_store_episode(int(series["id"]),entity,msg,media_msg,media_entity,num)
        log.info("VIP episode captured: source=%s msg=%s series=%s ep=%s",event.chat_id,msg.id,series["id"],num)
    except Exception: log.exception("VIP source ingest failed")

async def vip_backfill_sources():
    for username in VIP_SOURCE_CHANNELS:
        try:
            entity=await user_client.get_entity(username)
            async for msg in user_client.iter_messages(entity,limit=2000):
                if getattr(msg,"out",False): continue
                if not (is_actual_video(msg) or vip_source_bot_payload(msg)): continue
                if not vip_parse_episode(vip_message_text(msg)): continue
                await import_vip_source_message(type("VIPEvent",(),{"message":msg,"chat_id":utils.get_peer_id(entity)})())
        except Exception: log.exception("VIP source backfill failed: %s",username)
    log.info("VIP source backfill completed")

@vip_dp.message(Command("help"))
async def vip_help(message:Message):
    text=("💎 <b>GEM SERIES VIP</b>\n\n"
          "/catalog — сериалҳои VIP\n"
          "/search Ном — ҷустуҷӯ\n"
          "/status — обунаи ман\n"
          "/buy — харидани VIP\n"
          "/help — кӯмак")
    if message.from_user and message.from_user.id==VIP_ADMIN_ID:
        text += ("\n\n<b>ПАНЕЛИ АДМИН</b>\n"
                 "/vip_movies — рӯйхат ва интихоби сериал барои нашр\n"
                 "/vip_addseries Ном — илова кардани сериал ба рӯйхати VIP\n"
                 "/vip_scan ID 1-20 — ҷамъоварии қисмҳои ҳамон сериал\n"
                 "/vip_new Ном — бор кардани постер ва қисмҳо\n"
                 "/vip_done — анҷом ва нашр\n"
                 "/vip_cancel — бекор кардан\n"
                 "/vip_sources — манбаъҳои фаъол")
    await message.answer(text,parse_mode="HTML")

@vip_dp.message(Command("status"))
async def vip_status_command(message:Message):
    row=await pool.fetchrow("SELECT expires_at,status FROM vip_subscriptions WHERE user_id=$1",int(message.from_user.id))
    if vip_active(row):
        await message.answer("✅ VIP фаъол аст то: "+str(row["expires_at"]))
    else:
        await message.answer("❌ Обунаи VIP фаъол нест.",reply_markup=vip_keyboard())

@vip_dp.message(Command("buy"))
async def vip_buy_command(message:Message):
    await message.answer("💎 Барои фаъол кардани VIP — 20 сомонӣ / 30 рӯз.",reply_markup=vip_keyboard())

@vip_dp.message(Command("catalog"))
async def vip_catalog_command(message:Message):
    rows=await pool.fetchrow("SELECT COUNT(*) AS n FROM vip_series WHERE status='published'")
    count=int(rows["n"] or 0) if rows else 0
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,title FROM vip_series WHERE status='published' ORDER BY title COLLATE NOCASE LIMIT 50")
        series_rows=await cur.fetchall()
    if not series_rows:
        await message.answer("Ҳоло дар каталоги VIP сериал нест.",reply_markup=vip_keyboard()); return
    buttons=[[InlineKeyboardButton(text="🎬 "+r["title"][:45],callback_data="vip_catalog:"+str(r["id"]))] for r in series_rows]
    await message.answer("💎 <b>Каталоги GEM SERIES VIP</b>\nСериалҳо: "+str(count)+"\n\nБарои дидани қисмҳо интихоб кун:",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@vip_dp.message(Command("search"))
async def vip_search_command(message:Message):
    query=(message.text or "").partition(" ")[2].strip()
    if not query:
        await message.answer("Истифода: /search Номи сериал"); return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,title FROM vip_series WHERE status='published' AND title LIKE ? ORDER BY title LIMIT 20",("%"+query+"%",))
        rows=await cur.fetchall()
    if not rows:
        await message.answer("Сериал ёфт нашуд."); return
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎬 "+r["title"][:45],callback_data="vip_catalog:"+str(r["id"]))] for r in rows])
    await message.answer("Натиҷаи ҷустуҷӯ:",reply_markup=kb)

@vip_dp.message(Command("vip_addseries"))
async def vip_addseries(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    title=(message.text or "").partition(" ")[2].strip()
    if not title:
        await message.answer("Истифода: /vip_addseries Номи сериал"); return
    norm=normalize_series_name(title)
    existing=await pool.fetchrow("SELECT id,status FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete','published') ORDER BY id DESC LIMIT 1",norm)
    if existing:
        await message.answer(f"Ин сериал аллакай дар рӯйхати VIP аст. ID: {existing['id']} — {existing['status']}"); return
    await pool.execute("INSERT INTO vip_series(title,normalized_title,status) VALUES($1,$2,'collecting')",title,norm)
    row=await pool.fetchrow("SELECT id FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
    await message.answer(f"✅ «{title}» ба рӯйхати иҷозатдодашудаи VIP илова шуд. ID: {row['id']}\nАкнун /vip_scan {row['id']} 1-20 ё /vip_new {title}")

@vip_dp.message(Command("vip_movies"))
async def vip_movies_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    async with pool.lock:
        cur=await pool.connection.execute(
            "SELECT id,title,status,expected_count FROM vip_series WHERE status IN ('collecting','complete','published') ORDER BY title COLLATE NOCASE LIMIT 80"
        )
        rows=await cur.fetchall()
    if not rows:
        await message.answer("📭 Рӯйхати VIP холӣ аст. Аввал /vip_addseries Номро истифода бар.")
        return
    buttons=[]
    lines=["💎 <b>РӮЙХАТИ СЕРИАЛҲОИ VIP</b>",""]
    for row in rows:
        sid=int(row["id"])
        status=str(row["status"])
        label={"collecting":"🟡 ҷамъоварӣ","complete":"🟢 тайёр","published":"📢 нашршуда"}.get(status,status)
        lines.append(f"🎬 <b>{html.escape(row['title'])}</b> — {label} · ID {sid}")
        buttons.append([InlineKeyboardButton(text=("📢 Нашр: "+row["title"])[:60],callback_data="vip_admin_publish:"+str(sid))])
    lines.append("\nТанҳо сериалҳои дар ҳамин рӯйхат буда интихоб мешаванд. Манбаъҳои дигар худ аз худ нашр намешаванд.")
    await message.answer("\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@vip_dp.callback_query(lambda c:c.data and c.data.startswith("vip_admin_publish:"))
async def vip_admin_publish_callback(call:CallbackQuery):
    if not call.from_user or call.from_user.id!=VIP_ADMIN_ID:
        await call.answer("Ин амал танҳо барои администратор аст.",show_alert=True)
        return
    try:
        sid=int(call.data.split(":",1)[1])
    except (ValueError,IndexError):
        await call.answer("ID нодуруст аст.",show_alert=True)
        return
    row=await pool.fetchrow("SELECT title,status FROM vip_series WHERE id=$1 AND status IN ('collecting','complete','published')",sid)
    if not row:
        await call.answer("Сериал дар рӯйхати VIP нест.",show_alert=True)
        return
    ok,info=await vip_publish_series(sid)
    await call.answer("Нашр шуд." if ok else "Ҳоло нашр намешавад.",show_alert=not ok)
    if call.message:
        await call.message.answer(info)

@vip_dp.message(Command("vip_list"))
async def vip_list_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,title,status,expected_count FROM vip_series ORDER BY id DESC LIMIT 100")
        rows=await cur.fetchall()
    await message.answer("\n".join(f"{r['id']}. {r['title']} — {r['status']} — интизорӣ: {r['expected_count'] or '—'}" for r in rows) or "Рӯйхати VIP холӣ аст.")

@vip_dp.message(Command("vip_scan"))
async def vip_scan_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    if not user_client or not user_client.is_connected():
        await message.answer("❌ Пайвасти MTProto фаъол нест."); return
    parts=(message.text or "").split(maxsplit=2)
    if len(parts)!=3 or not parts[1].isdigit():
        await message.answer("Истифода: /vip_scan ID 1-20"); return
    sid=int(parts[1]); series=await pool.fetchrow("SELECT title,status FROM vip_series WHERE id=$1",sid)
    if not series or series["status"] not in ("collecting","complete"):
        await message.answer("Сериал дар рӯйхати фаъолонаи VIP нест. Аввал /vip_addseries Ном"); return
    _,nums=vip_parse_series_request("Қисмҳои "+parts[2])
    if not nums:
        await message.answer("Диапазони қисмҳоро дуруст навис: 1-20"); return
    await message.answer(f"🔎 Ҷустуҷӯи танҳо «{series['title']}» дар манбаъҳои VIP...")
    sid,found,missing,scanned=await vip_import_series(series["title"],nums,series_id=sid)
    await message.answer(f"Сериал: {series['title']}\nЁфт шуд: {len(found)}/{len(nums)}\nҚисмҳо: {', '.join(map(str,found)) or '—'}\nГумшуда: {', '.join(map(str,missing)) or '—'}\nПостҳои санҷидашуда: {scanned}")

@vip_dp.message(Command("panel"))
async def vip_admin_panel(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    await message.answer("🛠 <b>ПАНЕЛИ GEM SERIES</b>\n\nБарои иловаи сериал тугмаро пахш кун.",parse_mode="HTML",reply_markup=vip_admin_panel_keyboard())

@vip_dp.callback_query(lambda c:c.data=="vip_admin_add")
async def vip_admin_add_callback(call:CallbackQuery):
    if not call.from_user or call.from_user.id!=VIP_ADMIN_ID:
        await call.answer("Танҳо барои администратор.",show_alert=True); return
    vip_admin_title_waiting.discard(call.from_user.id)
    vip_manual_import_state[call.from_user.id]={"phase":"new_poster"}
    await call.message.answer("🖼 Акнун танҳо постери сериалро фирист ва номи сериалро дар caption-и худи акс навис. Баъд видео-қисмҳоро як-як фирист; бот аз caption рақами ҳар қисмро мехонад. Банерро барои ҳар қисм такрор намекунӣ.")
    await call.answer()

@vip_dp.callback_query(lambda c:c.data=="vip_admin_list")
async def vip_admin_list_callback(call:CallbackQuery):
    if not call.from_user or call.from_user.id!=VIP_ADMIN_ID:
        await call.answer("Дастрасӣ манъ аст.",show_alert=True); return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT title,status FROM vip_series WHERE status IN ('collecting','complete','published') ORDER BY title COLLATE NOCASE LIMIT 80")
        rows=await cur.fetchall()
    labels={"collecting":"🟡 Бор шуда истодааст","complete":"🟢 Тайёр","published":"📢 Нашр шудааст"}
    await call.message.answer("📚 <b>РӮЙХАТИ СЕРИАЛҲО</b>\n\n"+("\n".join("🎬 "+html.escape(x["title"])+" — "+labels.get(x["status"],x["status"]) for x in rows) if rows else "Ҳоло сериал нест."),parse_mode="HTML")
    await call.answer()

@vip_dp.callback_query(lambda c:c.data=="vip_admin_cancel")
async def vip_admin_cancel_callback(call:CallbackQuery):
    if not call.from_user or call.from_user.id!=VIP_ADMIN_ID:
        await call.answer("Дастрасӣ манъ аст.",show_alert=True); return
    vip_admin_title_waiting.discard(call.from_user.id)
    state=vip_manual_import_state.pop(call.from_user.id,None)
    if state and state.get("series_id"):
        await pool.execute("UPDATE vip_series SET status='cancelled' WHERE id=$1 AND status='collecting'",state["series_id"])
    await call.message.answer("❌ Амалиёт бекор шуд.")
    await call.answer()

@vip_dp.message(lambda m: bool(m.from_user and m.from_user.id==VIP_ADMIN_ID and m.from_user.id in vip_admin_title_waiting and m.text and not m.text.startswith("/")))
async def vip_admin_receive_title(message:Message):
    uid=message.from_user.id
    title=(message.text or "").strip()
    vip_admin_title_waiting.discard(uid)
    norm=normalize_series_name(title)
    existing=await pool.fetchrow("SELECT id,status FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete','published') ORDER BY id DESC LIMIT 1",norm)
    if existing:
        await message.answer("⚠️ Ин сериал аллакай ҳаст (ID "+str(existing["id"])+", "+str(existing["status"])+"). Дубора нашр намешавад.",reply_markup=vip_admin_panel_keyboard())
        return
    await pool.execute("INSERT INTO vip_series(title,normalized_title,status) VALUES($1,$2,'collecting')",title,norm)
    row=await pool.fetchrow("SELECT id FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
    vip_manual_import_state[uid]={"series_id":int(row["id"]),"title":title,"phase":"poster"}
    await message.answer("🎬 "+html.escape(title)+"\n\n1️⃣ Постерро фирист.\n2️⃣ Ҳамаи видео-қисмҳоро фирист.\n3️⃣ Дар охир /vip_done навис.",parse_mode="HTML")

@vip_dp.message(Command("series"))
async def vip_series_batch_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    parts=(message.text or "").split()
    if len(parts)==1:
        count=1
    elif len(parts)==2 and parts[1].isdigit() and int(parts[1])>=1:
        count=int(parts[1])
    else:
        await message.answer("Истифода: /series — 1 қисм, ё /series 7 — 7 қисм.")
        return
    vip_manual_import_state[message.from_user.id]={"phase":"series_batch","expected_batch":count,"received":0}
    await message.answer(
        f"🎬 Шумораи видеоҳо: {count}.\n\n"
        "🆕 СЕРИАЛИ НАВ: танҳо як постерро бо номи сериал дар caption фирист; баъд видеоҳо.\n"
        "➕ СЕРИАЛИ ҚАБЛӢ: постер дигар лозим нест. Дар caption-и видеои аввал номи сериал ва рақами қисми навро навис (масалан: Daha 17 — Қисми 8).\n\n"
        "Баъди гирифтани видеоҳо бот ҳамон постери сабтшударо истифода мебарад ва пости VIP-ро нав мекунад."
    )

@vip_dp.message(Command("vip_new"))
async def vip_new_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    title=(message.text or "").partition(" ")[2].strip()
    if not title:
        await message.answer("Истифода: /vip_new Номи сериал"); return
    norm=normalize_series_name(title)
    existing=await pool.fetchrow("SELECT id,status FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete','published') ORDER BY id DESC LIMIT 1",norm)
    if existing:
        await message.answer(f"⚠️ Ин сериал аллакай сабт шудааст (ID {existing['id']}, ҳолат: {existing['status']}). Дубора илова намешавад.")
        return
    await pool.execute("INSERT INTO vip_series(title,normalized_title,status) VALUES($1,$2,'collecting')",title,norm)
    row=await pool.fetchrow("SELECT id FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
    vip_manual_import_state[message.from_user.id]={"series_id":int(row["id"]),"title":title,"phase":"poster"}
    await message.answer(f"🎬 <b>{html.escape(title)}</b>\n\n1️⃣ Постерро фирист.\n2️⃣ Ҳамаи видео-қисмҳоро фирист.\n3️⃣ Дар охир /vip_done навис.",parse_mode="HTML")

@vip_dp.message(Command("vip_cancel"))
async def vip_cancel_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    state=vip_manual_import_state.pop(message.from_user.id,None)
    if not state:
        await message.answer("Ҷамъоварии дастӣ фаъол нест."); return
    await pool.execute("UPDATE vip_series SET status='cancelled' WHERE id=$1 AND status='collecting'",state["series_id"])
    await message.answer("Ҷамъоварӣ бекор шуд. Сабтҳои бойгонӣ нест карда намешаванд.")

@vip_dp.message(Command("vip_done"))
async def vip_done_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    state=vip_manual_import_state.get(message.from_user.id)
    if not state:
        await message.answer("Аввал /vip_new Номи сериал-ро иҷро кун."); return
    sid=state["series_id"]
    if not state.get("poster_archive_id"):
        await message.answer("⚠️ Аввал постерро фирист."); return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT episode_number FROM vip_episodes WHERE series_id=? AND status='stored' ORDER BY episode_number",(sid,))
        rows=await cur.fetchall()
    nums=[int(r["episode_number"]) for r in rows]
    if not nums:
        await message.answer("⚠️ Ҳоло ягон видео-қисм нагирифтаам."); return
    if nums!=list(range(1,max(nums)+1)):
        missing=sorted(set(range(1,max(nums)+1))-set(nums))
        await message.answer("❌ Қисмҳо пайдарпай нестанд. Қисмҳои гумшуда: "+", ".join(map(str,missing))); return
    await pool.execute("UPDATE vip_series SET expected_count=$2 WHERE id=$1",sid,max(nums))
    ok,info=await vip_publish_series(sid)
    if ok:
        vip_manual_import_state.pop(message.from_user.id,None)
        await message.answer("🎉 "+info,reply_markup=vip_admin_panel_keyboard())
    else:
        await message.answer(info)

@vip_dp.message(lambda m: bool(m.from_user and m.from_user.id==VIP_ADMIN_ID and m.from_user.id in vip_manual_import_state and (m.photo or m.video or m.document)))
async def vip_manual_media_handler(message:Message):
    state=vip_manual_import_state.get(message.from_user.id)
    if not state: return
    if state.get("phase")=="series_batch":
        if message.photo:
            title=(message.caption or "").strip()
            if not title:
                await message.answer("Номи сериали навро дар caption-и постер навис."); return
            norm=normalize_series_name(title)
            existing=await pool.fetchrow("SELECT id,status FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete','published') ORDER BY id DESC LIMIT 1",norm)
            if existing:
                await message.answer("Ин сериал аллакай ҳаст. Барои иловаи қисмҳои нав постер нафирист; номи сериал ва рақами қисми навро дар caption-и видео навис.")
                return
            await pool.execute("INSERT INTO vip_series(title,normalized_title,status) VALUES($1,$2,'collecting')",title,norm)
            row=await pool.fetchrow("SELECT id FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
            sid=int(row["id"])
            try:
                copied=await vip_bot.copy_message(VIP_DATABASE_CHANNEL,message.chat.id,message.message_id)
                await pool.execute("UPDATE vip_series SET poster_archive_id=$2 WHERE id=$1",sid,int(copied.message_id))
                state.update({"series_id":sid,"title":title,"phase":"episodes","poster_archive_id":int(copied.message_id)})
                await message.answer("✅ Постер нигоҳ дошта шуд. Акнун "+str(state["expected_batch"])+" видео фирист.")
            except Exception:
                log.exception("Series batch poster archive failed")
                await pool.execute("UPDATE vip_series SET status='cancelled' WHERE id=$1",sid)
                vip_manual_import_state.pop(message.from_user.id,None)
                await message.answer("Постер сабт нашуд. Аз нав /series N навис.")
            return
        is_video_now=bool(message.video) or bool(message.document and (message.document.mime_type or "").startswith("video/"))
        if not is_video_now:
            await message.answer("Аввал постери сериали навро фирист ё видеои қисми навро."); return
        if not state.get("series_id"):
            # Detect the episode number and match the forwarded caption to a saved VIP series.
            source_caption=message.caption or ""
            _,parsed_nums=vip_parse_series_request(source_caption)
            episode_no_from_caption=int(next(iter(parsed_nums))) if len(parsed_nums)==1 else None
            normalized_caption=normalize_series_name(source_caption)
            async with pool.lock:
                cur=await pool.connection.execute("SELECT id,title,normalized_title,poster_archive_id FROM vip_series WHERE status='published' ORDER BY id DESC")
                known_series=await cur.fetchall()
            matches=[]
            for candidate in known_series:
                canonical=(candidate["normalized_title"] or normalize_series_name(candidate["title"])).strip()
                if canonical and (canonical in normalized_caption or normalized_caption in canonical):
                    matches.append(candidate)
            if not matches and len(known_series)==1:
                matches=[known_series[0]]
            if len(matches)!=1 or episode_no_from_caption is None:
                await message.answer("⚠️ Аз caption-и аслии видео сериал ё рақами қисмро боэътимод муайян карда натавонистам. Видеоро мустақим аз канали манбаъ forward кун.")
                return
            series=matches[0]
            if not series["poster_archive_id"]:
                await message.answer("⚠️ Постери сабтшудаи ин сериал ёфт нашуд.")
                return
            state.update({"series_id":int(series["id"]),"title":series["title"],"phase":"episodes","poster_archive_id":int(series["poster_archive_id"])})
            await pool.execute("UPDATE vip_series SET status='collecting' WHERE id=$1",int(series["id"]))
    if state.get("phase")=="new_poster":
        if not message.photo:
            await message.answer("🖼 Аввал постери сериалро ҳамчун акс фирист ва номи сериалро дар caption-и акс гузор.")
            return
        title=(message.caption or "").strip()
        if not title:
            await message.answer("⚠️ Номи сериалро дар caption-и постер навис ва боз фирист.")
            return
        norm=normalize_series_name(title)
        existing=await pool.fetchrow("SELECT id,status FROM vip_series WHERE normalized_title=$1 AND status IN ('collecting','complete','published') ORDER BY id DESC LIMIT 1",norm)
        if existing:
            await message.answer("⚠️ Ин сериал аллакай сабт ё нашр шудааст. Барои пешгирӣ аз такрор онро дубора қабул намекунам.")
            vip_manual_import_state.pop(message.from_user.id,None)
            return
        await pool.execute("INSERT INTO vip_series(title,normalized_title,status) VALUES($1,$2,'collecting')",title,norm)
        row=await pool.fetchrow("SELECT id FROM vip_series WHERE normalized_title=$1 AND status='collecting' ORDER BY id DESC LIMIT 1",norm)
        sid=int(row["id"])
        try:
            copied=await vip_bot.copy_message(VIP_DATABASE_CHANNEL,message.chat.id,message.message_id)
            await pool.execute("UPDATE vip_series SET poster_archive_id=$2 WHERE id=$1",sid,int(copied.message_id))
            vip_manual_import_state[message.from_user.id]={"series_id":sid,"title":title,"phase":"episodes","poster_archive_id":int(copied.message_id)}
            await message.answer("✅ <b>"+html.escape(title)+"</b> оғоз шуд.\n\n🎞 Акнун ҳамаи видео-қисмҳоро як-як фирист. Рақами қисм аз caption-и видео гирифта мешавад.\n\nВақте тамом шуд: /vip_done",parse_mode="HTML")
        except Exception:
            log.exception("Manual VIP poster archive failed")
            await pool.execute("UPDATE vip_series SET status='cancelled' WHERE id=$1",sid)
            vip_manual_import_state.pop(message.from_user.id,None)
            await message.answer("❌ Постер сабт нашуд. Бори дигар кӯшиш кун.")
        return
    sid=state.get("series_id")
    if not sid:
        return
    if state["phase"]=="poster":
        if not message.photo:
            await message.answer("Постерро ҳамчун акс фирист, баъд видео-қисмҳоро фирист."); return
        try:
            copied=await vip_bot.copy_message(VIP_DATABASE_CHANNEL,message.chat.id,message.message_id)
            await pool.execute("UPDATE vip_series SET poster_archive_id=$2 WHERE id=$1",sid,int(copied.message_id))
            state["poster_archive_id"]=int(copied.message_id)
            state["phase"]="episodes"
            await message.answer("✅ Постер нигоҳ дошта шуд. Акнун видео-қисмҳоро фирист. Бот рақами қисмро аз caption-и худи видео мехонад.")
        except Exception:
            log.exception("Manual VIP poster archive failed")
            await message.answer("❌ Постер ба бойгонии VIP нусхабардорӣ нашуд. Иҷозати ботро санҷ.")
        return
    is_video=bool(message.video) or bool(message.document and (message.document.mime_type or "").startswith("video/"))
    if not is_video:
        await message.answer("Ин марҳила видео-қисмҳоро қабул мекунад. Барои анҷом /vip_done навис."); return
    # Read the episode number from the forwarded video's own caption/file name.
    # Supports Persian, Arabic, Tajik, Russian and English episode labels and digits.
    caption=message.caption or ""
    file_name=getattr(message.document,"file_name",None) if message.document else None
    source_text="\n".join(x for x in (caption,file_name or "") if x)
    normalized=source_text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩","01234567890123456789"))
    episode_no=None
    episode_patterns=(
        r"(?:قسمت|قسم|قسمتِ|episode|ep\.?|серия|серии|қисми|қисм)\s*(?:شماره|№|#)?\s*0*(\d+)",
        r"(?:فصل|فصلِ)\s*\d+\s*[,،؛;:/|—–-]*\s*(?:قسمت|قسم)\s*0*(\d+)",
    )
    for pattern in episode_patterns:
        match=re.search(pattern,normalized,re.I)
        if match:
            episode_no=int(match.group(1))
            break
    if episode_no is None:
        numbers=extract_episode_numbers(normalized)
        if len(numbers)==1:
            episode_no=int(next(iter(numbers)))
    if episode_no is None or episode_no<1:
        await message.answer("⚠️ Рақами қисмро аз матни видео муайян карда натавонистам. Caption-и видео бояд «قسمت 2» ё «Қисми 2» дошта бошад.")
        return
    duplicate=await pool.fetchrow("SELECT id FROM vip_episodes WHERE series_id=$1 AND episode_number=$2",sid,episode_no)
    if duplicate:
        await message.answer(f"Қисми {episode_no} аллакай сабт шудааст."); return
    try:
        copied=await vip_bot.copy_message(VIP_DATABASE_CHANNEL,message.chat.id,message.message_id)
        src_id=int(message.chat.id); src_mid=int(message.message_id)
        fobj=message.video or message.document
        fingerprint=":".join([str(getattr(fobj,"file_unique_id","")),str(getattr(fobj,"file_size",0) or 0),str(getattr(fobj,"duration",0) or 0)])
        await pool.execute("""INSERT INTO vip_episodes
          (series_id,source_chat_id,source_message_id,episode_number,duration,file_size,fingerprint,archive_message_id,source_date,status)
          VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,'stored')""",
          sid,src_id,src_mid,episode_no,int(getattr(fobj,"duration",0) or 0),
          int(getattr(fobj,"file_size",0) or 0),fingerprint,int(copied.message_id),
          message.date.isoformat() if message.date else None)
        if state.get("expected_batch"):
            state["received"]=int(state.get("received",0))+1
            left=int(state["expected_batch"])-int(state["received"])
            await message.answer(f"✅ Қисми {episode_no} сабт шуд. Боқӣ: {max(0,left)}")
            if left<=0:
                sid=int(state["series_id"])
                await pool.execute("UPDATE vip_series SET expected_count=(SELECT MAX(episode_number) FROM vip_episodes WHERE series_id=$1) WHERE id=$1",sid)
                ok,info=await vip_publish_series(sid)
                if ok:
                    vip_manual_import_state.pop(message.from_user.id,None)
                    await message.answer("🎉 "+info,reply_markup=vip_admin_panel_keyboard())
                else:
                    await message.answer(info+"\nБарои ислоҳ /vip_done навис.")
        else:
            await message.answer(f"✅ Қисми {episode_no} сабт шуд. Барои қисми дигар видео фирист ё /vip_done навис.")
    except Exception:
        log.exception("Manual VIP episode archive failed")
        await message.answer("❌ Қисм сабт нашуд. Иҷозати VIP-ботро дар бойгонии VIP санҷ.")

@vip_dp.message(CommandStart())
async def vip_start(message:Message):
    parts=(message.text or "").split(maxsplit=1)
    payload=parts[1] if len(parts)>1 else ""
    if payload.startswith("ep_"):
        try: eid=int(payload[3:])
        except ValueError: eid=0
        row=await pool.fetchrow("""SELECT e.archive_message_id,e.episode_number,s.title
          FROM vip_episodes e JOIN vip_series s ON s.id=e.series_id
          WHERE e.id=$1 AND e.status='published' AND s.status='published'""",eid)
        if not row or not row["archive_message_id"]:
            await message.answer("Қисм ҳоло дастрас нест."); return
        if int(row["episode_number"])>3 and not await vip_is_active(message.from_user.id):
            await message.answer("🔒 Қисмҳои 4 ба боло пулакӣ мебошанд. Барои идомаи тамошо VIP-ро фаъол кун.",reply_markup=vip_keyboard()); return
        caption=(f"🍿 <b>{html.escape(row['title'])}</b>\n"
                 f"🎞 ҚИСМИ: <b>{int(row['episode_number'])}</b>\n"
                 "🎙 ДУБЛЯЖ: ФОРСӢ\n"
                 "📌 СИФАТ: HD")
        await vip_bot.copy_message(message.chat.id,VIP_DATABASE_CHANNEL,
            int(row["archive_message_id"]),caption=caption,parse_mode="HTML")
        return
    if payload.startswith("series_"):
        try: sid=int(payload[7:])
        except ValueError:
            await message.answer("Пайванди сериал нодуруст аст."); return
        series=await pool.fetchrow("SELECT id,title FROM vip_series WHERE id=$1 AND status='published'",sid)
        if not series:
            await message.answer("Ин сериал ҳоло дастрас нест."); return
        async with pool.lock:
            cur=await pool.connection.execute(
                "SELECT id,episode_number,archive_message_id FROM vip_episodes WHERE series_id=? AND status='published' ORDER BY episode_number",
                (sid,)
            )
            episode_rows=await cur.fetchall()
        if not episode_rows:
            await message.answer("Ҳоло барои ин сериал қисм нашр нашудааст."); return
        is_vip=await vip_is_active(message.from_user.id)
        available=[e for e in episode_rows if is_vip or int(e["episode_number"])<=3]
        if not available:
            await message.answer("🔒 Барои тамошои қисмҳои ин сериал VIP-ро фаъол кун.",reply_markup=vip_keyboard()); return
        await message.answer(
            "🎬 <b>"+html.escape(series["title"])+"</b>\n"
            f"📺 Қисмҳои дастрас: {len(available)}\n"
            + ("💎 Ҳамаи қисмҳо барои VIP фиристода мешаванд." if is_vip else "🆓 Қисмҳои 1–3 ройгонанд. Қисмҳои 4 ба боло бо VIP дастрас мешаванд."),
            parse_mode="HTML"
        )
        delivered=0
        for episode in available:
            if not episode["archive_message_id"]:
                continue
            number=int(episode["episode_number"])
            caption=(f"🍿 <b>{html.escape(series['title'])}</b>\n"
                     f"🎞 ҚИСМИ: <b>{number}</b>\n"
                     "🎙 ДУБЛЯЖ: ФОРСӢ\n"
                     "📌 СИФАТ: HD")
            try:
                await vip_bot.copy_message(
                    message.chat.id,VIP_DATABASE_CHANNEL,
                    int(episode["archive_message_id"]),
                    caption=caption,parse_mode="HTML"
                )
                delivered+=1
            except Exception:
                log.exception("VIP series auto-delivery failed: series=%s episode=%s user=%s",
                              sid,number,message.from_user.id)
                await message.answer(f"⚠️ Қисми {number} фиристода нашуд.")
        if not is_vip and len(episode_rows)>3:
            await message.answer(
                "🔒 Қисмҳои 4 ба боло пулакӣ мебошанд. Барои гирифтани ҳамаи қисмҳо VIP-ро фаъол кун.",
                reply_markup=vip_keyboard()
            )
        log.info("VIP series auto-delivery complete: series=%s user=%s sent=%s/%s vip=%s",
                 sid,message.from_user.id,delivered,len(available),is_vip)
        return
    active=await vip_is_active(message.from_user.id)
    welcome=("👋 Асалому алайкум!\n\n🎬 Хуш омадед ба GEM SERIES!\n\nБарои гирифтани филм ё қисми сериал, аз канали GEM SERIES тугмаи «ТАМОШО КАРДАН»-ро пахш кунед.\n\n▶️ Видео мустақиман дар ҳамин бот ба шумо фиристода мешавад.")
    if active:
        await message.answer(welcome+"\n\n💎 Вазъият: VIP фаъол аст.\n\nФармонҳо: /catalog /search /status /help",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📚 КАТАЛОГИ VIP",callback_data="vip_open_catalog")],[InlineKeyboardButton(text="🎬 КАНАЛИ GEM SERIES",url=OWN_CHANNEL_URL)],[InlineKeyboardButton(text="📅 Вазъи обуна",callback_data="vip_status")]]))
    else:
        await message.answer(welcome+"\n\n🔒 Барои тамошои постҳои VIP обунаи 20 сомонӣ / 30 рӯзро фаъол кунед.\n\nФармонҳо: /catalog /buy /help",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📚 КАТАЛОГИ VIP",callback_data="vip_open_catalog")],[InlineKeyboardButton(text="🎬 КАНАЛИ GEM SERIES",url=OWN_CHANNEL_URL)],[InlineKeyboardButton(text="💎 Харидани VIP — 20 сомонӣ / 30 рӯз",callback_data="vip_buy")]]))

async def vip_show_episodes(chat_id,sid):
    series=await pool.fetchrow("SELECT * FROM vip_series WHERE id=$1 AND status='published'",sid)
    if not series: await vip_bot.send_message(chat_id,"Сериал ҳоло дастрас нест."); return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,episode_number FROM vip_episodes WHERE series_id=? AND status='published' ORDER BY episode_number",(sid,))
        rows=await cur.fetchall()
    buttons=[]
    for row in rows:
        number=int(row["episode_number"])
        label=f"▶️ Қисми {number}" if number<=3 else f"🔒 Қисми {number} · VIP"
        buttons.append([InlineKeyboardButton(text=label,callback_data=f"vip_ep:{row['id']}")])
    await vip_bot.send_message(chat_id,"🎬 <b>"+html.escape(series["title"])+"</b>\n📺 "+str(len(rows))+" қисм\n\n🆓 Қисмҳои 1–3 ройгонанд.\n💎 Қисмҳои 4 ба боло танҳо бо VIP.\n\nҚисми дилхоҳро интихоб кун:",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@vip_dp.callback_query(lambda c:c.data=="vip_open_catalog")
async def vip_open_catalog_callback(call:CallbackQuery):
    await vip_catalog_command(type("CatalogMessage",(),{"from_user":call.from_user,"answer":call.message.answer})())
    await call.answer()

@vip_dp.callback_query(lambda c:c.data and c.data.startswith("vip_catalog:"))
async def vip_catalog_callback(call:CallbackQuery):
    sid=int(call.data.split(":",1)[1])
    await vip_show_episodes(call.message.chat.id,sid)
    await call.answer()

@vip_dp.callback_query(lambda c:c.data and c.data.startswith("vip_ep:"))
async def vip_episode_callback(call:CallbackQuery):
    eid=int(call.data.split(":",1)[1])
    row=await pool.fetchrow("""SELECT e.archive_message_id,e.episode_number,s.title
      FROM vip_episodes e JOIN vip_series s ON s.id=e.series_id
      WHERE e.id=$1 AND e.status='published' AND s.status='published'""",eid)
    if not row or not row["archive_message_id"]:
        await call.answer("Қисм дастрас нест.",show_alert=True); return
    if int(row["episode_number"])>3 and not await vip_is_active(call.from_user.id):
        await call.answer("Қисмҳои 4 ба боло пулакӣ мебошанд. VIP-ро фаъол кун.",show_alert=True)
        await call.message.answer("💎 Барои тамошои қисмҳои 4 ба боло VIP лозим аст.",reply_markup=vip_keyboard())
        return
    caption=(f"🍿 <b>{html.escape(row['title'])}</b>\n"
             f"🎞 ҚИСМИ: <b>{int(row['episode_number'])}</b>\n"
             "🎙 ДУБЛЯЖ: ФОРСӢ\n"
             "📌 СИФАТ: HD")
    try:
        await vip_bot.copy_message(call.message.chat.id,VIP_DATABASE_CHANNEL,
            int(row["archive_message_id"]),caption=caption,parse_mode="HTML")
        await call.answer("Видео фиристода шуд.")
    except Exception:
        log.exception("VIP episode delivery failed: user=%s episode_id=%s",call.from_user.id,eid)
        await call.answer("Видео фиристода нашуд. Баъдтар кӯшиш кун.",show_alert=True)

@vip_dp.callback_query(lambda c:c.data=="vip_buy")
async def vip_buy(call:CallbackQuery):
    await pool.execute("INSERT INTO vip_payment_requests(user_id,amount,status) VALUES($1,20.0,'pending')",int(call.from_user.id))
    req=await pool.fetchrow("SELECT id FROM vip_payment_requests WHERE user_id=$1 AND status='pending' ORDER BY id DESC LIMIT 1",int(call.from_user.id))
    kb=InlineKeyboardMarkup(inline_keyboard=[
      [InlineKeyboardButton(text="💙 Душанбе Сити / DC",callback_data="vippay_dc_"+str(req["id"]))],
      [InlineKeyboardButton(text="🟢 Алиф Мобайл",callback_data="vippay_alif_"+str(req["id"]))]])
    await call.message.answer("💎 <b>GEM SERIES VIP</b>\nМаблағ: <b>20 сомонӣ</b>\n\nУсули пардохтро интихоб кун. Баъди пардохт расидро ба ҳамин бот фирист. Расид ба администратор меравад ва танҳо баъди тасдиқи ӯ VIP фаъол мешавад.",parse_mode="HTML",reply_markup=kb)
    await call.answer()

@vip_dp.callback_query(lambda c:c.data and c.data.startswith(("vippay_dc_","vippay_alif_")))
async def vip_choose_payment_method(call:CallbackQuery):
    parts=call.data.split("_"); method=parts[1]; rid=int(parts[2])
    req=await pool.fetchrow("SELECT * FROM vip_payment_requests WHERE id=$1 AND user_id=$2 AND status='pending'",rid,int(call.from_user.id))
    if not req: await call.answer("Фармоиш ёфт нашуд.",show_alert=True); return
    amount=20.0
    if method=="dc":
        card=os.getenv("RECEIVING_CARD_NUMBER",os.getenv("VIP_RECEIVING_CARD_NUMBER","")).strip()
        base=os.getenv("DC_PAY_BASE_URL",os.getenv("VIP_DC_PAY_BASE_URL","https://pay.dc.tj/")).strip()
        f1=os.getenv("DC_PAY_F1",os.getenv("VIP_DC_PAY_F1","133")).strip()
        pay_url=(f"{base}?a={card}&s={amount:.2f}&c=vip_{rid}&f1={f1}") if card else ""
        bank="Душанбе Сити"
    else:
        account=os.getenv("ALIF_DC_RECEIVING_ACCOUNT",os.getenv("VIP_ALIF_RECEIVING_ACCOUNT","")).strip()
        provider=os.getenv("ALIF_DC_PROVIDER_ID",os.getenv("VIP_ALIF_PROVIDER_ID","124")).strip()
        pay_url=(f"https://alifmobi.page.link/providers?id={provider}&amount={amount:.2f}&account={account}") if account else ""
        bank="Алиф Мобайл"
    await pool.execute("UPDATE vip_payment_requests SET payment_method=$2 WHERE id=$1",rid,method)
    if pay_url:
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Кушодани пардохт",url=pay_url)]])
        msg=f"💳 Усул: <b>{bank}</b>\n💰 Маблағи дақиқ: <b>20.00 сомонӣ</b>\n\nПас аз пардохт расидро (скриншот) ба ҳамин бот фирист. Расидро администратор месанҷад."
    else:
        missing="RECEIVING_CARD_NUMBER" if method=="dc" else "ALIF_DC_RECEIVING_ACCOUNT"
        kb=None; msg=f"⚠️ Пайванди {bank} танзим нашудааст. Secret-и {missing}-ро илова кун."
    await call.message.answer(msg,parse_mode="HTML",reply_markup=kb); await call.answer()

@vip_dp.callback_query(lambda c:c.data=="vip_status")
async def vip_status(call:CallbackQuery):
    row=await pool.fetchrow("SELECT expires_at,status FROM vip_subscriptions WHERE user_id=$1",int(call.from_user.id))
    await call.message.answer("✅ VIP фаъол то "+row["expires_at"] if vip_active(row) else "❌ Обунаи фаъол нест.",reply_markup=vip_keyboard())
    await call.answer()

@vip_dp.message(lambda m: bool(m.from_user and (m.photo or m.document)))
async def vip_receipt(message:Message):
    uid=int(message.from_user.id)
    if uid==VIP_ADMIN_ID and uid in vip_manual_import_state:
        await vip_manual_media_handler(message)
        return
    if uid==VIP_ADMIN_ID and uid in vip_series_import_waiting:
        await vip_series_import_request(message)
        return
    req=await pool.fetchrow("SELECT id,payment_method,amount FROM vip_payment_requests WHERE user_id=$1 AND status='pending' ORDER BY id DESC LIMIT 1",uid)
    if not req: return
    photo=bool(message.photo); fid=message.photo[-1].file_id if photo else message.document.file_id
    kind="photo" if photo else "document"
    await pool.execute("UPDATE vip_payment_requests SET receipt_file_id=$2,receipt_type=$3 WHERE id=$1",req["id"],fid,kind)
    kb=InlineKeyboardMarkup(inline_keyboard=[[
      InlineKeyboardButton(text="✅ Тасдиқ",callback_data="vipok_"+str(req["id"])),
      InlineKeyboardButton(text="❌ Рад",callback_data="vipno_"+str(req["id"]))]])
    caption=f"💎 GEM SERIES VIP receipt\nUser ID: {uid}\nRequest: {req['id']}\nMethod: {req['payment_method'] or 'unknown'}\nAmount: {req['amount'] or 20} TJS"
    if photo: await vip_bot.send_photo(VIP_ADMIN_ID,fid,caption=caption,reply_markup=kb)
    else: await vip_bot.send_document(VIP_ADMIN_ID,fid,caption=caption,reply_markup=kb)
    await message.answer("✅ Расид ба администратор фиристода шуд. Пас аз санҷиш ҷавоб меояд.")

@vip_dp.callback_query(lambda c:c.data and c.data.startswith(("vipok_","vipno_")))
async def vip_review(call:CallbackQuery):
    if call.from_user.id!=VIP_ADMIN_ID: await call.answer("Дастрасӣ манъ аст.",show_alert=True); return
    approve=call.data.startswith("vipok_"); rid=int(call.data.split("_",1)[1])
    req=await pool.fetchrow("SELECT * FROM vip_payment_requests WHERE id=$1 AND status='pending' AND receipt_file_id IS NOT NULL",rid)
    if not req: await call.answer("Дархост дастрас нест.",show_alert=True); return
    now=datetime.now(timezone.utc)
    if approve:
        old=await pool.fetchrow("SELECT expires_at FROM vip_subscriptions WHERE user_id=$1",req["user_id"])
        try:
            base=max(now,datetime.fromisoformat(old["expires_at"])) if old else now
            if base.tzinfo is None: base=base.replace(tzinfo=timezone.utc)
        except Exception: base=now
        finish=base+timedelta(days=30)
        await pool.execute("""INSERT INTO vip_subscriptions(user_id,starts_at,expires_at,status,approved_by) VALUES($1,$2,$3,'active',$4)
          ON CONFLICT(user_id) DO UPDATE SET starts_at=excluded.starts_at,expires_at=excluded.expires_at,status='active',approved_by=excluded.approved_by""",
          req["user_id"],now.isoformat(),finish.isoformat(),VIP_ADMIN_ID)
        await pool.execute("UPDATE vip_payment_requests SET status='approved' WHERE id=$1",rid)
        await vip_bot.send_message(req["user_id"],"🎉 Пардохт тасдиқ шуд. VIP барои 30 рӯз фаъол аст.")
        await call.message.edit_caption((call.message.caption or "")+"\n\nAPPROVED")
    else:
        await pool.execute("UPDATE vip_payment_requests SET status='rejected' WHERE id=$1",rid)
        await vip_bot.send_message(req["user_id"],"Пардохт тасдиқ нашуд. Бо администратор тамос гир.")
        await call.message.edit_caption((call.message.caption or "")+"\n\nREJECTED")
    await call.answer("Анҷом ёфт.")

@vip_dp.message(Command("vip_db_id"))
async def vip_database_id(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    origin=getattr(message,"forward_origin",None)
    chat=getattr(origin,"chat",None) if origin else None
    chat_id=getattr(chat,"id",None) if chat else None
    if not chat_id:
        await message.answer("Пости оддии канали базаи VIP-ро ба ин ҷо Forward кун. Агар Forward манъ бошад, ID-и каналро аз Telegram гир.")
        return
    await message.answer("ID-и базаи VIP: "+str(chat_id)+"\nИн рақамро дар Hugging Face Secrets ҳамчун VIP_DATABASE_CHANNEL_ID гузор. VIP-бот ва ҳисоби MTProto бояд узви канал бошанд.")
@vip_dp.message(Command("vip_import"))
async def vip_import_command(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID:
        return
    if not user_client or not user_client.is_connected():
        await message.answer("❌ Пайвасти MTProto фаъол нест. Аввал ҳисоби манбаъро пайваст кун.")
        return
    args=(message.text or "").partition(" ")[2].strip()
    if args:
        title,nums=vip_parse_series_request(args)
        if not title or not nums:
            await message.answer("Формат: /vip_import Номи сериал — қисмҳои 1–20")
            return
        vip_import_context[message.from_user.id]=args
        vip_series_import_waiting.add(message.from_user.id)
        await message.answer("Акнун постер, файли видео ё паёми манбаъро Forward кун. Агар паёми баъдӣ caption надошта бошад, номи сериал ва диапазон аз фармон истифода мешавад.")
    else:
        vip_series_import_waiting.add(message.from_user.id)
        vip_import_context.pop(message.from_user.id,None)
        await message.answer("🎬 Номи сериал ва диапазони қисмҳоро бо постер, файл ё паёми Forward фирист. Мисол: «Эшреф Тек — қисмҳои 1–20». Барои link низ номи сериал ва диапазонро дар caption навис.")

@vip_dp.message(lambda m: bool(m.from_user and m.from_user.id in vip_series_import_waiting))
async def vip_series_import_request(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    raw=message.caption or message.text or vip_import_context.get(message.from_user.id,"")
    if not raw:
        await message.answer("⚠️ Номи сериал ва диапазони қисмҳоро навис. Мисол: Эшреф Тек — қисмҳои 1–20.")
        return
    origin=getattr(message,"forward_origin",None)
    origin_mid=getattr(origin,"message_id",None)
    origin_chat=getattr(origin,"chat",None)
    if origin_chat and origin_mid:
        try:
            chat_id=getattr(origin_chat,"id",None)
            source_post=await user_client.get_messages(chat_id,ids=int(origin_mid))
            if source_post and source_post.message: raw=source_post.message
        except Exception: log.exception("Could not read forwarded VIP banner")
    title,nums=vip_parse_series_request(raw)
    if not title or not nums:
        await message.answer("⚠️ Ном ё рақами қисмҳо ёфт нашуд. Мисол: Номи сериал — қисмҳои 1–20.")
        return
    vip_series_import_waiting.discard(message.from_user.id)
    vip_import_context.pop(message.from_user.id,None)
    await message.answer("🔎 Ҷустуҷӯи <b>"+html.escape(title)+"</b> дар 7 манбаи VIP. Қисмҳо: "+", ".join(map(str,sorted(nums))),parse_mode="HTML")
    sid,found,missing,scanned=await vip_import_series(title,nums,message if (message.photo or message.document) else None)
    text_out=f"📚 Сериал: {title}\nID: {sid}\nЁфт шуд: {len(found)}/{len(nums)}\nҚисмҳо: {', '.join(map(str,found)) or '—'}\nГумшуда: {', '.join(map(str,missing)) or '—'}\nПостҳои санҷидашуда: {scanned}\n\nБарои рӯйхат: /vip_series\nБарои нашр баъди санҷиши пуррагӣ: /vip_complete "+str(sid)
    await message.answer(text_out)

@vip_dp.message(Command("vip_series"))
async def vip_series_list(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,title,status FROM vip_series ORDER BY id DESC LIMIT 40")
        rows=await cur.fetchall()
    await message.answer("\n".join(f"{r['id']}. {r['title']} — {r['status']}" for r in rows) or "Ҳоло сериал нест.")

@vip_dp.message(Command("vip_sources"))
async def vip_sources_status(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT username,chat_id,enabled FROM vip_sources ORDER BY username")
        rows=await cur.fetchall()
    await message.answer("\n".join(f"{'🟢' if r['enabled'] else '🔴'} {r['username']} — {r['chat_id']}" for r in rows) or "Ҳанӯз каналҳо пайваст нашудаанд.")

@vip_dp.message(Command("vip_missing"))
async def vip_missing(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    parts=(message.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit(): await message.answer("Истифода: /vip_missing ID"); return
    sid=int(parts[1])
    series=await pool.fetchrow("SELECT title FROM vip_series WHERE id=$1",sid)
    if not series: await message.answer("Сериал ёфт нашуд."); return
    async with pool.lock:
        cur=await pool.connection.execute("SELECT episode_number FROM vip_episodes WHERE series_id=? ORDER BY episode_number",(sid,))
        rows=await cur.fetchall()
    nums=[int(x["episode_number"]) for x in rows]
    if not nums: await message.answer("Ҳоло қисм нест."); return
    expected=await pool.fetchval("SELECT expected_count FROM vip_series WHERE id=$1",sid) or max(nums)
    missing=sorted(set(range(1,int(expected)+1))-set(nums))
    await message.answer("🎬 "+series["title"]+"\nИнтизорӣ: "+str(expected)+" қисм\nҚисмҳои сабтшуда: "+", ".join(map(str,nums))+"\nГумшуда: "+(", ".join(map(str,missing)) if missing else "нест"))

async def vip_publish_series(sid):
    series=await pool.fetchrow("SELECT * FROM vip_series WHERE id=$1",sid)
    if not series or series.get("status") not in ("collecting","complete","published"):
        return False,"❌ Сериал ёфт нашуд."
    async with pool.lock:
        cur=await pool.connection.execute("SELECT id,episode_number FROM vip_episodes WHERE series_id=? AND status IN ('stored','published') ORDER BY episode_number",(sid,))
        eps=await cur.fetchall()
    nums=[int(e["episode_number"]) for e in eps]
    expected=max(nums) if nums else 0
    if not nums or nums!=list(range(1,expected+1)):
        return False,"❌ Қисмҳо пайдарпай нестанд. Қисмҳои гумшударо аввал илова кун."
    poster_id=series.get("poster_archive_id")
    if not poster_id:
        return False,"❌ Постери сериал сабт нашудааст; барои нашри як постер он ҳатмист."
    caption=(f"💎 GEM SERIES | VIP\n"
             f"━━━━━━━━━━━━━━━━\n"
             f"👑 МАХСУС БАРОИ АЪЗОЁНИ VIP\n\n"
             f"🍿 {series['title']}\n"
             f"🎞 ҚИСМҲО: 1–{max(nums)}\n"
             f"🎙 ДУБЛЯЖ: ФОРСӢ\n"
             f"📌 СИФАТ: HD\n\n"
             f"💎 ДАСТРАСӢ: ТАНҲО VIP\n"
             f"━━━━━━━━━━━━━━━━\n"
             f"🔐 Барои тамошои ҳамаи қисмҳо ба GEM SERIES VIP дохил шавед.")
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="▶️ ТАМОШОИ ҲАМАИ ҚИСМҲО",url=f"https://t.me/{VIP_BOT_USERNAME}?start=series_{sid}")]])
    try:
        sent=await vip_bot.copy_message(DESTINATION_CHANNEL,VIP_DATABASE_CHANNEL,int(poster_id),caption=caption,reply_markup=kb)
        await pool.execute("UPDATE vip_series SET status='published' WHERE id=$1",sid)
        await pool.execute("UPDATE vip_episodes SET status='published' WHERE series_id=$1 AND status IN ('stored','published')",sid)
        return True,f"✅ Сериал дар канал бо як постер нашр шуд.\nҚисмҳо: {len(eps)}\nПости канал: {sent.message_id}"
    except Exception:
        log.exception("VIP series poster publish failed")
        return False,"❌ Нашри постер ноком шуд. Иҷозати VIP-ботро дар канали мақсад санҷ."

@vip_dp.message(Command("vip_complete"))
async def vip_complete(message:Message):
    if not message.from_user or message.from_user.id!=VIP_ADMIN_ID: return
    parts=(message.text or "").split()
    if len(parts)!=2 or not parts[1].isdigit():
        await message.answer("Истифода: /vip_complete ID"); return
    ok,info=await vip_publish_series(int(parts[1]))
    await message.answer(info)

async def vip_webhook(request:Request,x_telegram_bot_api_secret_token:str|None=Header(default=None)):
    if not vip_bot or not VIP_WEBHOOK_SECRET: raise HTTPException(status_code=503,detail="VIP bot is not configured")
    if x_telegram_bot_api_secret_token!=VIP_WEBHOOK_SECRET: raise HTTPException(status_code=403,detail="Invalid VIP webhook secret")
    try:
        upd=Update.model_validate(await request.json(),context={"bot":vip_bot})
        await vip_dp.feed_update(vip_bot,upd)
    except Exception:
        log.exception("VIP webhook processing failed"); raise HTTPException(status_code=400,detail="Invalid VIP update")
    return JSONResponse({"ok":True})


async def process_telegram_update(update):
    async with update_semaphore:
        update_id=getattr(update,"update_id",None)
        for attempt in range(1,4):
            try:
                await asyncio.wait_for(dp.feed_update(bot,update),timeout=30)
                log.info("Telegram update processed: update_id=%s",update_id)
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Telegram update failed (attempt %s/3): update_id=%s",attempt,update_id)
                if attempt < 3:
                    await asyncio.sleep(attempt * 2)
        log.error("Telegram update abandoned after retries: update_id=%s",update_id)

async def telegram_update_worker():
    log.info("Telegram update worker started; sequential processing enabled")
    while True:
        update=await update_queue.get()
        try:
            update_id=getattr(update,"update_id",None)
            if update_id is not None and update_id in processed_update_ids:
                log.info("Duplicate Telegram update ignored: update_id=%s",update_id)
                continue
            await process_telegram_update(update)
            if update_id is not None:
                processed_update_ids.add(update_id)
                if len(processed_update_ids)>5000:
                    processed_update_ids.clear()
                    processed_update_ids.add(update_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Telegram update worker failed")
        finally:
            update_queue.task_done()

async def telegram_worker_supervisor():
    """Keep the webhook update consumer alive for the entire app lifespan."""
    while True:
        try:
            await telegram_update_worker()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Telegram worker crashed; restarting in 2 seconds")
            await asyncio.sleep(2)

async def keepalive_worker():
    """Check webhook state without routing a self-request through the public HF proxy."""
    target_webhook=f"{PUBLIC_URL}/telegram/webhook"
    while True:
        await asyncio.sleep(600)
        try:
            info=await bot.get_webhook_info()
            if info.url != target_webhook:
                log.error("Webhook watchdog: expected=%s actual=%s; restoring",target_webhook,info.url)
                await bot.set_webhook(
                    url=target_webhook,
                    secret_token=WEBHOOK_SECRET,
                    allowed_updates=["message","callback_query"],
                    drop_pending_updates=False
                )
                info=await bot.get_webhook_info()
            log.info(
                "10-minute heartbeat: webhook_ok=%s expected=%s actual=%s pending=%s last_error=%s",
                info.url==target_webhook, target_webhook, info.url,
                info.pending_update_count, info.last_error_message
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("10-minute heartbeat/webhook watchdog failed")

@asynccontextmanager
async def lifespan(app:FastAPI):
    global pool, update_worker_task, heartbeat_task
    pool=None
    try:
        pool=await open_database()
        log.info("Persistent SQLite database ready; Neon is not used.")
    except Exception:
        log.exception("Persistent SQLite database could not be opened at %s.",DB_PATH)
        if pool:
            try:
                await pool.close()
            except Exception:
                pass
        pool=None
    global BOT_USERNAME
    me=await bot.get_me()
    if me.username:
        BOT_USERNAME=me.username
    log.info("Bot identity verified: @%s",BOT_USERNAME)
    try:
        await bot.set_my_description(
            description="🎬 GEM SERIES — Ҷаҳони сериалҳо!\n\n🍿 Тамошои сериалҳои гуногун бо дубляжи форсӣ ва сифати HD.\n🎞 Қисмҳои нав мунтазам илова мешаванд.\n▶️ Аз каталог сериалро интихоб кунед ё тугмаи «ТАМОШО КАРДАН»-ро пахш намоед.\n❤️ Сериалҳои дӯстдоштаатонро осон тамошо кунед!"
        )
        await bot.set_my_short_description(
            short_description="🎬 Сериалҳо бо дубляжи форсӣ ва сифати HD."
        )
        log.info("GEM SERIES bot profile descriptions updated")
    except Exception:
        log.exception("Could not update Telegram bot profile descriptions")
    update_worker_task=asyncio.create_task(telegram_worker_supervisor(),name="telegram-update-worker-supervisor")
    heartbeat_task=asyncio.create_task(keepalive_worker(),name="ten-minute-heartbeat")
    log.info("Telegram update worker supervisor started")
    log.info("10-minute health heartbeat scheduled")
    if pool is not None:
        await start_mtproto_listener()
    target_webhook=f"{PUBLIC_URL}/telegram/webhook"
    log.info("Resolved public host: SPACE_HOST=%r PUBLIC_URL=%s webhook_target=%s",
             SPACE_HOST,PUBLIC_URL,target_webhook)
    # Always re-apply the complete webhook configuration. Checking only the URL
    # leaves stale secret_token / allowed_updates in place after Space restarts.
    await bot.set_webhook(
        url=target_webhook,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["message","callback_query"],
        drop_pending_updates=False
    )
    webhook_info=await bot.get_webhook_info()
    log.info(
        "Telegram webhook configured: url=%s pending=%s last_error=%s allowed_updates=%s",
        webhook_info.url, webhook_info.pending_update_count,
        webhook_info.last_error_message, webhook_info.allowed_updates
    )
    if webhook_info.url != target_webhook:
        raise RuntimeError("Telegram webhook URL verification failed")
    log.info("Telegram webhook ready: %s", target_webhook)
    if vip_bot:
        vip_me=await vip_bot.get_me()
        if vip_me.username: VIP_BOT_USERNAME=vip_me.username
        await vip_bot.set_my_commands([
            BotCommand(command="start",description="Менюи асосӣ"),
            BotCommand(command="help",description="Кӯмак ва фармонҳо"),
            BotCommand(command="catalog",description="Каталоги сериалҳои VIP"),
            BotCommand(command="search",description="Ҷустуҷӯи сериал"),
            BotCommand(command="status",description="Вазъи обуна"),
            BotCommand(command="buy",description="Харидани VIP"),
        ])
        await vip_bot.set_my_commands([
            BotCommand(command="panel",description="🛠 Панели идоракунии админ"),
            BotCommand(command="series",description="🎬 1 қисм ё /series 7 барои 7 қисм"),
            BotCommand(command="vip_done",description="✅ Анҷом ва нашри сериал"),
            BotCommand(command="vip_cancel",description="❌ Бекор кардани боркунӣ"),
        ],scope=BotCommandScopeChat(chat_id=VIP_ADMIN_ID))
        vip_target=PUBLIC_URL+"/vip/telegram/webhook"
        await vip_bot.set_webhook(url=vip_target,secret_token=VIP_WEBHOOK_SECRET,allowed_updates=["message","callback_query"],drop_pending_updates=False)
        vip_info=await vip_bot.get_webhook_info()
        if vip_info.url!=vip_target: raise RuntimeError("VIP webhook URL verification failed")
        log.info("VIP webhook ready: @%s",VIP_BOT_USERNAME)
    else: log.warning("VIP_BOT_TOKEN absent; VIP bot disabled.")
    log.info("Channel config: source=%r archive=%r target=%r subscription_channels=%r",
             SOURCE_CHANNEL,DATABASE_CHANNEL,DESTINATION_CHANNEL,SUBSCRIPTION_CHANNELS)
    log.info("GEM SERIES started; database_mode=%s db_path=%s", "sqlite" if pool is not None else "unavailable",DB_PATH)
    try:
        yield
    finally:
        if heartbeat_task:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
        if update_worker_task:
            update_worker_task.cancel()
            try:
                await update_worker_task
            except asyncio.CancelledError:
                pass
        for task in list(update_tasks):
            task.cancel()
        if update_tasks:
            await asyncio.gather(*update_tasks,return_exceptions=True)
        if user_client and user_client.is_connected():
            await user_client.disconnect()
        # Keep the webhook registered during shutdown. An old/restarting
        # Space process must not erase the webhook configured by its replacement.
        await bot.session.close()
        if vip_bot: await vip_bot.session.close()
        if pool:
            await pool.close()

app=FastAPI(title="GEM SERIES Bot",lifespan=lifespan)
app.post("/vip/telegram/webhook")(vip_webhook)

@app.get("/api/status")
async def root():
    return {"service":"GEM SERIES","status":"ok"}

@app.get("/health")
async def health():
    if pool is None:
        return {"status":"starting"}
    count=None
    session=False
    db_status="unavailable"
    if pool is not None:
        try:
            count=await pool.fetchval("SELECT COUNT(*) FROM gem_posts")
            session=await pool.fetchval("SELECT EXISTS(SELECT 1 FROM gem_listener_sessions WHERE session_name='gem-series-user')")
            db_status="connected"
        except Exception:
            log.exception("Health database probe failed")
            db_status="unavailable"
    try:
        webhook_info=await bot.get_webhook_info()
        webhook={"url":webhook_info.url,"pending":webhook_info.pending_update_count,
                 "last_error":webhook_info.last_error_message}
    except Exception as exc:
        webhook={"url":None,"pending":None,"last_error":type(exc).__name__}
    vip_connected=0
    vip_episode_count=0
    vip_series_count=0
    try:
        vip_connected=await pool.fetchval("SELECT COUNT(*) FROM vip_sources WHERE enabled=1") or 0
        vip_episode_count=await pool.fetchval("SELECT COUNT(*) FROM vip_episodes") or 0
        vip_series_count=await pool.fetchval("SELECT COUNT(*) FROM vip_series") or 0
    except Exception:
        log.exception("VIP health probe failed")
    try:
        vip_hook_info=await vip_bot.get_webhook_info() if vip_bot else None
        vip_hook={"url":vip_hook_info.url,"pending":vip_hook_info.pending_update_count,
                  "last_error":vip_hook_info.last_error_message} if vip_hook_info else None
    except Exception as exc:
        vip_hook={"url":None,"pending":None,"last_error":type(exc).__name__}
    return {"status":"degraded" if db_status!="connected" else "healthy","database":db_status,"posts":count,
            "mtproto_session_configured":bool(session),
            "listener_connected":bool(user_client and user_client.is_connected()),
            "telegram_worker_running":bool(update_worker_task and not update_worker_task.done()),
            "telegram_queue_size":update_queue.qsize(),
            "telegram_webhook":webhook,
            "source_bot_cooldown_seconds":source_bot_cooldown_remaining(),
            "source":"@"+str(SOURCE_CHANNEL).lstrip("@"),
            "vip_bot_configured":bool(vip_bot and VIP_WEBHOOK_SECRET),
            "vip_webhook":vip_hook,"vip_sources_configured":len(VIP_SOURCE_CHANNELS),
            "vip_sources_resolved":vip_connected,"vip_series":vip_series_count,"vip_episodes":vip_episode_count}


def owner_key_ok(request: Request):
    import hmac
    expected=os.getenv("TELETHON_LOGIN_ADMIN_KEY","")
    supplied=request.headers.get("x-owner-key","")
    if len(expected)<24 or not supplied or not hmac.compare_digest(expected,supplied):
        raise HTTPException(status_code=403,detail="Owner access denied")

def session_cipher():
    secret=os.getenv("TELETHON_SESSION_ENCRYPTION_KEY","")
    if len(secret)<24:
        raise HTTPException(status_code=503,detail="Session encryption secret is not configured")
    key=base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)

@app.get("/owner",response_class=HTMLResponse)
async def owner_login_page():
    return HTMLResponse("""<!doctype html><html lang="tg"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GEM SERIES — Telegram setup</title><style>
body{font:16px Arial;background:#07110c;color:#eef7ef;margin:0;padding:18px}
main{max-width:480px;margin:25px auto;background:#101d15;padding:20px;border-radius:16px}
input,button{box-sizing:border-box;width:100%;padding:14px;margin:7px 0;border-radius:9px;border:1px solid #45634d;font-size:16px}
input{background:#07110c;color:white}button{background:#28b463;color:#061009;font-weight:bold}
small{color:#b7c9bb}#status{white-space:pre-wrap;margin-top:14px}
</style><main><h2>🎬 GEM SERIES</h2><p>Танзими пайвасти Telegram</p>
<input id="key" type="password" placeholder="Калиди соҳиби бот (Admin Key)" autocomplete="off">
<input id="phone" placeholder="Рақами Telegram, мисол +992..." autocomplete="tel">
<button onclick="sendCode()">1. Фиристодани рамз</button>
<input id="code" placeholder="Рамзи Telegram" autocomplete="one-time-code">
<input id="password" type="password" placeholder="Пароли 2-қадама (агар фаъол бошад)" autocomplete="off">
<button onclick="verify()">2. Тасдиқ ва пайваст кардан</button>
<div id="status">Калид ва рамзи Telegram-ро ба касе нафиристед. Онҳо танҳо дар ҳамин саҳифа ворид карда мешаванд.</div>
</main><script>
const statusBox=document.getElementById('status');
async function call(path,data){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Owner-Key':document.getElementById('key').value},body:JSON.stringify(data)});const j=await r.json();if(!r.ok)throw Error(j.detail||'Хато');return j}
async function sendCode(){try{statusBox.textContent='Дархост фиристода мешавад...';let j=await call('/owner/request-code',{phone:document.getElementById('phone').value});statusBox.textContent=j.message}catch(e){statusBox.textContent='Хато: '+e.message}}
async function verify(){try{statusBox.textContent='Пайваст карда мешавад...';let j=await call('/owner/verify-code',{phone:document.getElementById('phone').value,code:document.getElementById('code').value,password:document.getElementById('password').value});statusBox.textContent=j.message}catch(e){statusBox.textContent='Хато: '+e.message}}
</script></html>""")

@app.post("/owner/request-code")
async def owner_request_code(request:Request):
    owner_key_ok(request)
    data=await request.json()
    phone=str(data.get("phone","")).strip()
    if not re.fullmatch(r"\+[1-9]\d{7,14}",phone):
        raise HTTPException(status_code=400,detail="Рақами телефонро бо формати +992 нависед")
    old=pending_login.pop(phone,None)
    if old:
        try: await old["client"].disconnect()
        except Exception: pass
    client=TelegramClient(StringSession(),API_ID,API_HASH)
    await client.connect()
    try:
        sent=await client.send_code_request(phone)
        pending_login[phone]={"client":client,"phone_code_hash":sent.phone_code_hash,"created":time.monotonic()}
        return {"ok":True,"message":"Рамз ба Telegram фиристода шуд. Рамзро танҳо дар ҳамин саҳифа ворид кунед."}
    except Exception:
        await client.disconnect()
        log.exception("Telegram login code request failed")
        raise HTTPException(status_code=400,detail="Telegram рамз нафиристод. Рақам ва API танзимотро санҷед.")

@app.post("/owner/verify-code")
async def owner_verify_code(request:Request):
    owner_key_ok(request)
    data=await request.json()
    phone=str(data.get("phone","")).strip()
    code=str(data.get("code","")).strip().replace(" ","")
    password=str(data.get("password",""))
    state=pending_login.get(phone)
    if not state or time.monotonic()-state["created"]>600:
        pending_login.pop(phone,None)
        raise HTTPException(status_code=400,detail="Дархости рамз гузаштааст. Рамзи нав гиред.")
    if not code or len(code)>16:
        raise HTTPException(status_code=400,detail="Рамз нодуруст аст.")
    client=state["client"]
    try:
        try:
            if password:
                await client.sign_in(password=password)
            else:
                await client.sign_in(phone=phone,code=code,phone_code_hash=state["phone_code_hash"])
        except SessionPasswordNeededError:
            raise HTTPException(status_code=428,detail="Пароли тасдиқи дуқадамаро дар майдони парол ворид кунед.")
        if not await client.is_user_authorized():
            raise HTTPException(status_code=400,detail="Telegram аккаунтро тасдиқ накард.")
        if pool is None:
            raise HTTPException(status_code=503,detail="Базаи маҳаллӣ дастрас нест. Space-ро аз нав оғоз кунед ва /health-ро санҷед.")
        encrypted=session_cipher().encrypt(client.session.save().encode("utf-8")).decode("ascii")
        await pool.execute("""INSERT INTO gem_listener_sessions(session_name,session_data,updated_at)
          VALUES('gem-series-user',$1,NOW())
          ON CONFLICT(session_name) DO UPDATE SET session_data=EXCLUDED.session_data,updated_at=NOW()""",encrypted)
        await client.disconnect()
        pending_login.pop(phone,None)
        await start_mtproto_listener()
        return {"ok":True,"message":"Telegram пайваст шуд. Ҳоло /health-ро санҷед."}
    except HTTPException:
        raise
    except Exception:
        log.exception("Telegram login verification failed")
        raise HTTPException(status_code=400,detail="Тасдиқ нашуд. Рамзро санҷед ё рамзи нав гиред.")


@app.post("/telegram/webhook")
async def telegram_webhook(request:Request,
 x_telegram_bot_api_secret_token:str|None=Header(default=None)):
    if x_telegram_bot_api_secret_token!=WEBHOOK_SECRET:
        raise HTTPException(status_code=403,detail="Invalid webhook secret")
    try:
        update=Update.model_validate(await request.json(),context={"bot":bot})
        update_queue.put_nowait(update)
        log.info("Webhook update queued: update_id=%s queue_size=%s",update.update_id,update_queue.qsize())
    except asyncio.QueueFull:
        log.error("Telegram update queue is full; asking Telegram to retry")
        raise HTTPException(status_code=503,detail="Bot is busy; retry later")
    except Exception:
        log.exception("Invalid Telegram webhook update")
        raise HTTPException(status_code=400,detail="Invalid update")
    return JSONResponse({"ok":True,"queued":True})


# Hugging Face ZeroGPU requires the Gradio SDK. Mount the Gradio interface
# onto the existing FastAPI application so the Telegram webhook remains available.
import gradio as gr

@spaces.GPU(duration=30)
def zerogpu_probe():
    # Minimal registered ZeroGPU handler; this bot itself does not need GPU compute.
    return "ZeroGPU handler registered. GEM SERIES uses CPU for Telegram tasks."

async def gradio_status():
    try:
        data = await health()
        return "\n".join(f"- **{k}:** {v}" for k, v in data.items())
    except Exception as exc:
        return f"Status check failed: {type(exc).__name__}: {exc}"

with gr.Blocks(title="GEM SERIES") as demo:
    gr.Markdown("# 🎬 GEM SERIES\nПанели санҷиши бот")
    status_box = gr.Markdown("Барои дидани ҳолати сервер тугмаро пахш кунед.")
    refresh = gr.Button("🔄 Санҷидани сервер", variant="primary")
    refresh.click(fn=gradio_status, outputs=status_box)
    gpu_check = gr.Button("Санҷиши ZeroGPU")
    gpu_result = gr.Markdown()
    gpu_check.click(fn=zerogpu_probe, outputs=gpu_result)
    demo.load(fn=gradio_status, outputs=status_box)

@app.get("/", include_in_schema=False)
async def app_home():
    return RedirectResponse(url="/ui", status_code=307)

app = gr.mount_gradio_app(app, demo, path="/ui")

def report_zerogpu_startup():
    """Report registered @spaces.GPU handlers when using a mounted Gradio app."""
    try:
        from spaces.zero import startup as zero_startup
        zero_startup()
        log.info("ZeroGPU startup report sent.")
    except ImportError:
        log.info("Non-ZeroGPU runtime; skipping ZeroGPU startup report.")


# Public one-screen idea collection page. Submissions are stored in the persistent
# GEM SERIES SQLite database and are never automatically deleted.
@app.get("/ideas", response_class=HTMLResponse, include_in_schema=False)
async def ideas_page():
    return HTMLResponse("""<!doctype html>
<html lang="tg"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#07111b"><title>Idea Space — Пешниҳоди идея</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:28px 15px 48px;font-family:Inter,system-ui,-apple-system,Arial,sans-serif;color:#f3f8ff;
background:radial-gradient(ellipse at 8% 8%,#12634a88 0,transparent 38%),radial-gradient(ellipse at 95% 88%,#1557a588 0,transparent 42%),linear-gradient(135deg,#050b12,#08151b 52%,#07101d)}
.wrap{width:min(100%,620px);margin:0 auto}
.top{display:flex;align-items:center;justify-content:space-between;margin:5px 3px 20px}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;letter-spacing:.2px}.brandmark{width:38px;height:38px;border-radius:13px;display:grid;place-items:center;background:linear-gradient(135deg,#36e6a0,#4b9cff);color:#06131b;font-size:19px}
.tag{font-size:11px;letter-spacing:1.5px;color:#9db8c9;border:1px solid #ffffff1c;padding:8px 11px;border-radius:30px;background:#ffffff08}
.panel{position:relative;overflow:hidden;padding:clamp(22px,5vw,34px);border:1px solid #ffffff25;border-radius:30px;background:linear-gradient(145deg,#ffffff1c,#ffffff08 55%,#ffffff0b);backdrop-filter:blur(28px);-webkit-backdrop-filter:blur(28px);box-shadow:0 28px 90px #0008,inset 0 1px #ffffff24}
.panel:before{content:"";position:absolute;inset:0 auto auto 10%;width:75%;height:1px;background:linear-gradient(90deg,transparent,#ffffff70,transparent)}
.eyebrow{display:inline-flex;align-items:center;gap:8px;color:#74e8b2;font-size:12px;font-weight:800;letter-spacing:1.8px;text-transform:uppercase}
h1{font-size:clamp(29px,7vw,39px);line-height:1.12;letter-spacing:-1.2px;margin:14px 0 10px}
.intro{margin:0 0 25px;color:#b5c8d5;line-height:1.7;font-size:15px}
.field{margin:18px 0}label{display:block;margin:0 0 9px;color:#d9e7f0;font-size:13px;font-weight:700}
input,select,textarea{display:block;width:100%;border:1px solid #ffffff25;border-radius:16px;padding:15px 16px;background:#07131dcc;color:#f4f9ff;font:inherit;outline:none;box-shadow:inset 0 1px 8px #0003;transition:border-color .2s,box-shadow .2s}
input:focus,select:focus,textarea:focus{border-color:#4ce6ae;box-shadow:0 0 0 4px #3de5a31c}
textarea{min-height:126px;resize:vertical;line-height:1.55}select{appearance:auto}
::placeholder{color:#718797}
.note{display:flex;gap:10px;align-items:flex-start;margin:19px 0 4px;padding:13px 14px;border:1px solid #4ce6ae2b;border-radius:15px;background:#35d99a0c;color:#b8d9ca;font-size:12px;line-height:1.55}
.note span{font-size:17px}
button{width:100%;margin-top:20px;padding:16px;border:0;border-radius:16px;background:linear-gradient(100deg,#3de6a0,#54a4ff);color:#04151a;font-size:16px;font-weight:900;letter-spacing:.1px;box-shadow:0 10px 28px #239e8b35;cursor:pointer}
button:disabled{opacity:.65;cursor:wait}
.foot{text-align:center;margin:18px 0 0;color:#718b9b;font-size:11px;letter-spacing:.2px}
#result{display:none;margin-top:16px;padding:15px;border:1px solid #4ce6ae55;border-radius:15px;background:#12372b;color:#d5ffea;line-height:1.5}
@media(max-width:430px){body{padding:16px 11px 32px}.panel{border-radius:24px}.top{margin-bottom:14px}}
</style></head><body><div class="wrap">
<header class="top"><div class="brand"><div class="brandmark">✦</div><span>IDEA SPACE</span></div><div class="tag">YOUR VOICE MATTERS</div></header>
<main class="panel">
<div class="eyebrow">✧ Фикри ту муҳим аст</div>
<h1>Идеяатро пешниҳод кун 💡</h1>
<p class="intro">Чӣ барнома, вебсайт ё бот метавонист зиндагиро осонтар кунад? Фикратро навис — ҳар идея хуш омадед аст. Пешниҳод комилан ройгон аст.</p>
<form id="ideaForm">
<div class="field"><label for="kind">Навъи идея</label><select id="kind" name="kind" required>
<option value="">Интихоб кун</option><option>📱 Барнома</option><option>🌐 Вебсайт</option><option>🛒 Интернет-мағоза</option><option>🤖 Telegram-бот</option><option>💡 Идеяи дигар</option></select></div>
<div class="field"><label for="problem">Идеяат чист?</label><textarea id="problem" name="problem" maxlength="3000" required placeholder="Масалан: мехоҳам интернет-мағозае бошад, ки ..."></textarea></div>
<div class="field"><label for="features">Кадом имкониятҳо дошта бошад?</label><textarea id="features" name="features" maxlength="3000" placeholder="Функсияҳо ва хусусиятҳои дилхоҳатро навис..."></textarea></div>
<div class="field"><label for="contact">Номи Telegram ё роҳи тамос <span style="color:#8ba3b2;font-weight:400">(ихтиёрӣ)</span></label><input id="contact" name="contact" maxlength="120" placeholder="@username"></div>
<div class="note"><span>🔒</span><div>Пешниҳоди идея ройгон аст. Барои фиристодани фикрат ҳеҷ гуна пардохт лозим нест.</div></div>
<button id="submitBtn" type="submit">Ирсоли идея <span aria-hidden="true">↗</span></button>
<div id="result" role="status" aria-live="polite"></div>
</form><div class="foot">IDEA SPACE · ҲАР ИДЕЯ АЗ ЯК ФИКР ОҒОЗ МЕШАВАД</div>
</main></div>
<script>
const form=document.getElementById('ideaForm'),btn=document.getElementById('submitBtn'),result=document.getElementById('result');
form.addEventListener('submit',async e=>{e.preventDefault();btn.disabled=true;btn.textContent='Фиристода мешавад...';result.style.display='none';
const payload=Object.fromEntries(new FormData(form).entries());payload.pay='Танҳо пешниҳоди ройгони идея';payload.budget='Ройгон';
try{const response=await fetch('/api/ideas',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
const data=await response.json();if(!response.ok)throw new Error(data.detail||'Хатогӣ');
result.textContent='✅ Идеяат қабул ва сабт шуд! Ташаккур барои пешниҳодат.';result.style.display='block';form.reset();
}catch(err){result.textContent='❌ '+err.message+' Лутфан дубора кӯшиш кун.';result.style.display='block'}
finally{btn.disabled=false;btn.textContent='Ирсоли идея ↗'}});
</script></body></html>""")

@app.get("/ideas/admin", response_class=HTMLResponse, include_in_schema=False)
async def ideas_admin_page():
    return HTMLResponse("""<!doctype html><html lang="tg"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#07110d">
<title>GEM SERIES — Идеяҳои қабулшуда</title><style>
*{box-sizing:border-box}body{margin:0;padding:20px 13px 40px;background:#050b08;color:#eef8f2;font:15px system-ui,Arial}
main{max-width:720px;margin:15px auto}h1{font-size:24px}.sub{color:#9fb6a8}
input,button{width:100%;padding:14px;border-radius:12px;font:inherit;margin:7px 0}
input{background:#0b1710;color:white;border:1px solid #ffffff28}button{border:0;background:linear-gradient(100deg,#39e58d,#58a9ff);font-weight:800;color:#06130c}
.card{margin:12px 0;padding:17px;border:1px solid #ffffff20;border-radius:17px;background:#0d1912;overflow-wrap:anywhere}
.meta{font-size:12px;color:#9fb6a8}.empty{padding:20px;text-align:center;color:#b9cbbf}
</style></head><body><main><h1>🔐 GEM SERIES — Идеяҳои қабулшуда</h1>
<p class="sub">Калиди админро ворид кунед, то пешниҳодҳои корбаронро бинед.</p>
<form method="post" action="/ideas/admin">
<input name="admin_key" type="password" placeholder="Admin Key" autocomplete="off" required>
<button type="submit">Намоиш додани идеяҳо</button>
</form></main></body></html>""")

@app.post("/ideas/admin", response_class=HTMLResponse, include_in_schema=False)
async def ideas_admin_submit(request: Request):
    import html as html_escape
    import hmac
    from urllib.parse import parse_qs
    body = (await request.body()).decode("utf-8", "replace")
    form = parse_qs(body, keep_blank_values=True)
    supplied = form.get("admin_key", [""])[0].strip()
    expected = os.getenv("TELETHON_LOGIN_ADMIN_KEY", "").strip()
    supplied = supplied.strip()
    if len(expected) < 24:
        return HTMLResponse("""<!doctype html><html lang="tg"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#050b08;color:#fff;font:16px Arial;padding:24px"><h2>Калиди админ дар сервер танзим нашудааст</h2><p>Дар Hugging Face → Settings → Secrets, номи TELETHON_LOGIN_ADMIN_KEY-ро санҷед ва Space-ро Restart кунед.</p><a style="color:#58a9ff" href="/ideas/admin">Бозгашт</a></body></html>""", status_code=503)
    if not supplied or not hmac.compare_digest(expected, supplied):
        return HTMLResponse("""<!doctype html><html lang="tg"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#050b08;color:#fff;font:16px Arial;padding:24px"><h2>Калиди воридшуда нодуруст аст</h2><p>Калид бояд айнан бо Value-и ҷории TELETHON_LOGIN_ADMIN_KEY мувофиқат кунад. Фосилаи иловагӣ ё калиди кӯҳнаро истифода накунед.</p><a style="color:#58a9ff" href="/ideas/admin">Боз кӯшиш кардан</a></body></html>""", status_code=403)
    if pool is None:
        return HTMLResponse("<h2>Database unavailable</h2><a href='/ideas/admin'>Бозгашт</a>", status_code=503)
    await pool.execute("""CREATE TABLE IF NOT EXISTS idea_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL, problem TEXT NOT NULL, features TEXT NOT NULL DEFAULT '',
        pay_intent TEXT NOT NULL, budget TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    async with pool.lock:
        cur = await pool.connection.execute(
            "SELECT id,kind,problem,features,pay_intent,budget,contact,created_at FROM idea_submissions ORDER BY id DESC"
        )
        rows = await cur.fetchall()
    esc = html_escape.escape
    cards = "".join(
        "<article class='card'><div class='meta'>#" + esc(str(row["id"])) + " · " + esc(str(row["created_at"])) +
        "</div><h3>" + esc(str(row["kind"])) + "</h3><p><b>Мушкил:</b><br>" + esc(str(row["problem"])).replace("\\n", "<br>") +
        "</p><p><b>Имкониятҳо:</b><br>" + esc(str(row["features"] or "Нишон дода нашудааст")).replace("\\n", "<br>") +
        "</p><p><b>Пардохт:</b> " + esc(str(row["pay_intent"])) + "</p><p><b>Буҷа:</b> " + esc(str(row["budget"])) +
        "</p><p><b>Тамос:</b> " + esc(str(row["contact"] or "Надодааст")) + "</p></article>"
        for row in rows
    ) or "<div class='empty'>Ҳоло ягон идея пешниҳод нашудааст.</div>"
    page = """<!doctype html><html lang="tg"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>GEM SERIES — Идеяҳо</title><style>
    body{margin:0;padding:20px 13px 40px;background:#050b08;color:#eef8f2;font:15px system-ui,Arial}
    main{max-width:720px;margin:15px auto}h1{font-size:24px}.card{margin:12px 0;padding:17px;border:1px solid #ffffff20;border-radius:17px;background:#0d1912;overflow-wrap:anywhere}
    .meta,.sub{font-size:12px;color:#9fb6a8}.empty{padding:20px;text-align:center;color:#b9cbbf}a{color:#58a9ff}
    </style></head><body><main><h1>🔐 GEM SERIES — Идеяҳои қабулшуда</h1><p class="sub">Ҳамагӣ: COUNT идея</p>CARDS<p><a href="/ideas/admin">Бозгашт</a></p></main></body></html>"""
    page = page.replace("COUNT", str(len(rows))).replace("CARDS", cards)
    return HTMLResponse(page)

@app.post("/api/ideas")
async def submit_idea(request: Request):
    if pool is None:
        raise HTTPException(status_code=503, detail="Базаи маълумот ҳоло дастрас нест.")
    data = await request.json()
    kind = str(data.get("kind", "")).strip()[:80]
    problem = str(data.get("problem", "")).strip()[:3000]
    features = str(data.get("features", "")).strip()[:3000]
    pay = str(data.get("pay", "")).strip()[:100]
    budget = str(data.get("budget", "Намедонам")).strip()[:100]
    contact = str(data.get("contact", "")).strip()[:120]
    if not kind or not problem or not pay:
        raise HTTPException(status_code=400, detail="Майдонҳои ҳатмиро пур кунед.")
    if len(problem) < 10:
        raise HTTPException(status_code=400, detail="Мушкилро каме муфассалтар нависед.")
    await pool.execute("""CREATE TABLE IF NOT EXISTS idea_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL, problem TEXT NOT NULL, features TEXT NOT NULL DEFAULT '',
        pay_intent TEXT NOT NULL, budget TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    await pool.execute("""INSERT INTO idea_submissions(kind,problem,features,pay_intent,budget,contact)
        VALUES($1,$2,$3,$4,$5,$6)""", kind, problem, features, pay, budget, contact)
    log.info("New idea submission saved")
    return {"ok": True, "message": "Идея сабт шуд."}

@app.get("/api/ideas")
async def list_ideas(request: Request):
    owner_key_ok(request)
    if pool is None:
        raise HTTPException(status_code=503, detail="Database unavailable")
    await pool.execute("""CREATE TABLE IF NOT EXISTS idea_submissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL, problem TEXT NOT NULL, features TEXT NOT NULL DEFAULT '',
        pay_intent TEXT NOT NULL, budget TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    async with pool.lock:
        cur = await pool.connection.execute(
            "SELECT id,kind,problem,features,pay_intent,budget,contact,created_at FROM idea_submissions ORDER BY id DESC"
        )
        rows = await cur.fetchall()
    return {"count": len(rows), "ideas": [dict(row) for row in rows]}

if __name__=="__main__":
 report_zerogpu_startup()
 import uvicorn
 uvicorn.run(app,host="0.0.0.0",port=7860)