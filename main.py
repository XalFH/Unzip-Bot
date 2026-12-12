import asyncio
import json
import logging
import mimetypes
import os
import secrets
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

# Enable uvloop for maximum async I/O throughput on Linux/Docker
try:
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except Exception:
    pass

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

from aiohttp import web
from jinja2 import Environment, FileSystemLoader
from pyrogram import Client, filters, idle
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import FloodWait, UserNotParticipant
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ================= CONFIGURATION =================
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_RAW = os.getenv("ADMIN", "")
ADMIN_IDS = [int(x.strip()) for x in ADMIN_RAW.split(",") if x.strip().isdigit()]

PORT = int(os.getenv("PORT", "8080"))
CUSTOM_DOMAIN = "https://www.unzip.devs.surf"
BASE_URL = (os.getenv("BASE_URL") or CUSTOM_DOMAIN).rstrip("/")

WORK_DIR = Path("/tmp/unzip_bot_work")
DOWNLOAD_DIR = WORK_DIR / "downloads"
EXTRACT_DIR = WORK_DIR / "extracted"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
EXTRACT_DIR.mkdir(parents=True, exist_ok=True)

SUPPORTED_EXTS = (
    ".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz",
    ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".gz", ".bz2", ".xz", ".cab", ".iso"
)

# State & Fast In-Memory Caches
PENDING_PASSWORDS: dict[int, dict] = {}
ADMIN_INPUT_STATE: dict[int, str] = {}
USER_INPUT_STATE: dict[int, str] = {}
ACTIVE_DL_ALL: set[int] = set()
JOB_META_CACHE: dict[str, dict] = {}
SETTINGS_CACHE: dict = {"data": None, "expires": 0.0}
CACHED_404_HTML: str | None = None

BATCH_SEMAPHORE = asyncio.Semaphore(6)  # 6 concurrent Telegram transfers
BOT_USERNAME = ""

jinja_env = Environment(loader=FileSystemLoader(str(Path(__file__).parent)), autoescape=True)

app = Client(
    "unzip_cloud_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    workers=24,
    max_concurrent_transmissions=8,
)


# ================= FAST CACHED SETTINGS & HELPERS =================
async def get_cached_settings() -> dict:
    now = time.monotonic()
    if SETTINGS_CACHE["data"] is not None and now < SETTINGS_CACHE["expires"]:
        return SETTINGS_CACHE["data"]
    data = await db.get_bot_settings()
    SETTINGS_CACHE["data"] = data
    SETTINGS_CACHE["expires"] = now + 20.0  # 20s RAM cache
    return data


def invalidate_settings_cache():
    SETTINGS_CACHE["expires"] = 0.0


def human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def is_supported_archive(filename: str) -> bool:
    name = filename.lower()
    return any(name.endswith(ext) for ext in SUPPORTED_EXTS)


async def send_log(client: Client, text: str):
    try:
        settings = await get_cached_settings()
        log_ch = settings.get("log_channel")
        if log_ch:
            await client.send_message(log_ch, text, disable_web_page_preview=True)
    except Exception as e:
        logger.warning(f"Failed to send log message: {e}")


async def check_all_fsub(client: Client, user_id: int) -> list[dict]:
    if user_id in ADMIN_IDS:
        return []

    settings = await get_cached_settings()
    if not settings.get("fsub_enabled"):
        return []

    channels = settings.get("fsub_channels", [])
    if not channels:
        return []

    async def _check_one(ch: dict):
        ch_id = ch.get("id")
        if not ch_id:
            return None
        try:
            member = await client.get_chat_member(ch_id, user_id)
            if member.status in (
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.OWNER,
            ):
                return None
            return ch
        except UserNotParticipant:
            return ch
        except Exception as e:
            logger.warning(f"FSub check warning for {ch_id}: {e}")
            return None

    results = await asyncio.gather(*[_check_one(c) for c in channels])
    return [c for c in results if c is not None]


def build_fsub_keyboard(missing_channels: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for idx, ch in enumerate(missing_channels, start=1):
        title = ch.get("title") or f"Channel {idx}"
        url = ch.get("link") or "https://t.me/"
        rows.append([InlineKeyboardButton(f"📢 Join {title[:28]}", url=url)])
    rows.append([InlineKeyboardButton("✅ I Have Joined All — Verify", callback_data="verify_fsub")])
    return InlineKeyboardMarkup(rows)


async def enforce_access(client: Client, message_or_cb) -> bool:
    u = message_or_cb.from_user
    is_cb = isinstance(message_or_cb, CallbackQuery)
    msg = message_or_cb.message if is_cb else message_or_cb

    try:
        is_new, user, settings = await asyncio.gather(
            db.add_user(u.id, u.first_name or "", u.username or ""),
            db.get_user(u.id),
            get_cached_settings(),
        )
        if is_new:
            uname = f"@{u.username}" if u.username else "N/A"
            asyncio.create_task(
                send_log(
                    client,
                    f"🆕 **New User Joined**\n\n"
                    f"👤 **Name:** {u.first_name}\n"
                    f"🆔 **ID:** `{u.id}`\n"
                    f"🔗 **Username:** {uname}",
                )
            )
    except Exception as e:
        logger.error(f"DB access error: {e}")
        return True

    if user.get("is_banned") and u.id not in ADMIN_IDS:
        if is_cb:
            await message_or_cb.answer("🚫 You are banned from using this bot!", show_alert=True)
        else:
            await msg.reply_text("🚫 **Access Denied!**\nYou have been banned from using this bot.")
        return False

    if settings.get("maintenance") and u.id not in ADMIN_IDS:
        if is_cb:
            await message_or_cb.answer("🛠️ Bot is currently in maintenance mode!", show_alert=True)
        else:
            await msg.reply_text("🛠️ **Maintenance Mode Active**\nThe bot is temporarily under maintenance. Please try again later.")
        return False

    missing = await check_all_fsub(client, u.id)
    if missing:
        kb = build_fsub_keyboard(missing)
        fsub_text = (
            f"🔒 **Join Required Channels ({len(missing)} remaining)**\n\n"
            "You must join all required channels below to use this bot.\n"
            "After joining, tap **✅ I Have Joined All — Verify**."
        )
        if is_cb:
            await message_or_cb.answer("Please join all required channels first!", show_alert=True)
            await msg.reply_text(fsub_text, reply_markup=kb)
        else:
            await msg.reply_text(fsub_text, reply_markup=kb)
        return False

    return True


def extract_archive_sync(archive_path: Path, out_dir: Path, password: str = "") -> tuple[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["7z", "x", "-y", "-mmt=on", f"-p{password}", f"-o{str(out_dir)}", str(archive_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    output = (proc.stdout + "\n" + proc.stderr).lower()

    if proc.returncode == 0:
        return "ok", ""

    if any(k in output for k in ("wrong password", "can not open encrypted", "encrypted", "enter password")):
        shutil.rmtree(out_dir, ignore_errors=True)
        return ("wrong_password" if password else "need_password"), "Invalid or missing password."

    if archive_path.suffix.lower() == ".rar":
        out_dir.mkdir(parents=True, exist_ok=True)
        unrar_cmd = ["unrar-free", "-x"]
        if password:
            unrar_cmd.append(f"-p{password}")
        unrar_cmd.extend([str(archive_path), str(out_dir)])
        p2 = subprocess.run(unrar_cmd, capture_output=True, text=True)
        if p2.returncode == 0:
            return "ok", ""

    shutil.rmtree(out_dir, ignore_errors=True)
    return "error", (proc.stderr or proc.stdout or "Extraction failed.")[:300]


def collect_extracted_files(out_dir: Path) -> list[dict]:
    files = []
    idx = 0
    for root, _, filenames in os.walk(out_dir):
        for fname in sorted(filenames):
            if fname == ".meta.json" or fname.startswith(".bundle_"):
                continue
            fpath = Path(root) / fname
            if fpath.is_file():
                rel = fpath.relative_to(out_dir).as_posix()
                stat = fpath.stat()
                files.append({
                    "id": idx,
                    "name": fname,
                    "rel_path": rel,
                    "size": stat.st_size,
                    "size_str": human_size(stat.st_size),
                    "ext": fpath.suffix.lower().lstrip(".") or "file",
                })
                idx += 1
    return files


def save_job_metadata(token: str, owner_id: int, archive_name: str, files: list[dict]):
    meta = {
        "owner_id": owner_id,
        "archive_name": archive_name,
        "created_at": int(time.time()),
        "total_files": len(files),
        "total_size": human_size(sum(f["size"] for f in files)),
        "files": files,
    }
    JOB_META_CACHE[token] = meta
    meta_path = EXTRACT_DIR / token / ".meta.json"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def load_job_metadata(token: str) -> dict | None:
    if not token or "/" in token or "\\" in token or ".." in token:
        return None

    now = time.time()
    cached = JOB_META_CACHE.get(token)
    if cached:
        if now - cached.get("created_at", 0) > 7200:
            JOB_META_CACHE.pop(token, None)
            shutil.rmtree(EXTRACT_DIR / token, ignore_errors=True)
            return None
        return cached

    meta_path = EXTRACT_DIR / token / ".meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if now - meta.get("created_at", 0) > 7200:
            shutil.rmtree(EXTRACT_DIR / token, ignore_errors=True)
            return None
        JOB_META_CACHE[token] = meta
        return meta
    except Exception:
        return None


def main_extraction_keyboard(token: str, total_files: int) -> InlineKeyboardMarkup:
    cloud_url = f"{BASE_URL}/files/{token}"
    zip_url = f"{BASE_URL}/zipall/{token}"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"📥 Download All ({total_files})", callback_data=f"dlall:{token}"),
            InlineKeyboardButton("☁️ Cloud Download", url=cloud_url),
        ],
        [
            InlineKeyboardButton("📋 View & Pick Files", callback_data=f"flist:{token}:0"),
            InlineKeyboardButton("📦 ZIP Bundle", url=zip_url),
        ],
    ])


def file_list_keyboard(token: str, files: list[dict], page: int = 0) -> InlineKeyboardMarkup:
    per_page = 8
    total_pages = max(1, (len(files) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start = page * per_page
    chunk = files[start : start + per_page]

    rows = []
    for f in chunk:
        label = f"📄 {f['name'][:28]} ({f['size_str']})"
        rows.append([InlineKeyboardButton(label, callback_data=f"sfile:{token}:{f['id']}")])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"flist:{token}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"📑 {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"flist:{token}:{page + 1}"))
    rows.append(nav)

    rows.append([
        InlineKeyboardButton("📥 Download All", callback_data=f"dlall:{token}"),
        InlineKeyboardButton("☁️ Cloud Page", url=f"{BASE_URL}/files/{token}"),
    ])
    rows.append([InlineKeyboardButton("🔙 Back to Summary", callback_data=f"backsum:{token}")])
    return InlineKeyboardMarkup(rows)


async def send_single_extracted_file(
    client: Client,
    chat_id: int,
    fpath: Path,
    fmeta: dict,
    upload_as_doc: bool = True,
    prefix: str = "",
):
    display_name = f"{prefix}_{fmeta['name']}" if prefix else fmeta["name"]
    caption = f"📄 **File:** `{display_name}`\n💾 **Size:** `{fmeta['size_str']}`"
    ext = fmeta["ext"].lower()

    async with BATCH_SEMAPHORE:
        while True:
            try:
                if not upload_as_doc and ext in ("mp4", "mkv", "mov", "webm"):
                    await client.send_video(chat_id, video=str(fpath), caption=caption, file_name=display_name)
                elif not upload_as_doc and ext in ("mp3", "m4a", "flac", "wav", "ogg"):
                    await client.send_audio(chat_id, audio=str(fpath), caption=caption, file_name=display_name)
                elif not upload_as_doc and ext in ("jpg", "jpeg", "png", "webp"):
                    await client.send_photo(chat_id, photo=str(fpath), caption=caption)
                else:
                    await client.send_document(chat_id, document=str(fpath), caption=caption, file_name=display_name)
                break
            except FloodWait as fw:
                await asyncio.sleep(fw.value + 1)


async def dump_extracted_files(client: Client, user, archive_name: str, out_dir: Path, files: list[dict], cloud_url: str):
    try:
        settings = await get_cached_settings()
        dump_ch = settings.get("dump_channel")
        if not dump_ch:
            return

        total_size = human_size(sum(f["size"] for f in files))
        uname = f"@{user.username}" if user.username else "N/A"
        header = (
            f"📥 **Archive Dump**\n\n"
            f"👤 **User:** {user.first_name} (`{user.id}`) | {uname}\n"
            f"📦 **Archive:** `{archive_name}`\n"
            f"📂 **Files:** `{len(files)}` | **Size:** `{total_size}`\n"
            f"☁️ **Cloud Link:** {cloud_url}"
        )
        await client.send_message(dump_ch, header, disable_web_page_preview=True)

        tasks = []
        for f in files[:25]:
            fpath = out_dir / f["rel_path"]
            if fpath.is_file():
                tasks.append(send_single_extracted_file(client, dump_ch, fpath, f, upload_as_doc=True, prefix=""))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        if len(files) > 25:
            await client.send_message(
                dump_ch,
                f"ℹ️ `{len(files) - 25}` additional files available on Cloud Link: {cloud_url}",
                disable_web_page_preview=True,
            )
    except Exception as e:
        logger.warning(f"Dump channel error: {e}")


async def finalize_extraction(
    client: Client,
    message: Message,
    status_msg: Message,
    archive_path: Path,
    file_name: str,
    file_size: int,
    out_dir: Path,
    token: str,
    start_ts: float,
):
    files = await asyncio.to_thread(collect_extracted_files, out_dir)

    if archive_path.exists():
        archive_path.unlink(missing_ok=True)

    if not files:
        shutil.rmtree(out_dir, ignore_errors=True)
        await status_msg.edit_text("❌ **Extraction Failed:** The archive appears to be empty.")
        return

    save_job_metadata(token, message.from_user.id, file_name, files)
    asyncio.create_task(db.add_usage(message.from_user.id, file_size))

    elapsed = max(0.05, time.perf_counter() - start_ts)
    total_size = human_size(sum(f["size"] for f in files))
    cloud_url = f"{BASE_URL}/files/{token}"

    preview_lines = "\n".join(
        [f"• `{f['name'][:38]}` ({f['size_str']})" for f in files[:6]]
    )
    if len(files) > 6:
        preview_lines += f"\n*...and {len(files) - 6} more files*"

    await status_msg.edit_text(
        f"⚡ **Extracted in {elapsed:.2f}s!**\n\n"
        f"📦 **Archive:** `{file_name}`\n"
        f"📂 **Total Files:** `{len(files)}`\n"
        f"💾 **Total Extracted Size:** `{total_size}`\n\n"
        f"📋 **Files Preview:**\n{preview_lines}\n\n"
        f"👇 **Select an option below:**\n"
        f"• **📥 Download All** — Fast batch delivery in Telegram\n"
        f"• **☁️ Cloud Download** — View, preview & download any file online\n"
        f"• **📋 View & Pick** — Pick individual files in Telegram",
        reply_markup=main_extraction_keyboard(token, len(files)),
        disable_web_page_preview=True,
    )

    asyncio.create_task(dump_extracted_files(client, message.from_user, file_name, out_dir, files, cloud_url))
    asyncio.create_task(
        send_log(
            client,
            f"📦 **Archive Extracted ({elapsed:.2f}s)**\n\n"
            f"👤 **User:** {message.from_user.first_name} (`{message.from_user.id}`)\n"
            f"📄 **Archive:** `{file_name}` (`{human_size(file_size)}`)\n"
            f"📂 **Extracted Files:** `{len(files)}` (`{total_size}`)\n"
            f"☁️ **Cloud Link:** [Open Page]({cloud_url})",
        )
    )


async def cleanup_old_jobs():
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for folder in EXTRACT_DIR.iterdir():
            if folder.is_dir():
                try:
                    if now - folder.stat().st_mtime > 7200:
                        JOB_META_CACHE.pop(folder.name, None)
                        shutil.rmtree(folder, ignore_errors=True)
                except Exception:
                    pass


# ================= ADMIN PANEL UI BUILDER =================
async def build_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    s, cfg = await asyncio.gather(db.get_stats(), db.get_bot_settings())

    fsub_channels = cfg.get("fsub_channels", [])
    fsub_status = "✅ Active" if (cfg.get("fsub_enabled") and fsub_channels) else "❌ Off"
    dump_ch = cfg.get("dump_channel") or "Not Set"
    log_ch = cfg.get("log_channel") or "Not Set"
    limit_mb = cfg.get("daily_limit_mb", 20)
    maint = "🛠️ ON" if cfg.get("maintenance") else "🟢 OFF"

    if fsub_channels:
        fsub_lines = "\n".join(
            [f"  {i + 1}. **{c.get('title', 'Channel')}** (`{c.get('id')}`)" for i, c in enumerate(fsub_channels)]
        )
    else:
        fsub_lines = "  *No FSub channels configured*"

    fsub_toggle_label = "📢 FSub: ON" if cfg.get("fsub_enabled") else "📢 FSub: OFF"
    maint_toggle_label = "🛠️ Maint: ON" if cfg.get("maintenance") else "🛠️ Maint: OFF"

    text = (
        "⚙️ **Admin Control Panel**\n\n"
        f"🌐 **Domain:** `{BASE_URL}`\n"
        f"👥 **Users:** `{s['total']}` | 🚫 **Banned:** `{s['banned']}` | 📦 **Extractions:** `{s['extractions']}`\n\n"
        f"📢 **Force Subscribe ({len(fsub_channels)}/{db.MAX_FSUB_CHANNELS}):** `{fsub_status}`\n"
        f"{fsub_lines}\n\n"
        f"📥 **Dump Channel:** `{dump_ch}`\n"
        f"📜 **Log Channel:** `{log_ch}`\n"
        f"📊 **Daily Limit:** `{limit_mb} MB / Day`\n"
        f"🚦 **Maintenance:** `{maint}`"
    )

    rows = [
        [
            InlineKeyboardButton(fsub_toggle_label, callback_data="adm:toggle_fsub"),
            InlineKeyboardButton(
                f"➕ Add FSub ({len(fsub_channels)}/{db.MAX_FSUB_CHANNELS})",
                callback_data="adm:add_fsub",
            ),
        ]
    ]

    if fsub_channels:
        rem_row = [
            InlineKeyboardButton(f"🗑️ #{i + 1}", callback_data=f"adm:rem_fsub:{i}")
            for i in range(len(fsub_channels))
        ]
        rows.append(rem_row)

    rows.extend([
        [
            InlineKeyboardButton("📥 Set Dump Channel", callback_data="adm:set_dump"),
            InlineKeyboardButton("📜 Set Log Channel", callback_data="adm:set_log"),
        ],
        [
            InlineKeyboardButton(f"📊 Limit ({limit_mb} MB)", callback_data="adm:set_limit"),
            InlineKeyboardButton(maint_toggle_label, callback_data="adm:toggle_maint"),
        ],
        [
            InlineKeyboardButton("🚫 Ban User", callback_data="adm:ban_user"),
            InlineKeyboardButton("✅ Unban User", callback_data="adm:unban_user"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh Panel", callback_data="adm:refresh"),
        ],
    ])
    return text, InlineKeyboardMarkup(rows)


# ================= USER SETTINGS UI BUILDER =================
async def build_user_settings(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    user = await db.get_user(user_id)
    mode = "📄 Document" if user.get("upload_as_doc", True) else "🎬 Streamable Media"
    prefix = user.get("custom_prefix") or "None"

    text = (
        "⚙️ **Your Personal Settings**\n\n"
        f"📤 **Upload Mode:** `{mode}`\n"
        f"🏷️ **Filename Prefix:** `{prefix}`\n\n"
        "Customize how extracted files are delivered to you:"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📤 Mode: {mode}", callback_data="usr:toggle_mode")],
        [
            InlineKeyboardButton("🏷️ Set Prefix", callback_data="usr:set_prefix"),
            InlineKeyboardButton("🗑️ Clear Prefix", callback_data="usr:clear_prefix"),
        ],
    ])
    return text, kb


# ================= TELEGRAM COMMAND HANDLERS =================
@app.on_message(filters.command("start") & filters.private)
async def start_cmd(client: Client, message: Message):
    if not await enforce_access(client, message):
        return

    u = message.from_user
    user, cfg = await asyncio.gather(db.get_user(u.id), get_cached_settings())
    limit_mb = int(cfg.get("daily_limit_mb", 20))
    limit_bytes = limit_mb * 1024 * 1024

    is_admin = u.id in ADMIN_IDS
    used = human_size(user.get("daily_used", 0))
    rem = "Unlimited" if is_admin else human_size(max(0, limit_bytes - user.get("daily_used", 0)))
    limit_display = "Unlimited" if is_admin else f"{limit_mb} MB / Day"

    text = (
        f"👋 **Welcome, {u.first_name}!**\n\n"
        f"⚡ **Turbo Unzip & Cloud Downloader Bot**\n"
        f"Send any archive file (including password-protected archives) to extract it instantly with **One-Tap Download All** and a **Universal Cloud File Viewer**.\n\n"
        f"📦 **Supported Formats:**\n"
        f"`.zip` `.rar` `.7z` `.tar` `.tar.gz` `.tgz` `.tar.bz2` `.tar.xz` `.gz` `.iso`\n\n"
        f"📊 **Daily Limit:** `{limit_display}`\n"
        f"📈 **Used Today:** `{used}` | **Remaining:** `{rem}`"
    )

    rows = [
        [
            InlineKeyboardButton("📊 My Quota", callback_data="my_quota"),
            InlineKeyboardButton("⚙️ My Settings", callback_data="open_usettings"),
        ],
        [
            InlineKeyboardButton("📦 Supported Formats", callback_data="formats"),
        ],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton("🛠️ Admin Control Panel", callback_data="adm:refresh")])

    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.MARKDOWN)


@app.on_message(filters.command(["admin", "settings"]) & filters.private)
async def admin_panel_cmd(client: Client, message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.reply_text("❌ **Access Denied:** Admin only command.")
        return
    text, kb = await build_admin_panel()
    await message.reply_text(text, reply_markup=kb)


@app.on_message(filters.command("usettings") & filters.private)
async def user_settings_cmd(client: Client, message: Message):
    if not await enforce_access(client, message):
        return
    text, kb = await build_user_settings(message.from_user.id)
    await message.reply_text(text, reply_markup=kb)


@app.on_message(filters.command("myquota") & filters.private)
async def myquota_cmd(client: Client, message: Message):
    if not await enforce_access(client, message):
        return
    u = message.from_user
    user, cfg = await asyncio.gather(db.get_user(u.id), get_cached_settings())
    limit_mb = int(cfg.get("daily_limit_mb", 20))
    limit_bytes = limit_mb * 1024 * 1024
    is_admin = u.id in ADMIN_IDS
    used = human_size(user.get("daily_used", 0))
    rem = "Unlimited" if is_admin else human_size(max(0, limit_bytes - user.get("daily_used", 0)))
    limit_display = "Unlimited" if is_admin else f"{limit_mb} MB"

    await message.reply_text(
        f"📊 **Your Daily Quota**\n\n"
        f"👤 **User ID:** `{u.id}`\n"
        f"📦 **Daily Limit:** `{limit_display}`\n"
        f"📈 **Used Today:** `{used}`\n"
        f"🔋 **Remaining Today:** `{rem}`\n"
        f"⚡ **Total Extractions:** `{user.get('total_extractions', 0)}`"
    )


@app.on_message(filters.command("cancel") & filters.private)
async def cancel_cmd(client: Client, message: Message):
    uid = message.from_user.id
    cancelled = False

    if uid in PENDING_PASSWORDS:
        info = PENDING_PASSWORDS.pop(uid)
        if info["archive_path"].exists():
            info["archive_path"].unlink(missing_ok=True)
        cancelled = True
    if uid in ADMIN_INPUT_STATE:
        ADMIN_INPUT_STATE.pop(uid, None)
        cancelled = True
    if uid in USER_INPUT_STATE:
        USER_INPUT_STATE.pop(uid, None)
        cancelled = True
    if uid in ACTIVE_DL_ALL:
        ACTIVE_DL_ALL.discard(uid)
        cancelled = True

    if cancelled:
        await message.reply_text("✅ **Active task cancelled.**")
    else:
        await message.reply_text("ℹ️ No active task running.")


# ================= DOCUMENT HANDLER =================
@app.on_message(filters.document & filters.private)
async def handle_document(client: Client, message: Message):
    if not await enforce_access(client, message):
        return

    start_ts = time.perf_counter()
    u = message.from_user
    doc = message.document
    file_name = doc.file_name or "archive.zip"
    file_size = doc.file_size or 0

    if not is_supported_archive(file_name):
        await message.reply_text(
            "❌ **Unsupported File Format!**\n\n"
            "Send a supported archive file:\n"
            "`.zip`, `.rar`, `.7z`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`, `.gz`, `.iso`"
        )
        return

    allowed, remaining, limit_bytes = await db.check_quota(u.id, file_size, ADMIN_IDS)
    if not allowed:
        await message.reply_text(
            f"🚫 **Daily Limit Reached ({human_size(limit_bytes)} / Day)!**\n\n"
            f"📦 **Archive Size:** `{human_size(file_size)}`\n"
            f"🔋 **Remaining Quota Today:** `{human_size(remaining)}`\n\n"
            f"Your quota resets daily at midnight (IST)."
        )
        return

    status_msg = await message.reply_text(
        f"⚡ **Downloading...** `{file_name}` (`{human_size(file_size)}`)"
    )

    token = secrets.token_urlsafe(10)
    archive_path = DOWNLOAD_DIR / f"{token}_{file_name}"
    out_dir = EXTRACT_DIR / token

    try:
        await message.download(file_name=str(archive_path))
    except Exception as e:
        await status_msg.edit_text(f"❌ **Download Failed:** `{e}`")
        return

    await status_msg.edit_text("⚙️ **Extracting archive at turbo speed...**")

    status, err = await asyncio.to_thread(extract_archive_sync, archive_path, out_dir, "")

    if status == "ok":
        await finalize_extraction(client, message, status_msg, archive_path, file_name, file_size, out_dir, token, start_ts)
    elif status == "need_password":
        PENDING_PASSWORDS[u.id] = {
            "archive_path": archive_path,
            "file_name": file_name,
            "file_size": file_size,
            "token": token,
            "out_dir": out_dir,
        }
        await status_msg.edit_text(
            f"🔐 **Password Protected Archive!**\n\n"
            f"📦 **File:** `{file_name}`\n"
            f"🔑 Reply with the **password** to unlock & extract (or `/cancel`)."
        )
    else:
        archive_path.unlink(missing_ok=True)
        await status_msg.edit_text(f"❌ **Extraction Error:**\n`{err}`")


# ================= CALLBACK QUERY HANDLER =================
@app.on_callback_query()
async def cb_handler(client: Client, cb: CallbackQuery):
    u = cb.from_user
    data = cb.data or ""

    if data == "noop":
        await cb.answer()
        return

    if data == "verify_fsub":
        missing = await check_all_fsub(client, u.id)
        if not missing:
            await cb.answer("✅ All channels verified! You can use the bot now.", show_alert=True)
            try:
                await cb.message.delete()
            except Exception:
                pass
        else:
            await cb.answer(f"❌ Still need to join {len(missing)} channel(s)!", show_alert=True)
            try:
                await cb.message.edit_reply_markup(build_fsub_keyboard(missing))
            except Exception:
                pass
        return

    # Admin Panel Callbacks
    if data.startswith("adm:"):
        if u.id not in ADMIN_IDS:
            await cb.answer("Admin only!", show_alert=True)
            return

        payload = data.split(":", 1)[1]
        cfg = await db.get_bot_settings()

        if payload == "toggle_fsub":
            if not cfg.get("fsub_channels") and not cfg.get("fsub_enabled"):
                await cb.answer("Add at least 1 FSub channel first!", show_alert=True)
                return
            new_val = not cfg.get("fsub_enabled", False)
            await db.update_bot_settings(fsub_enabled=new_val)
            invalidate_settings_cache()
            await cb.answer(f"Force Subscribe {'ON' if new_val else 'OFF'}!")
        elif payload == "toggle_maint":
            new_val = not cfg.get("maintenance", False)
            await db.update_bot_settings(maintenance=new_val)
            invalidate_settings_cache()
            await cb.answer(f"Maintenance {'ON' if new_val else 'OFF'}!")
        elif payload.startswith("rem_fsub:"):
            idx = int(payload.split(":")[1])
            removed = await db.remove_fsub_channel_at(idx)
            invalidate_settings_cache()
            await cb.answer("Removed FSub channel!" if removed else "Channel not found!", show_alert=True)
        elif payload == "add_fsub":
            if len(cfg.get("fsub_channels", [])) >= db.MAX_FSUB_CHANNELS:
                await cb.answer(f"Max {db.MAX_FSUB_CHANNELS} FSub channels already added!", show_alert=True)
                return
            ADMIN_INPUT_STATE[u.id] = "add_fsub"
            await cb.message.reply_text(
                f"📢 **Add Force Subscribe Channel ({len(cfg.get('fsub_channels', []))}/{db.MAX_FSUB_CHANNELS})**\n\n"
                "Send channel `@username` (e.g. `@mychannel`) or numeric ID (e.g. `-1001234567890`).\n"
                "⚠️ *Bot must be an Admin in that channel!*\n\n"
                "Send `/cancel` to abort."
            )
            await cb.answer()
            return
        elif payload == "set_dump":
            ADMIN_INPUT_STATE[u.id] = "set_dump"
            await cb.message.reply_text(
                "📥 **Set Dump Channel**\n\n"
                "Send the Dump Channel numeric ID (e.g. `-1001234567890`) or `0` to disable dumping.\n"
                "⚠️ *Bot must be an Admin in the dump channel!*\n\n"
                "Send `/cancel` to abort."
            )
            await cb.answer()
            return
        elif payload == "set_log":
            ADMIN_INPUT_STATE[u.id] = "set_log"
            await cb.message.reply_text(
                "📜 **Set Log Channel**\n\n"
                "Send the Log Channel numeric ID (e.g. `-1001234567890`) or `0` to disable.\n"
                "Send `/cancel` to abort."
            )
            await cb.answer()
            return
        elif payload == "set_limit":
            ADMIN_INPUT_STATE[u.id] = "set_limit"
            await cb.message.reply_text(
                "📊 **Set Daily Free Limit (MB)**\n\n"
                "Send the daily limit in MB (e.g. `20`, `50`, `100`), or `/cancel`."
            )
            await cb.answer()
            return
        elif payload == "ban_user":
            ADMIN_INPUT_STATE[u.id] = "ban_user"
            await cb.message.reply_text("🚫 Send numeric **User ID** to ban (or `/cancel`):")
            await cb.answer()
            return
        elif payload == "unban_user":
            ADMIN_INPUT_STATE[u.id] = "unban_user"
            await cb.message.reply_text("✅ Send numeric **User ID** to unban (or `/cancel`):")
            await cb.answer()
            return

        text, kb = await build_admin_panel()
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:
            pass
        await cb.answer()
        return

    if not await enforce_access(client, cb):
        return

    # User Settings Callbacks
    if data == "open_usettings":
        text, kb = await build_user_settings(u.id)
        await cb.message.reply_text(text, reply_markup=kb)
        await cb.answer()
        return

    if data.startswith("usr:"):
        act = data.split(":", 1)[1]
        user = await db.get_user(u.id)
        if act == "toggle_mode":
            new_mode = not user.get("upload_as_doc", True)
            await db.update_user_pref(u.id, upload_as_doc=new_mode)
            await cb.answer("Upload mode updated!")
        elif act == "clear_prefix":
            await db.update_user_pref(u.id, custom_prefix="")
            await cb.answer("Prefix cleared!")
        elif act == "set_prefix":
            USER_INPUT_STATE[u.id] = "set_prefix"
            await cb.message.reply_text("🏷️ Send a custom prefix (up to 30 chars) or `/cancel`:")
            await cb.answer()
            return

        text, kb = await build_user_settings(u.id)
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:
            pass
        return

    if data == "my_quota":
        user, cfg = await asyncio.gather(db.get_user(u.id), get_cached_settings())
        limit_bytes = int(cfg.get("daily_limit_mb", 20)) * 1024 * 1024
        is_admin = u.id in ADMIN_IDS
        used = human_size(user.get("daily_used", 0))
        rem = "Unlimited" if is_admin else human_size(max(0, limit_bytes - user.get("daily_used", 0)))
        await cb.answer(f"Used: {used} | Remaining: {rem}", show_alert=True)
        return

    if data == "formats":
        await cb.answer(
            "ZIP, RAR, 7Z, TAR, TAR.GZ, TGZ, TAR.BZ2, TAR.XZ, GZ, BZ2, XZ, CAB, ISO",
            show_alert=True,
        )
        return

    # Extraction Action Callbacks: Download All / File List / Single File
    if data.startswith(("dlall:", "flist:", "sfile:", "backsum:")):
        parts = data.split(":")
        action = parts[0]
        token = parts[1]

        meta = load_job_metadata(token)
        if not meta:
            await cb.answer("❌ Extraction session expired (2h limit).", show_alert=True)
            return

        out_dir = EXTRACT_DIR / token
        files = meta["files"]

        if action == "backsum":
            preview_lines = "\n".join(
                [f"• `{f['name'][:38]}` ({f['size_str']})" for f in files[:6]]
            )
            if len(files) > 6:
                preview_lines += f"\n*...and {len(files) - 6} more files*"

            await cb.message.edit_text(
                f"⚡ **Extracted & Ready!**\n\n"
                f"📦 **Archive:** `{meta['archive_name']}`\n"
                f"📂 **Total Files:** `{meta['total_files']}`\n"
                f"💾 **Total Extracted Size:** `{meta['total_size']}`\n\n"
                f"📋 **Files Preview:**\n{preview_lines}\n\n"
                f"👇 **Select an option below:**",
                reply_markup=main_extraction_keyboard(token, len(files)),
            )
            await cb.answer()
            return

        if action == "flist":
            page = int(parts[2]) if len(parts) > 2 else 0
            await cb.message.edit_text(
                f"📋 **Extracted Files — `{meta['archive_name']}`**\n"
                f"Tap any file to send it to Telegram:",
                reply_markup=file_list_keyboard(token, files, page),
            )
            await cb.answer()
            return

        if action == "sfile":
            file_id = int(parts[2])
            target_meta = next((x for x in files if x["id"] == file_id), None)
            if not target_meta:
                await cb.answer("File not found!", show_alert=True)
                return
            fpath = out_dir / target_meta["rel_path"]
            if not fpath.is_file():
                await cb.answer("File expired!", show_alert=True)
                return
            await cb.answer(f"📤 Sending {target_meta['name']}...")
            user_doc = await db.get_user(u.id)
            await send_single_extracted_file(
                client,
                u.id,
                fpath,
                target_meta,
                upload_as_doc=user_doc.get("upload_as_doc", True),
                prefix=(user_doc.get("custom_prefix") or "").strip(),
            )
            return

        if action == "dlall":
            if u.id in ACTIVE_DL_ALL:
                await cb.answer("⏳ Already sending all files for you!", show_alert=True)
                return

            await cb.answer("⚡ Turbo batch sending started...")
            ACTIVE_DL_ALL.add(u.id)
            user_doc = await db.get_user(u.id)
            upload_as_doc = user_doc.get("upload_as_doc", True)
            prefix = (user_doc.get("custom_prefix") or "").strip()

            prog = await cb.message.reply_text(
                f"⚡ **Sending All Files (0/{len(files)})...**\n"
                f"Send `/cancel` anytime to stop."
            )

            sent = 0
            try:
                chunk_size = 6
                for i in range(0, len(files), chunk_size):
                    if u.id not in ACTIVE_DL_ALL:
                        await prog.edit_text(f"🛑 **Stopped ({sent}/{len(files)} sent).**")
                        return

                    batch = files[i : i + chunk_size]
                    tasks = []
                    valid_items = []
                    for f in batch:
                        fpath = out_dir / f["rel_path"]
                        if fpath.is_file():
                            valid_items.append(f)
                            tasks.append(
                                send_single_extracted_file(
                                    client, u.id, fpath, f, upload_as_doc=upload_as_doc, prefix=prefix
                                )
                            )

                    if tasks:
                        results = await asyncio.gather(*tasks, return_exceptions=True)
                        for f_item, res in zip(valid_items, results):
                            if not isinstance(res, Exception):
                                sent += 1
                            else:
                                logger.error(f"Batch send error ({f_item['name']}): {res}")

                    try:
                        await prog.edit_text(
                            f"⚡ **Sending All Files ({sent}/{len(files)})...**\n"
                            f"Send `/cancel` anytime to stop."
                        )
                    except Exception:
                        pass

                await prog.edit_text(
                    f"✅ **All Done! Sent `{sent}/{len(files)}` files.**",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("☁️ Open Cloud Download Page", url=f"{BASE_URL}/files/{token}")]
                    ]),
                )
            finally:
                ACTIVE_DL_ALL.discard(u.id)


# ================= TEXT INPUT HANDLER =================
@app.on_message(
    filters.text
    & filters.private
    & ~filters.command(["start", "admin", "settings", "usettings", "myquota", "cancel", "stats", "broadcast"])
)
async def handle_text_inputs(client: Client, message: Message):
    uid = message.from_user.id
    text = message.text.strip()

    if uid in ADMIN_INPUT_STATE and uid in ADMIN_IDS:
        state = ADMIN_INPUT_STATE.pop(uid)

        if state == "add_fsub":
            ch_val: int | str = int(text) if text.lstrip("-").isdigit() else text
            try:
                chat = await client.get_chat(ch_val)
                invite = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username else None)
                if not invite:
                    invite = await client.export_chat_invite_link(ch_val)
                ok, msg_txt = await db.add_fsub_channel({
                    "id": chat.id,
                    "title": chat.title or str(chat.id),
                    "link": invite,
                })
                invalidate_settings_cache()
                if ok:
                    await message.reply_text(
                        f"✅ **{msg_txt}**\n\n"
                        f"📢 **Channel:** {chat.title} (`{chat.id}`)\n"
                        f"🔗 **Link:** {invite}"
                    )
                else:
                    await message.reply_text(f"⚠️ {msg_txt}")
            except Exception as e:
                await message.reply_text(
                    f"❌ **Failed to add channel `{text}`:** `{e}`\n\n"
                    f"Ensure the bot is an **Admin** in that channel."
                )
            return

        if state == "set_dump":
            if text == "0":
                await db.update_bot_settings(dump_channel=None)
                invalidate_settings_cache()
                await message.reply_text("✅ **Dump channel disabled.**")
                return
            if not text.lstrip("-").isdigit():
                await message.reply_text("❌ Enter a valid numeric channel ID (e.g. `-1001234567890`).")
                return
            ch_id = int(text)
            try:
                await client.send_message(ch_id, "✅ **Dump Channel Connected!** Extracted files will be dumped here.")
                await db.update_bot_settings(dump_channel=ch_id)
                invalidate_settings_cache()
                await message.reply_text(f"✅ **Dump Channel set to `{ch_id}`!**")
            except Exception as e:
                await message.reply_text(f"❌ **Failed to connect dump channel `{ch_id}`:** `{e}`")
            return

        if state == "set_log":
            if text == "0":
                await db.update_bot_settings(log_channel=None)
                invalidate_settings_cache()
                await message.reply_text("✅ **Log channel disabled.**")
                return
            if not text.lstrip("-").isdigit():
                await message.reply_text("❌ Enter a valid numeric channel ID (e.g. `-1001234567890`).")
                return
            ch_id = int(text)
            try:
                await client.send_message(ch_id, "✅ **Log Channel Connected!**")
                await db.update_bot_settings(log_channel=ch_id)
                invalidate_settings_cache()
                await message.reply_text(f"✅ **Log Channel set to `{ch_id}`!**")
            except Exception as e:
                await message.reply_text(f"❌ **Failed to connect log channel `{ch_id}`:** `{e}`")
            return

        if state == "set_limit":
            if not text.isdigit() or int(text) < 1:
                await message.reply_text("❌ Enter a valid positive number in MB.")
                return
            await db.update_bot_settings(daily_limit_mb=int(text))
            invalidate_settings_cache()
            await message.reply_text(f"✅ **Daily limit updated to `{text} MB`!**")
            return

        if state in ("ban_user", "unban_user"):
            if not text.isdigit():
                await message.reply_text("❌ Enter a valid numeric User ID.")
                return
            target_id = int(text)
            is_ban = state == "ban_user"
            await db.set_ban_status(target_id, is_ban)
            await message.reply_text(f"✅ User `{target_id}` {'banned' if is_ban else 'unbanned'}.")
            return

    if uid in USER_INPUT_STATE:
        state = USER_INPUT_STATE.pop(uid)
        if state == "set_prefix":
            clean_prefix = text[:30]
            await db.update_user_pref(uid, custom_prefix=clean_prefix)
            await message.reply_text(f"✅ **Custom prefix set to:** `{clean_prefix}`")
            return

    if uid in PENDING_PASSWORDS:
        start_ts = time.perf_counter()
        job = PENDING_PASSWORDS[uid]
        status_msg = await message.reply_text("🔓 **Unlocking & extracting...**")

        status, err = await asyncio.to_thread(
            extract_archive_sync, job["archive_path"], job["out_dir"], text
        )

        if status == "ok":
            PENDING_PASSWORDS.pop(uid, None)
            await finalize_extraction(
                client,
                message,
                status_msg,
                job["archive_path"],
                job["file_name"],
                job["file_size"],
                job["out_dir"],
                job["token"],
                start_ts,
            )
        elif status == "wrong_password":
            await status_msg.edit_text("❌ **Incorrect Password!** Try again or send `/cancel`.")
        else:
            PENDING_PASSWORDS.pop(uid, None)
            if job["archive_path"].exists():
                job["archive_path"].unlink(missing_ok=True)
            await status_msg.edit_text(f"❌ **Extraction Failed:**\n`{err}`")


# ================= DIRECT ADMIN SLASH COMMANDS =================
@app.on_message(filters.command("stats") & filters.private)
async def stats_cmd(client: Client, message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    s = await db.get_stats()
    await message.reply_text(
        f"📊 **Bot Statistics**\n\n"
        f"👥 **Total Users:** `{s['total']}`\n"
        f"🚫 **Banned Users:** `{s['banned']}`\n"
        f"📦 **Total Extractions:** `{s['extractions']}`"
    )


@app.on_message(filters.command("broadcast") & filters.private)
async def broadcast_cmd(client: Client, message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.reply_to_message:
        await message.reply_text("Reply to any message with `/broadcast` to send it to all users.")
        return
    user_ids = await db.get_all_user_ids()
    sent, failed = 0, 0
    prog = await message.reply_text(f"📢 **Broadcasting to `{len(user_ids)}` users...**")
    for uid in user_ids:
        try:
            await message.reply_to_message.copy(uid)
            sent += 1
            await asyncio.sleep(0.03)
        except FloodWait as fw:
            await asyncio.sleep(fw.value + 1)
        except Exception:
            failed += 1
    await prog.edit_text(f"✅ **Broadcast Done!**\n📤 Sent: `{sent}` | ❌ Failed: `{failed}`")


# ================= WEB SERVER (UNIVERSAL VIEWER + CLOUD DOWNLOADS + INSTANT 404) =================
def render_404_page() -> web.Response:
    global CACHED_404_HTML
    if CACHED_404_HTML is None:
        bot_url = f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "https://t.me/"
        template = jinja_env.get_template("404.html")
        CACHED_404_HTML = template.render(bot_url=bot_url)

    return web.Response(
        text=CACHED_404_HTML,
        status=404,
        content_type="text/html",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


async def health_check(request: web.Request):
    return web.Response(
        text=f"Turbo Unzip Cloud Bot is Running! ({BASE_URL})",
        content_type="text/plain",
    )


async def files_page(request: web.Request):
    token = request.match_info.get("token", "")
    meta = load_job_metadata(token)

    if not meta:
        return render_404_page()

    view_files = []
    for f in meta["files"]:
        encoded_rel = quote(f["rel_path"])
        item = dict(f)
        item["dl_url"] = f"/dl/{token}/{encoded_rel}"
        item["view_url"] = f"/view/{token}/{encoded_rel}"
        view_files.append(item)

    template = jinja_env.get_template("index.html")
    html = template.render(
        archive_name=meta["archive_name"],
        total_files=meta["total_files"],
        total_size=meta["total_size"],
        zip_all_url=f"/zipall/{token}",
        files=view_files,
    )
    return web.Response(
        text=html,
        content_type="text/html",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


async def stream_file_response(request: web.Request, file_path: Path, filename: str, inline: bool = False):
    mime_type, _ = mimetypes.guess_type(filename)
    if not mime_type:
        mime_type = "application/octet-stream"

    disposition = f'inline; filename="{filename}"' if inline else f'attachment; filename="{filename}"'
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": mime_type if inline else "application/octet-stream",
            "Content-Disposition": disposition,
            "Content-Length": str(file_path.stat().st_size),
            "Accept-Ranges": "bytes",
        },
    )
    await resp.prepare(request)
    chunk_size = 1024 * 1024  # 1 MB non-blocking chunks
    with open(file_path, "rb") as f:
        while True:
            chunk = await asyncio.to_thread(f.read, chunk_size)
            if not chunk:
                break
            await resp.write(chunk)
    await resp.write_eof()
    return resp


async def download_file(request: web.Request):
    token = request.match_info.get("token", "")
    rel_path = request.match_info.get("filepath", "")
    if not load_job_metadata(token):
        return render_404_page()

    base_dir = (EXTRACT_DIR / token).resolve()
    target = (base_dir / rel_path).resolve()

    if not str(target).startswith(str(base_dir)) or not target.is_file():
        return render_404_page()

    return await stream_file_response(request, target, target.name, inline=False)


async def view_file_inline(request: web.Request):
    token = request.match_info.get("token", "")
    rel_path = request.match_info.get("filepath", "")
    if not load_job_metadata(token):
        return render_404_page()

    base_dir = (EXTRACT_DIR / token).resolve()
    target = (base_dir / rel_path).resolve()

    if not str(target).startswith(str(base_dir)) or not target.is_file():
        return render_404_page()

    return await stream_file_response(request, target, target.name, inline=True)


def create_bundle_zip_sync(base_dir: Path, zip_path: Path, files: list[dict]):
    if not zip_path.exists():
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                fp = base_dir / f["rel_path"]
                if fp.is_file():
                    zf.write(fp, arcname=f["rel_path"])


async def download_all_zip(request: web.Request):
    token = request.match_info.get("token", "")
    meta = load_job_metadata(token)
    if not meta:
        return render_404_page()

    base_dir = (EXTRACT_DIR / token).resolve()
    bundle_path = base_dir / f".bundle_{token}.zip"

    await asyncio.to_thread(create_bundle_zip_sync, base_dir, bundle_path, meta["files"])
    clean_name = Path(meta["archive_name"]).stem + "_extracted.zip"
    return await stream_file_response(request, bundle_path, clean_name, inline=False)


@web.middleware
async def custom_404_middleware(request: web.Request, handler):
    try:
        resp = await handler(request)
        if resp.status == 404:
            return render_404_page()
        return resp
    except (web.HTTPNotFound, web.HTTPException) as exc:
        if getattr(exc, "status", 404) == 404:
            return render_404_page()
        raise


async def start_services():
    global BOT_USERNAME, CACHED_404_HTML
    await db.ping_db()

    web_app = web.Application(middlewares=[custom_404_middleware])
    web_app.router.add_get("/", health_check)
    web_app.router.add_get("/files/{token}", files_page)
    web_app.router.add_get("/dl/{token}/{filepath:.+}", download_file)
    web_app.router.add_get("/view/{token}/{filepath:.+}", view_file_inline)
    web_app.router.add_get("/zipall/{token}", download_all_zip)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Web server started on port {PORT} | Base URL: {BASE_URL}")

    asyncio.create_task(cleanup_old_jobs())

    await app.start()
    me = await app.get_me()
    BOT_USERNAME = me.username or ""
    CACHED_404_HTML = None  # Force refresh with actual bot username
    logger.info(f"Bot @{me.username} (ID: {me.id}) started successfully!")
    await idle()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(start_services())
