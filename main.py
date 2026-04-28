#!/usr/bin/env python3
"""Telegram Multi-Service SaaS Bot – Single File Production – Auto Encryption Enabled"""

import os, sys, asyncio, logging
from datetime import datetime
from typing import Dict

import dotenv
from pyrogram import Client, filters, idle
from pyrogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    Message, ChatJoinRequest, CallbackQuery
)
from pyrogram.errors import FloodWait
from motor.motor_asyncio import AsyncIOMotorClient
from cryptography.fernet import Fernet

# Load environment variables
dotenv.load_dotenv()

# ---------- CONFIG ----------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
MONGO_URI = os.environ["MONGO_URI"]
OWNER_ID = int(os.environ["OWNER_ID"])
LOG_CHANNEL = int(os.environ.get("LOG_CHANNEL", 0))
ENCRYPTION_KEY = os.environ["ENCRYPTION_KEY"]  # Must be a valid Fernet key

# ---------- ENCRYPTION SETUP (Auto validation) ----------
try:
    cipher = Fernet(ENCRYPTION_KEY.encode())
except Exception:
    print("❌ Invalid ENCRYPTION_KEY! Please set a valid Fernet key.")
    sys.exit(1)

def encrypt(token: str) -> str:
    return cipher.encrypt(token.encode()).decode()

def decrypt(enc_token: str) -> str:
    return cipher.decrypt(enc_token.encode()).decode()

# ---------- LOGGING ----------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("SaaS-Bot")

# ---------- MONGODB ----------
db_client = AsyncIOMotorClient(MONGO_URI)
db = db_client["telegram_saas"]

# Collections
users = db.users
bots = db.connected_bots
channels = db.connected_channels
reachable = db.reachable_users
broadcasts = db.broadcasts
welcomes = db.welcomes
approve_settings = db.approve_settings
admin_logs = db.admin_logs

# ---------- UI HELPERS ----------
def dark_menu(title: str, buttons: list, footer: str = None) -> InlineKeyboardMarkup:
    """Create premium dark inline keyboard."""
    kb = []
    for row in buttons:
        kb.append([InlineKeyboardButton(text, callback_data=cb) for text, cb in row])
    if footer:
        kb.append([InlineKeyboardButton(footer, callback_data="none")])
    return InlineKeyboardMarkup(kb)

def mix_ui(eng_text: str, beng_text: str = "") -> str:
    if beng_text:
        return f"✨ {beng_text}\n━━━━━━━━━━\n{eng_text}"
    return eng_text

# ---------- BOT POOL (Clone Manager) ----------
class BotPool:
    def __init__(self):
        self.clients: Dict[int, Client] = {}  # bot_id -> Client

    async def start_all(self):
        """Load and start all connected bots from database."""
        async for bot_doc in bots.find({"is_active": True}):
            await self.start_bot(bot_doc)
        asyncio.create_task(self.health_monitor())

    async def start_bot(self, bot_doc: dict):
        bot_id = bot_doc["bot_id"]
        if bot_id in self.clients:
            try:
                await self.stop_bot(bot_id)
            except Exception:
                pass
        token = decrypt(bot_doc["encrypted_token"])
        client = Client(
            f"clone_{bot_id}",
            api_id=API_ID,
            api_hash=API_HASH,
            bot_token=token,
            in_memory=True,
            workers=4
        )
        await client.start()
        self.clients[bot_id] = client
        asyncio.create_task(self.register_clone_handlers(client, bot_doc))
        logger.info(f"Clone bot @{bot_doc['bot_username']} started")

    async def stop_bot(self, bot_id: int):
        client = self.clients.pop(bot_id, None)
        if client:
            await client.stop()

    async def register_clone_handlers(self, client: Client, bot_doc: dict):
        """Attach auto‑approve, start, and user collection to clone bot."""
        @client.on_chat_join_request()
        async def auto_approve_clone(_, chat_join_request: ChatJoinRequest):
            channel_id = chat_join_request.chat.id
            user = chat_join_request.from_user
            setting = await approve_settings.find_one({
                "channel_id": channel_id,
                "bot_id": client.me.id
            })
            if not setting or not setting.get("enabled", False):
                return
            try:
                await client.approve_chat_join_request(channel_id, user.id)
                await save_user(user, channel_id=channel_id, bot_id=client.me.id)
            except FloodWait as e:
                await asyncio.sleep(e.value)
                await client.approve_chat_join_request(channel_id, user.id)
                await save_user(user, channel_id=channel_id, bot_id=client.me.id)
            except Exception as e:
                logger.error(f"Approval error: {e}")

        @client.on_message(filters.command("start") & filters.private)
        async def clone_start(_, message: Message):
            user = message.from_user
            await save_reachable_user(user, bot_id=client.me.id)
            await message.reply(
                "🤖 This is a connected bot.\nUse /help for commands.",
                reply_markup=dark_menu("Clone Bot", [
                    ("📊 Status", "clone_status"),
                    ("📢 Info", "clone_info")
                ])
            )

    async def health_monitor(self):
        while True:
            for bot_id, client in list(self.clients.items()):
                try:
                    await client.get_me()
                except Exception:
                    logger.warning(f"Bot {bot_id} dead, restarting...")
                    bot_doc = await bots.find_one({"bot_id": bot_id})
                    if bot_doc:
                        await self.stop_bot(bot_id)
                        await self.start_bot(bot_doc)
            await asyncio.sleep(30)

bot_pool = BotPool()

# ---------- USER COLLECTION HELPERS ----------
async def save_user(user, channel_id: int = None, bot_id: int = None):
    await users.update_one(
        {"user_id": user.id},
        {"$set": {
            "user_id": user.id,
            "first_name": user.first_name,
            "username": user.username,
            "language_code": getattr(user, "language_code", None),
            "last_updated": datetime.utcnow(),
            "source_channel": channel_id,
            "source_bot": bot_id
        }},
        upsert=True
    )

async def save_reachable_user(user, bot_id: int):
    await reachable.update_one(
        {"user_id": user.id, "bot_id": bot_id},
        {"$set": {
            "user_id": user.id,
            "first_name": user.first_name,
            "username": user.username,
            "bot_id": bot_id,
            "last_interaction": datetime.utcnow()
        }},
        upsert=True
    )

# ---------- MAIN BOT ----------
app = Client(
    "main_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True
)

@app.on_message(filters.command("start"))
async def main_start(_, message: Message):
    user = message.from_user
    await save_user(user)
    text = mix_ui(
        "Welcome to the Premium Telegram SaaS Bot.",
        "স্বাগতম! আপনি এখন প্ল্যাটফর্মের সাথে যুক্ত।"
    )
    await message.reply(
        text,
        reply_markup=dark_menu("Main Menu", [
            ("📢 Connect Channel", "connect"),
            ("🤖 Add Bot", "add_bot"),
            ("📊 My Bots", "list_bots"),
            ("⚡ Auto Approve", "auto_approve"),
            ("👑 Admin Panel", "admin_panel")
        ])
    )

@app.on_message(filters.command("admin") & filters.user(OWNER_ID))
async def admin_panel(_, message: Message):
    await message.reply(
        "👑 Admin Control Panel",
        reply_markup=dark_menu("Admin", [
            ("📋 All Bots", "admin_all_bots"),
            ("📢 All Channels", "admin_all_channels"),
            ("🌐 Global Broadcast", "admin_global_bcast"),
            ("📊 Global Stats", "admin_stats"),
            ("🔁 Restart All", "admin_restart"),
            ("⛔ Maintenance", "admin_maintenance")
        ])
    )

@app.on_callback_query()
async def handle_admin_callback(_, query: CallbackQuery):
    data = query.data
    if data == "admin_stats":
        total_users = await users.count_documents({})
        reachable_count = await reachable.count_documents({})
        active_bots = await bots.count_documents({"is_active": True})
        msg = (
            f"📊 **Global Stats**\n\n"
            f"👥 Total Users: {total_users}\n"
            f"📬 Reachable: {reachable_count}\n"
            f"🤖 Active Bots: {active_bots}"
        )
        await query.edit_message_text(msg)
    elif data == "admin_restart":
        for bid in list(bot_pool.clients.keys()):
            bot_doc = await bots.find_one({"bot_id": bid})
            if bot_doc:
                await bot_pool.start_bot(bot_doc)
        await query.answer("All clone bots restarted")
    else:
        await query.answer("Feature coming soon")

@app.on_message(filters.command("addbot") & filters.private)
async def add_bot_cmd(_, message: Message):
    parts = message.text.split()
    if len(parts) < 2:
        return await message.reply("Usage: `/addbot 12345:ABC...`")
    token = parts[1]

    # Validate token
    test = Client("test", api_id=API_ID, api_hash=API_HASH, bot_token=token, in_memory=True)
    try:
        await test.start()
        me = await test.get_me()
        await test.stop()
    except Exception as e:
        return await message.reply(f"❌ Invalid token or error: {e}")

    # Check duplicate
    exist = await bots.find_one({"bot_id": me.id, "owner_id": message.from_user.id})
    if exist:
        return await message.reply("⚠️ This bot is already connected by you.")

    # Encrypt token and store
    enc_token = encrypt(token)
    bot_doc = {
        "bot_id": me.id,
        "bot_username": me.username,
        "owner_id": message.from_user.id,
        "encrypted_token": enc_token,
        "is_active": True,
        "added_at": datetime.utcnow()
    }
    await bots.insert_one(bot_doc)
    await bot_pool.start_bot(bot_doc)

    await message.reply(
        f"✅ Bot @{me.username} connected and started!\n"
        "It now auto‑approves join requests (if configured for channels)."
    )

@app.on_message(filters.command("connect") & filters.private)
async def connect_channel(_, message: Message):
    await message.reply(
        "📢 Forward a message from your channel (where you are admin) to connect.\n"
        "The bot will check permissions and add it."
    )

@app.on_message(filters.forwarded & filters.private)
async def handle_forward(_, message: Message):
    if message.forward_from_chat and message.forward_from_chat.type in ("channel", "supergroup"):
        chat = message.forward_from_chat
        user_id = message.from_user.id

        # Check bot admin rights
        try:
            bot_member = await app.get_chat_member(chat.id, "me")
        except Exception:
            return await message.reply("❌ Please add the main bot as admin in the channel first.")
        if not bot_member.can_manage_chat or not bot_member.can_invite_users:
            return await message.reply("❌ Bot needs 'Manage Chat' & 'Invite Users' permissions.")

        # Check user admin rights
        user_member = await app.get_chat_member(chat.id, user_id)
        if user_member.status not in ("creator", "administrator"):
            return await message.reply("❌ You must be admin of the channel.")

        # Save channel
        await channels.update_one(
            {"channel_id": chat.id, "owner_id": user_id},
            {"$set": {
                "channel_id": chat.id,
                "channel_title": chat.title,
                "owner_id": user_id,
                "connected_date": datetime.utcnow()
            }},
            upsert=True
        )
        await message.reply(
            f"✅ Channel **{chat.title}** connected!\n"
            f"Use `/approve {chat.id}` to enable auto‑approve."
        )

@app.on_message(filters.command("approve") & filters.private)
async def toggle_approve(_, message: Message):
    parts = message.text.split()
    if len(parts) < 2:
        return await message.reply("Usage: `/approve -100channelid`")
    ch_id = int(parts[1])
    setting = await approve_settings.find_one({
        "channel_id": ch_id,
        "owner_id": message.from_user.id
    })
    if setting:
        new_val = not setting["enabled"]
        await approve_settings.update_one(
            {"channel_id": ch_id, "owner_id": message.from_user.id},
            {"$set": {"enabled": new_val, "bot_id": app.me.id}}
        )
        state = "enabled" if new_val else "disabled"
    else:
        await approve_settings.insert_one({
            "channel_id": ch_id,
            "owner_id": message.from_user.id,
            "bot_id": app.me.id,
            "enabled": True
        })
        state = "enabled"
    await message.reply(f"⚡ Auto‑approve for channel `{ch_id}` is now **{state}**.")

# ---------- MAIN ENTRY POINT ----------
async def main():
    # Validate encryption key (already done at module level, but double-check)
    if not ENCRYPTION_KEY:
        logger.critical("ENCRYPTION_KEY not set! Exiting.")
        sys.exit(1)

    await app.start()
    logger.info("Main bot started.")

    await bot_pool.start_all()
    logger.info("All clone bots loaded.")

    await idle()

    # Cleanup
    for client in bot_pool.clients.values():
        await client.stop()
    await app.stop()

if __name__ == "__main__":
    asyncio.run(main())
