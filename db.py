import logging
import os
from datetime import datetime, timedelta, timezone
from motor.motor_asyncio import AsyncIOMotorClient

logger = logging.getLogger(__name__)

MONGO_DB = os.getenv("MONGO_DB", "")
DEFAULT_DAILY_LIMIT_MB = 20
MAX_FSUB_CHANNELS = 4

client = AsyncIOMotorClient(MONGO_DB, serverSelectionTimeoutMS=5000)
db = client["unzip_cloud_bot"]
users_col = db["users"]
settings_col = db["settings"]


def today_str() -> str:
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%Y-%m-%d")


async def ping_db() -> bool:
    try:
        await client.admin.command("ping")
        logger.info("MongoDB connected successfully!")
        return True
    except Exception as e:
        logger.error(f"MongoDB connection failed: {e}")
        return False


# ================= GLOBAL BOT SETTINGS (ADMIN PANEL) =================
async def get_bot_settings() -> dict:
    doc = await settings_col.find_one({"_id": "global"})
    if not doc:
        doc = {
            "_id": "global",
            "fsub_enabled": True,
            "fsub_channels": [],        # list of dicts: [{"id": -100..., "title": "...", "link": "https://t.me/..."}] (max 4)
            "dump_channel": None,       # int ID (-100...) where extracted files are dumped
            "log_channel": None,        # int ID (-100...) for user/extraction logs
            "daily_limit_mb": DEFAULT_DAILY_LIMIT_MB,
            "maintenance": False,
        }
        await settings_col.insert_one(doc)
    else:
        doc.setdefault("fsub_enabled", True)
        doc.setdefault("fsub_channels", [])
        doc.setdefault("dump_channel", None)
        doc.setdefault("log_channel", None)
        doc.setdefault("daily_limit_mb", DEFAULT_DAILY_LIMIT_MB)
        doc.setdefault("maintenance", False)
    return doc


async def update_bot_settings(**kwargs):
    await settings_col.update_one(
        {"_id": "global"},
        {"$set": kwargs},
        upsert=True,
    )


async def add_fsub_channel(channel_info: dict) -> tuple[bool, str]:
    cfg = await get_bot_settings()
    channels = list(cfg.get("fsub_channels", []))

    for existing in channels:
        if str(existing.get("id")) == str(channel_info["id"]):
            existing.update(channel_info)
            await update_bot_settings(fsub_channels=channels, fsub_enabled=True)
            return True, "Updated existing Force-Subscribe channel."

    if len(channels) >= MAX_FSUB_CHANNELS:
        return False, f"Maximum {MAX_FSUB_CHANNELS} Force-Subscribe channels allowed. Remove one first."

    channels.append(channel_info)
    await update_bot_settings(fsub_channels=channels, fsub_enabled=True)
    return True, f"Added Force-Subscribe channel ({len(channels)}/{MAX_FSUB_CHANNELS})."


async def remove_fsub_channel_at(index: int) -> bool:
    cfg = await get_bot_settings()
    channels = list(cfg.get("fsub_channels", []))
    if 0 <= index < len(channels):
        channels.pop(index)
        await update_bot_settings(fsub_channels=channels)
        return True
    return False


# ================= USER MANAGEMENT =================
async def add_user(user_id: int, first_name: str = "", username: str = "") -> bool:
    """Returns True if this is a brand-new user."""
    user = await users_col.find_one({"_id": user_id})
    if not user:
        await users_col.insert_one({
            "_id": user_id,
            "first_name": first_name,
            "username": username,
            "is_banned": False,
            "daily_used": 0,
            "last_date": today_str(),
            "total_extractions": 0,
            "upload_as_doc": True,
            "custom_prefix": "",
            "joined_at": datetime.now(timezone.utc),
        })
        return True
    else:
        await users_col.update_one(
            {"_id": user_id},
            {"$set": {"first_name": first_name, "username": username}},
        )
        return False


async def get_user(user_id: int) -> dict:
    user = await users_col.find_one({"_id": user_id})
    if not user:
        await add_user(user_id)
        user = await users_col.find_one({"_id": user_id})

    today = today_str()
    if user.get("last_date") != today:
        await users_col.update_one(
            {"_id": user_id},
            {"$set": {"daily_used": 0, "last_date": today}},
        )
        user["daily_used"] = 0
        user["last_date"] = today

    return user


async def update_user_pref(user_id: int, **kwargs):
    await users_col.update_one({"_id": user_id}, {"$set": kwargs}, upsert=True)


async def check_quota(user_id: int, file_size: int, admin_ids: list[int]) -> tuple[bool, int, int]:
    """Returns (allowed, remaining_bytes, limit_bytes)"""
    settings = await get_bot_settings()
    limit_bytes = int(settings.get("daily_limit_mb", DEFAULT_DAILY_LIMIT_MB)) * 1024 * 1024

    if user_id in admin_ids:
        return True, -1, limit_bytes

    user = await get_user(user_id)
    used = user.get("daily_used", 0)
    remaining = max(0, limit_bytes - used)
    if used + file_size > limit_bytes:
        return False, remaining, limit_bytes
    return True, remaining - file_size, limit_bytes


async def add_usage(user_id: int, file_size: int):
    await users_col.update_one(
        {"_id": user_id},
        {
            "$inc": {"daily_used": file_size, "total_extractions": 1},
            "$set": {"last_date": today_str()},
        },
    )


async def set_ban_status(user_id: int, banned: bool):
    await users_col.update_one(
        {"_id": user_id},
        {"$set": {"is_banned": banned}},
        upsert=True,
    )


async def get_stats() -> dict:
    total = await users_col.count_documents({})
    banned = await users_col.count_documents({"is_banned": True})
    pipeline = [{"$group": {"_id": None, "extractions": {"$sum": "$total_extractions"}}}]
    agg = await users_col.aggregate(pipeline).to_list(1)
    extractions = agg[0]["extractions"] if agg else 0
    return {
        "total": total,
        "banned": banned,
        "extractions": extractions,
    }


async def get_all_user_ids() -> list[int]:
    cursor = users_col.find({}, {"_id": 1})
    return [doc["_id"] async for doc in cursor]
