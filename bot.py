import asyncio
import sys

# Force event loop creation for Python 3.14+ compatibility
try:
    loop = asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

import os
import logging
import re
import io
import hashlib
import imaplib
import email
import email.utils
import secrets
import string
import time
import shutil
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from flask import Flask
from pyrogram import Client, filters, idle
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery, InputMediaPhoto
from pyrogram.errors import SessionPasswordNeeded, PhoneCodeInvalid, FloodWait, RPCError
from pyrogram.raw.functions.messages import GetDialogs
from pyrogram.raw.functions.account import UpdateProfile
from pyrogram.raw.types import InputPeerEmpty
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import PyMongoError

# Actual Bot API button colours are applied after Pyrogram sends/edits
# the keyboard. Pyrogram's MTProto markup does not expose the style field.
import json
import urllib.request

TelegramInlineKeyboardMarkup = InlineKeyboardMarkup
BUTTON_COLOUR_SEQUENCE = ("success", "primary", "danger")

class InlineKeyboardMarkup(TelegramInlineKeyboardMarkup):
    def __init__(self, inline_keyboard):
        super().__init__(inline_keyboard)
        self._colour_rows = inline_keyboard


def _styled_markup(markup):
    if not isinstance(markup, InlineKeyboardMarkup):
        return None
    rows = []
    i = 0
    for row in markup.inline_keyboard:
        styled_row = []
        for button in row:
            data = {"text": button.text, "style": BUTTON_COLOUR_SEQUENCE[i % 3]}
            i += 1
            for key in ("callback_data", "url", "switch_inline_query", "switch_inline_query_current_chat", "callback_game", "pay"):
                value = getattr(button, key, None)
                if value is not None:
                    data[key] = value
            styled_row.append(data)
        rows.append(styled_row)
    return {"inline_keyboard": rows}


async def _apply_button_colours(message, markup):
    payload = _styled_markup(markup)
    if not payload or not message:
        return
    def update():
        body = json.dumps({"chat_id": message.chat.id, "message_id": message.id,
                           "reply_markup": payload}).encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageReplyMarkup",
            data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.load(response)
    try:
        result = await asyncio.to_thread(update)
        if not result.get("ok"):
            logger.warning("Button styling not applied: %s", result.get("description"))
    except Exception as exc:
        logger.warning("Button styling unavailable (keyboard still works): %s", exc)


def _install_coloured_buttons():
    # Keep Pyrogram's original sending/editing and callback handling intact.
    for method_name in ("reply", "reply_text", "reply_photo", "reply_video",
                        "edit_text", "edit_caption", "edit_media", "edit_reply_markup"):
        original = getattr(Message, method_name, None)
        if original is None:
            continue
        def wrap(original_method):
            async def coloured(self, *args, **kwargs):
                markup = kwargs.get("reply_markup")
                result = await original_method(self, *args, **kwargs)
                if isinstance(markup, InlineKeyboardMarkup):
                    asyncio.create_task(_apply_button_colours(result or self, markup))
                return result
            return coloured
        setattr(Message, method_name, wrap(original))

_install_coloured_buttons()

# Enable logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# --- Configuration & Environment Variables ---
API_ID = int(os.environ.get("API_ID", "123456"))
API_HASH = os.environ.get("API_HASH", "your_api_hash")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "your_bot_token")
MONGO_URI = os.environ.get("MONGO_URI", "mongodb+srv://user:pass@cluster.mongodb.net/?retryWrites=true&w=majority")

# Fixed Admin ID (1936430807)
PRIMARY_ADMIN_ID = 1936430807

PORT = int(os.environ.get("PORT", "8080"))

# Timezone constants (UTC storage, IST display)
UTC = timezone.utc
IST = timezone(timedelta(hours=5, minutes=30))

# Initialize Flask for Uptime
app_flask = Flask(__name__)

@app_flask.route('/')
def home():
    return "Ads Manager Bot is running smoothly!"

def run_flask():
    app_flask.run(host="0.0.0.0", port=PORT)

# Initialize Bot Client
bot = Client("ads_manager_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# Initialize Database
mongo_client = AsyncIOMotorClient(
    MONGO_URI,
    maxPoolSize=50,
    minPoolSize=5,
    serverSelectionTimeoutMS=5000,
    connectTimeoutMS=10000,
)
db = mongo_client["ads_manager_database"]
users_col = db["users"]
accounts_col = db["accounts"]
ads_col = db["ads"]
settings_col = db["settings"]
forcesub_col = db["forcesub"]
admins_col = db["admins"]
welcome_col = db["welcome_msg"]
welcomed_dms_col = db["welcomed_dms"]
subscriptions_col = db["subscriptions"]
payments_col = db["premium_payments"]
coupons_col = db["premium_coupons"]
server_usage_col = db["server_usage"]
server_snapshots_col = db["server_usage_snapshots"]
server_monitor_task = None
subscription_maintenance_task = None
SERVER_MONITOR_INTERVAL = 300
SERVER_BANDWIDTH_LIMIT_GB = float(os.environ.get("SERVER_BANDWIDTH_LIMIT_GB", "60"))

# Active running tasks dictionary
active_workers = {}
temp_sessions = {}
admin_states = {}
coupon_wizard_data = {}
payment_watchers = {}
gmail_check_semaphore = asyncio.Semaphore(3)

# Subscription configuration
PREMIUM_PRICE = Decimal("15.00")
PREMIUM_DAYS = 30
PREMIUM_GRACE_DAYS = 3
INACTIVE_ACCOUNT_DAYS = 7
SUPPORTED_PLANS = (1, 30, 60, 90)
OWNER_BIO_MARKER = "@Soniya20_bot"
FAMPAY_SENDER = "no-reply@famapp.in"


def _normalize_user_id(user_id):
    if isinstance(user_id, int):
        return user_id
    if isinstance(user_id, str):
        cleaned = user_id.strip()
        if re.fullmatch(r"-?\d+", cleaned):
            return int(cleaned)
    return user_id


def _user_id_query(user_id):
    norm = _normalize_user_id(user_id)
    variants = {user_id, norm}
    if isinstance(norm, int):
        variants.add(str(norm))
    variants = [v for v in variants if v is not None]
    if len(variants) == 1:
        return {"user_id": variants[0]}
    return {"user_id": {"$in": variants}}


def _utcnow_aware() -> datetime:
    return datetime.now(UTC)


def _utcnow() -> datetime:
    """Return timezone-aware UTC now (consistent UTC timestamp across Python/MongoDB)."""
    return _utcnow_aware()


def _ensure_aware_utc(dt):
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if isinstance(dt, str):
        try:
            parsed = datetime.fromisoformat(dt)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            return None
    return None


def _ensure_naive_utc(dt):
    aware = _ensure_aware_utc(dt)
    return aware.replace(tzinfo=None) if aware else None


def _format_ist(dt, fmt="%d %b %Y, %I:%M %p IST") -> str:
    aware = _ensure_aware_utc(dt)
    if not aware:
        return "N/A"
    return aware.astimezone(IST).strftime(fmt)


def _parse_positive_days(raw_value):
    if isinstance(raw_value, bool):
        return None
    try:
        days = int(str(raw_value).strip())
    except (TypeError, ValueError):
        return None
    if days < 1 or days > 3650:
        return None
    return days


def _plan_label(days: int, is_custom: bool = False) -> str:
    days = int(days)
    if is_custom or days not in SUPPORTED_PLANS:
        return f"Custom Plan ({days} {'Day' if days == 1 else 'Days'})"
    return f"Premium – {days} {'Day' if days == 1 else 'Days'}"


# Permanently frozen, deleted, or revoked Telegram sessions are removed
# from the hosted-account database and every phone-based selection.
DEAD_ACCOUNT_ERROR_NAMES = {
    "USERDEACTIVATED", "USERDEACTIVATEDBAN", "AUTHKEYUNREGISTERED",
    "SESSIONREVOKED", "AUTHKEYDUPLICATED", "PHONENUMBERBANNED",
    "FROZENMETHODINVALID",
}

def _is_dead_account_error(error):
    name = error.__class__.__name__.replace("_", "").upper()
    message = str(error).upper().replace("_", " ")
    known_messages = (
        "USER DEACTIVATED", "USER DEACTIVATED BAN", "AUTH KEY UNREGISTERED",
        "SESSION REVOKED", "AUTH KEY DUPLICATED", "PHONE NUMBER BANNED",
        "FROZEN METHOD INVALID",
    )
    return name in DEAD_ACCOUNT_ERROR_NAMES or any(item in message for item in known_messages)

async def _remove_dead_account(user_id, account_id, account, reason):
    """Remove a permanently unusable Telegram account from all bot views."""
    uid = _normalize_user_id(user_id)
    result = await accounts_col.delete_one({"_id": account_id, **_user_id_query(uid)})
    if not result.deleted_count:
        return False

    phone = account.get("phone", "") if account else ""
    normalized_phone = _normalize_phone_number(phone)
    if normalized_phone:
        cfg = await settings_col.find_one({"type": "global_text"}) or {}
        selected = [
            value for value in cfg.get("selected_phones", [])
            if _normalize_phone_number(value) != normalized_phone
        ]
        await settings_col.update_one(
            {"type": "global_text"},
            {"$set": {"type": "global_text", "selected_phones": selected}},
            upsert=True,
        )

    logger.warning(
        "Removed unusable Telegram account %s for user %s (%s): %s",
        phone or account_id, uid, account_id, reason
    )
    try:
        await bot.send_message(
            uid,
            f"🗑 **Account Removed Automatically**\n\n"
            f"Account: `{phone or 'Unknown'}`\n"
            "Reason: Telegram account is frozen, deleted, or its session is revoked.\n"
            "It has been removed from all account lists and selections.",
        )
    except Exception:
        pass
    return True

# Default Values
DEFAULT_DASHBOARD_PIC = "https://telegra.ph/file/0b93892809e072d627c54.jpg"
DEFAULT_DASHBOARD_TEXT = (
    "─── **Powered by @adsmanage13_bot** ───\n\n"
    "• **Hosted Accounts:** `{acc_count}/20`\n"
    "• **Service:** `{service_status}`\n"
    "• **Advertisement status:** `{ad_status}`\n"
    "• **Interval:** `{interval} seconds`\n"
    "• **Current plan:** `{plan_status}`"
)

# --- Helper Functions ---
async def is_admin(user_id: int):
    uid = _normalize_user_id(user_id)
    if uid == PRIMARY_ADMIN_ID:
        return True
    try:
        admin = await admins_col.find_one(_user_id_query(uid))
        return bool(admin)
    except PyMongoError:
        logger.exception("Admin lookup failed for %s", uid)
        return False


async def get_all_admin_ids():
    """Return the primary admin plus every configured admin, without duplicates."""
    ids = {int(PRIMARY_ADMIN_ID)}
    try:
        async for admin in admins_col.find({}, {"user_id": 1}):
            try:
                ids.add(int(admin.get("user_id")))
            except (TypeError, ValueError):
                continue
    except Exception:
        logger.exception("Could not load configured admin IDs")
    return sorted(ids)

async def check_forcesub(client, user_id):
    try:
        channels = await forcesub_col.find().to_list(length=100)
        if not channels:
            return []
        
        async def check_one(ch):
            ch_id = ch["channel"]
            try:
                member = await client.get_chat_member(ch_id, user_id)
                return ch_id if member.status in ["left", "kicked"] else None
            except Exception:
                return None
        results = await asyncio.gather(*(check_one(ch) for ch in channels), return_exceptions=True)
        return [x for x in results if isinstance(x, str)]
    except Exception:
        return []

async def get_dashboard_config():
    config = await settings_col.find_one({"type": "bot_config"})
    pic = config.get("dashboard_pic", DEFAULT_DASHBOARD_PIC) if config else DEFAULT_DASHBOARD_PIC
    text_template = config.get("dashboard_text", DEFAULT_DASHBOARD_TEXT) if config else DEFAULT_DASHBOARD_TEXT
    return pic, text_template

# --- /start Command & Welcome Feature ---
@bot.on_message(filters.command("start") & filters.private)
async def start_handler(client, message: Message):
    user_id = _normalize_user_id(message.from_user.id)
    first_name = message.from_user.first_name or "User"
    username = message.from_user.username or ""
    now = _utcnow_aware()
    
    user_exists = await users_col.find_one(_user_id_query(user_id))
    
    if not user_exists:
        await users_col.insert_one({
            "user_id": user_id, 
            "first_name": first_name, 
            "username": username, 
            "joined_date": now, 
            "bio_set": False,
            "premium_active": False,
            "payment_status": "none",
            "premium_notice_sent": False,
        })
    else:
        await users_col.update_one(
            {"_id": user_exists["_id"]},
            {"$set": {"user_id": user_id, "first_name": first_name, "username": username}},
        )

    not_joined = await check_forcesub(client, user_id)
    if not_joined and not await is_admin(user_id):
        buttons = []
        for ch in not_joined:
            clean_ch = ch.replace('@','').replace('-100','')
            buttons.append([InlineKeyboardButton("Join Channel", url=f"https://t.me/{clean_ch}")])
        buttons.append([InlineKeyboardButton("🔄 Try Again", callback_data="check_forcesub")])
        await message.reply("⚠️ **Please join our update channels first to use this bot!**", reply_markup=InlineKeyboardMarkup(buttons))
        return

    start_parts = (message.text or "").split(maxsplit=1)
    if len(start_parts) > 1 and start_parts[1].strip().lower() in {"premium", "buy_premium"}:
        await create_premium_payment(message)
        return

    await show_dashboard(message)

# --- Dashboard View ---
async def show_dashboard(message_or_query, edit=False):
    if isinstance(message_or_query, CallbackQuery):
        user_id = _normalize_user_id(message_or_query.from_user.id)
        msg = message_or_query.message
    else:
        user_id = _normalize_user_id(message_or_query.from_user.id)
        msg = message_or_query

    acc_count, ad_data, settings, premium_state = await asyncio.gather(
        accounts_col.count_documents(_user_id_query(user_id)),
        ads_col.find_one(_user_id_query(user_id)),
        settings_col.find_one(_user_id_query(user_id)),
        validate_premium_subscription(user_id),
    )
    settings = settings or {"interval": 300, "ad_status": "Stopped ⛔", "auto_reply": False}
    service_status = "Set ✅" if ad_data else "Not set ❌"
    ad_status = settings.get("ad_status", "Stopped ⛔")
    interval = settings.get("interval", 300)
    plan_status = "Premium" if premium_state.get("active") else "Required"
    
    dash_pic, text_template = await get_dashboard_config()

    try:
        text = text_template.format(
            acc_count=acc_count,
            service_status=service_status,
            ad_status=ad_status,
            interval=interval,
            plan_status=plan_status
        )
    except Exception:
        text = text_template

    btn_layout = [
        [InlineKeyboardButton("👤 Manage Accounts", callback_data="manage_accounts"), InlineKeyboardButton("📢 Set Advertisement", callback_data="set_ad")],
        [InlineKeyboardButton("⏰ Interval & Delay", callback_data="set_interval")],
        [InlineKeyboardButton("👋 Set Welcome Message", callback_data="set_welcome")],
        [InlineKeyboardButton("✏️ Change Profile Name", callback_data="change_profile_name")],
        [InlineKeyboardButton("🖼️ Change Profile Photo", callback_data="change_profile_photo")],
        [InlineKeyboardButton("🤖 Auto Reply Settings", callback_data="auto_reply")],
        [InlineKeyboardButton("▶️ Run Ads", callback_data="run_ads"), InlineKeyboardButton("⏹ Stop Ads", callback_data="stop_ads")],
        [InlineKeyboardButton("💎 Buy Premium", callback_data="premium_buy")],
        [InlineKeyboardButton("ℹ️ About Bot", callback_data="about_bot")]
    ]

    if await is_admin(user_id):
        btn_layout.append([InlineKeyboardButton("👑 Admin Panel", callback_data="open_admin_panel")])

    keyboard = InlineKeyboardMarkup(btn_layout)

    if edit:
        try:
            await msg.edit_media(
                media=InputMediaPhoto(media=dash_pic, caption=text),
                reply_markup=keyboard
            )
        except Exception:
            await msg.edit_text(text, reply_markup=keyboard)
    else:
        try:
            await msg.reply_photo(photo=dash_pic, caption=text, reply_markup=keyboard)
        except Exception:
            await msg.reply(text, reply_markup=keyboard)

@bot.on_callback_query(filters.regex("check_forcesub"))
async def check_forcesub_cb(client, callback: CallbackQuery):
    not_joined = await check_forcesub(client, callback.from_user.id)
    if not_joined:
        await callback.answer("❌ You still haven't joined all required channels!", show_alert=True)
    else:
        await callback.answer("✅ Verified successfully!")
        await show_dashboard(callback, edit=True)

# --- Manage Accounts Flow ---
@bot.on_callback_query(filters.regex("manage_accounts"))
async def manage_accounts_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    accounts = await accounts_col.find(_user_id_query(user_id)).to_list(length=30)
    
    if not accounts:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Account", callback_data="add_account")],
            [InlineKeyboardButton("🔙 Back", callback_data="back_home")]
        ])
        await callback.message.edit_caption(caption="📋 **Your Accounts:**\n\nYou haven't added any Telegram accounts yet.", reply_markup=keyboard)
        return

    keyboard_buttons = []
    for acc in accounts:
        keyboard_buttons.append([InlineKeyboardButton(f"📱 {acc['phone']} (❌ Remove)", callback_data=f"rem_acc_{acc['phone']}")])
    
    keyboard_buttons.append([InlineKeyboardButton("➕ Add Another Account", callback_data="add_account")])
    keyboard_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="back_home")])
    
    await callback.message.edit_caption(caption="📋 **Your Hosted Accounts:**\nClick on any account below to remove it:", reply_markup=InlineKeyboardMarkup(keyboard_buttons))

@bot.on_callback_query(filters.regex(r"^rem_acc_"))
async def remove_account_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    phone = callback.data.replace("rem_acc_", "")
    
    await accounts_col.delete_one({**_user_id_query(user_id), "phone": phone})
    
    if user_id in active_workers:
        active_workers[user_id].cancel()
        del active_workers[user_id]
        await settings_col.update_one({"user_id": user_id}, {"$set": {"ad_status": "Stopped ⛔"}}, upsert=True)
        
    await manage_accounts_cb(client, callback)

@bot.on_callback_query(filters.regex("add_account"))
async def add_account_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    acc_count = await accounts_col.count_documents(_user_id_query(user_id))
    user_doc = await users_col.find_one(_user_id_query(user_id)) or {}
    account_limit = max(1, min(30, int(user_doc.get("premium_max_devices", 20) or 20)))
    if acc_count >= account_limit:
        await callback.answer(f"⚠️ Your plan allows a maximum of {account_limit} hosted account(s).", show_alert=True)
        return
    await callback.answer()
    temp_sessions[user_id] = {"step": "waiting_phone"}
    await callback.message.reply("Send your phone number with country code.\nExample: `+919876543210`")

# --- Set Welcome Setup ---
@bot.on_callback_query(filters.regex("set_welcome"))
async def set_welcome_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    temp_sessions[user_id] = {"step": "waiting_welcome_msg"}
    instruction = (
        "👋 **Set Custom Welcome Message**\n\n"
        "Send welcome **text**, **photo**, or **video** for your hosted accounts DM.\n\n"
        "💡 **To add a button link, use format:**\n"
        "`Text Message | Button Name | https://yourlink.com`"
    )
    await callback.message.reply(instruction)

# Unified Text/Media Router
@bot.on_message(filters.private & (filters.text | filters.photo | filters.video))
async def unified_text_handler(client, message: Message):
    user_id = _normalize_user_id(message.from_user.id)

    # Profile changes are applied only to the account selected by this user.
    profile_session = temp_sessions.get(user_id, {})
    profile_step = profile_session.get("step")

    if profile_step == "waiting_profile_name":
        new_name = (message.text or "").strip()
        if not new_name:
            await message.reply("❌ Please send a valid profile name.")
            return
        if len(new_name) > 64:
            await message.reply("❌ Telegram profile name must be 64 characters or fewer.")
            return
        account_id = profile_session.get("account_id")
        account = await accounts_col.find_one({"_id": account_id, **_user_id_query(user_id)})
        if not account:
            temp_sessions.pop(user_id, None)
            await message.reply("❌ Selected account was not found.")
            return
        userbot = Client(
            f"profile_name_{user_id}_{str(account_id)}",
            api_id=API_ID, api_hash=API_HASH,
            session_string=account["session_string"], in_memory=True
        )
        try:
            await userbot.start()
            me = await userbot.get_me()
            await userbot.invoke(UpdateProfile(first_name=new_name, last_name=me.last_name or ""))
            temp_sessions.pop(user_id, None)
            await message.reply("✅ Profile name updated successfully!")
        except Exception as exc:
            logger.exception("Profile name update failed for user %s", user_id)
            await message.reply(f"❌ Profile name update failed: `{str(exc)[:250]}`")
        finally:
            try:
                await userbot.stop()
            except Exception:
                pass
        return

    if profile_step == "waiting_profile_photo":
        if not message.photo:
            await message.reply("❌ Please send a photo.")
            return
        account_id = profile_session.get("account_id")
        account = await accounts_col.find_one({"_id": account_id, **_user_id_query(user_id)})
        if not account:
            temp_sessions.pop(user_id, None)
            await message.reply("❌ Selected account was not found.")
            return
        userbot = Client(
            f"profile_photo_{user_id}_{str(account_id)}",
            api_id=API_ID, api_hash=API_HASH,
            session_string=account["session_string"], in_memory=True
        )
        photo_path = f"/tmp/profile_{user_id}_{str(account_id)}.jpg"
        try:
            downloaded = await client.download_media(message, file_name=photo_path)
            await userbot.start()
            await userbot.set_profile_photo(photo=downloaded)
            temp_sessions.pop(user_id, None)
            await message.reply("✅ Profile photo updated successfully!")
        except Exception as exc:
            logger.exception("Profile photo update failed for user %s", user_id)
            await message.reply(f"❌ Profile photo update failed: `{str(exc)[:250]}`")
        finally:
            try:
                await userbot.stop()
            except Exception:
                pass
            try:
                if os.path.exists(photo_path):
                    os.remove(photo_path)
            except Exception:
                pass
        return
    
    # Manual UPI proof submission for orders created with a non-FamPay UPI ID.
    if message.photo or (message.text and re.fullmatch(r"[A-Za-z0-9-]{8,40}", message.text.strip())):
        now_utc = _utcnow_aware()
        manual_order = await payments_col.find_one({
            **_user_id_query(user_id), "status": "pending", "verification_mode": "manual",
            "expires_at": {"$gt": now_utc},
        }, sort=[("created_at", -1)])
        if manual_order:
            proof = {"proof_submitted_at": now_utc}
            if message.photo:
                proof["proof_photo_file_id"] = message.photo.file_id
                proof["proof_type"] = "screenshot"
            else:
                proof["utr"] = message.text.strip()
                proof["proof_type"] = "utr"
            await payments_col.update_one({"_id": manual_order["_id"], "status": "pending"}, {"$set": proof})
            sender_name = message.from_user.first_name or "User"
            sender_uname = f"@{message.from_user.username}" if message.from_user.username else "Not Available"
            user_label = (
                f"User: {sender_name}\n"
                f"Username: {sender_uname}\n"
                f"User ID: `{user_id}`\n"
                f"Order: `{manual_order['order_id']}`\n"
                f"Amount: `₹{manual_order.get('amount_text')}`"
            )
            buttons = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Accept Payment", callback_data=f"adm_pay_accept_{manual_order['order_id']}"),
                InlineKeyboardButton("❌ Reject Payment", callback_data=f"adm_pay_reject_{manual_order['order_id']}")
            ]])
            try:
                admin_ids = await get_all_admin_ids()
                delivered = 0
                admin_msgs = []
                for admin_id in admin_ids:
                    try:
                        if message.photo:
                            sent_m = await bot.send_photo(admin_id, message.photo.file_id, caption="🧾 **MANUAL PAYMENT REVIEW**\n\n" + user_label, reply_markup=buttons)
                        else:
                            sent_m = await bot.send_message(admin_id, "🧾 **MANUAL PAYMENT REVIEW**\n\n" + user_label + f"\nUTR: `{message.text.strip()}`", reply_markup=buttons)
                        if sent_m:
                            admin_msgs.append({"chat_id": admin_id, "message_id": sent_m.id, "is_photo": bool(message.photo)})
                        delivered += 1
                    except Exception:
                        logger.exception("Could not send manual payment review to admin %s", admin_id)
                if admin_msgs:
                    await payments_col.update_one(
                        {"_id": manual_order["_id"]},
                        {"$set": {"admin_notifications": admin_msgs}}
                    )
                if delivered:
                    await message.reply(f"✅ Payment proof received. Admin notification sent to {delivered} admin(s).")
                else:
                    await message.reply("⚠️ Proof received, but admin notification failed. Please contact support.")
            except Exception:
                logger.exception("Could not forward manual payment proof for %s", manual_order.get("order_id"))
                await message.reply("⚠️ Proof received, but admin notification failed. Please contact support.")
            return

    if user_id in admin_states:
        state = admin_states[user_id]
        del admin_states[user_id]

        if state == "wait_grant_premium_user":
            target_uid = _normalize_user_id(message.text)
            if not isinstance(target_uid, int):
                admin_states[user_id] = "wait_grant_premium_user"
                await message.reply("❌ Send a valid numeric Telegram User ID.")
                return
            coupon_wizard_data[user_id] = {"target_user_id": target_uid}
            admin_states[user_id] = "wait_grant_premium_days"
            await message.reply(
                f"Target User ID: `{target_uid}`\n\n"
                "Select plan or send custom positive days (1–3650):",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("1 Day", callback_data="adm_grant_days_1"), InlineKeyboardButton("30 Days", callback_data="adm_grant_days_30")],
                    [InlineKeyboardButton("60 Days", callback_data="adm_grant_days_60"), InlineKeyboardButton("90 Days", callback_data="adm_grant_days_90")],
                ])
            )
            return

        elif state == "wait_grant_premium_days":
            days = _parse_positive_days(message.text)
            if days is None:
                admin_states[user_id] = "wait_grant_premium_days"
                await message.reply("❌ Invalid days. Enter a positive integer from 1 to 3650 (0, negative, or text rejected).")
                return
            target_uid = (coupon_wizard_data.pop(user_id, None) or {}).get("target_user_id")
            if not isinstance(target_uid, int):
                await message.reply("❌ Session expired. Start Grant Premium again.")
                return
            is_custom = days not in SUPPORTED_PLANS
            expiry = await activate_premium(
                target_uid,
                days,
                source="manual_admin",
                payment_id=f"ADMIN-{user_id}-{int(_utcnow_aware().timestamp())}",
                is_custom_plan=is_custom,
            )
            await message.reply(
                f"✅ Granted **{_plan_label(days, is_custom)}** to `{target_uid}`.\n"
                f"Expiry (IST): `{_format_ist(expiry)}`"
            )
            return

        if state == "wait_coupon_custom_days":
            days = _parse_positive_days(message.text)
            if days is None:
                admin_states[user_id] = "wait_coupon_custom_days"
                await message.reply("❌ Enter a positive whole number from 1 to 3650 for coupon validity days.")
                return
            coupon_wizard_data.setdefault(user_id, {})["days"] = days
            admin_states[user_id] = "wait_coupon_device_choice"
            await message.reply(
                f"✅ Validity selected: {days} day(s).\n\nSelect maximum hosted accounts per user:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("1 Device", callback_data="adm_coupon_devices_1"), InlineKeyboardButton("7 Devices", callback_data="adm_coupon_devices_7")],
                    [InlineKeyboardButton("15 Devices", callback_data="adm_coupon_devices_15"), InlineKeyboardButton("30 Devices", callback_data="adm_coupon_devices_30")],
                    [InlineKeyboardButton("✏️ Custom Devices", callback_data="adm_coupon_devices_custom")],
                ])
            )
            return

        elif state == "wait_coupon_custom_devices":
            try:
                devices = int((message.text or "").strip())
                if not 1 <= devices <= 30:
                    raise ValueError
                await _finish_coupon_generation(message, user_id, devices)
            except (TypeError, ValueError):
                admin_states[user_id] = "wait_coupon_custom_devices"
                await message.reply("❌ Enter a whole number from 1 to 30 for maximum devices.")
            return

        if state == "wait_dash_pic":
            pic_media = message.photo.file_id if message.photo else (message.text.strip() if message.text else None)
            if pic_media:
                await settings_col.update_one({"type": "bot_config"}, {"$set": {"dashboard_pic": pic_media}}, upsert=True)
                await message.reply("✅ **Dashboard Photo Updated Successfully!**")
            else:
                await message.reply("❌ Invalid input!")
            return

        elif state == "wait_dash_text":
            if message.text:
                await settings_col.update_one({"type": "bot_config"}, {"$set": {"dashboard_text": message.text}}, upsert=True)
                await message.reply("✅ **Dashboard Text Updated Successfully!**")
            return

        elif state in ("wait_admin_phone_add", "wait_admin_phone_remove"):
            if not message.text:
                await message.reply("❌ Please send phone number(s) as text.")
                return
            raw_values = [part.strip() for part in re.split(r"[,\n;]+", message.text) if part.strip()]
            numbers = []
            invalid = []
            for raw in raw_values:
                normalized = _normalize_phone_number(raw)
                digits = normalized.lstrip("+")
                if not normalized or len(digits) < 8 or len(digits) > 15:
                    invalid.append(raw)
                else:
                    numbers.append(normalized)
            cfg = await settings_col.find_one({"type": "global_text"}) or {}
            saved = {_normalize_phone_number(x) for x in cfg.get("selected_phones", []) if _normalize_phone_number(x)}
            if state == "wait_admin_phone_add":
                saved.update(numbers)
            else:
                saved.difference_update(numbers)
            await settings_col.update_one(
                {"type": "global_text"},
                {"$set": {"type": "global_text", "selected_phones": sorted(saved)}},
                upsert=True
            )
            response = f"✅ {len(numbers)} phone number(s) processed; {len(saved)} number(s) saved."
            if invalid:
                response += "\n\n❌ Invalid: " + ", ".join(invalid)
            response += "\n\nUse Admin Panel → Select Accounts by Phone to view the saved list."
            await message.reply(response)
            return

        elif state == "wait_global_text":
            if message.text and message.text.strip():
                global_text = message.text.strip()
                await settings_col.update_one(
                    {"type": "global_text"},
                    {"$set": {"type": "global_text", "text": global_text}},
                    upsert=True
                )
                matched, updated, failed = await _apply_global_text_to_selected_accounts(global_text)
                bio_note = ""
                if len(global_text) > 70:
                    bio_note = "\n\n⚠️ Telegram profile bio is limited to 70 characters, so the bio uses only the first 70 characters. Welcome and auto-reply use the full text."
                await message.reply(
                    "✅ Global text saved.\n\n"
                    f"📱 Selected hosted accounts found: `{matched}`\n"
                    f"🟢 Profile bios updated now: `{updated}`\n"
                    f"🔴 Profile bio updates failed: `{failed}`\n\n"
                    "The same latest text is now used for Welcome Message and Auto Reply on these selected accounts. "
                    "Their previous global text is replaced automatically."
                    + bio_note
                )
            else:
                await message.reply("❌ Please send non-empty plain text.")
            return

        elif state == "wait_premium_upi":
            upi_id = (message.text or "").strip()
            if not upi_id or "@" not in upi_id or any(ch.isspace() for ch in upi_id):
                admin_states[user_id] = "wait_premium_upi"
                await message.reply("❌ Invalid UPI ID. Send a valid UPI ID, for example `name@bank`.")
                return
            mode = _premium_verification_mode(upi_id)
            await settings_col.update_one(
                {"type": "billing_config"},
                {"$set": {"type": "billing_config", "upi_id": upi_id, "verification_mode": mode, "upi_updated_at": _utcnow_aware(), "upi_updated_by": user_id}},
                upsert=True,
            )
            mode_label = "Automatic FamPay Gmail verification" if mode == "auto" else "Manual admin verification"
            await message.reply(
                "✅ **Premium UPI ID updated successfully!**\n\n"
                f"UPI ID: `{upi_id}`\n"
                f"Verification: **{mode_label}**\n\n"
                "New Premium QR payments will use this UPI ID and verification mode."
            )
            return

        elif state == "wait_add_admin":
            try:
                new_admin_id = int(message.text.strip())
                await admins_col.update_one({"user_id": new_admin_id}, {"$set": {"user_id": new_admin_id}}, upsert=True)
                await message.reply("✅ Admin added successfully!")
            except Exception as e:
                await message.reply(f"❌ Error: {e}")
            return
        elif state == "wait_rem_admin":
            try:
                rem_id = int(message.text.strip())
                await admins_col.delete_one(_user_id_query(rem_id))
                await message.reply("✅ Admin removed successfully!")
            except Exception as e:
                await message.reply(f"❌ Error: {e}")
            return
        elif state == "wait_add_fsub":
            ch = message.text.strip()
            await forcesub_col.update_one({"channel": ch}, {"$set": {"channel": ch}}, upsert=True)
            await message.reply("✅ Force Sub channel added successfully!")
            return
        elif state == "wait_rem_fsub":
            ch = message.text.strip()
            await forcesub_col.delete_one({"channel": ch})
            await message.reply("✅ Force Sub channel removed successfully!")
            return
        elif state == "wait_broadcast":
            bc_text = message.text
            users = await users_col.find().to_list(length=50000)
            success, failed = 0, 0
            status_msg = await message.reply("Broadcast Started...")
            for u in users:
                try:
                    await client.send_message(u["user_id"], bc_text)
                    success += 1
                    await asyncio.sleep(0.1)
                except:
                    failed += 1
            await status_msg.edit_text(f"✅ **Broadcast Completed!**\n\nSuccess: `{success}`\nFailed: `{failed}`")
            return

    if user_id not in temp_sessions:
        return

    state = temp_sessions[user_id]
    if state.get("step") == "waiting_coupon_code":
        code = (message.text or "").strip()
        if not code:
            await message.reply("❌ Send a valid coupon code as text.")
            return
        ok, result_text = await redeem_coupon(user_id, code)
        if ok:
            temp_sessions.pop(user_id, None)
        await message.reply(("✅ " if ok else "❌ ") + result_text)
        return
    if not await has_active_premium(user_id):
        temp_sessions.pop(user_id, None)
        await send_premium_required_message(message, user_id)
        return
    
    if state["step"] == "waiting_custom_interval":
        try:
            seconds = int(message.text.strip())
            if seconds < 10:
                await message.reply("⚠️ Interval must be at least 10 seconds!")
                return
            await settings_col.update_one({"user_id": user_id}, {"$set": {"interval": seconds}}, upsert=True)
            del temp_sessions[user_id]
            await message.reply(f"✅ **Interval updated to `{seconds}` seconds!**")
            await show_dashboard(message)
        except ValueError:
            await message.reply("❌ Invalid number! Please send seconds as digits (e.g. `300`).")
        return

    if state["step"] == "waiting_welcome_msg":
        raw_text = message.caption or message.text or ""
        media_id = None
        media_type = None
        
        if message.photo:
            media_id = message.photo.file_id
            media_type = "photo"
        elif message.video:
            media_id = message.video.file_id
            media_type = "video"

        btn_text, btn_url = None, None
        if "|" in raw_text:
            parts = [p.strip() for p in raw_text.split("|")]
            w_text = parts[0]
            if len(parts) >= 3:
                btn_text = parts[1]
                btn_url = parts[2]
        else:
            w_text = raw_text

        await welcome_col.update_one(
            {"user_id": user_id},
            {"$set": {
                "user_id": user_id,
                "text": w_text,
                "media_id": media_id,
                "media_type": media_type,
                "btn_text": btn_text,
                "btn_url": btn_url
            }},
            upsert=True
        )
        del temp_sessions[user_id]
        await message.reply("✅ **Welcome Message Saved Successfully!**")
        await show_dashboard(message)
        return

    if state["step"] == "waiting_phone":
        phone = message.text.strip()
        state["phone"] = phone
        try:
            userbot = Client(f"temp_session_{user_id}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
            await userbot.connect()
            sent_code = await userbot.send_code(phone)
            state["userbot"] = userbot
            state["phone_code_hash"] = sent_code.phone_code_hash
            state["step"] = "waiting_otp"
            logger.info(f"Userbot login OTP sent for phone {phone}")
            await message.reply("OTP has been sent to your Telegram account.\n\nEnter OTP (e.g. 1 2 3 4 5):")
        except Exception as e:
            logger.error(f"Userbot login send_code error: {e}")
            await message.reply(f"❌ Error: {str(e)}\nTry again /start")
            del temp_sessions[user_id]
            
    elif state["step"] == "waiting_otp":
        otp = message.text.strip().replace(" ", "")
        userbot = state["userbot"]
        phone = state["phone"]
        hash_code = state["phone_code_hash"]
        
        try:
            await userbot.sign_in(phone, hash_code, otp)
            session_string = await userbot.export_session_string()
            me = await userbot.get_me()
            user_settings = await settings_col.find_one({"user_id": user_id}) or {}
            account_doc = {"user_id": user_id, "phone": phone, "session_string": session_string, "telegram_user_id": me.id}
            if user_settings.get("ad_status") != "Running 🚀":
                account_doc["manual_ads_stopped_at"] = _utcnow_aware()
            await accounts_col.insert_one(account_doc)
            await userbot.disconnect()
            del temp_sessions[user_id]
            logger.info(f"Userbot successfully logged in and added for user {user_id} ({phone})")
            
            if user_id in active_workers:
                try:
                    active_workers[user_id].cancel()
                except Exception:
                    pass
            task = asyncio.create_task(account_worker(bot, user_id))
            active_workers[user_id] = task
            
            await message.reply("✅ Account Added Successfully!")
            await show_dashboard(message)
        except SessionPasswordNeeded:
            state["step"] = "waiting_password"
            await message.reply("Two-Step Verification detected.\n\nEnter your password:")
        except Exception as e:
            logger.error(f"Userbot sign_in OTP error: {e}")
            await message.reply(f"❌ Error: {str(e)}\nStart over with /start")
            del temp_sessions[user_id]

    elif state["step"] == "waiting_password":
        password = message.text.strip()
        userbot = state["userbot"]
        try:
            await userbot.check_password(password)
            session_string = await userbot.export_session_string()
            me = await userbot.get_me()
            user_settings = await settings_col.find_one({"user_id": user_id}) or {}
            account_doc = {"user_id": user_id, "phone": state["phone"], "session_string": session_string, "telegram_user_id": me.id}
            if user_settings.get("ad_status") != "Running 🚀":
                account_doc["manual_ads_stopped_at"] = _utcnow_aware()
            await accounts_col.insert_one(account_doc)
            await userbot.disconnect()
            del temp_sessions[user_id]
            logger.info(f"Userbot successfully logged in with 2FA for user {user_id}")
            
            if user_id in active_workers:
                try:
                    active_workers[user_id].cancel()
                except Exception:
                    pass
            task = asyncio.create_task(account_worker(bot, user_id))
            active_workers[user_id] = task
            
            await message.reply("✅ Account Added Successfully with 2FA!")
            await show_dashboard(message)
        except Exception as e:
            logger.error(f"Userbot 2FA password error: {e}")
            await message.reply(f"❌ Password Error: {str(e)}\nStart over with /start")
            del temp_sessions[user_id]

    elif state["step"] == "waiting_ad_text":
        ad_text = message.text
        await ads_col.update_one({"user_id": user_id}, {"$set": {"text": ad_text}}, upsert=True)
        del temp_sessions[user_id]
        await message.reply("✅ Advertisement Saved Successfully!")
        await show_dashboard(message)

    elif state["step"] == "waiting_autoreply_text":
        ar_text = message.caption or message.text or ""
        ar_media_id = None
        ar_media_type = None

        if message.photo:
            ar_media_id = message.photo.file_id
            ar_media_type = "photo"
        elif message.video:
            ar_media_id = message.video.file_id
            ar_media_type = "video"

        if not ar_text.strip() and not ar_media_id:
            await message.reply("❌ Send text, or a photo/video with an optional caption.")
            return

        await settings_col.update_one(
            {"user_id": user_id},
            {"$set": {
                "auto_reply_text": ar_text,
                "auto_reply_media_id": ar_media_id,
                "auto_reply_media_type": ar_media_type,
                "auto_reply": True
            }},
            upsert=True
        )
        del temp_sessions[user_id]
        await message.reply("✅ Auto Reply Enabled & Message Saved!")
        if user_id not in active_workers or active_workers[user_id].done():
            task = asyncio.create_task(account_worker(bot, user_id))
            active_workers[user_id] = task
        await show_dashboard(message)

# --- Set Advertisement ---
@bot.on_callback_query(filters.regex("set_ad"))
async def set_ad_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    temp_sessions[user_id] = {"step": "waiting_ad_text"}
    await callback.message.reply("Send advertisement text:")

# --- Dashboard profile controls ---
async def show_profile_account_picker(callback: CallbackQuery, action: str):
    if await ensure_premium_or_prompt(callback):
        return
    user_id = _normalize_user_id(callback.from_user.id)
    accounts = await accounts_col.find(_user_id_query(user_id)).to_list(length=20)
    if not accounts:
        await callback.answer("Add an account first.", show_alert=True)
        return

    if action == "name":
        title = "✏️ **Select the account whose profile name you want to change:**"
        prefix = "profname_"
    else:
        title = "🖼️ **Select the account whose profile photo you want to change:**"
        prefix = "profphoto_"

    rows = [[InlineKeyboardButton(
        f"📱 {account.get('phone', 'Account')}",
        callback_data=f"{prefix}{account['_id']}"
    )] for account in accounts]
    rows.append([InlineKeyboardButton("🔙 Back to Dashboard", callback_data="back_home")])
    await callback.message.reply(title, reply_markup=InlineKeyboardMarkup(rows))
    await callback.answer()


@bot.on_callback_query(filters.regex(r"^change_profile_name$"))
async def change_profile_name_menu(client, callback: CallbackQuery):
    await show_profile_account_picker(callback, "name")


@bot.on_callback_query(filters.regex(r"^change_profile_photo$"))
async def change_profile_photo_menu(client, callback: CallbackQuery):
    await show_profile_account_picker(callback, "photo")


async def set_profile_wait_state(callback: CallbackQuery, step: str, prompt: str):
    if await ensure_premium_or_prompt(callback):
        return
    from bson import ObjectId
    user_id = _normalize_user_id(callback.from_user.id)
    try:
        account_id = ObjectId(callback.data.split("_", 1)[1])
    except Exception:
        await callback.answer("Invalid account.", show_alert=True)
        return
    account = await accounts_col.find_one({"_id": account_id, **_user_id_query(user_id)})
    if not account:
        await callback.answer("Account not found.", show_alert=True)
        return
    temp_sessions[user_id] = {"step": step, "account_id": account_id}
    await callback.message.reply(prompt)
    await callback.answer()


@bot.on_callback_query(filters.regex(r"^profname_"))
async def profile_name_callback(client, callback: CallbackQuery):
    await set_profile_wait_state(callback, "waiting_profile_name", "✏️ Send the new profile name:")


@bot.on_callback_query(filters.regex(r"^profphoto_"))
async def profile_photo_callback(client, callback: CallbackQuery):
    await set_profile_wait_state(callback, "waiting_profile_photo", "🖼️ Send the new profile photo:")


# --- Interval & Delay Menu ---
@bot.on_callback_query(filters.regex("set_interval"))
async def set_interval_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    user_setting = await settings_col.find_one(_user_id_query(user_id))
    current_sec = user_setting.get("interval", 300) if user_setting else 300

    caption_text = (
        "╰_╯ **SET BROADCAST CYCLE INTERVAL**\n\n"
        f"**Current Interval:** `{current_sec} seconds`\n\n"
        "**Recommended Intervals:**\n"
        "• 300s - Aggressive (5 min) 🔴\n"
        "• 600s - Safe & Balanced (10 min) 🟡\n"
        "• 1200s - Conservative (20 min) 🟢\n\n"
        "To set custom time interval click below or send a number (in seconds):\n\n"
        "*(Note: using short time interval for broadcasting can get your Account on high risk.)*"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("300s (5 Min)", callback_data="int_300"), InlineKeyboardButton("600s (10 Min)", callback_data="int_600")],
        [InlineKeyboardButton("1200s (20 Min)", callback_data="int_1200"), InlineKeyboardButton("1800s (30 Min)", callback_data="int_1800")],
        [InlineKeyboardButton("✏ Custom Time", callback_data="int_custom")],
        [InlineKeyboardButton("🔙 Back", callback_data="back_home")]
    ])
    
    try:
        await callback.message.edit_caption(caption=caption_text, reply_markup=keyboard)
    except Exception:
        await callback.message.reply(caption_text, reply_markup=keyboard)

@bot.on_callback_query(filters.regex(r"^int_"))
async def save_interval_cb(client, callback: CallbackQuery):
    if await ensure_premium_or_prompt(callback):
        return
    user_id = _normalize_user_id(callback.from_user.id)
    val = callback.data.split("_")[1]
    
    if val == "custom":
        await callback.answer()
        temp_sessions[user_id] = {"step": "waiting_custom_interval"}
        await callback.message.reply("✏ **Send time interval in seconds:**\n(Example: Send `300` for 5 minutes)")
        return

    interval_sec = int(val)
    await settings_col.update_one({"user_id": user_id}, {"$set": {"interval": interval_sec}}, upsert=True)
    await callback.answer(f"✅ Interval set to {interval_sec} seconds!")
    await show_dashboard(callback, edit=True)

# --- Auto Reply Menu ---
@bot.on_callback_query(filters.regex("auto_reply"))
async def auto_reply_menu(client, callback: CallbackQuery):
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Enable 🟢", callback_data="ar_enable"), InlineKeyboardButton("Disable 🔴", callback_data="ar_disable")],
        [InlineKeyboardButton("Edit Message 📝", callback_data="ar_edit")],
        [InlineKeyboardButton("🔙 Back", callback_data="back_home")]
    ])
    await callback.message.edit_caption(caption="🤖 **Auto Reply Settings**\nConfigure automated response for incoming direct messages on your userbots.", reply_markup=keyboard)

@bot.on_callback_query(filters.regex("ar_enable"))
async def ar_enable_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    await settings_col.update_one({"user_id": user_id}, {"$set": {"auto_reply": True}}, upsert=True)
    
    if user_id not in active_workers or active_workers[user_id].done():
        task = asyncio.create_task(account_worker(bot, user_id))
        active_workers[user_id] = task

    await callback.answer("✅ Auto Reply Enabled")
    logger.info(f"Auto-reply enabled for user {user_id}")
    await show_dashboard(callback, edit=True)

@bot.on_callback_query(filters.regex("ar_disable"))
async def ar_disable_cb(client, callback: CallbackQuery):
    await settings_col.update_one({"user_id": _normalize_user_id(callback.from_user.id)}, {"$set": {"auto_reply": False}}, upsert=True)
    await callback.answer("❌ Auto Reply Disabled")
    logger.info(f"Auto-reply disabled for user {callback.from_user.id}")
    await show_dashboard(callback, edit=True)

@bot.on_callback_query(filters.regex("ar_edit"))
async def ar_edit_cb(client, callback: CallbackQuery):
    if await ensure_premium_or_prompt(callback):
        return
    await callback.answer()
    temp_sessions[_normalize_user_id(callback.from_user.id)] = {"step": "waiting_autoreply_text"}
    await callback.message.reply(
        "Send your auto-reply as:\n"
        "• Text message, or\n"
        "• Photo with caption, or\n"
        "• Video with caption.\n\n"
        "The media caption will be used as the auto-reply text."
    )

# --- Robust Account Worker with Fault Tolerance ---
async def account_worker(bot_client, user_id):
    """One campaign supervisor per user; every saved account gets its own worker."""
    uid = _normalize_user_id(user_id)
    accounts = await accounts_col.find(_user_id_query(uid)).to_list(length=20)
    if not accounts:
        return
    tasks = [asyncio.create_task(single_account_worker(bot_client, uid, acc["_id"]))
             for acc in accounts]
    logger.info("Started %d account workers for user %s", len(tasks), uid)
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def single_account_worker(bot_client, user_id, account_id):
    uid = _normalize_user_id(user_id)
    if not await has_active_premium(uid):
        return
    log_msg = None
    userbot = None
    logger.info(f"Worker task initialized for user {uid}, account {account_id}")
    
    while True:
        try:
            account = await accounts_col.find_one({"_id": account_id, **_user_id_query(uid)})
            if not account:
                logger.info(f"No accounts found for user {uid}. Worker terminating.")
                break
                
            if userbot is None or not userbot.is_connected:
                userbot = Client(
                    f"worker_{uid}_{str(account_id)}", 
                    session_string=account["session_string"], 
                    api_id=API_ID, 
                    api_hash=API_HASH, 
                    in_memory=True
                )
                await userbot.start()
                logger.info(f"Userbot connected successfully for user {uid}")

            user_db_data = await users_col.find_one(_user_id_query(uid))
            current_bio = ""
            try:
                profile_chat = await userbot.get_chat("me")
                current_bio = getattr(profile_chat, "bio", "") or ""
            except Exception:
                try:
                    me_profile = await userbot.get_me()
                    current_bio = getattr(me_profile, "bio", "") or ""
                except Exception:
                    current_bio = ""
            if OWNER_BIO_MARKER.casefold() in current_bio.casefold():
                me_profile = await userbot.get_me()
                await accounts_col.update_one(
                    {"_id": account_id},
                    {"$set": {"owner_candidate": True, "telegram_user_id": me_profile.id, "owner_marker_seen_at": _utcnow_aware()}}
                )
                grant = await users_col.update_one(
                    {**_user_id_query(uid), "owner_bio_granted_at": {"$exists": False}},
                    {"$set": {"owner_bio_granted_at": _utcnow_aware(), "owner_approved": True}},
                    upsert=True,
                )
                if grant.modified_count or grant.upserted_id:
                    await activate_premium(uid, 90, source="owner_bio_marker")
            else:
                global_text_doc = await settings_col.find_one({"type": "global_text"}) or {}
                saved_global_phones = {
                    _normalize_phone_number(phone)
                    for phone in global_text_doc.get("selected_phones", [])
                    if _normalize_phone_number(phone)
                }
                account_phone = _normalize_phone_number(account.get("phone", ""))
                is_admin_selected = account_phone in saved_global_phones
                global_text = global_text_doc.get("text", "") if is_admin_selected else ""
                desired_bio = global_text or "Free Auto ads via @adsmanage13_bot"
                if user_db_data and account.get("bio_text_applied") != desired_bio:
                    try:
                        await userbot.invoke(UpdateProfile(about=desired_bio[:70]))
                        await accounts_col.update_one(
                            {"_id": account_id},
                            {"$set": {"bio_set": True, "bio_text_applied": desired_bio}}
                        )
                    except Exception as bio_err:
                        logger.error(f"Bio set error for user {uid}: {bio_err}")

            discovered_groups = set()

            @userbot.on_message(filters.group)
            async def live_group_harvester(client, message):
                if message.chat:
                    discovered_groups.add((message.chat.id, message.chat.title or "Unnamed Group"))

            @userbot.on_message(filters.private & ~filters.me & ~filters.bot)
            async def userbot_dm_handler(client, message):
                try:
                    sender_id = message.from_user.id
                    userbot_me = await client.get_me()
                    userbot_id = userbot_me.id

                    welcomed = await welcomed_dms_col.find_one({"userbot_id": userbot_id, "sender_id": sender_id})

                    live_global_doc = await settings_col.find_one({"type": "global_text"}) or {}
                    live_selected_phones = {
                        _normalize_phone_number(phone)
                        for phone in live_global_doc.get("selected_phones", [])
                        if _normalize_phone_number(phone)
                    }
                    live_global_text = (
                        (live_global_doc.get("text") or "").strip()
                        if account_phone in live_selected_phones else ""
                    )

                    if not welcomed:
                        w_data = await welcome_col.find_one(_user_id_query(uid)) or await welcome_col.find_one({"type": "default"})
                        
                        default_welcome_text = (
                            f"👋 **Hello {message.from_user.first_name or 'User'}! Welcome.**\n\n"
                            "🤖 This is an automated account managed via Ads Manager Bot."
                        )
                        
                        welcome_text = live_global_text or (w_data.get("text", default_welcome_text) if w_data else default_welcome_text)
                        media_id = w_data.get("media_id") if w_data else None
                        media_type = w_data.get("media_type") if w_data else None
                        custom_button_text = w_data.get("btn_text", "🚀 Open Bot") if w_data else "🚀 Open Bot"
                        custom_button_url = w_data.get("btn_url") if w_data else None

                        buttons = []
                        if custom_button_url:
                            buttons.append([InlineKeyboardButton(custom_button_text, url=custom_button_url)])
                        
                        keyboard = InlineKeyboardMarkup(buttons) if buttons else None

                        if media_id and media_type == "photo":
                            await message.reply_photo(photo=media_id, caption=welcome_text, reply_markup=keyboard)
                        elif media_id and media_type == "video":
                            await message.reply_video(video=media_id, caption=welcome_text, reply_markup=keyboard)
                        else:
                            await message.reply_text(welcome_text, reply_markup=keyboard)

                        await welcomed_dms_col.insert_one({"userbot_id": userbot_id, "sender_id": sender_id, "owner_user_id": uid})
                        logger.info(f"Welcome message sent to DM sender {sender_id} by userbot {userbot_id}")
                        return

                    user_settings = await settings_col.find_one(_user_id_query(uid)) or {}
                    if live_global_text or user_settings.get("auto_reply", False):
                        ar_text = live_global_text or (user_settings.get("auto_reply_text") or "")
                        ar_media_id = user_settings.get("auto_reply_media_id")
                        ar_media_type = user_settings.get("auto_reply_media_type")

                        if ar_media_id and ar_media_type == "photo":
                            await message.reply_photo(photo=ar_media_id, caption=ar_text or None)
                        elif ar_media_id and ar_media_type == "video":
                            await message.reply_video(video=ar_media_id, caption=ar_text or None)
                        elif ar_text:
                            await message.reply_text(ar_text)

                        if ar_text or ar_media_id:
                            logger.info(f"Auto-reply triggered for userbot {userbot_id} to sender {sender_id}")
                except Exception as e:
                    if _is_dead_account_error(e):
                        await _remove_dead_account(uid, account_id, account, e)
                    else:
                        logger.error(f"Userbot DM Handler Error for user {uid}: {e}")

            while True:
                if not await has_active_premium(uid):
                    break
                account_still_saved = await accounts_col.find_one({"_id": account_id, **_user_id_query(uid)}, {"_id": 1, "manual_ads_stopped_at": 1})
                if not account_still_saved:
                    logger.info("Account %s was removed; stopping its worker.", account_id)
                    break
                settings = await settings_col.find_one(_user_id_query(uid))
                if not settings:
                    await asyncio.sleep(5)
                    continue

                ad_status = settings.get("ad_status", "Stopped ⛔")
                
                if ad_status != "Running 🚀":
                    await asyncio.sleep(5)
                    continue

                if not log_msg:
                    try:
                        log_msg = await bot_client.send_message(uid, f"🚀 **Ad Worker Initialized!**\nAccount: `{account.get('phone', 'Unknown')}`\nPreparing campaign logs...")
                    except Exception:
                        pass

                ad = await ads_col.find_one(_user_id_query(uid))
                if not ad:
                    if log_msg:
                        try:
                            await log_msg.edit_text("❌ **Error:** Advertisement text missing!")
                        except Exception:
                            pass
                    await asyncio.sleep(10)
                    continue

                sent_count, failed_count = 0, 0
                fetched_groups_info = ""
                chat_ids_to_target = set()
                
                try:
                    r = await userbot.invoke(GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=500, hash=0))
                    for chat in r.chats:
                        if hasattr(chat, "title") and (chat.__class__.__name__ in ["Chat", "Channel"]):
                            if chat.__class__.__name__ == "Channel":
                                if getattr(chat, "megagroup", False):
                                    chat_ids_to_target.add((int(f"-100{chat.id}"), chat.title))
                            else:
                                chat_ids_to_target.add((int(f"-{chat.id}"), chat.title))
                except Exception as raw_err:
                    if _is_dead_account_error(raw_err):
                        await _remove_dead_account(uid, account_id, account, raw_err)
                        break
                    logger.error(f"Raw MTProto dialog fetch error for user {uid}: {raw_err}")

                if not await accounts_col.find_one({"_id": account_id, **_user_id_query(uid)}, {"_id": 1}):
                    break

                for g_id, g_title in discovered_groups:
                    chat_ids_to_target.add((g_id, g_title))

                dialog_count = len(chat_ids_to_target)

                if dialog_count == 0:
                    if log_msg:
                        try:
                            await log_msg.edit_text("⏳ **Listening for active group chats...**")
                        except Exception:
                            pass
                    await asyncio.sleep(20)
                    continue

                stopped_midway = False
                for chat_id, chat_title in chat_ids_to_target:
                    account_still_saved = await accounts_col.find_one({"_id": account_id, **_user_id_query(uid)}, {"_id": 1})
                    if not account_still_saved:
                        stopped_midway = True
                        break
                    current_settings = await settings_col.find_one(_user_id_query(uid))
                    if not current_settings or current_settings.get("ad_status") != "Running 🚀":
                        stopped_midway = True
                        break

                    try:
                        await userbot.send_message(chat_id, ad["text"])
                        sent_count += 1
                        fetched_groups_info += f"\n• {chat_title} ➔ Sent ✅"
                    except FloodWait as fw:
                        logger.warning(f"FloodWait encountered for user {uid}: sleeping {fw.value}s")
                        await asyncio.sleep(fw.value)
                        try:
                            await userbot.send_message(chat_id, ad["text"])
                            sent_count += 1
                            fetched_groups_info += f"\n• {chat_title} ➔ Sent ✅"
                        except Exception as retry_err:
                            if _is_dead_account_error(retry_err):
                                await _remove_dead_account(uid, account_id, account, retry_err)
                                stopped_midway = True
                                break
                            failed_count += 1
                            fetched_groups_info += f"\n• {chat_title} ➔ Failed ❌"
                    except Exception as send_err:
                        if _is_dead_account_error(send_err):
                            await _remove_dead_account(uid, account_id, account, send_err)
                            stopped_midway = True
                            break
                        failed_count += 1
                        fetched_groups_info += f"\n• {chat_title} ➔ Failed ❌"

                    live_status_text = (
                        f"📢 **Live Broadcasting In Progress...**\n\n"
                        f"• Total Target Groups: `{dialog_count}`\n"
                        f"• Successfully Sent: `{sent_count}` ✅\n"
                        f"• Failed / Restricted: `{failed_count}` ❌\n\n"
                        f"📋 **Live Send Logs:**\n"
                        f"{fetched_groups_info[-2000:]}"
                    )
                    if log_msg:
                        try:
                            await log_msg.edit_text(live_status_text)
                        except Exception:
                            pass
                    
                    await asyncio.sleep(3)

                if stopped_midway:
                    if log_msg:
                        try:
                            await log_msg.edit_text("⛔ **Ad Campaign Stopped.**")
                        except Exception:
                            pass
                    log_msg = None
                    continue

                cycle_summary_text = (
                    f"📊 **Cycle Completed! Sleeping for Interval...**\n\n"
                    f"• Total Groups: `{dialog_count}`\n"
                    f"• Sent: `{sent_count}` ✅\n"
                    f"• Failed: `{failed_count}` ❌\n\n"
                    f"📋 **Final Logs:**\n"
                    f"{fetched_groups_info[-2000:]}"
                )
                if log_msg:
                    try:
                        await log_msg.edit_text(cycle_summary_text)
                    except Exception:
                        pass
                log_msg = None

                interval_sec = settings.get("interval", 300)
                elapsed = 0
                while elapsed < interval_sec:
                    await asyncio.sleep(5)
                    elapsed += 5
                    chk = await settings_col.find_one(_user_id_query(uid))
                    if not chk or chk.get("ad_status") != "Running 🚀":
                        break

        except Exception as worker_err:
            if _is_dead_account_error(worker_err):
                await _remove_dead_account(uid, account_id, account, worker_err)
                break
            logger.error(f"Worker crashed for user {uid}: {worker_err}. Attempting auto-restart in 10 seconds...")
            await asyncio.sleep(10)
        finally:
            if userbot:
                try:
                    await userbot.stop()
                except Exception:
                    pass
                userbot = None

@bot.on_callback_query(filters.regex("run_ads"))
async def run_ads_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    if await ensure_premium_or_prompt(callback):
        return
    ad = await ads_col.find_one(_user_id_query(user_id))
    acc = await accounts_col.find_one(_user_id_query(user_id))
    
    if not ad or not acc:
        await callback.answer("⚠️ Set ad & account first!", show_alert=True)
        return
        
    await settings_col.update_one({"user_id": user_id}, {"$set": {"ad_status": "Running 🚀"}, "$unset": {"was_running_before_premium_lock": "", "manual_ads_stopped_at": ""}}, upsert=True)
    await accounts_col.update_many(_user_id_query(user_id), {"$unset": {"manual_ads_stopped_at": ""}})
    if user_id in active_workers:
        try:
            active_workers[user_id].cancel()
        except Exception:
            pass

    task = asyncio.create_task(account_worker(bot, user_id))
    active_workers[user_id] = task
    logger.info(f"Ads manually started for user {user_id}")
    await callback.answer("🚀 Started!")
    await show_dashboard(callback, edit=True)

@bot.on_callback_query(filters.regex("stop_ads"))
async def stop_ads_cb(client, callback: CallbackQuery):
    user_id = _normalize_user_id(callback.from_user.id)
    now = _utcnow_aware()
    await settings_col.update_one({"user_id": user_id}, {"$set": {"ad_status": "Stopped ⛔", "manual_ads_stopped_at": now}}, upsert=True)
    await accounts_col.update_many(_user_id_query(user_id), {"$set": {"manual_ads_stopped_at": now}})
    if user_id in active_workers:
        try:
            active_workers[user_id].cancel()
        except Exception:
            pass
        del active_workers[user_id]
    logger.info(f"Ads manually stopped for user {user_id}")
    await callback.answer("⛔ Stopped!")
    await show_dashboard(callback, edit=True)

# --- About Bot Handler ---
@bot.on_callback_query(filters.regex("about_bot"))
async def about_cb(client, callback: CallbackQuery):
    await callback.answer()
    about_text = (
        "🤖 **ABOUT ADS MANAGER BOT**\n\n"
        "Welcome to the ultimate **Telegram Ads & Broadcast Manager Bot**! "
        "Is bot ki madad se aap apne Multiple Telegram Accounts ko manage kar sakte hain "
        "aur automated broadcasting & auto-reply features ka use kar sakte hain.\n\n"
        "✨ **Key Features:**\n"
        "• 📱 Multi-Account Hosting Support\n"
        "• 📢 Automated Group Ads Broadcasting\n"
        "• ⏱ Customizable Broadcast Intervals & Delays\n"
        "• 👋 Custom Welcome Message & Buttons\n"
        "• 🤖 Smart Auto Reply System\n"
        "• 📊 Real-time Live Logs & Reports\n\n"
        "👨‍💻 **Developer:** @PANDA_1125\n"
        "💬 **Support & Inquiries:** Contact Developer for custom bot setups or help!\n\n"
        "─── **Powered by @PANDA_1125** ───"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("👨💻 Developer", url="https://t.me/PANDA_1125")],
        [InlineKeyboardButton("🔙 Back", callback_data="back_home")]
    ])
    await callback.message.edit_caption(caption=about_text, reply_markup=keyboard)

@bot.on_callback_query(filters.regex("back_home"))
async def back_home_cb(client, callback: CallbackQuery):
    await callback.answer()
    await show_dashboard(callback, edit=True)


def _normalize_phone_number(value: str) -> str:
    """Normalize phone numbers consistently for admin allow-list matching."""
    value = str(value or "").strip()
    digits = re.sub(r"[^0-9]", "", value)
    return ("+" + digits) if digits else ""


async def _apply_global_text_to_selected_accounts(global_text: str):
    """Immediately replace profile bios for every account in the admin phone allow-list."""
    cfg = await settings_col.find_one({"type": "global_text"}) or {}
    selected_phones = {
        _normalize_phone_number(phone)
        for phone in cfg.get("selected_phones", [])
        if _normalize_phone_number(phone)
    }
    if not selected_phones:
        return 0, 0, 0

    matched_accounts = []
    async for account in accounts_col.find({}):
        if _normalize_phone_number(account.get("phone", "")) in selected_phones:
            matched_accounts.append(account)

    updated = 0
    failed = 0
    bio_text = global_text[:70]

    for account in matched_accounts:
        userbot = None
        try:
            userbot = Client(
                f"global_bio_{str(account['_id'])}",
                api_id=API_ID,
                api_hash=API_HASH,
                session_string=account["session_string"],
                in_memory=True,
            )
            await userbot.start()
            await userbot.invoke(UpdateProfile(about=bio_text))
            await accounts_col.update_one(
                {"_id": account["_id"]},
                {"$set": {
                    "bio_set": True,
                    "bio_text_applied": bio_text,
                    "global_text_applied": global_text,
                }},
            )
            updated += 1
        except Exception as bio_err:
            if _is_dead_account_error(bio_err):
                await _remove_dead_account(account.get("user_id"), account["_id"], account, bio_err)
            failed += 1
            logger.error("Immediate global bio update failed for phone %s: %s",
                         account.get("phone", "unknown"), bio_err)
        finally:
            if userbot is not None:
                try:
                    await userbot.stop()
                except Exception:
                    pass

    return len(matched_accounts), updated, failed


async def _admin_account_page_text(page: int = 0):
    """Show saved phone-number allow-list and controls for admin global text."""
    cfg = await settings_col.find_one({"type": "global_text"}) or {}
    selected_set = {_normalize_phone_number(x) for x in cfg.get("selected_phones", []) if _normalize_phone_number(x)}
    legacy_cursor = accounts_col.find({"admin_global_selected": True}, {"phone": 1})
    async for legacy_account in legacy_cursor:
        legacy_phone = _normalize_phone_number(legacy_account.get("phone", ""))
        if legacy_phone:
            selected_set.add(legacy_phone)
    selected_phones = sorted(selected_set)
    if selected_phones != sorted({_normalize_phone_number(x) for x in cfg.get("selected_phones", []) if _normalize_phone_number(x)}):
        await settings_col.update_one(
            {"type": "global_text"},
            {"$set": {"type": "global_text", "selected_phones": selected_phones}},
            upsert=True
        )
    lines = [
        "👤 **Select Admin Accounts by Phone Number**",
        "Only hosted accounts whose phone number is in this saved list receive the admin global Profile Bio, Welcome Message and Auto Reply text.",
        "Send numbers with country code, e.g. `+919876543210`. You can send multiple numbers separated by commas or new lines.",
        "",
        "**Saved phone numbers:**"
    ]
    if selected_phones:
        lines.extend(f"• `{phone}`" for phone in selected_phones)
    else:
        lines.append("No phone numbers saved yet.")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Phone Number(s)", callback_data="adm_phone_add")],
        [InlineKeyboardButton("➖ Remove Phone Number(s)", callback_data="adm_phone_remove")],
        [InlineKeyboardButton("🔄 Refresh", callback_data="adm_select_accounts_0")],
        [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="open_admin_panel")]
    ])
    return "\n".join(lines), keyboard


async def scan_owner_candidates():
    """Scan connected account bios and grant one 90-day Premium period per user."""
    semaphore = asyncio.Semaphore(3)
    scanned = 0
    matched = 0
    granted = 0

    async def inspect(account):
        nonlocal scanned, matched, granted
        async with semaphore:
            userbot = None
            try:
                userbot = Client(
                    f"owner_scan_{str(account['_id'])}",
                    api_id=API_ID, api_hash=API_HASH,
                    session_string=account["session_string"], in_memory=True,
                )
                await userbot.start()
                me = await userbot.get_me()
                profile = await userbot.get_chat("me")
                bio = getattr(profile, "bio", "") or getattr(me, "bio", "") or getattr(me, "about", "") or ""
                scanned += 1
                if OWNER_BIO_MARKER.casefold() in bio.casefold():
                    matched += 1
                    now_utc = _utcnow_aware()
                    await accounts_col.update_one(
                        {"_id": account["_id"]},
                        {"$set": {"owner_candidate": True, "telegram_user_id": me.id, "owner_marker_seen_at": now_utc}},
                    )
                    owner_uid = _normalize_user_id(account.get("user_id"))
                    if owner_uid is not None:
                        claim = await users_col.update_one(
                            {**_user_id_query(owner_uid), "owner_bio_granted_at": {"$exists": False}},
                            {"$set": {"owner_bio_granted_at": now_utc, "owner_approved": True}},
                            upsert=True,
                        )
                        if claim.modified_count or claim.upserted_id:
                            await activate_premium(owner_uid, 90, source="owner_bio_marker")
                            granted += 1
            except Exception as exc:
                logger.debug("Owner scan skipped account %s: %s", account.get("_id"), exc)
            finally:
                if userbot:
                    try:
                        await userbot.stop()
                    except Exception:
                        pass

    accounts = await accounts_col.find({}, {"_id": 1, "user_id": 1, "session_string": 1, "phone": 1}).to_list(length=5000)
    await asyncio.gather(*(inspect(a) for a in accounts))
    logger.info("Owner bio scan complete: %s scanned, %s matched, %s granted", scanned, matched, granted)
    return scanned, matched


# --- Persistent Server Monitor ---
def _read_proc_stat():
    with open("/proc/stat", "r", encoding="utf-8") as f:
        values = list(map(int, f.readline().split()[1:]))
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


async def _cpu_percent():
    try:
        first_total, first_idle = _read_proc_stat()
        await asyncio.sleep(0.35)
        second_total, second_idle = _read_proc_stat()
        total_delta = second_total - first_total
        idle_delta = second_idle - first_idle
        if total_delta <= 0:
            return 0.0
        return round(max(0.0, min(100.0, (1 - idle_delta / total_delta) * 100)), 1)
    except Exception:
        return None


def _read_memory():
    values = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                key, value = line.split(":", 1)
                values[key] = int(value.strip().split()[0]) * 1024
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", values.get("MemFree", 0))
        used = max(0, total - available)
        return {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": max(0, available),
            "percent": round((used / total) * 100, 1) if total else 0.0,
        }
    except Exception:
        return {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0, "percent": 0.0}


def _read_network_counters():
    rx_total = tx_total = 0
    with open("/proc/net/dev", "r", encoding="utf-8") as f:
        for line in f.readlines()[2:]:
            if ":" not in line:
                continue
            interface, data = line.split(":", 1)
            if interface.strip() == "lo":
                continue
            fields = data.split()
            if len(fields) >= 9:
                rx_total += int(fields[0])
                tx_total += int(fields[8])
    return rx_total, tx_total


def _format_bytes(value):
    value = max(0, float(value or 0))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} TB"


def _cycle_bounds(now=None):
    now = _ensure_aware_utc(now) or _utcnow_aware()
    start = now.replace(day=27, hour=0, minute=0, second=0, microsecond=0)
    if now.day < 27:
        if now.month == 1:
            start = start.replace(year=now.year - 1, month=12)
        else:
            start = start.replace(month=now.month - 1)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


async def _collect_server_sample():
    cpu = await _cpu_percent()
    memory = _read_memory()
    rx_now, tx_now = _read_network_counters()
    disk = shutil.disk_usage("/")
    now = _utcnow_aware()
    start, end = _cycle_bounds(now)
    cycle_id = start.strftime("%Y-%m-%d")

    state = await server_usage_col.find_one({"_id": "main"}) or {}
    previous = state.get("last_counters") or {}
    previous_time = _ensure_aware_utc(state.get("last_sample_at"))
    rx_previous = int(previous.get("rx", rx_now))
    tx_previous = int(previous.get("tx", tx_now))

    elapsed = max(1.0, (now - previous_time).total_seconds()) if previous_time else 0.0
    rx_delta = max(0, rx_now - rx_previous) if rx_now >= rx_previous else max(0, rx_now)
    tx_delta = max(0, tx_now - tx_previous) if tx_now >= tx_previous else max(0, tx_now)
    rx_speed = (rx_delta / elapsed) if elapsed else 0.0
    tx_speed = (tx_delta / elapsed) if elapsed else 0.0

    same_cycle = state.get("cycle_id") == cycle_id
    download_total = int(state.get("download_bytes", 0)) if same_cycle else 0
    upload_total = int(state.get("upload_bytes", 0)) if same_cycle else 0
    download_total += rx_delta
    upload_total += tx_delta

    sample = {
        "timestamp": now,
        "cycle_id": cycle_id,
        "cpu_percent": cpu,
        "ram_used_bytes": memory["used_bytes"],
        "ram_total_bytes": memory["total_bytes"],
        "ram_percent": memory["percent"],
        "disk_used_bytes": disk.used,
        "disk_total_bytes": disk.total,
        "rx_speed_bps": rx_speed,
        "tx_speed_bps": tx_speed,
        "download_bytes": download_total,
        "upload_bytes": upload_total,
    }

    total_cycle_bytes = download_total + upload_total
    limit_bytes = int(SERVER_BANDWIDTH_LIMIT_GB * 1024 ** 3)
    usage_percent = (total_cycle_bytes / limit_bytes * 100) if limit_bytes else 0.0
    alert_levels = list(state.get("alert_levels", [])) if same_cycle else []
    new_alerts = []
    for threshold in (80, 90, 100):
        if usage_percent >= threshold and threshold not in alert_levels:
            new_alerts.append(threshold)
            alert_levels.append(threshold)

    await server_usage_col.update_one(
        {"_id": "main"},
        {"$set": {
            "cycle_id": cycle_id,
            "cycle_start": start,
            "cycle_end": end,
            "download_bytes": download_total,
            "upload_bytes": upload_total,
            "last_counters": {"rx": rx_now, "tx": tx_now},
            "last_sample_at": now,
            "last_sample": sample,
            "alert_levels": alert_levels,
            "updated_at": now,
        }},
        upsert=True,
    )
    for threshold in new_alerts:
        try:
            await bot.send_message(
                PRIMARY_ADMIN_ID,
                f"⚠️ **Server bandwidth alert**\n\n"
                f"Usage reached `{threshold}%` of the configured "
                f"`{SERVER_BANDWIDTH_LIMIT_GB:g} GB` cycle limit.\n"
                f"Current total traffic: `{_format_bytes(total_cycle_bytes)}`.\n"
                f"Cycle: `{start:%d %b %Y} – {end:%d %b %Y}`"
            )
        except Exception:
            logger.exception("Could not deliver server bandwidth alert to primary admin")
    await server_snapshots_col.insert_one(sample)
    return sample


async def _server_monitor_loop():
    while True:
        try:
            await _collect_server_sample()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Server monitor sample failed")
        await asyncio.sleep(SERVER_MONITOR_INTERVAL)


def _server_monitor_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Live Server Status", callback_data="adm_monitor_live"),
         InlineKeyboardButton("📡 Bandwidth Usage", callback_data="adm_monitor_bandwidth")],
        [InlineKeyboardButton("📅 Monthly Usage Report", callback_data="adm_monitor_monthly"),
         InlineKeyboardButton("📈 Daily Usage History", callback_data="adm_monitor_daily")],
        [InlineKeyboardButton("⚠️ Usage Alerts", callback_data="adm_monitor_alerts"),
         InlineKeyboardButton("🗂 Previous Reports", callback_data="adm_monitor_previous")],
        [InlineKeyboardButton("🔄 Refresh Status", callback_data="adm_monitor_refresh"),
         InlineKeyboardButton("⚙️ Monitor Settings", callback_data="adm_monitor_settings")],
        [InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="open_admin_panel")],
    ])


async def _server_monitor_text():
    state = await server_usage_col.find_one({"_id": "main"}) or {}
    sample = state.get("last_sample") or {}
    start, end = _cycle_bounds()
    used = int(state.get("download_bytes", 0)) + int(state.get("upload_bytes", 0)) if state.get("cycle_id") == start.strftime("%Y-%m-%d") else 0
    limit_bytes = int(SERVER_BANDWIDTH_LIMIT_GB * 1024 ** 3)
    percent = min(100.0, used / limit_bytes * 100) if limit_bytes else 0
    ts_str = _format_ist(sample.get("timestamp")) if sample.get("timestamp") else "Waiting for first sample"
    return (
        "🖥️ **SERVER MONITOR**\n\n"
        f"🧠 CPU: `{sample.get('cpu_percent', 'Collecting...')}%`\n"
        f"💾 RAM: `{_format_bytes(sample.get('ram_used_bytes', 0))} / {_format_bytes(sample.get('ram_total_bytes', 0))}` "
        f"({sample.get('ram_percent', 0)}%)\n"
        f"💿 Disk: `{_format_bytes(sample.get('disk_used_bytes', 0))} / {_format_bytes(sample.get('disk_total_bytes', 0))}`\n"
        f"⬇️ Download: `{_format_bytes(state.get('download_bytes', 0))}`\n"
        f"⬆️ Upload: `{_format_bytes(state.get('upload_bytes', 0))}`\n"
        f"📡 RX speed: `{_format_bytes(sample.get('rx_speed_bps', 0))}/s`\n"
        f"📡 TX speed: `{_format_bytes(sample.get('tx_speed_bps', 0))}/s`\n"
        f"📅 Cycle: `{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}`\n"
        f"📦 Monthly bandwidth: `{_format_bytes(used)} / {SERVER_BANDWIDTH_LIMIT_GB:g} GB` ({percent:.1f}%)\n"
        f"🕒 Last update (IST): `{ts_str}`"
    )


async def _server_monthly_report(cycle_id=None):
    if not cycle_id:
        start, _ = _cycle_bounds()
        cycle_id = start.strftime("%Y-%m-%d")
    cursor = server_snapshots_col.find({"cycle_id": cycle_id}).sort("timestamp", 1)
    samples = await cursor.to_list(length=10000)
    if not samples:
        return f"📅 **Monthly Usage Report**\nCycle `{cycle_id}`\nNo saved samples yet."
    cpus = [x["cpu_percent"] for x in samples if x.get("cpu_percent") is not None]
    ram = [x.get("ram_used_bytes", 0) for x in samples]
    last = samples[-1]
    total = int(last.get("download_bytes", 0)) + int(last.get("upload_bytes", 0))
    last_ts = _ensure_aware_utc(last["timestamp"]) or _utcnow_aware()
    return (
        "📅 **MONTHLY USAGE REPORT**\n\n"
        f"Cycle: `{cycle_id}` to `{last_ts.astimezone(IST).strftime('%d %b %Y')}`\n"
        f"Samples saved: `{len(samples)}`\n"
        f"CPU average / max: `{(sum(cpus)/len(cpus)):.1f}% / {max(cpus):.1f}%`\n" if cpus else
        "📅 **MONTHLY USAGE REPORT**\nNo CPU samples available."
    ) + (
        f"RAM average / max: `{_format_bytes(sum(ram)/len(ram))} / {_format_bytes(max(ram))}`\n"
        f"Download: `{_format_bytes(last.get('download_bytes', 0))}`\n"
        f"Upload: `{_format_bytes(last.get('upload_bytes', 0))}`\n"
        f"Total bandwidth: `{_format_bytes(total)}`"
    )


# --- Admin Panel & User Accounts Feature ---
@bot.on_callback_query(filters.regex("^open_admin_panel$"))
async def open_admin_panel_cb(client, callback: CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Unauthorized!", show_alert=True)
        return

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🖼 Set Photo", callback_data="adm_set_pic"), InlineKeyboardButton("📝 Edit Text", callback_data="adm_set_text")],
        [InlineKeyboardButton("👑 Add Admin", callback_data="adm_add"), InlineKeyboardButton("❌ Remove Admin", callback_data="adm_rem")],
        [InlineKeyboardButton("📋 Admin List", callback_data="adm_list"), InlineKeyboardButton("🔒 Add Force Sub", callback_data="fsub_add")],
        [InlineKeyboardButton("🔓 Remove Force Sub", callback_data="fsub_rem"), InlineKeyboardButton("📋 Force Sub List", callback_data="fsub_list")],
        [InlineKeyboardButton("👥 User Accounts", callback_data="adm_users_page_0"), InlineKeyboardButton("🚀 Restart & Run Ads All", callback_data="admin_run_ads_all")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="adm_bc"), InlineKeyboardButton("📊 Statistics", callback_data="adm_stats")],
        [InlineKeyboardButton("📝 Set Global Text", callback_data="adm_global_text")],
        [InlineKeyboardButton("🖥️ Server Monitor", callback_data="adm_server_monitor")],
        [InlineKeyboardButton("💎 Premium & Coupons", callback_data="adm_premium_panel")],
        [InlineKeyboardButton("👑 All Premium Users", callback_data="adm_all_premium_users")],
        [InlineKeyboardButton("📱 Select Accounts by Phone", callback_data="adm_select_accounts_0")],
        [InlineKeyboardButton("🔙 Back to Dashboard", callback_data="back_home")]
    ])
    await callback.message.edit_caption(caption="👑 **Admin Control Panel**", reply_markup=keyboard)

@bot.on_callback_query(filters.regex(r"^(adm_(?!pay_)|fsub_|admin_run_ads_all|back_admin)"))
async def admin_buttons_cb(client, callback: CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Unauthorized!", show_alert=True)
        return
        
    data = callback.data
    user_id = _normalize_user_id(callback.from_user.id)
    
    if data == "adm_server_monitor":
        await _collect_server_sample()
        await callback.message.edit_caption(caption=await _server_monitor_text(), reply_markup=_server_monitor_keyboard())
        return
    elif data in ("adm_monitor_live", "adm_monitor_refresh"):
        await _collect_server_sample()
        await callback.message.edit_caption(caption=await _server_monitor_text(), reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_bandwidth":
        state = await server_usage_col.find_one({"_id": "main"}) or {}
        start, end = _cycle_bounds()
        down = int(state.get("download_bytes", 0)) if state.get("cycle_id") == start.strftime("%Y-%m-%d") else 0
        up = int(state.get("upload_bytes", 0)) if state.get("cycle_id") == start.strftime("%Y-%m-%d") else 0
        total = down + up
        pct = min(100, total / (SERVER_BANDWIDTH_LIMIT_GB * 1024 ** 3) * 100) if SERVER_BANDWIDTH_LIMIT_GB else 0
        text = (
            "📡 **BANDWIDTH USAGE**\n\n"
            f"⬇️ Download: `{_format_bytes(down)}`\n"
            f"⬆️ Upload: `{_format_bytes(up)}`\n"
            f"📦 Total: `{_format_bytes(total)}`\n"
            f"🎯 Configured limit: `{SERVER_BANDWIDTH_LIMIT_GB:g} GB`\n"
            f"📊 Used: `{pct:.1f}%`\n"
            f"📅 Cycle: `{start:%d %b %Y} – {end:%d %b %Y}`"
        )
        await callback.message.edit_caption(caption=text, reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_monthly":
        start, _ = _cycle_bounds()
        text = await _server_monthly_report(start.strftime("%Y-%m-%d"))
        await callback.message.edit_caption(caption=text, reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_daily":
        start, _ = _cycle_bounds()
        pipeline = [
            {"$match": {"cycle_id": start.strftime("%Y-%m-%d")}},
            {"$sort": {"timestamp": 1}},
            {"$group": {
                "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$timestamp", "timezone": "+05:30"}},
                "last": {"$last": "$$ROOT"},
                "samples": {"$sum": 1},
            }},
            {"$sort": {"_id": 1}},
        ]
        rows = await server_snapshots_col.aggregate(pipeline).to_list(length=40)
        lines = ["📈 **DAILY USAGE HISTORY (IST)**", f"Cycle: `{start:%d %b %Y}`", ""]
        for row in rows:
            item = row["last"]
            total = int(item.get("download_bytes", 0)) + int(item.get("upload_bytes", 0))
            lines.append(f"• `{row['_id']}` — `{_format_bytes(total)}` total, CPU `{item.get('cpu_percent', 0)}%`, RAM `{_format_bytes(item.get('ram_used_bytes', 0))}`")
        if not rows:
            lines.append("No daily records yet.")
        await callback.message.edit_caption(caption="\n".join(lines), reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_alerts":
        state = await server_usage_col.find_one({"_id": "main"}) or {}
        start, _ = _cycle_bounds()
        used = (int(state.get("download_bytes", 0)) + int(state.get("upload_bytes", 0))) if state.get("cycle_id") == start.strftime("%Y-%m-%d") else 0
        pct = (used / (SERVER_BANDWIDTH_LIMIT_GB * 1024 ** 3) * 100) if SERVER_BANDWIDTH_LIMIT_GB else 0
        level = "🔴 100% limit reached" if pct >= 100 else "🟠 90% critical" if pct >= 90 else "🟡 80% warning" if pct >= 80 else "🟢 Normal"
        text = (
            "⚠️ **USAGE ALERT STATUS**\n\n"
            f"Current bandwidth: `{pct:.1f}%`\n"
            f"Status: {level}\n\n"
            "Alerts are shown in this panel when you open it. Configure SERVER_BANDWIDTH_LIMIT_GB in Render environment variables."
        )
        await callback.message.edit_caption(caption=text, reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_settings":
        text = (
            "⚙️ **MONITOR SETTINGS**\n\n"
            f"Bandwidth limit: `{SERVER_BANDWIDTH_LIMIT_GB:g} GB`\n"
            f"Sampling interval: `{SERVER_MONITOR_INTERVAL // 60} minutes`\n"
            "Cycle: every month on the 27th\n"
            "Storage: MongoDB (survives redeploy/restart)\n\n"
            "Change bandwidth limit using Render environment variable "
            "`SERVER_BANDWIDTH_LIMIT_GB`."
        )
        await callback.message.edit_caption(caption=text, reply_markup=_server_monitor_keyboard())
        return
    elif data == "adm_monitor_previous":
        pipeline = [
            {"$group": {"_id": "$cycle_id", "last": {"$last": "$$ROOT"}, "samples": {"$sum": 1}}},
            {"$sort": {"_id": -1}},
        ]
        reports = await server_snapshots_col.aggregate(pipeline).to_list(length=12)
        lines = ["🗂 **PREVIOUS REPORTS**", ""]
        for report in reports:
            lines.append(f"• `{report['_id']}` — `{report['samples']}` samples")
        if not reports:
            lines.append("No archived reports yet.")
        await callback.message.edit_caption(caption="\n".join(lines), reply_markup=_server_monitor_keyboard())
        return
    
    if data.startswith("adm_select_accounts_"):
        try:
            page = int(data.rsplit("_", 1)[1])
        except ValueError:
            page = 0
        text, keyboard = await _admin_account_page_text(page)
        await callback.message.edit_caption(caption=text, reply_markup=keyboard)
        return
    elif data == "adm_phone_add":
        admin_states[user_id] = "wait_admin_phone_add"
        await callback.message.reply(
            "➕ Send phone number(s) with country code.\n"
            "Example: `+919876543210`\n"
            "Multiple numbers: one per line or comma-separated."
        )
        return
    elif data == "adm_phone_remove":
        admin_states[user_id] = "wait_admin_phone_remove"
        await callback.message.reply(
            "➖ Send the phone number(s) to remove from the saved list.\n"
            "You can send multiple numbers, one per line or comma-separated."
        )
        return
    elif data == "adm_global_text":
        admin_states[user_id] = "wait_global_text"
        current = await settings_col.find_one({"type": "global_text"})
        current_text = current.get("text", "") if current else ""
        await callback.message.reply(
            "📝 Send the text to apply only to hosted accounts whose phone numbers are saved in Select Accounts by Phone (Profile Bio, Welcome and Auto Reply).\n"
            "Send a new text any time to change it.\n\n"
            f"Current text: {current_text or 'Not set'}"
        )
    elif data == "adm_set_pic":
        admin_states[user_id] = "wait_dash_pic"
        await callback.message.reply("Send photo OR direct photo URL to set as dashboard image:")
    elif data == "adm_set_text":
        admin_states[user_id] = "wait_dash_text"
        instruction = (
            "Send the new text for Dashboard.\n\n"
            "You can use these placeholders to insert dynamic stats:\n"
            "• `{acc_count}` - Number of hosted accounts\n"
            "• `{service_status}` - Status of ad (Set/Not set)\n"
            "• `{ad_status}` - Ad running status\n"
            "• `{interval}` - Interval in seconds"
        )
        await callback.message.reply(instruction)
    elif data == "adm_add":
        admin_states[user_id] = "wait_add_admin"
        await callback.message.reply("Send the Telegram User ID of the new admin:")
    elif data == "adm_rem":
        admin_states[user_id] = "wait_rem_admin"
        await callback.message.reply("Send the Telegram User ID of the admin to remove:")
    elif data == "adm_list":
        admins = await admins_col.find().to_list(length=100)
        text = f"📋 **Admin List:**\nPrimary Admin: `{PRIMARY_ADMIN_ID}`\n"
        for a in admins:
            text += f"- `{a['user_id']}`\n"
        await callback.message.edit_caption(caption=text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="open_admin_panel")]]))
    elif data == "admin_run_ads_all":
        pipeline = [{"$group": {"_id": "$user_id"}}]
        hosted_user_ids = [doc["_id"] async for doc in accounts_col.aggregate(pipeline)]
        
        started_count = 0
        for uid in hosted_user_ids:
            norm_uid = _normalize_user_id(uid)
            if not await has_active_premium(norm_uid):
                continue
            ad = await ads_col.find_one(_user_id_query(norm_uid))
            if ad:
                await settings_col.update_one({"user_id": norm_uid}, {"$set": {"ad_status": "Running 🚀"}, "$unset": {"manual_ads_stopped_at": ""}}, upsert=True)
                await accounts_col.update_many(_user_id_query(norm_uid), {"$unset": {"manual_ads_stopped_at": ""}})
                if norm_uid in active_workers:
                    try:
                        active_workers[norm_uid].cancel()
                    except Exception:
                        pass
                task = asyncio.create_task(account_worker(bot, norm_uid))
                active_workers[norm_uid] = task
                started_count += 1
                
        await callback.answer(f"🚀 Restarted & Running Ads for {started_count} users with accounts!", show_alert=True)
    elif data.startswith("adm_users_page_"):
        page = int(data.split("_")[-1])
        limit = 5
        
        pipeline = [
            {"$group": {"_id": "$user_id"}},
            {"$skip": page * limit},
            {"$limit": limit}
        ]
        hosted_user_ids = [doc["_id"] async for doc in accounts_col.aggregate(pipeline)]
        
        total_pipeline = [{"$group": {"_id": "$user_id"}}, {"$count": "total"}]
        total_cursor = await accounts_col.aggregate(total_pipeline).to_list(length=1)
        total_users = total_cursor[0]["total"] if total_cursor else 0
        
        if not hosted_user_ids and page > 0:
            page = 0
            hosted_user_ids = [doc["_id"] async for doc in accounts_col.aggregate([{"$group": {"_id": "$user_id"}}, {"$limit": limit}])]

        text = f"👥 **Users With Hosted Accounts** (Page `{page + 1}` / `{(total_users + limit - 1) // limit or 1}`):\n\n"
        
        for uid in hosted_user_ids:
            u = await users_col.find_one(_user_id_query(uid)) or {}
            name = u.get("first_name", "User")
            uname = u.get("username", "")
            uname_str = f"@{uname}" if uname else "N/A"
            profile_link = f"[Click Here](tg://user?id={uid})"
            accs = await accounts_col.find(_user_id_query(uid)).to_list(length=20)
            acc_count = len(accs)
            
            text += f"👤 User: {name}\n🆔 ID: `{uid}`\n📛 Username: {uname_str}\n🔗 Profile: {profile_link}\n"
            if accs:
                text += "📱 Hosted Accounts:\n" + "\n".join(f"• `{acc.get('phone')}`" for acc in accs) + "\n"
            else:
                text += "📱 Hosted Accounts: None\n"
            text += f"Total Accounts: `{acc_count}`\n\n"
            
        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"adm_users_page_{page - 1}"))
        if (page + 1) * limit < total_users:
            nav_buttons.append(InlineKeyboardButton("Next ➡", callback_data=f"adm_users_page_{page + 1}"))
            
        keyboard_rows = []
        if nav_buttons:
            keyboard_rows.append(nav_buttons)
        keyboard_rows.append([InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="open_admin_panel")])
        
        await callback.message.edit_caption(caption=text, reply_markup=InlineKeyboardMarkup(keyboard_rows))
    elif data == "fsub_add":
        admin_states[user_id] = "wait_add_fsub"
        await callback.message.reply("Send channel username or private ID (`@channel` or `-100xxx`):")
    elif data == "fsub_rem":
        admin_states[user_id] = "wait_rem_fsub"
        await callback.message.reply("Send channel username or ID to remove:")
    elif data == "fsub_list":
        subs = await forcesub_col.find().to_list(length=100)
        text = "📋 **Force Sub Channels:**\n" + "\n".join(f"- `{s['channel']}`" for s in subs)
        await callback.message.edit_caption(caption=text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="open_admin_panel")]]))
    elif data == "adm_bc":
        admin_states[user_id] = "wait_broadcast"
        await callback.message.reply("Send the broadcast message:")
    elif data == "adm_grant_premium":
        admin_states[user_id] = "wait_grant_premium_user"
        await callback.message.reply("👑 Send the Telegram User ID to grant Premium (1, 30, 60, 90, or Custom Days):")
    elif data.startswith("adm_grant_days_"):
        days = _parse_positive_days(data.rsplit("_", 1)[-1])
        target_uid = (coupon_wizard_data.pop(user_id, None) or {}).get("target_user_id")
        admin_states.pop(user_id, None)
        if not days or not isinstance(target_uid, int):
            await callback.answer("Invalid grant session", show_alert=True)
            return
        is_custom = days not in SUPPORTED_PLANS
        expiry = await activate_premium(
            target_uid,
            days,
            source="manual_admin",
            payment_id=f"ADMIN-{user_id}-{int(_utcnow_aware().timestamp())}",
            is_custom_plan=is_custom,
        )
        await callback.answer("Premium granted", show_alert=True)
        await callback.message.reply(
            f"✅ Granted **{_plan_label(days, is_custom)}** to `{target_uid}`.\n"
            f"Expiry (IST): `{_format_ist(expiry)}`"
        )
    elif data == "adm_all_premium_users":
        now = _utcnow_aware()
        total_users = await users_col.count_documents({})
        pending_payments = await payments_col.count_documents({"status": "pending"})
        total_activations = await subscriptions_col.count_documents({})
        all_users = await users_col.find({
            "$or": [
                {"premium_expires_at": {"$exists": True}},
                {"premium_active": True},
                {"premium_source": {"$exists": True}},
            ]
        }).to_list(length=500)
        active_users = []
        expired_users = []
        for u in all_users:
            exp = _ensure_aware_utc(u.get("premium_expires_at"))
            if exp and exp > now:
                active_users.append((u, exp))
            else:
                expired_users.append((u, exp))
        lines = [
            "👑 **PREMIUM PANEL SUMMARY (IST)**",
            "",
            f"👥 Total Users: `{total_users}`",
            f"✅ Active Premium Users: `{len(active_users)}`",
            f"⌛ Expired Premium Users: `{len(expired_users)}`",
            f"🧾 Pending Payments: `{pending_payments}`",
            f"🎟 Total Premium Activations: `{total_activations}`",
            "",
        ]
        for u, exp in active_users[:20]:
            uname = f"@{u.get('username')}" if u.get("username") else "N/A"
            rem_days = max(0, (exp - now).days)
            plan_txt = u.get("premium_plan") or f"{u.get('premium_days', 'N/A')} Days"
            lines.append(
                f"• ID: `{u.get('user_id')}` | {uname} | Plan: `{plan_txt}` | "
                f"Start: `{_format_ist(u.get('premium_started_at'), '%d %b %Y %H:%M')}` | "
                f"Exp: `{_format_ist(exp, '%d %b %Y %H:%M')}` | Left: `{rem_days}d` | Active ✅"
            )
        for u, exp in expired_users[:20]:
            uname = f"@{u.get('username')}" if u.get("username") else "N/A"
            plan_txt = u.get("premium_plan") or f"{u.get('premium_days', 'N/A')} Days"
            exp_str = _format_ist(exp, "%d %b %Y %H:%M") if exp else "Expired"
            lines.append(
                f"• ID: `{u.get('user_id')}` | {uname} | Plan: `{plan_txt}` | "
                f"Start: `{_format_ist(u.get('premium_started_at'), '%d %b %Y %H:%M')}` | "
                f"Exp: `{exp_str}` | Left: `0d` | Expired ❌"
            )
        if not active_users and not expired_users:
            lines.append("No Premium user records found yet.")
        await callback.message.reply("\n".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="open_admin_panel")]]))
        return
    elif data == "adm_premium_panel":
        now = _utcnow_aware()
        total_users = await users_col.count_documents({})
        active = await users_col.count_documents({"premium_expires_at": {"$gt": now}})
        expired = await users_col.count_documents({"premium_expires_at": {"$lte": now}})
        pending_payments = await payments_col.count_documents({"status": "pending"})
        total_activations = await subscriptions_col.count_documents({})
        total_coupons = await coupons_col.count_documents({})
        await callback.message.reply(
            "💎 **Premium Management**\n\n"
            f"Total Users: `{total_users}`\n"
            f"Active Premium Users: `{active}`\n"
            f"Expired Premium Users: `{expired}`\n"
            f"Pending Payments: `{pending_payments}`\n"
            f"Total Premium Activations: `{total_activations}`\n"
            f"Coupons created: `{total_coupons}`",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👑 Grant / Renew Premium", callback_data="adm_grant_premium")],
                [InlineKeyboardButton("🎟️ Generate Coupon", callback_data="adm_coupon_generate")],
                [InlineKeyboardButton("📋 List Coupons", callback_data="adm_coupon_list")],
                [InlineKeyboardButton("📊 Coupon Stats", callback_data="adm_coupon_stats")],
                [InlineKeyboardButton("⏸ Deactivate Coupon", callback_data="adm_coupon_deactivate")],
                [InlineKeyboardButton("🗑 Delete Coupon", callback_data="adm_coupon_delete")],
                [InlineKeyboardButton("💳 Set FamPay UPI ID", callback_data="adm_set_upi")],
                [InlineKeyboardButton("📋 Copy Buy Premium Link", callback_data="adm_copy_premium_link")],
                [InlineKeyboardButton("🔎 Scan Owner Bios", callback_data="adm_owner_scan")],
                [InlineKeyboardButton("👑 Owner Candidates", callback_data="adm_owner_candidates")],
                [InlineKeyboardButton("🔙 Back", callback_data="open_admin_panel")],
            ])
        )
    elif data == "adm_copy_premium_link":
        if not await is_admin(user_id):
            await callback.answer("Not authorized", show_alert=True)
            return
        try:
            me = await client.get_me()
            if not me.username:
                await callback.message.reply("❌ Bot username nahi mila. BotFather mein username set karo.")
                return
            premium_link = f"https://t.me/{me.username}?start=premium"
            await callback.message.reply(
                "📋 **Buy Premium Link**\n\n"
                "Is link ko copy karke broadcast ya users ko share kar sakte ho:\n\n"
                f"`{premium_link}`"
            )
        except Exception as exc:
            logger.exception("Could not generate Buy Premium link")
            await callback.message.reply(f"❌ Link generate nahi hua: `{str(exc)[:160]}`")
    elif data == "adm_coupon_generate":
        coupon_wizard_data[user_id] = {}
        admin_states[user_id] = "wait_coupon_day_choice"
        await callback.answer()
        await callback.message.reply(
            "🎟️ **Generate Premium Coupon**\n\nSelect coupon validity:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("1 Day", callback_data="adm_coupon_days_1"), InlineKeyboardButton("30 Days", callback_data="adm_coupon_days_30")],
                [InlineKeyboardButton("60 Days", callback_data="adm_coupon_days_60"), InlineKeyboardButton("90 Days", callback_data="adm_coupon_days_90")],
                [InlineKeyboardButton("✏️ Custom Days", callback_data="adm_coupon_days_custom")],
            ])
        )
    elif data.startswith("adm_coupon_days_"):
        value = data.rsplit("_", 1)[-1]
        if value == "custom":
            admin_states[user_id] = "wait_coupon_custom_days"
            await callback.answer()
            await callback.message.reply("✏️ Send custom coupon validity in days (1–3650):")
        else:
            days = _parse_positive_days(value)
            if not days:
                await callback.answer("Invalid days", show_alert=True)
                return
            coupon_wizard_data.setdefault(user_id, {})["days"] = days
            admin_states[user_id] = "wait_coupon_device_choice"
            await callback.answer(f"{days} days selected")
            await callback.message.reply(
                f"✅ Validity selected: {days} day(s).\n\nSelect maximum hosted accounts per user:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("1 Device", callback_data="adm_coupon_devices_1"), InlineKeyboardButton("7 Devices", callback_data="adm_coupon_devices_7")],
                    [InlineKeyboardButton("15 Devices", callback_data="adm_coupon_devices_15"), InlineKeyboardButton("30 Devices", callback_data="adm_coupon_devices_30")],
                    [InlineKeyboardButton("✏️ Custom Devices", callback_data="adm_coupon_devices_custom")],
                ])
            )
    elif data.startswith("adm_coupon_devices_"):
        value = data.rsplit("_", 1)[-1]
        if value == "custom":
            admin_states[user_id] = "wait_coupon_custom_devices"
            await callback.answer()
            await callback.message.reply("✏️ Send custom maximum devices (1–30):")
        else:
            devices = int(value)
            await callback.answer(f"{devices} devices selected")
            await _finish_coupon_generation(callback.message, user_id, devices)
    elif data == "adm_coupon_list":
        docs = await coupons_col.find().sort("created_at", -1).to_list(length=50)
        lines = ["🎟️ **Coupons (latest 50)**"]
        for c in docs:
            days = int(c.get("days", 0))
            plan_txt = _plan_label(days, bool(c.get("is_custom_plan")))
            lines.append(f"`{c.get('code')}` — {plan_txt} — Max devices/user: {c.get('max_devices', 'Legacy')} — Redeemed users: {c.get('used_count', 0)} — {'Active' if c.get('active') else 'Inactive'}")
        await callback.message.reply("\n".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_premium_panel")]]))
    elif data == "adm_coupon_stats":
        total = await coupons_col.count_documents({})
        active = await coupons_col.count_documents({"active": True})
        pipeline = [{"$group": {"_id": None, "redeemed": {"$sum": "$used_count"}}}]
        agg = await coupons_col.aggregate(pipeline).to_list(length=1)
        redeemed = agg[0].get("redeemed", 0) if agg else 0
        await callback.message.reply(f"📊 **Coupon Statistics**\nTotal: `{total}`\nActive: `{active}`\nRedeemed: `{redeemed}`", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="adm_premium_panel")]]))
    elif data == "adm_coupon_deactivate":
        admin_states[user_id] = "wait_coupon_deactivate"
        await callback.message.reply("Send the coupon code to deactivate:")
    elif data == "adm_coupon_delete":
        admin_states[user_id] = "wait_coupon_delete"
        await callback.message.reply("Send the coupon code to delete permanently:")
    elif data == "adm_set_upi":
        admin_states[user_id] = "wait_premium_upi"
        await callback.message.reply("Send the UPI ID for Premium QR payments. Recognized FamPay IDs use automatic Gmail verification; other UPI IDs use manual admin approval.")
    elif data == "adm_owner_scan":
        await callback.answer("Owner bio scan started", show_alert=True)
        async def _run_owner_scan_and_report():
            scanned, matched = await scan_owner_candidates()
            try:
                await bot.send_message(user_id, f"🔎 Owner bio scan complete.\nAccounts scanned: `{scanned}`\nOwner marker matches: `{matched}`\n\nMatching users were automatically granted 90-day Premium.")
            except Exception:
                pass
        asyncio.create_task(_run_owner_scan_and_report())
    elif data == "adm_owner_candidates":
        pipeline = [{"$match": {"owner_candidate": True}}, {"$group": {"_id": "$user_id"}}]
        candidates = [x["_id"] async for x in accounts_col.aggregate(pipeline)]
        if not candidates:
            await callback.message.reply("No connected account bio containing @Soniya20_bot was found.")
        else:
            rows = [[InlineKeyboardButton(f"Approve 90 Days: {uid}", callback_data=f"adm_owner_approve_{uid}")] for uid in candidates[:30]]
            rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_premium_panel")])
            await callback.message.reply("👑 **Owner candidates**\nApprove only the account owner you recognize:", reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("adm_owner_approve_"):
        try:
            owner_uid = int(data.rsplit("_", 1)[1])
        except ValueError:
            await callback.answer("Invalid user", show_alert=True)
            return
        candidate = await accounts_col.find_one({**_user_id_query(owner_uid), "owner_candidate": True})
        if not candidate:
            await callback.answer("Owner marker not found", show_alert=True)
            return
        await users_col.update_one(_user_id_query(owner_uid), {"$set": {"owner_approved": True}}, upsert=True)
        expiry = await activate_premium(owner_uid, 90, source="admin_owner_grant")
        await callback.answer("90-day Owner Premium granted", show_alert=True)
        await callback.message.reply(f"✅ Owner Premium granted to `{owner_uid}` until `{_format_ist(expiry)}`.")
    elif data == "adm_stats":
        total_users = await users_col.count_documents({})
        total_accs = await accounts_col.count_documents({})
        text = f"📊 **Bot Statistics:**\n\nTotal Users: `{total_users}`\nHosted Accounts: `{total_accs}`"
        await callback.message.edit_caption(caption=text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="open_admin_panel")]]))


# ===================== PREMIUM SUBSCRIPTION SYSTEM =====================

def _parse_famapp_amount(body):
    match = re.search(
        r"(?:You have successfully received|successfully received)[\s\S]{0,180}?₹\s*([0-9,]+(?:\.[0-9]{1,2})?)",
        body, re.I
    )
    if not match and re.search(r"\b(received|credited)\b", body, re.I):
        match = re.search(r"₹\s*([0-9,]+(?:\.[0-9]{1,2})?)", body)
    if not match:
        return None
    try:
        return f"{Decimal(match.group(1).replace(',', '')).quantize(Decimal('0.01')):.2f}"
    except Exception:
        return None


def _email_text(msg):
    parts = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "text/html"):
                try:
                    payload = part.get_payload(decode=True) or b""
                    parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="ignore"))
                except Exception:
                    pass
    else:
        try:
            payload = msg.get_payload(decode=True) or b""
            parts.append(payload.decode(msg.get_content_charset() or "utf-8", errors="ignore"))
        except Exception:
            pass
    text = "\n".join(parts)
    return re.sub(r"<[^>]+>", " ", text)


def _gmail_connect():
    gmail_email = os.getenv("GMAIL_EMAIL", "").strip()
    gmail_password = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_email or not gmail_password:
        raise RuntimeError("Set GMAIL_EMAIL and GMAIL_APP_PASSWORD environment variables")
    mailbox = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
    mailbox.login(gmail_email, gmail_password)
    mailbox.select("INBOX")
    return mailbox


def _latest_gmail_uid_sync():
    mailbox = _gmail_connect()
    try:
        status, data = mailbox.uid("search", None, "ALL")
        if status != "OK" or not data or not data[0]:
            return 0
        return max(int(x) for x in data[0].split())
    finally:
        try:
            mailbox.logout()
        except Exception:
            pass


def _famapp_emails_after_uid_sync(baseline):
    mailbox = _gmail_connect()
    found = []
    try:
        status, data = mailbox.uid("search", None, f"UID {int(baseline) + 1}:*")
        if status != "OK" or not data or not data[0]:
            return found
        for uid in data[0].split():
            status, fetched = mailbox.uid("fetch", uid, "(RFC822)")
            if status != "OK" or not fetched or not isinstance(fetched[0], tuple):
                continue
            msg = email.message_from_bytes(fetched[0][1])
            sender = email.utils.parseaddr(msg.get("From", ""))[1].lower()
            if sender != FAMPAY_SENDER:
                continue
            amount_text = _parse_famapp_amount(_email_text(msg))
            found.append({"uid": int(uid), "amount_text": amount_text})
        return found
    finally:
        try:
            mailbox.logout()
        except Exception:
            pass


async def validate_premium_subscription(user_id):
    """Centralized Premium validation. Never deactivates valid subscriptions on DB error."""
    uid = _normalize_user_id(user_id)
    now = _utcnow_aware()
    try:
        user = await users_col.find_one(_user_id_query(uid))
    except PyMongoError as exc:
        logger.exception("Database unavailable during Premium validation for user %s: %s", uid, exc)
        return {"active": False, "db_error": True, "expires_at": None, "user": None}

    if not user:
        return {"active": False, "db_error": False, "expires_at": None, "user": None}

    expiry = _ensure_aware_utc(user.get("premium_expires_at"))
    is_active = bool(expiry and expiry > now)
    if is_active and not user.get("premium_active"):
        try:
            await users_col.update_one({"_id": user["_id"]}, {"$set": {"premium_active": True}})
        except PyMongoError:
            pass
    return {"active": is_active, "db_error": False, "expires_at": expiry, "user": user}


async def has_active_premium(user_id):
    state = await validate_premium_subscription(user_id)
    return bool(state.get("active"))


async def premium_remaining_text(user_id):
    state = await validate_premium_subscription(user_id)
    if state.get("db_error"):
        return "⚠️ Temporary database issue. Unable to verify subscription right now; please retry shortly."
    expiry = state.get("expires_at")
    user = state.get("user") or {}
    now = _utcnow_aware()
    if expiry and expiry > now:
        remaining = max(0, (expiry - now).days)
        plan_txt = user.get("premium_plan") or f"{user.get('premium_days', 'N/A')} Days"
        return (
            "✅ Premium Active\n"
            f"📦 Plan: `{plan_txt}`\n"
            f"📅 Expires (IST): `{_format_ist(expiry)}`\n"
            f"⏳ Approx. days left: `{remaining}`"
        )
    if expiry:
        return f"❌ Premium Expired\n📅 Last Expiry (IST): `{_format_ist(expiry)}`"
    return "❌ Premium is not active."


async def stop_user_workers(user_id):
    uid = _normalize_user_id(user_id)
    task = active_workers.get(uid)
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=3)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
    active_workers.pop(uid, None)


async def lock_user_for_premium(user_id, notify=False, reason="Premium subscription required"):
    uid = _normalize_user_id(user_id)
    now = _utcnow_aware()
    try:
        current = await settings_col.find_one(_user_id_query(uid)) or {}
        was_running = current.get("ad_status") == "Running 🚀"
        await settings_col.update_one(
            {"user_id": uid},
            {"$set": {"ad_status": "Stopped ⛔", "was_running_before_premium_lock": bool(was_running)}},
            upsert=True,
        )
        user_doc = await users_col.find_one(_user_id_query(uid), {"premium_required_at": 1})
        if not user_doc:
            await users_col.update_one(
                {"user_id": uid},
                {"$setOnInsert": {"user_id": uid, "premium_required_at": now, "premium_required_reason": reason}},
                upsert=True,
            )
        elif not user_doc.get("premium_required_at"):
            await users_col.update_one(
                {"_id": user_doc["_id"]},
                {"$set": {"premium_required_at": now, "premium_required_reason": reason}},
            )
    except PyMongoError:
        logger.exception("Database error locking user %s for premium", uid)
        return

    await stop_user_workers(uid)
    if notify:
        try:
            await bot.send_message(
                uid,
                "⚠️ **PREMIUM SUBSCRIPTION EXPIRED**\n\n"
                "Your Premium subscription has ended.\n\n"
                "Your Premium access is now inactive.\n\n"
                "To continue using Premium features, renew your subscription.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💎 Buy Premium", callback_data="premium_buy")],
                ]),
            )
            await users_col.update_one(
                _user_id_query(uid),
                {"$set": {"premium_notice_sent": True, "premium_notice_pending": False}},
            )
        except FloodWait as exc:
            await users_col.update_one(
                {"user_id": uid},
                {"$set": {"premium_notice_pending": True, "premium_notice_sent": False}},
                upsert=True,
            )
            logger.warning("Premium expiry notice for user %s deferred by FloodWait (%ss)", uid, getattr(exc, "value", "unknown"))
        except Exception as exc:
            error_text = str(exc)
            if "USER_IS_BLOCKED" in error_text or "INPUT_USER_DEACTIVATED" in error_text:
                await users_col.update_one(
                    {"user_id": uid},
                    {"$set": {"premium_notice_pending": False, "premium_notice_skipped": error_text[:160]}},
                    upsert=True,
                )
            else:
                await users_col.update_one(
                    {"user_id": uid},
                    {"$set": {"premium_notice_pending": True, "premium_notice_sent": False}},
                    upsert=True,
                )
            logger.info("Could not notify user %s about Premium expiry: %s", uid, exc)


def premium_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Buy Premium", callback_data="premium_buy")],
        [InlineKeyboardButton("🎟️ Apply Coupon", callback_data="premium_coupon")],
        [InlineKeyboardButton("📅 My Subscription", callback_data="premium_status")],
    ])


async def send_premium_required_message(message, user_id):
    uid = _normalize_user_id(user_id)
    await lock_user_for_premium(uid, notify=False)
    user = await users_col.find_one(_user_id_query(uid)) or {}
    since = _ensure_aware_utc(user.get("premium_required_at")) or _utcnow_aware()
    deadline = since + timedelta(days=PREMIUM_GRACE_DAYS)
    text = (
        "⚠️ **Premium Subscription Required**\n\n"
        "To use Run Ads, Manage Accounts and other bot features, activate Premium.\n\n"
        "💰 **Price:** ₹15\n"
        "📅 **Validity:** 30 Days\n"
        f"⏳ **Data cleanup after (IST):** `{_format_ist(deadline)}`\n\n"
        "Your saved accounts are kept during the 3-day grace period."
    )
    try:
        await message.reply(text, reply_markup=premium_keyboard())
    except Exception:
        await message.reply_text(text, reply_markup=premium_keyboard())


async def ensure_premium_or_prompt(callback):
    uid = _normalize_user_id(callback.from_user.id)
    state = await validate_premium_subscription(uid)
    if state.get("active"):
        return False
    try:
        await callback.answer()
    except Exception:
        pass
    if state.get("db_error"):
        await callback.message.reply("⚠️ Temporary database error. Your subscription status could not be verified; please try again.")
        return True
    await lock_user_for_premium(uid, notify=False)
    text = (
        "⚠️ **Premium Subscription Required**\n\n"
        "💰 Price: ₹15\n"
        "📅 Validity: 30 Days\n\n"
        "Purchase Premium or apply a valid coupon to unlock this feature."
    )
    try:
        await callback.message.edit_caption(caption=text, reply_markup=premium_keyboard())
    except Exception:
        try:
            await callback.message.edit_text(text, reply_markup=premium_keyboard())
        except Exception:
            await callback.message.reply(text, reply_markup=premium_keyboard())
    return True


async def activate_premium(user_id, days, source, payment_id=None, coupon_code=None, is_custom_plan=False):
    uid = _normalize_user_id(user_id)
    days_int = _parse_positive_days(days)
    if not days_int:
        raise ValueError(f"Invalid premium days: {days}")

    now = _utcnow_aware()
    plan_name = _plan_label(days_int, is_custom=is_custom_plan or (days_int not in SUPPORTED_PLANS))

    # Idempotency guard for duplicate payment callbacks / activations
    if payment_id:
        existing_sub = await subscriptions_col.find_one({"payment_id": payment_id, "user_id": uid})
        if existing_sub:
            logger.info("Duplicate activation skipped for payment_id=%s user=%s", payment_id, uid)
            return _ensure_aware_utc(existing_sub.get("expires_at")) or now

    user = await users_col.find_one(_user_id_query(uid)) or {}
    old_expiry = _ensure_aware_utc(user.get("premium_expires_at"))
    is_renewal = bool(old_expiry and old_expiry > now)
    start_from = old_expiry if is_renewal else now
    expiry = start_from + timedelta(days=days_int)

    started_at = _ensure_aware_utc(user.get("premium_started_at")) if is_renewal and user.get("premium_started_at") else now
    payment_ref = payment_id or coupon_code or source

    await users_col.update_one(
        {"user_id": uid},
        {"$set": {
            "user_id": uid,
            "premium_active": True,
            "premium_started_at": started_at,
            "premium_expires_at": expiry,
            "premium_plan": plan_name,
            "premium_days": days_int,
            "payment_status": "paid",
            "payment_reference": payment_ref,
            "activation_source": source,
            "premium_notice_sent": False,
            "premium_notice_pending": False,
            "premium_expiry_notified_for": None,
            "premium_source": source,
            "premium_last_payment_id": payment_id,
            "premium_last_coupon": coupon_code,
        }, "$unset": {"premium_required_at": "", "premium_required_reason": "", "premium_notice_skipped": ""}},
        upsert=True,
    )
    await subscriptions_col.insert_one({
        "user_id": uid,
        "days": days_int,
        "plan": plan_name,
        "is_custom_plan": bool(is_custom_plan or days_int not in SUPPORTED_PLANS),
        "source": source,
        "payment_id": payment_id,
        "coupon_code": coupon_code,
        "created_at": now,
        "expires_at": expiry,
    })

    settings = await settings_col.find_one(_user_id_query(uid)) or {}
    if settings.get("was_running_before_premium_lock") and not settings.get("manual_ads_stopped_at"):
        ad = await ads_col.find_one(_user_id_query(uid))
        acc = await accounts_col.find_one(_user_id_query(uid))
        if ad and acc:
            await settings_col.update_one(
                {"user_id": uid},
                {"$set": {"ad_status": "Running 🚀"}, "$unset": {"was_running_before_premium_lock": ""}},
                upsert=True,
            )
            await accounts_col.update_many(_user_id_query(uid), {"$unset": {"manual_ads_stopped_at": ""}})
            await stop_user_workers(uid)
            active_workers[uid] = asyncio.create_task(account_worker(bot, uid))

    try:
        await bot.send_message(
            uid,
            "🎉 **Premium Activated Successfully!**\n\n"
            f"📦 Plan: `{plan_name}`\n"
            f"📅 Added: `{days_int} days`\n"
            f"⏳ Expiry (IST): `{_format_ist(expiry)}`\n\n"
            "Your Premium features are now unlocked.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Open Dashboard", callback_data="premium_open_dashboard")]]),
        )
    except Exception as exc:
        logger.info("Premium activation message failed for %s: %s", uid, exc)

    if source in {"fampay_gmail", "manual_admin"}:
        try:
            payment = await payments_col.find_one({"order_id": payment_id}) or {}
            user_info = await users_col.find_one(_user_id_query(uid)) or {}
            first_name = user_info.get("first_name") or "User"
            last_name = user_info.get("last_name") or ""
            username = (user_info.get("username") or "").strip()
            try:
                telegram_user = await bot.get_users(uid)
                first_name = telegram_user.first_name or first_name
                last_name = telegram_user.last_name or last_name
                username = telegram_user.username or username
            except Exception:
                pass
            full_name = (first_name + " " + last_name).strip()
            username_line = f"@{username}" if username else "Not Available"
            paid_amount = payment.get("amount_text") or f"{payment.get('amount', PREMIUM_PRICE):.2f}"
            verified_at = _ensure_aware_utc(payment.get("verified_at")) or now
            admin_text = (
                "🎉 **NEW PREMIUM SUBSCRIPTION ACTIVATED**\n\n"
                "USER DETAILS\n"
                f"- Name: {full_name}\n"
                f"- Username: {username_line}\n"
                f"- User ID: `{uid}`\n\n"
                "PAYMENT DETAILS\n"
                f"- Amount Paid: ₹{paid_amount}\n"
                "- Payment Status: ✅ Verified\n"
                f"- Payment Method: {'UPI / FamPay' if source == 'fampay_gmail' else 'UPI / Manual Admin Review'}\n"
                f"- Payment Reference: `{payment_ref}`\n"
                f"- Verified On (IST): `{_format_ist(verified_at)}`\n\n"
                "SUBSCRIPTION DETAILS\n"
                f"- Plan: {plan_name}\n"
                f"- Total Days: {days_int}\n"
                f"- Activated On (IST): `{_format_ist(now)}`\n"
                f"- Expiry Date (IST): `{_format_ist(expiry)}`\n\n"
                "Premium access activated successfully."
            )
            for admin_id in await get_all_admin_ids():
                try:
                    await bot.send_message(admin_id, admin_text)
                except Exception:
                    logger.exception("Could not send Premium payment notification to admin %s for order %s", admin_id, payment_id)
        except Exception:
            logger.exception("Could not send Premium payment notification to admins for order %s", payment_id)
    return expiry


def _make_order_id():
    return "ADS" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))


async def _allocate_unique_amount():
    now = _utcnow_aware()
    for _ in range(150):
        paise = secrets.randbelow(99) + 1
        amount = PREMIUM_PRICE + (Decimal(paise) / Decimal("100"))
        amount_text = f"{amount:.2f}"
        existing = await payments_col.find_one({
            "amount_text": amount_text,
            "created_at": {"$gte": now - timedelta(hours=24)},
            "status": {"$in": ["pending", "paid"]},
        })
        if not existing:
            return amount, amount_text
    raise RuntimeError("Could not reserve a unique payment amount. Try again shortly.")


def _premium_verification_mode(upi_id, billing=None):
    normalized_upi = (upi_id or "").strip().lower()
    return "auto" if normalized_upi == "soniyanancy@fam" else "manual"

def _make_upi_qr_bytes(upi_id, amount, order_id):
    try:
        import qrcode
    except ImportError as exc:
        raise RuntimeError("QR library missing. Install qrcode[pil].") from exc
    from urllib.parse import quote
    uri = (
        "upi://pay?pa=" + quote(str(upi_id), safe="@.-_") +
        "&pn=" + quote("Ads Manager Premium") +
        "&am=" + quote(str(amount)) + "&cu=INR&tn=" + quote(str(order_id))
    )
    qr = qrcode.QRCode(box_size=8, border=3, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(uri)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    buffer.name = f"{order_id}.png"
    return buffer


async def create_premium_payment(callback_or_message):
    user_id = _normalize_user_id(callback_or_message.from_user.id)
    target_message = callback_or_message.message if isinstance(callback_or_message, CallbackQuery) else callback_or_message
    billing = await settings_col.find_one({"type": "billing_config"}) or {}
    upi_id = (billing.get("upi_id") or os.getenv("FAMPAY_UPI_ID", "")).strip()
    if not upi_id:
        await target_message.reply("⚠️ Payment is not configured yet. Please contact the bot admin.")
        return
    verification_mode = _premium_verification_mode(upi_id, billing)
    baseline = 0
    try:
        if verification_mode == "auto":
            if not os.getenv("GMAIL_EMAIL") or not os.getenv("GMAIL_APP_PASSWORD"):
                await target_message.reply("⚠️ Automatic FamPay verification is not configured. Please contact the bot admin.")
                logger.error("Missing GMAIL_EMAIL/GMAIL_APP_PASSWORD environment variables")
                return
            baseline = await asyncio.to_thread(_latest_gmail_uid_sync)
        amount, amount_text = await _allocate_unique_amount()
    except Exception as exc:
        logger.exception("Could not prepare Premium payment")
        await target_message.reply(f"❌ Could not create payment QR: `{str(exc)[:180]}`")
        return
    order_id = _make_order_id()
    created = _utcnow_aware()
    order = {
        "order_id": order_id, "user_id": user_id, "base_price": float(PREMIUM_PRICE),
        "amount": float(amount), "amount_text": amount_text, "upi_id": upi_id,
        "gmail_uid_baseline": int(baseline), "verification_mode": verification_mode, "status": "pending",
        "created_at": created, "expires_at": created + timedelta(hours=1),
        "subscription_days": PREMIUM_DAYS,
    }
    await payments_col.insert_one(order)
    premium_intro = (
        "💎 **ADS MANAGER PREMIUM**\n\n"
        "Unlock the complete Ads Manager experience!\n\n"
        "✅ Add & Manage Up to **20 Telegram Accounts**\n"
        "✅ 24/7 Automatic Ads\n"
        "✅ Auto Welcome Messages & Auto Reply\n"
        "✅ Custom Interval & Delay Settings\n"
        "✅ Change Profile Name & Photo\n"
        "✅ Automatic Group & Chat Detection\n"
        "✅ Automatic Ads Resume\n"
        "✅ Fast & Smooth Performance\n"
        + ("✅ Automatic Payment Verification\n\n" if verification_mode == "auto" else "✅ Manual Admin Payment Verification\n\n")
        + "💰 **Subscription: ₹15 / 30 Days**\n\n"
        + "👇 Your payment QR and UPI details are below. Pay the exact amount shown to activate Premium."
    )
    await target_message.reply(premium_intro)
    qr_buffer = _make_upi_qr_bytes(upi_id, amount_text, order_id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Check Payment", callback_data=f"premium_check_{order_id}")],
        [InlineKeyboardButton("🔙 Back", callback_data="premium_back")],
    ])
    await target_message.reply_photo(
        photo=qr_buffer,
        caption=(
            "💳 **Premium Payment**\n\n"
            f"💰 **Pay:** `₹{amount_text}`\n"
            "📅 **Validity:** `30 Days`\n"
            f"🆔 **Order ID:** `{order_id}`\n\n"
            f"UPI ID: `{upi_id}`\n\n"
            + ("Pay the exact amount shown. FamPay Gmail notification verification runs automatically. "
               "QR expires after 1 hour." if verification_mode == "auto" else
               "Pay the exact amount shown, then send your payment screenshot or UTR here. Admin will verify it manually. QR expires after 1 hour.")
        ),
        reply_markup=keyboard,
    )
    if verification_mode == "auto":
        payment_watchers[order_id] = asyncio.create_task(watch_premium_payment(order_id))
    else:
        await target_message.reply("📩 **Next step:** Payment karne ke baad isi chat mein payment screenshot ya UTR/reference number bhejein. Admin verification ke baad Premium activate hoga.")


async def watch_premium_payment(order_id):
    try:
        order = await payments_col.find_one({"order_id": order_id, "status": "pending"})
        if not order:
            return
        baseline = int(order.get("gmail_uid_baseline", 0))
        expected = str(order.get("amount_text", ""))
        for attempt in range(12):
            current = await payments_col.find_one({"order_id": order_id, "status": "pending"})
            if not current:
                return
            now_utc = _utcnow_aware()
            expires_at = _ensure_aware_utc(current.get("expires_at")) or now_utc
            if expires_at <= now_utc:
                await payments_col.update_one({"order_id": order_id, "status": "pending"}, {"$set": {"status": "expired"}})
                return
            try:
                async with gmail_check_semaphore:
                    emails = await asyncio.to_thread(_famapp_emails_after_uid_sync, baseline)
            except Exception:
                logger.exception("FamApp Gmail check failed for order %s", order_id)
                await asyncio.sleep(5)
                continue
            matched = next((item for item in emails if item.get("amount_text") == expected), None)
            if matched:
                update = await payments_col.update_one(
                    {"order_id": order_id, "status": "pending"},
                    {"$set": {"status": "paid", "gmail_uid": matched["uid"], "verified_at": _utcnow_aware()}},
                )
                if update.modified_count:
                    await activate_premium(
                        order["user_id"], order.get("subscription_days", PREMIUM_DAYS),
                        source="fampay_gmail", payment_id=order_id,
                    )
                    return
            await asyncio.sleep(5)
        try:
            await bot.send_message(
                order["user_id"],
                f"⌛ Payment not detected yet for `{order_id}`. If you paid, tap Check Payment again or contact support.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Check Payment", callback_data=f"premium_check_{order_id}")]]),
            )
        except Exception:
            pass
    finally:
        payment_watchers.pop(order_id, None)


@bot.on_callback_query(filters.regex(r"^premium_buy$"))
async def premium_buy_cb(client, callback):
    await callback.answer()
    await create_premium_payment(callback)


@bot.on_callback_query(filters.regex(r"^premium_check_"))
async def premium_check_cb(client, callback):
    order_id = callback.data.split("premium_check_", 1)[1]
    order = await payments_col.find_one({"order_id": order_id, **_user_id_query(callback.from_user.id)})
    if not order:
        await callback.answer("Order not found", show_alert=True)
        return
    if order.get("status") == "paid":
        await callback.answer("Payment already verified")
        return
    if order.get("verification_mode") == "manual":
        await callback.answer("Manual verification: send payment screenshot or UTR to the bot.", show_alert=True)
        return
    expires_at = _ensure_aware_utc(order.get("expires_at")) or _utcnow_aware()
    if order.get("status") == "expired" or expires_at <= _utcnow_aware():
        await payments_col.update_one({"order_id": order_id, "status": "pending"}, {"$set": {"status": "expired"}})
        await callback.answer("QR expired. Generate a new QR.", show_alert=True)
        await callback.message.reply("⌛ This payment QR has expired. Tap Buy Premium to create a fresh QR.", reply_markup=premium_keyboard())
        return
    if order_id not in payment_watchers or payment_watchers[order_id].done():
        payment_watchers[order_id] = asyncio.create_task(watch_premium_payment(order_id))
    await callback.answer("Checking latest FamPay email…")


@bot.on_callback_query(filters.regex(r"^adm_pay_(accept|reject)_"))
async def manual_payment_decision_cb(client, callback):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Admins only", show_alert=True)
        return
    match = re.match(r"^adm_pay_(accept|reject)_(.+)$", callback.data)
    if not match:
        await callback.answer("Invalid request", show_alert=True)
        return
    decision, order_id = match.groups()
    order = await payments_col.find_one({"order_id": order_id, "verification_mode": "manual"})
    if not order or order.get("status") != "pending":
        await callback.answer("Order is no longer pending", show_alert=True)
        return
    if decision == "accept":
        result = await payments_col.update_one(
            {"_id": order["_id"], "status": "pending"},
            {"$set": {"status": "paid", "verified_at": _utcnow_aware(), "verified_by": callback.from_user.id, "verification_source": "manual_admin"}},
        )
        if result.modified_count:
            await activate_premium(order["user_id"], int(order.get("subscription_days", PREMIUM_DAYS)), source="manual_admin", payment_id=order_id)
            suffix = f"\n\n✅ **ACCEPTED by Admin `{callback.from_user.id}`**"
            try:
                await callback.message.edit_caption((callback.message.caption or "") + suffix, reply_markup=None) if callback.message.photo else await callback.message.edit_text((callback.message.text or "") + suffix, reply_markup=None)
            except Exception:
                pass
            for ref in order.get("admin_notifications", []):
                if ref.get("chat_id") == callback.message.chat.id and ref.get("message_id") == callback.message.id:
                    continue
                try:
                    if ref.get("is_photo"):
                        await bot.edit_message_caption(ref["chat_id"], ref["message_id"], caption=f"🧾 **MANUAL PAYMENT REVIEW**\nOrder: `{order_id}`" + suffix, reply_markup=None)
                    else:
                        await bot.edit_message_text(ref["chat_id"], ref["message_id"], text=f"🧾 **MANUAL PAYMENT REVIEW**\nOrder: `{order_id}`" + suffix, reply_markup=None)
                except Exception:
                    pass
            await callback.answer("Payment accepted")
        else:
            await callback.answer("Already processed", show_alert=True)
    else:
        result = await payments_col.update_one(
            {"_id": order["_id"], "status": "pending"},
            {"$set": {"status": "rejected", "rejected_at": _utcnow_aware(), "rejected_by": callback.from_user.id}},
        )
        if result.modified_count:
            try:
                await bot.send_message(
                    order["user_id"],
                    "❌ **Payment Verification Failed**\n\n"
                    f"Order ID: `{order_id}`\n"
                    "Your payment proof could not be approved. Please double-check the payment details or contact support if you believe this is a mistake."
                )
            except Exception:
                pass
            suffix = f"\n\n❌ **REJECTED by Admin `{callback.from_user.id}`**"
            try:
                await callback.message.edit_caption((callback.message.caption or "") + suffix, reply_markup=None) if callback.message.photo else await callback.message.edit_text((callback.message.text or "") + suffix, reply_markup=None)
            except Exception:
                pass
            for ref in order.get("admin_notifications", []):
                if ref.get("chat_id") == callback.message.chat.id and ref.get("message_id") == callback.message.id:
                    continue
                try:
                    if ref.get("is_photo"):
                        await bot.edit_message_caption(ref["chat_id"], ref["message_id"], caption=f"🧾 **MANUAL PAYMENT REVIEW**\nOrder: `{order_id}`" + suffix, reply_markup=None)
                    else:
                        await bot.edit_message_text(ref["chat_id"], ref["message_id"], text=f"🧾 **MANUAL PAYMENT REVIEW**\nOrder: `{order_id}`" + suffix, reply_markup=None)
                except Exception:
                    pass
            await callback.answer("Payment rejected")
        else:
            await callback.answer("Already processed", show_alert=True)

@bot.on_callback_query(filters.regex(r"^premium_coupon$"))
async def premium_coupon_cb(client, callback):
    await callback.answer()
    temp_sessions[_normalize_user_id(callback.from_user.id)] = {"step": "waiting_coupon_code"}
    await callback.message.reply("🎟️ Send your coupon code:")


async def redeem_coupon(user_id, code):
    uid = _normalize_user_id(user_id)
    code = (code or "").strip().upper()
    now = _utcnow_aware()
    coupon = await coupons_col.find_one({"code": code, "active": True})
    if not coupon:
        return False, "Coupon is invalid or inactive."
    exp = _ensure_aware_utc(coupon.get("expires_at"))
    if exp and exp <= now:
        return False, "Coupon has expired."
    used_by = coupon.get("used_by", [])
    user_hash = hashlib.sha256(f"ads-coupon:{uid}".encode()).hexdigest()
    if uid in used_by or str(uid) in used_by or user_hash in coupon.get("used_by_hashes", []):
        return False, "You have already used this coupon."
    if coupon.get("max_uses") is not None:
        limit = int(coupon.get("max_uses", 1))
        used_count = int(coupon.get("used_count", 0))
        if used_count >= limit:
            return False, "Coupon usage limit reached."
        result = await coupons_col.update_one(
            {"_id": coupon["_id"], "active": True, "used_count": used_count, "used_by": {"$nin": [uid, str(uid)]}},
            {"$addToSet": {"used_by": uid}, "$inc": {"used_count": 1}},
        )
    else:
        result = await coupons_col.update_one(
            {"_id": coupon["_id"], "active": True, "used_by": {"$nin": [uid, str(uid)]}},
            {"$addToSet": {"used_by": uid}, "$inc": {"used_count": 1}},
        )
    if not result.modified_count:
        return False, "Coupon was already redeemed by you or is no longer available."
    device_limit = max(1, min(30, int(coupon.get("max_devices", 20) or 20)))
    await users_col.update_one(
        {"user_id": uid},
        {"$set": {"premium_max_devices": device_limit}},
        upsert=True,
    )
    days = int(coupon["days"])
    is_custom = bool(coupon.get("is_custom_plan") or days not in SUPPORTED_PLANS)
    await activate_premium(uid, days, source="coupon", coupon_code=code, is_custom_plan=is_custom)
    return True, f"Coupon applied: {days} Premium days added."


@bot.on_callback_query(filters.regex(r"^premium_status$"))
async def premium_status_cb(client, callback):
    await callback.answer()
    await callback.message.reply(await premium_remaining_text(callback.from_user.id), reply_markup=premium_keyboard())


@bot.on_callback_query(filters.regex(r"^premium_open_dashboard$"))
async def premium_open_dashboard_cb(client, callback):
    await callback.answer()
    await show_dashboard(callback, edit=True)


@bot.on_callback_query(filters.regex(r"^premium_back$"))
async def premium_back_cb(client, callback):
    await callback.answer()
    await show_dashboard(callback, edit=True)


async def _delete_user_data(user_id, reason="grace_period_expired"):
    uid = _normalize_user_id(user_id)
    await stop_user_workers(uid)
    temp_sessions.pop(uid, None)
    admin_states.pop(uid, None)
    pending_orders = await payments_col.find({**_user_id_query(uid), "status": "pending"}, {"order_id": 1}).to_list(length=1000)
    for order in pending_orders:
        watcher = payment_watchers.get(order.get("order_id"))
        if watcher and not watcher.done():
            watcher.cancel()
        payment_watchers.pop(order.get("order_id"), None)
    accounts = await accounts_col.find(_user_id_query(uid)).to_list(length=1000)
    telegram_ids = [a.get("telegram_user_id") for a in accounts if a.get("telegram_user_id")]
    await welcomed_dms_col.delete_many({"owner_user_id": uid})
    if telegram_ids:
        await welcomed_dms_col.delete_many({"userbot_id": {"$in": telegram_ids}})
    phones = {_normalize_phone_number(a.get("phone", "")) for a in accounts if _normalize_phone_number(a.get("phone", ""))}
    await accounts_col.delete_many(_user_id_query(uid))
    await ads_col.delete_many(_user_id_query(uid))
    await settings_col.delete_many(_user_id_query(uid))
    await welcome_col.delete_many(_user_id_query(uid))
    await subscriptions_col.delete_many(_user_id_query(uid))
    await payments_col.delete_many(_user_id_query(uid))
    user_hash = hashlib.sha256(f"ads-coupon:{uid}".encode()).hexdigest()
    await coupons_col.update_many(
        {"used_by": uid},
        {"$pull": {"used_by": uid}, "$addToSet": {"used_by_hashes": user_hash}},
    )
    await users_col.delete_many(_user_id_query(uid))
    if phones:
        cfg = await settings_col.find_one({"type": "global_text"}) or {}
        selected = [x for x in cfg.get("selected_phones", []) if _normalize_phone_number(x) not in phones]
        await settings_col.update_one({"type": "global_text"}, {"$set": {"selected_phones": selected}}, upsert=True)
    logger.warning("Deleted all saved data for user %s (%s)", uid, reason)


async def _delete_inactive_account(account):
    user_id = _normalize_user_id(account.get("user_id"))
    account_id = account.get("_id")
    phone = _normalize_phone_number(account.get("phone", ""))
    telegram_id = account.get("telegram_user_id")
    await accounts_col.delete_one({"_id": account_id, **_user_id_query(user_id)})
    if telegram_id:
        await welcomed_dms_col.delete_many({"userbot_id": telegram_id})
    if phone:
        cfg = await settings_col.find_one({"type": "global_text"}) or {}
        selected = [x for x in cfg.get("selected_phones", []) if _normalize_phone_number(x) != phone]
        await settings_col.update_one({"type": "global_text"}, {"$set": {"selected_phones": selected}}, upsert=True)
    logger.info("Removed manually stopped inactive account %s for user %s", phone or account_id, user_id)
    try:
        await bot.send_message(user_id, f"🧹 Account `{phone or 'Unknown'}` was removed because its ads had been manually stopped for more than 7 days. Other accounts were not affected.")
    except Exception:
        pass


async def premium_notification_loop():
    """Send queued Premium notices slowly and stop on Telegram FloodWait."""
    while True:
        try:
            user = await users_col.find_one({"premium_notice_pending": True})
            if not user:
                await asyncio.sleep(10)
                continue
            uid = _normalize_user_id(user.get("user_id"))
            if not isinstance(uid, int):
                await users_col.update_one({"_id": user["_id"]}, {"$set": {"premium_notice_pending": False}})
                continue
            try:
                await bot.send_message(
                    uid,
                    "⚠️ **PREMIUM SUBSCRIPTION EXPIRED**\n\n"
                    "Your Premium subscription has ended.\n\n"
                    "Your Premium access is now inactive.\n\n"
                    "To continue using Premium features, renew your subscription.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("💎 Buy Premium", callback_data="premium_buy")],
                    ]),
                )
                await users_col.update_one(
                    {"_id": user["_id"]},
                    {"$set": {"premium_notice_pending": False, "premium_notice_sent": True},
                     "$unset": {"premium_notice_skipped": ""}},
                )
                await asyncio.sleep(1.5)
            except FloodWait as exc:
                wait_seconds = max(1, int(getattr(exc, "value", 60))) + 5
                logger.warning("Premium notification queue paused for Telegram FloodWait: %ss", wait_seconds)
                await asyncio.sleep(wait_seconds)
            except Exception as exc:
                error_text = str(exc)
                if "USER_IS_BLOCKED" in error_text or "INPUT_USER_DEACTIVATED" in error_text:
                    await users_col.update_one(
                        {"_id": user["_id"]},
                        {"$set": {"premium_notice_pending": False, "premium_notice_skipped": error_text[:160]}},
                    )
                else:
                    logger.warning("Premium notification failed for user %s: %s", uid, exc)
                    await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Premium notification queue error")
            await asyncio.sleep(10)


async def subscription_maintenance_loop():
    while True:
        try:
            now = _utcnow_aware()
            try:
                expired_cursor = users_col.find({"premium_expires_at": {"$exists": True, "$ne": None}})
                expired_users = await expired_cursor.to_list(length=5000)
            except PyMongoError as db_err:
                logger.warning("Subscription maintenance DB query failed; skipping cycle safely: %s", db_err)
                await asyncio.sleep(30)
                continue

            for user in expired_users:
                uid = _normalize_user_id(user.get("user_id"))
                if uid is None:
                    continue
                exp = _ensure_aware_utc(user.get("premium_expires_at"))
                if not exp or exp > now:
                    continue
                exp_marker = exp.isoformat()
                already_notified = (user.get("premium_expiry_notified_for") == exp_marker)
                # Preserve premium_expires_at permanently; only mark inactive & notify once.
                await users_col.update_one(
                    {"_id": user["_id"]},
                    {"$set": {"premium_active": False, "payment_status": "expired"}},
                )
                if not already_notified:
                    await lock_user_for_premium(uid, notify=True, reason="Subscription expired")
                    await users_col.update_one(
                        {"_id": user["_id"]},
                        {"$set": {"premium_expiry_notified_for": exp_marker, "premium_notice_sent": True}},
                    )
                else:
                    await lock_user_for_premium(uid, notify=False, reason="Subscription expired")

            grace_cutoff = now - timedelta(days=PREMIUM_GRACE_DAYS)
            try:
                due_users = await users_col.find({
                    "premium_required_at": {"$lte": grace_cutoff},
                    "$or": [{"premium_expires_at": {"$exists": False}}, {"premium_expires_at": None}],
                }).to_list(length=500)
                for user in due_users:
                    await _delete_user_data(user["user_id"])

                inactive_cutoff = now - timedelta(days=INACTIVE_ACCOUNT_DAYS)
                inactive_accounts = await accounts_col.find({"manual_ads_stopped_at": {"$lte": inactive_cutoff}}).to_list(length=500)
                for account in inactive_accounts:
                    await _delete_inactive_account(account)
            except PyMongoError as db_err:
                logger.warning("Grace/inactive cleanup skipped due to DB error: %s", db_err)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Subscription maintenance loop error")
        await asyncio.sleep(60)


async def initialize_subscription_system():
    global subscription_maintenance_task
    try:
        await users_col.create_index("user_id")
        await users_col.create_index([("premium_expires_at", 1), ("premium_active", 1)])
        await accounts_col.create_index([("user_id", 1)])
        await ads_col.create_index([("user_id", 1)])
        await settings_col.create_index([("user_id", 1)])
        await welcome_col.create_index([("user_id", 1)])
        await accounts_col.create_index([("user_id", 1), ("manual_ads_stopped_at", 1)])
        await payments_col.create_index("order_id", unique=True)
        await payments_col.create_index([("amount_text", 1), ("created_at", -1)])
        await coupons_col.create_index("code", unique=True)
        await subscriptions_col.create_index([("user_id", 1), ("created_at", -1)])
    except PyMongoError as exc:
        logger.warning("Index creation skipped during transient DB outage: %s", exc)

    now_utc = _utcnow_aware()
    try:
        rollout = await settings_col.find_one({"type": "premium_rollout"})
        if not rollout or not rollout.get("done"):
            old_ids = set()
            async for user in users_col.find({}, {"user_id": 1}):
                uid = _normalize_user_id(user.get("user_id"))
                if isinstance(uid, int):
                    old_ids.add(uid)
            async for item in accounts_col.aggregate([{"$group": {"_id": "$user_id"}}]):
                uid = _normalize_user_id(item.get("_id"))
                if isinstance(uid, int):
                    old_ids.add(uid)
            for uid in old_ids:
                if not await has_active_premium(uid):
                    await lock_user_for_premium(uid, notify=False, reason="New paid subscription rollout")
                    await users_col.update_one(
                        {"user_id": uid},
                        {"$set": {"premium_notice_pending": True}},
                        upsert=True,
                    )
            await settings_col.update_one(
                {"type": "premium_rollout"},
                {"$set": {"type": "premium_rollout", "done": True, "completed_at": now_utc}},
                upsert=True,
            )

        async for order in payments_col.find({"status": "pending", "expires_at": {"$gt": now_utc}}).limit(100):
            order_id = order.get("order_id")
            if order_id and order_id not in payment_watchers:
                payment_watchers[order_id] = asyncio.create_task(watch_premium_payment(order_id))
    except PyMongoError as exc:
        logger.warning("Rollout/watcher recovery deferred due to DB error: %s", exc)

    if subscription_maintenance_task is None or subscription_maintenance_task.done():
        subscription_maintenance_task = asyncio.create_task(subscription_maintenance_loop())
    logger.info("Premium subscription system initialized; payment watcher and cleanup scheduler ready")
    return subscription_maintenance_task


async def _finish_coupon_generation(message, admin_user_id, max_devices):
    data = coupon_wizard_data.get(admin_user_id) or {}
    days = _parse_positive_days(data.get("days", 0))
    if not days or not 1 <= int(max_devices) <= 30:
        await message.reply("❌ Coupon details invalid. Please start Generate Coupon again.")
        coupon_wizard_data.pop(admin_user_id, None)
        admin_states.pop(admin_user_id, None)
        return
    is_custom = days not in SUPPORTED_PLANS
    code = "ADS" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
    await coupons_col.insert_one({
        "code": code,
        "days": days,
        "plan": _plan_label(days, is_custom=is_custom),
        "is_custom_plan": is_custom,
        "max_devices": int(max_devices),
        "used_count": 0,
        "used_by": [],
        "active": True,
        "created_at": _utcnow_aware(),
        "expires_at": None,
    })
    coupon_wizard_data.pop(admin_user_id, None)
    admin_states.pop(admin_user_id, None)
    await message.reply(
        "🎟️ **Coupon Generated Successfully!**\n\n"
        f"🔑 Code: `{code}`\n"
        f"⏳ Premium Validity: `{days} days`\n"
        f"📱 Maximum Devices per User: `{max_devices}`\n"
        "👥 Different users can redeem this coupon."
    )


async def create_coupon_from_admin(message, input_text):
    parts = (input_text or "").strip().split()
    if len(parts) < 2:
        await message.reply("Use the Generate Coupon buttons to select validity and devices.")
        return
    days = _parse_positive_days(parts[0])
    try:
        max_devices = int(parts[1])
    except ValueError:
        await message.reply("❌ Invalid coupon values.")
        return
    if not days:
        await message.reply("❌ Coupon days must be a positive integer.")
        return
    admin_user_id = _normalize_user_id(message.from_user.id)
    coupon_wizard_data[admin_user_id] = {"days": days}
    await _finish_coupon_generation(message, admin_user_id, max_devices)


# --- Startup Worker Recovery Hook ---
async def restore_active_workers():
    started = 0
    skipped = 0
    try:
        cursor = accounts_col.aggregate([{"$group": {"_id": "$user_id"}}])
        async for entry in cursor:
            user_id = _normalize_user_id(entry.get("_id"))
            if not isinstance(user_id, int):
                skipped += 1
                continue
            if not await has_active_premium(user_id):
                skipped += 1
                continue
            settings = await settings_col.find_one(_user_id_query(user_id)) or {}
            if settings.get("manual_ads_stopped_at"):
                skipped += 1
                continue
            if await accounts_col.find_one({**_user_id_query(user_id), "manual_ads_stopped_at": {"$exists": True}}):
                skipped += 1
                continue
            ad = await ads_col.find_one(_user_id_query(user_id))
            if not ad or not ad.get("text"):
                skipped += 1
                continue
            task = active_workers.get(user_id)
            if task is not None and not task.done():
                continue
            await settings_col.update_one(
                {"user_id": user_id},
                {"$set": {"ad_status": "Running 🚀"}},
                upsert=True,
            )
            active_workers[user_id] = asyncio.create_task(account_worker(bot, user_id))
            started += 1
        logger.info("Startup auto-run: started %s campaigns, skipped %s users", started, skipped)
    except Exception:
        logger.exception("Error during startup auto-run recovery")


# --- Main Entry Point ---
async def main():
    import threading
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    print("Bot is starting...")
    while True:
        try:
            await bot.start()
            break
        except FloodWait as exc:
            wait_seconds = max(1, int(getattr(exc, "value", 495))) + 5
            logger.warning(
                "Telegram authorization FloodWait: waiting %s seconds before retrying bot.start()",
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)
    maintenance_task = None
    premium_notice_task = None
    global server_monitor_task
    try:
        try:
            await _collect_server_sample()
        except Exception:
            logger.exception("Initial server monitor sample failed; bot will continue starting")
        server_monitor_task = asyncio.create_task(_server_monitor_loop())
        maintenance_task = await initialize_subscription_system()
        premium_notice_task = asyncio.create_task(premium_notification_loop())
        await restore_active_workers()
        await idle()
    finally:
        if server_monitor_task:
            server_monitor_task.cancel()
            await asyncio.gather(server_monitor_task, return_exceptions=True)
        if maintenance_task:
            maintenance_task.cancel()
            await asyncio.gather(maintenance_task, return_exceptions=True)
        if premium_notice_task:
            premium_notice_task.cancel()
            await asyncio.gather(premium_notice_task, return_exceptions=True)
        for task in active_workers.values():
            task.cancel()
        if active_workers:
            await asyncio.gather(*active_workers.values(), return_exceptions=True)
        await bot.stop()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
