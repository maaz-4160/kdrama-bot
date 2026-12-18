import os
import json
import uuid
import asyncio
import logging
import threading
import random
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)
from telegram.error import TelegramError, BadRequest
from pymongo import MongoClient

# =====================================
# CONFIG (from .env)
# =====================================

TOKEN = os.getenv("TOKEN")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "FFHACKOFFICIAL1")
MONGO_URI = os.getenv("MONGO_URI")
PORT = int(os.getenv("PORT", 10000))
BACKUP_HOUR = int(os.getenv("BACKUP_HOUR", 3))  # 3 AM backup
BACKUP_CHAT_ID = os.getenv("BACKUP_CHAT_ID")  # admin chat id for backup

if not TOKEN or not MONGO_URI:
    raise SystemExit("❌ TOKEN aur MONGO_URI .env me set karo")

mongo_client = MongoClient(MONGO_URI)
mongo_col = mongo_client["kdrama_bot"]["state"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger(__name__)


# =====================================
# KEEP ALIVE PORT SERVER (Render)
# =====================================

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is Live")

    def log_message(self, *args):
        pass


def keep_alive():
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


threading.Thread(target=keep_alive, daemon=True).start()


# =====================================
# DATABASE (MongoDB)
# =====================================

def default_data():
    return {
        "categories": {
            "kdrama": "🎬 K-Drama",
            "anime": "🎌 Anime"
        },
        "items": {},
        "channels": [],
        "users": [],
        "blocked": [],
        "requests": [],
        "mylist": {},
        "history": {},
        "views": {},
        "quality_views": {"480p": 0, "720p": 0, "1080p": 0, "4K": 0},
        "delete_time": 30,
        "admin_id": None,
        "force_join": True,
        "bot_profile": {"photo": None, "about": "K-Drama + Anime Bot"}
    }


def load_data():
    for attempt in range(3):
        try:
            doc = mongo_col.find_one({"_id": "main"})
            if not doc:
                return default_data()
            doc.pop("_id", None)
            base = default_data()
            for k, v in base.items():
                doc.setdefault(k, v)
            return doc
        except Exception:
            log.exception("DB load fail attempt %s", attempt + 1)
            asyncio.run(asyncio.sleep(1))
    return default_data()


def save():
    for attempt in range(3):
        try:
            mongo_col.update_one(
                {"_id": "main"},
                {"$set": data},
                upsert=True
            )
            return True
        except Exception:
            log.exception("Save fail attempt %s", attempt + 1)
            try:
                asyncio.run(asyncio.sleep(1))
            except Exception:
                pass
    return False


data = load_data()


# =====================================
# HELPERS
# =====================================

QUALITY_LIST = ["480p", "720p", "1080p", "4K"]


def uid():
    return uuid.uuid4().hex[:10]


def admin(user):
    return bool(
        user and user.username
        and user.username.lower() == ADMIN_USERNAME.lower()
    )


def is_admin_id(uid_):
    return data.get("admin_id") and int(uid_) == int(data["admin_id"])


def add_user(user):
    if user.id not in data["users"]:
        data["users"].append(user.id)
        save()


def norm_name(s):
    return (s or "").strip().lower()


def make_key(cat, name):
    return cat + "_" + norm_name(name)


def get_item(iid):
    return data["items"].get(iid)


def item_name(iid, item=None):
    if item is None:
        item = get_item(iid)
    if not item:
        return iid
    return item.get("name") or iid


def item_poster(item):
    return item.get("poster") if item else None


def item_cat(iid, item=None):
    if item is None:
        item = get_item(iid)
    if not item:
        return "kdrama"
    cat = item.get("cat")
    if cat and cat in data["categories"]:
        return cat
    if "_" in iid:
        return iid.split("_", 1)[0]
    return "kdrama"


def get_available_qualities(item):
    if not item:
        return []
    qs = item.get("qualities", {})
    return [q for q in QUALITY_LIST if qs.get(q)]


def get_missing_qualities(item):
    if not item:
        return list(QUALITY_LIST)
    qs = item.get("qualities", {})
    return [q for q in QUALITY_LIST if not qs.get(q)]


def all_episode_fids(item):
    fids = set()
    for ql, eps in item.get("qualities", {}).items():
        for ep in eps:
            if isinstance(ep, str):
                fids.add(ep)
            elif isinstance(ep, dict):
                fids.add(ep.get("file_id"))
    return fids


def kb(rows):
    return InlineKeyboardMarkup(rows)


def back(callback):
    return [InlineKeyboardButton("🔙 Back", callback_data=callback)]


def cancel_btn():
    return [InlineKeyboardButton("❌ Cancel", callback_data="cancel_flow")]


def error_msg(e):
    log.exception("Error: %s", e)
    return "❌ Dobara try karo."


# =====================================
# SAFE RENDER
# =====================================

async def render(q, text, markup=None, **kwargs):
    try:
        if q.message.photo:
            await q.message.delete()
            await q.get_bot().send_message(
                chat_id=q.from_user.id,
                text=text,
                reply_markup=markup,
                **kwargs
            )
        else:
            await q.edit_message_text(
                text=text,
                reply_markup=markup,
                **kwargs
            )
    except BadRequest as e:
        if "Message is not modified" in str(e):
            return
        try:
            await q.get_bot().send_message(
                chat_id=q.from_user.id,
                text=text,
                reply_markup=markup,
                **kwargs
            )
        except TelegramError:
            log.exception("Render fallback failed")
    except TelegramError:
        log.exception("Render failed")


async def show_home(q):
    await render(
        q,
        "👋 Welcome!\n\nApni category chuno:",
        main_menu(admin(q.from_user))
    )


# =====================================
# MAIN MENU
# =====================================

def main_menu(is_admin=False):
    rows = []
    cats = list(data["categories"].items())
    for i in range(0, len(cats), 2):
        row = [InlineKeyboardButton(cats[i][1], callback_data="cat:" + cats[i][0])]
        if i + 1 < len(cats):
            row.append(InlineKeyboardButton(cats[i + 1][1], callback_data="cat:" + cats[i + 1][0]))
        rows.append(row)
    rows.extend([
        [
            InlineKeyboardButton("🔍 Search", callback_data="search"),
            InlineKeyboardButton("📌 My List", callback_data="mylist")
        ],
        [
            InlineKeyboardButton("🔥 Trending", callback_data="trending"),
            InlineKeyboardButton("🕘 History", callback_data="history")
        ],
        [
            InlineKeyboardButton("🎲 Random", callback_data="random"),
            InlineKeyboardButton("📩 Request", callback_data="request")
        ]
    ])
    if is_admin:
        rows.append([InlineKeyboardButton("🛠 Admin Panel", callback_data="admin")])
    return kb(rows)


def admin_menu():
    return kb([
        [
            InlineKeyboardButton("➕ Add New", callback_data="a:add"),
            InlineKeyboardButton("➕ Add Episode", callback_data="a:adde")
        ],
        [
            InlineKeyboardButton("📋 Copy Quality", callback_data="a:copy"),
            InlineKeyboardButton("✏️ Edit Drama", callback_data="a:edit")
        ],
        [
            InlineKeyboardButton("🗑 Delete Drama", callback_data="a:delete"),
            InlineKeyboardButton("🗑 Delete Quality", callback_data="a:delq")
        ],
        [
            InlineKeyboardButton("🗑 Delete Episode", callback_data="a:dele"),
            InlineKeyboardButton("🖼 Poster Delete", callback_data="a:poster")
        ],
        [
            InlineKeyboardButton("➕ Category Add", callback_data="a:catadd"),
            InlineKeyboardButton("🗑 Category Delete", callback_data="a:catdel")
        ],
        [
            InlineKeyboardButton("🖼 Category DP", callback_data="a:catdp"),
            InlineKeyboardButton("📢 Channel Add", callback_data="a:chadd")
        ],
        [
            InlineKeyboardButton("🗑 Channel Delete", callback_data="a:chdel"),
            InlineKeyboardButton("🔁 Force Join", callback_data="a:force")
        ],
        [
            InlineKeyboardButton("🔥 Trending", callback_data="a:trend"),
            InlineKeyboardButton("📩 Requests", callback_data="a:req")
        ],
        [
            InlineKeyboardButton("⏳ Delete Time", callback_data="a:time"),
            InlineKeyboardButton("📣 Broadcast", callback_data="a:broadcast")
        ],
        [
            InlineKeyboardButton("📊 Stats", callback_data="a:stats"),
            InlineKeyboardButton("🕘 User History", callback_data="a:hist")
        ],
        [
            InlineKeyboardButton("🚫 Block User", callback_data="a:block"),
            InlineKeyboardButton("✅ Unblock User", callback_data="a:unblock")
        ],
        [
            InlineKeyboardButton("📤 Export Data", callback_data="a:export"),
            InlineKeyboardButton("📥 Import Data", callback_data="a:import")
        ],
        [
            InlineKeyboardButton("🖼 Bot Profile", callback_data="a:profile"),
            InlineKeyboardButton("💾 Backup Now", callback_data="a:backup")
        ],
        [InlineKeyboardButton("🔙 Home", callback_data="home")]
    ])


async def show_admin(q):
    top = sorted(data["views"].items(), key=lambda x: x[1], reverse=True)[:1]
    top_txt = ""
    if top:
        top_iid, top_cnt = top[0]
        top_txt = f"\n🔥 Top: {item_name(top_iid)} ({top_cnt} views)"
    text = (
        "🛠 ADMIN PANEL\n\n"
        f"👥 Users: {len(data['users'])}\n"
        f"🚫 Blocked: {len(data['blocked'])}\n"
        f"🎬 Items: {len(data['items'])}\n"
        f"📩 Requests: {len(data['requests'])}\n"
        f"📢 Channels: {len(data['channels'])}\n"
        f"🔁 Force Join: {'ON' if data.get('force_join', True) else 'OFF'}\n"
        f"⏳ Delete Time: {data['delete_time']} sec"
        f"{top_txt}"
    )
    await render(q, text, admin_menu())


# =====================================
# CATEGORY SCREEN
# =====================================

async def show_category(q, cat):
    if cat not in data["categories"]:
        await render(q, "❌ Category delete ho chuki hai.", main_menu(admin(q.from_user)))
        return
    rows = []
    for iid, item in data["items"].items():
        if item.get("cat") == cat:
            rows.append([InlineKeyboardButton(item_name(iid, item), callback_data="item:" + iid)])
    rows.append(back("home"))
    await render(
        q,
        "📂 " + data["categories"][cat] + "\n\n"
        + ("Content chuno:" if len(rows) > 1 else "❌ Abhi koi content available nahi hai."),
        kb(rows)
    )


# =====================================
# ITEM DETAILS
# =====================================

async def show_item(q, iid):
    item = get_item(iid)
    if not item:
        await render(q, "❌ Content nahi mila.", main_menu(admin(q.from_user)))
        return
    available = get_available_qualities(item)
    views = data["views"].get(iid, 0)
    caption = (
        f"🎬 {item_name(iid, item)}\n\n"
        f"📖 Story:\n{item.get('desc', '')}\n\n"
        f"⭐ Rating: {item.get('rating', 'Not Rated')}\n"
        f"👁 Views: {views}\n\n"
        f"📺 Available Quality:\n"
        f"{', '.join(available) if available else 'Coming Soon'}"
    )
    markup = kb([
        [InlineKeyboardButton("📺 Quality Chuno", callback_data="quality:" + iid)],
        [
            InlineKeyboardButton("📌 My List", callback_data="save:" + iid),
            InlineKeyboardButton("🔙 Back", callback_data="cat:" + item_cat(iid, item))
        ],
        [InlineKeyboardButton("🏠 Home", callback_data="home")]
    ])
    if item_poster(item):
        try:
            await q.message.delete()
        except TelegramError:
            pass
        try:
            await q.get_bot().send_photo(
                chat_id=q.from_user.id,
                photo=item_poster(item),
                caption=caption,
                reply_markup=markup
            )
        except TelegramError:
            await q.get_bot().send_message(
                q.from_user.id,
                caption,
                reply_markup=markup
            )
    else:
        await render(q, caption, markup)


# =====================================
# QUALITY SCREEN
# =====================================

async def show_quality(q, iid):
    item = get_item(iid)
    if not item:
        await render(q, "❌ Content nahi mila.", main_menu())
        return
    available = get_available_qualities(item)
    rows = []
    if available:
        rows.append([
            InlineKeyboardButton(x, callback_data=f"send:{iid}:{x}")
            for x in available
        ])
    rows.append(back("item:" + iid))
    await render(
        q,
        f"📺 {item_name(iid, item)}\n\n"
        + ("Quality Chuno:" if available else "❌ Koi quality available nahi hai."),
        kb(rows)
    )


# =====================================
# AUTO DELETE
# =====================================

async def auto_delete(bot, chat_id, message_id, seconds):
    await asyncio.sleep(seconds)
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramError:
        pass


# =====================================
# FORCE JOIN
# =====================================

async def check_join(bot, user_id):
    if not data.get("force_join", True):
        return True
    if not data["channels"]:
        return True
    for channel in data["channels"]:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status in ("left", "kicked"):
                return False
            if member.status == "restricted" and not member.is_member:
                return False
        except TelegramError:
            log.exception("Join verification error")
            return False
    return True


async def force_join(q, iid, quality):
    rows = []
    for channel in data["channels"]:
        try:
            chat = await q.get_bot().get_chat(channel)
            url = getattr(chat, "invite_link", None)
            if not url and chat.username:
                url = "https://t.me/" + chat.username
            if url:
                rows.append([InlineKeyboardButton("📢 Join " + channel, url=url)])
        except TelegramError:
            log.exception("Join link error")
    rows.append([InlineKeyboardButton("✅ Join Kar Liya", callback_data=f"send:{iid}:{quality}")])
    await render(
        q,
        "⚠️ Pehle Channel Join Karo!\n\n"
        "Sabhi channels join karne ke baad Join Kar Liya dabao.",
        kb(rows)
    )


# =====================================
# TRACKING
# =====================================

def track_view(user_id, iid, quality):
    data["views"][iid] = data["views"].get(iid, 0) + 1
    data["quality_views"][quality] = data["quality_views"].get(quality, 0) + 1
    hist = data["history"].setdefault(str(user_id), [])
    hist.append({
        "iid": iid,
        "quality": quality,
        "date": datetime.now().isoformat()
    })
    if len(hist) > 50:
        data["history"][str(user_id)] = hist[-50:]
    save()


# =====================================
# SEND EPISODES
# =====================================

async def send_episodes(q, context, iid, quality):
    item = get_item(iid)
    if not item:
        await render(q, "❌ Content available nahi hai.")
        return
    episodes = item.get("qualities", {}).get(quality, [])
    if not episodes:
        await render(q, "❌ Is quality mein episodes nahi hain.", kb([back("quality:" + iid)]))
        return
    if not admin(q.from_user):
        if not await check_join(context.bot, q.from_user.id):
            await force_join(q, iid, quality)
            return
    track_view(q.from_user.id, iid, quality)
    seconds = max(1, int(data.get("delete_time", 30)))
    try:
        await q.message.delete()
    except TelegramError:
        pass
    status = await context.bot.send_message(
        q.from_user.id,
        f"⏳ {item_name(iid, item)} - {quality}\n"
        f"Total Episodes: {len(episodes)}\n\nSending..."
    )
    success = 0
    for index, episode in enumerate(episodes, 1):
        try:
            if isinstance(episode, str):
                fid = episode
                kind = "video"
            else:
                fid = episode.get("file_id")
                kind = episode.get("kind", "video")
            caption = (
                f"🎬 {item_name(iid, item)}\n"
                f"📺 Quality: {quality}\n"
                f"🎞 Episode: {index}\n"
                f"⏳ Delete: {seconds} seconds"
            )
            if kind == "document":
                msg = await context.bot.send_document(q.from_user.id, fid, caption=caption)
            else:
                msg = await context.bot.send_video(q.from_user.id, fid, caption=caption)
            success += 1
            asyncio.create_task(auto_delete(context.bot, q.from_user.id, msg.message_id, seconds))
            await asyncio.sleep(0.15)
        except TelegramError:
            log.exception("Episode %s failed", index)
    try:
        await status.delete()
    except TelegramError:
        pass
    await context.bot.send_message(
        q.from_user.id,
        f"✅ Complete!\n\nSuccessful: {success}/{len(episodes)}",
        reply_markup=kb([
            [InlineKeyboardButton("🔙 Drama", callback_data="item:" + iid)],
            [InlineKeyboardButton("🏠 Home", callback_data="home")]
        ])
    )


# =====================================
# ADMIN LISTS
# =====================================

async def admin_item_list(q, action):
    rows = []
    for iid, item in data["items"].items():
        if action == "poster" and not item_poster(item):
            continue
        if action == "delete":
            cb = f"execute:delete:{iid}"
        else:
            cb = f"confirm:{action}:{iid}"
        label = f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}"
        rows.append([InlineKeyboardButton(label[:60], callback_data=cb)])
    rows.append(back("admin"))
    await render(q, "👇 Select karo:", kb(rows))


async def admin_category_list(q):
    rows = []
    for code, name in data["categories"].items():
        rows.append([InlineKeyboardButton("🗑 " + name, callback_data="confirm:cat:" + code)])
    rows.append(back("admin"))
    await render(q, "🗑 Category Delete:", kb(rows))


async def confirm_delete(q, action, key):
    if action == "cat":
        name = data["categories"].get(key, key)
    elif action == "ep":
        name = key
    else:
        item = get_item(key)
        name = item_name(key, item) if item else "Unknown"
    await render(
        q,
        f"⚠️ Confirm Delete?\n\n{name}",
        kb([
            [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"execute:{action}:{key}")],
            [InlineKeyboardButton("❌ Cancel", callback_data="admin")]
        ])
    )


# =====================================
# TRENDING
# =====================================

def get_trending():
    ranked = sorted(data["views"].items(), key=lambda x: x[1], reverse=True)
    return [(iid, cnt) for iid, cnt in ranked if get_item(iid)][:10]


async def show_trending(q):
    trending = get_trending()
    if not trending:
        await render(
            q,
            "🔥 TRENDING\n\nAbhi koi views nahi hain.",
            kb([back("home")])
        )
        return
    rows = []
    lines = ["🔥 TRENDING (Auto)\n"]
    for idx, (iid, cnt) in enumerate(trending, 1):
        item = get_item(iid)
        if not item:
            continue
        nm = item_name(iid, item)
        cat = data["categories"].get(item_cat(iid, item), item_cat(iid, item))
        lines.append(f"{idx}. [{cat}] {nm} — {cnt} views")
        rows.append([InlineKeyboardButton(f"{idx}. {nm}", callback_data="item:" + iid)])
    rows.append(back("home"))
    await render(q, "\n".join(lines), kb(rows))


# =====================================
# HISTORY
# =====================================

async def show_history(q, user_id):
    hist = data["history"].get(str(user_id), [])
    if not hist:
        await render(q, "🕘 HISTORY\n\nAbhi tak koi content nahi dekha.", kb([back("home")]))
        return
    lines = ["🕘 Your History\n"]
    rows = []
    for h in reversed(hist[-20:]):
        iid = h.get("iid")
        item = get_item(iid)
        nm = item_name(iid, item) if item else "Deleted"
        ql = h.get("quality", "")
        dt = h.get("date", "")[:10]
        lines.append(f"🎬 {nm} ({ql}) — {dt}")
        if item:
            rows.append([InlineKeyboardButton(nm, callback_data="item:" + iid)])
    rows.append(back("home"))
    await render(q, "\n".join(lines), kb(rows))


# =====================================
# STATS
# =====================================

async def show_stats(q):
    lines = ["📊 STATS\n"]
    lines.append(f"👥 Users: {len(data['users'])}")
    lines.append(f"🚫 Blocked: {len(data['blocked'])}")
    lines.append(f"🎬 Items: {len(data['items'])}")
    lines.append(f"📩 Requests: {len(data['requests'])}")
    lines.append(f"📢 Channels: {len(data['channels'])}\n")
    lines.append("🔥 TOP CONTENT:")
    top = get_trending()
    if top:
        for idx, (iid, cnt) in enumerate(top, 1):
            lines.append(f"{idx}. {item_name(iid)} — {cnt} views")
    else:
        lines.append("Abhi koi views nahi.")
    lines.append("\n📺 QUALITY VIEWS:")
    for ql in QUALITY_LIST:
        lines.append(f"{ql}: {data['quality_views'].get(ql, 0)}")
    await render(q, "\n".join(lines), kb([back("admin")]))


async def show_admin_history(q):
    rows = []
    lines = ["🕘 USER HISTORY\n"]
    for uid_str, hist in data["history"].items():
        if not hist:
            continue
        lines.append(f"👤 User {uid_str}: {len(hist)} items")
        rows.append([InlineKeyboardButton(f"👤 {uid_str} ({len(hist)})", callback_data="ahist:" + uid_str)])
    rows.append(back("admin"))
    if len(lines) == 1:
        lines.append("Abhi koi history nahi.")
    await render(q, "\n".join(lines[:40]), kb(rows))


# =====================================
# DELETE COMMAND
# =====================================

async def delete_command(update, context):
    if not admin(update.effective_user):
        return
    rows = []
    for code, name in data["categories"].items():
        rows.append([InlineKeyboardButton(name, callback_data="delcmd:cat:" + code)])
    rows.append([InlineKeyboardButton("🔙 Cancel", callback_data="home")])
    await update.message.reply_text(
        "🗑 DELETE SYSTEM\n\nPehle Category chuno:",
        reply_markup=kb(rows)
    )


async def delete_cmd_category(q, cat):
    if cat not in data["categories"]:
        await render(q, "❌ Category nahi mili.")
        return
    rows = []
    for iid, item in data["items"].items():
        if item.get("cat") == cat:
            rows.append([InlineKeyboardButton(item_name(iid, item), callback_data="delcmd:item:" + iid)])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="delcmd:home")])
    if len(rows) == 1:
        await render(q, "❌ Is category mein koi item nahi.", kb(rows))
        return
    await render(
        q,
        f"🗑 {data['categories'][cat]}\n\nKis item ka saara data delete karna hai?",
        kb(rows)
    )


async def delete_cmd_item(q, iid):
    item = get_item(iid)
    if not item:
        await render(q, "❌ Item nahi mila.", kb([back("delcmd:home")]))
        return
    await render(
        q,
        f"⚠️ Confirm Delete?\n\n"
        f"🎬 {item_name(iid, item)}\n"
        f"Category: {data['categories'].get(item_cat(iid, item), item_cat(iid, item))}\n"
        f"Qualities: {', '.join(get_available_qualities(item)) or 'None'}\n\n"
        f"Saara data delete ho jayega.",
        kb([
            [InlineKeyboardButton("✅ Yes, Delete", callback_data="delcmd:confirm:" + iid)],
            [InlineKeyboardButton("❌ Cancel", callback_data="delcmd:home")]
        ])
    )


async def delete_cmd_confirm(q, iid):
    item = get_item(iid)
    if not item:
        await render(q, "❌ Item nahi mila.", kb([back("delcmd:home")]))
        return
    nm = item_name(iid, item)
    if iid in data["items"]:
        del data["items"][iid]
    for user_id in data["mylist"]:
        data["mylist"][user_id] = [x for x in data["mylist"][user_id] if x != iid]
    data["views"].pop(iid, None)
    save()
    await render(
        q,
        f"✅ {nm} delete ho gaya.\n\nMy List se bhi remove ho gaya.",
        kb([back("delcmd:home")])
    )


# =====================================
# RANDOM + EXPORT + IMPORT + BACKUP
# =====================================

async def show_random(q):
    iids = list(data["items"].keys())
    if not iids:
        await render(q, "❌ Abhi koi content nahi hai.", kb([back("home")]))
        return
    iid = random.choice(iids)
    await show_item(q, iid)


async def export_data(q):
    try:
        text = json.dumps(data, indent=2, ensure_ascii=False)
        if len(text) > 3800:
            await render(
                q,
                "📤 Export data bahut bada hai (3800+ chars).\n"
                "MongoDB se direct copy karo.",
                kb([back("admin")])
            )
            return
        await render(q, "📤 EXPORT DATA:\n\n" + text, kb([back("admin")]))
    except Exception:
        log.exception("Export error")
        await render(q, "❌ Export error.", kb([back("admin")]))


async def backup_now(q, context):
    try:
        text = json.dumps(data, indent=2, ensure_ascii=False)
        fname = f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        with open("/tmp/" + fname, "w", encoding="utf-8") as f:
            f.write(text)
        chat_id = int(BACKUP_CHAT_ID) if BACKUP_CHAT_ID else q.from_user.id
        with open("/tmp/" + fname, "rb") as f:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=fname,
                caption=f"💾 Backup {datetime.now().isoformat()}"
            )
        await render(q, "✅ Backup admin ko bhej diya.", kb([back("admin")]))
    except Exception:
        log.exception("Backup error")
        await render(q, "❌ Backup fail hua.", kb([back("admin")]))


async def daily_backup_loop(app):
    while True:
        try:
            now = datetime.now()
            target = now.replace(hour=BACKUP_HOUR, minute=0, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait = (target - now).total_seconds()
            await asyncio.sleep(wait)
            chat_id = int(BACKUP_CHAT_ID) if BACKUP_CHAT_ID else data.get("admin_id")
            if not chat_id:
                continue
            text = json.dumps(data, indent=2, ensure_ascii=False)
            fname = f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            with open("/tmp/" + fname, "w", encoding="utf-8") as f:
                f.write(text)
            with open("/tmp/" + fname, "rb") as f:
                await app.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=fname,
                    caption="💾 Auto Daily Backup"
                )
        except Exception:
            log.exception("Daily backup error")
            await asyncio.sleep(3600)


# =====================================
# CANCEL FLOW
# =====================================

async def cancel_flow_cb(q, context):
    context.user_data.pop("flow", None)
    context.user_data.pop("waiting_search", None)
    context.user_data.pop("waiting_request", None)
    await render(q, "✅ Flow cancel ho gaya.", main_menu(admin(q.from_user)))


# =====================================
# CALLBACK HANDLER
# =====================================

async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data or ""
    try:
        await q.answer()
        if d == "cancel_flow":
            await cancel_flow_cb(q, context)
            return
        if d == "home":
            await show_home(q)
            return
        admin_actions = (
            "admin", "a:", "addcat:", "confirm:",
            "execute:", "edit:", "chdelete:", "ahist:",
            "delcmd:"
        )
        if d.startswith(admin_actions):
            if not admin(q.from_user):
                await q.answer("❌ Admin Only!", show_alert=True)
                return
        if d == "admin":
            await show_admin(q)
            return
        if d.startswith("cat:"):
            await show_category(q, d.split(":", 1)[1])
            return
        if d.startswith("item:"):
            await show_item(q, d.split(":", 1)[1])
            return
        if d.startswith("quality:"):
            await show_quality(q, d.split(":", 1)[1])
            return
        if d.startswith("send:"):
            _, iid, quality = d.split(":", 2)
            await send_episodes(q, context, iid, quality)
            return
        if d.startswith("save:"):
            iid = d.split(":", 1)[1]
            if not get_item(iid):
                await q.answer("Item nahi mila!", show_alert=True)
                return
            saved = data["mylist"].setdefault(str(q.from_user.id), [])
            if iid not in saved:
                saved.append(iid)
                save()
                await q.answer("📌 Saved!")
            else:
                await q.answer("Already saved!")
            return
        if d == "mylist":
            saved = data["mylist"].get(str(q.from_user.id), [])
            rows = []
            for iid in saved:
                item = get_item(iid)
                if item:
                    rows.append([
                        InlineKeyboardButton(item_name(iid, item), callback_data="item:" + iid),
                        InlineKeyboardButton("❌", callback_data="unsave:" + iid)
                    ])
            rows.append(back("home"))
            await render(
                q,
                "📌 MY LIST\n\n"
                + ("Saved items:" if rows and len(rows) > 1 else "List khali hai."),
                kb(rows)
            )
            return
        if d.startswith("unsave:"):
            iid = d.split(":", 1)[1]
            saved = data["mylist"].setdefault(str(q.from_user.id), [])
            if iid in saved:
                saved.remove(iid)
                save()
            await q.answer("Removed!")
            saved = data["mylist"].get(str(q.from_user.id), [])
            rows = []
            for x in saved:
                item = get_item(x)
                if item:
                    rows.append([
                        InlineKeyboardButton(item_name(x, item), callback_data="item:" + x),
                        InlineKeyboardButton("❌", callback_data="unsave:" + x)
                    ])
            rows.append(back("home"))
            await render(
                q,
                "📌 MY LIST\n\n"
                + ("Saved items:" if len(rows) > 1 else "List khali hai."),
                kb(rows)
            )
            return
        if d == "search":
            context.user_data["waiting_search"] = True
            await render(q, "🔍 Content ka naam bhejo:", kb([cancel_btn()]))
            return
        if d == "request":
            context.user_data["waiting_request"] = True
            await render(q, "📩 Content ka naam bhejo:", kb([cancel_btn()]))
            return
        if d == "trending":
            await show_trending(q)
            return
        if d == "history":
            await show_history(q, q.from_user.id)
            return
        if d == "random":
            await show_random(q)
            return
        if d.startswith("ahist:"):
            uid_str = d.split(":", 1)[1]
            await show_history(q, int(uid_str))
            return
        if d == "delcmd:home":
            rows = []
            for code, name in data["categories"].items():
                rows.append([InlineKeyboardButton(name, callback_data="delcmd:cat:" + code)])
            rows.append([InlineKeyboardButton("🔙 Cancel", callback_data="home")])
            await render(q, "🗑 DELETE SYSTEM\n\nPehle Category chuno:", kb(rows))
            return
        if d.startswith("delcmd:cat:"):
            cat = d.split(":", 2)[2]
            await delete_cmd_category(q, cat)
            return
        if d.startswith("delcmd:item:"):
            iid = d.split(":", 2)[2]
            await delete_cmd_item(q, iid)
            return
        if d.startswith("delcmd:confirm:"):
            iid = d.split(":", 2)[2]
            await delete_cmd_confirm(q, iid)
            return
        if d.startswith("a:"):
            action = d.split(":", 1)[1]
            if action == "add":
                rows = [
                    [InlineKeyboardButton(name, callback_data="addcat:" + code)]
                    for code, name in data["categories"].items()
                ]
                rows.append(back("admin"))
                await render(q, "➕ Category Chuno:", kb(rows))
                return
            if action == "adde":
                rows = []
                for iid, item in data["items"].items():
                    label = f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}"
                    rows.append([InlineKeyboardButton(label[:60], callback_data="adde:" + iid)])
                rows.append(back("admin"))
                if len(rows) == 1:
                    await render(q, "❌ Koi content nahi hai.", kb([back("admin")]))
                    return
                await render(q, "➕ Add Episode — Content chuno:", kb(rows))
                return
            if action == "copy":
                rows = []
                for iid, item in data["items"].items():
                    label = f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}"
                    rows.append([InlineKeyboardButton(label[:60], callback_data="copy:" + iid)])
                rows.append(back("admin"))
                await render(q, "📋 Copy Quality — Content chuno:", kb(rows))
                return
            if action == "edit":
                await admin_item_list(q, "edit")
                return
            if action == "delete":
                await admin_item_list(q, "delete")
                return
            if action == "delq":
                rows = []
                for iid, item in data["items"].items():
                    if get_available_qualities(item):
                        label = f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}"
                        rows.append([InlineKeyboardButton(label[:60], callback_data="delq:" + iid)])
                rows.append(back("admin"))
                await render(q, "🗑 Delete Quality — Content chuno:", kb(rows))
                return
            if action == "dele":
                rows = []
                for iid, item in data["items"].items():
                    if get_available_qualities(item):
                        label = f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}"
                        rows.append([InlineKeyboardButton(label[:60], callback_data="dele:" + iid)])
                rows.append(back("admin"))
                await render(q, "🗑 Delete Episode — Content chuno:", kb(rows))
                return
            if action == "poster":
                await admin_item_list(q, "poster")
                return
            if action == "catadd":
                context.user_data["flow"] = {"step": "newcat"}
                await render(q, "Format:\ncode | Button Naam\nExample: movie | 🎬 Movie", kb([cancel_btn()]))
                return
            if action == "catdel":
                await admin_category_list(q)
                return
            if action == "catdp":
                rows = []
                for code, name in data["categories"].items():
                    rows.append([InlineKeyboardButton(name, callback_data="catdp:" + code)])
                rows.append(back("admin"))
                await render(q, "🖼 Kis category ki DP set karni hai?", kb(rows))
                return
            if action == "chadd":
                context.user_data["flow"] = {"step": "newch"}
                await render(q, "📢 Channel username bhejo:\n@channel", kb([cancel_btn()]))
                return
            if action == "chdel":
                rows = [
                    [InlineKeyboardButton(c, callback_data="chdelete:" + str(i))]
                    for i, c in enumerate(data["channels"])
                ]
                rows.append(back("admin"))
                await render(q, "Channel Delete:", kb(rows))
                return
            if action == "force":
                data["force_join"] = not data.get("force_join", True)
                save()
                await render(
                    q,
                    f"🔁 Force Join: {'ON' if data['force_join'] else 'OFF'}",
                    kb([back("admin")])
                )
                return
            if action == "trend":
                await show_trending(q)
                return
            if action == "req":
                if not data["requests"]:
                    await render(q, "❌ Koi request nahi.", kb([back("admin")]))
                    return
                lines = ["📩 REQUESTS:\n"]
                rows = []
                for r in data["requests"][-30:]:
                    txt = r.get("text", "") if isinstance(r, dict) else str(r)
                    rid = r.get("id", "") if isinstance(r, dict) else ""
                    lines.append(f"- {txt}")
                    rows.append([InlineKeyboardButton("🗑 " + txt[:30], callback_data="confirm:req:" + rid)])
                rows.append(back("admin"))
                await render(q, "\n".join(lines), kb(rows))
                return
            if action == "time":
                context.user_data["flow"] = {"step": "time"}
                await render(q, "⏳ Delete time seconds mein bhejo:", kb([cancel_btn()]))
                return
            if action == "broadcast":
                context.user_data["flow"] = {"step": "broadcast"}
                await render(
                    q,
                    "📣 Broadcast message bhejo.\n"
                    "Text ya Photo (caption ke saath).",
                    kb([cancel_btn()])
                )
                return
            if action == "stats":
                await show_stats(q)
                return
            if action == "hist":
                await show_admin_history(q)
                return
            if action == "block":
                context.user_data["flow"] = {"step": "block_user"}
                await render(q, "🚫 Kis user ko block karna hai? User ID bhejo:", kb([cancel_btn()]))
                return
            if action == "unblock":
                context.user_data["flow"] = {"step": "unblock_user"}
                await render(q, "✅ Kis user ko unblock karna hai? User ID bhejo:", kb([cancel_btn()]))
                return
            if action == "export":
                await export_data(q)
                return
            if action == "import":
                context.user_data["flow"] = {"step": "import_data"}
                await render(
                    q,
                    "📥 Import ke liye JSON data bhejo.\nPura data JSON object.",
                    kb([cancel_btn()])
                )
                return
            if action == "profile":
                rows = [
                    [InlineKeyboardButton("🖼 Set Bot Photo", callback_data="prof:photo")],
                    [InlineKeyboardButton("✏️ Set About", callback_data="prof:about")],
                    back("admin")
                ]
                await render(q, "🖼 BOT PROFILE SETTINGS:", kb(rows))
                return
            if action == "backup":
                await backup_now(q, context)
                return
        if d.startswith("catdp:"):
            cat = d.split(":", 1)[1]
            context.user_data["flow"] = {"step": "catdp", "cat": cat}
            await render(
                q,
                f"🖼 {data['categories'].get(cat, cat)} ki DP bhejo (photo):",
                kb([cancel_btn()])
            )
            return
        if d == "prof:photo":
            context.user_data["flow"] = {"step": "bot_photo"}
            await render(q, "🖼 Bot ki photo bhejo:", kb([cancel_btn()]))
            return
        if d == "prof:about":
            context.user_data["flow"] = {"step": "bot_about"}
            await render(q, "✏️ Bot ka About text bhejo:", kb([cancel_btn()]))
            return
        if d.startswith("addcat:"):
            cat = d.split(":", 1)[1]
            if cat not in data["categories"]:
                await render(q, "❌ Category nahi mili.")
                return
            context.user_data["flow"] = {"step": "name", "cat": cat, "mode": "add"}
            await render(q, "✏️ Content ka naam bhejo:", kb([cancel_btn()]))
            return
        if d.startswith("adde:"):
            iid = d.split(":", 1)[1]
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            rows = [[InlineKeyboardButton(x, callback_data=f"addeq:{iid}:{x}")] for x in QUALITY_LIST]
            rows.append(back("admin"))
            await render(
                q,
                f"➕ {item_name(iid, item)}\n\n"
                f"Quality chuno (episodes add karne ke liye):",
                kb(rows)
            )
            return
        if d.startswith("addeq:"):
            _, iid, quality = d.split(":", 2)
            context.user_data["flow"] = {
                "step": "add_ep_file",
                "iid": iid,
                "quality": quality
            }
            await render(
                q,
                f"📹 {quality} ke episodes forward karo (bulk supported).\n"
                f"Done likho to save.",
                kb([cancel_btn()])
            )
            return
        if d.startswith("copy:"):
            iid = d.split(":", 1)[1]
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            rows = []
            for ql in get_available_qualities(item):
                rows.append([InlineKeyboardButton("From " + ql, callback_data=f"copyq:{iid}:{ql}")])
            rows.append(back("admin"))
            await render(q, "📋 Kis Quality se copy karna hai?", kb(rows))
            return
        if d.startswith("copyq:"):
            _, iid, quality = d.split(":", 2)
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            src = item.get("qualities", {}).get(quality, [])
            if not src:
                await render(q, "❌ Us quality mein episodes nahi hain.")
                return
            target = [x for x in QUALITY_LIST if x != quality and not item.get("qualities", {}).get(x)]
            if not target:
                await render(q, "✅ Saari quality already filled hai.", kb([back("admin")]))
                return
            rows = [[InlineKeyboardButton(x, callback_data=f"copyto:{iid}:{quality}:{x}")] for x in target]
            rows.append(back("admin"))
            await render(q, f"📋 {quality} se kis quality mein copy karein?", kb(rows))
            return
        if d.startswith("copyto:"):
            _, iid, src_q, dst_q = d.split(":", 3)
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            src = item.get("qualities", {}).get(src_q, [])
            if not src:
                await render(q, "❌ Source quality khali hai.")
                return
            item["qualities"][dst_q] = list(src)
            save()
            await render(q, f"✅ {src_q} se {dst_q} mein copy ho gaya ({len(src)} episodes).", kb([back("admin")]))
            return
        if d.startswith("delq:"):
            iid = d.split(":", 1)[1]
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            rows = []
            for ql in get_available_qualities(item):
                rows.append([InlineKeyboardButton("🗑 " + ql, callback_data=f"delqq:{iid}:{ql}")])
            rows.append(back("admin"))
            await render(q, f"🗑 {item_name(iid, item)}\n\nQuality chuno:", kb(rows))
            return
        if d.startswith("delqq:"):
            _, iid, quality = d.split(":", 2)
            await render(
                q,
                f"⚠️ Confirm Delete?\n\n{quality} quality ke saare episodes delete honge.",
                kb([
                    [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"delqqy:{iid}:{quality}")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="admin")]
                ])
            )
            return
        if d.startswith("delqqy:"):
            _, iid, quality = d.split(":", 2)
            item = get_item(iid)
            if item and quality in item.get("qualities", {}):
                item["qualities"][quality] = []
                save()
            await render(q, f"✅ {quality} delete ho gayi.", kb([back("admin")]))
            return
        if d.startswith("dele:"):
            iid = d.split(":", 1)[1]
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            rows = []
            for ql in get_available_qualities(item):
                rows.append([InlineKeyboardButton("📺 " + ql, callback_data=f"deleq:{iid}:{ql}")])
            rows.append(back("admin"))
            await render(q, f"🗑 {item_name(iid, item)}\n\nQuality chuno:", kb(rows))
            return
        if d.startswith("deleq:"):
            _, iid, quality = d.split(":", 2)
            item = get_item(iid)
            if not item:
                await render(q, "❌ Content nahi mila.")
                return
            eps = item.get("qualities", {}).get(quality, [])
            rows = []
            for idx, ep in enumerate(eps):
                rows.append([InlineKeyboardButton(f"Episode {idx+1}", callback_data=f"deleep:{iid}:{quality}:{idx}")])
            rows.append(back("admin"))
            if not rows or len(rows) == 1:
                await render(q, "❌ Is quality mein episodes nahi hain.", kb([back("admin")]))
                return
            await render(q, f"🗑 {item_name(iid, item)} — {quality}\nEpisode chuno:", kb(rows))
            return
        if d.startswith("deleep:"):
            _, iid, quality, idx = d.split(":", 3)
            idx = int(idx)
            await render(
                q,
                f"⚠️ Confirm Delete?\n\n{quality} — Episode {idx+1}",
                kb([
                    [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"delepy:{iid}:{quality}:{idx}")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="admin")]
                ])
            )
            return
        if d.startswith("delepy:"):
            _, iid, quality, idx = d.split(":", 3)
            idx = int(idx)
            item = get_item(iid)
            if item:
                eps = item.get("qualities", {}).get(quality, [])
                if 0 <= idx < len(eps):
                    eps.pop(idx)
                    save()
            await render(q, f"✅ Episode {idx+1} delete ho gaya.", kb([back("admin")]))
            return
        if d.startswith("confirm:"):
            _, action, key = d.split(":", 2)
            await confirm_delete(q, action, key)
            return
        if d.startswith("execute:"):
            _, action, key = d.split(":", 2)
            if action == "delete":
                if key in data["items"]:
                    del data["items"][key]
                    for user_id in data["mylist"]:
                        data["mylist"][user_id] = [
                            x for x in data["mylist"][user_id] if x != key
                        ]
                    data["views"].pop(key, None)
                    save()
            elif action == "cat":
                if key in data["categories"]:
                    del data["categories"][key]
                    removed = [
                        iid for iid, item in data["items"].items()
                        if item.get("cat") == key
                    ]
                    for iid in removed:
                        del data["items"][iid]
                        data["views"].pop(iid, None)
                    for user_id in data["mylist"]:
                        data["mylist"][user_id] = [
                            x for x in data["mylist"][user_id] if x not in removed
                        ]
                    save()
            elif action == "poster":
                if key in data["items"]:
                    data["items"][key]["poster"] = None
                    save()
            elif action == "req":
                new_reqs = []
                for r in data["requests"]:
                    rid = r.get("id", "") if isinstance(r, dict) else ""
                    if rid != key:
                        new_reqs.append(r)
                data["requests"] = new_reqs
                save()
            elif action == "edit":
                if key not in data["items"]:
                    await render(q, "❌ Item nahi mila.")
                    return
                context.user_data["flow"] = {"step": "edit", "iid": key}
                await render(q, "✏️ Nayi Story bhejo:", kb([cancel_btn()]))
                return
            await render(q, "✅ Delete operation complete!", kb([back("admin")]))
            return
        if d.startswith("chdelete:"):
            index = int(d.split(":", 1)[1])
            if 0 <= index < len(data["channels"]):
                data["channels"].pop(index)
                save()
            await render(q, "✅ Channel delete ho gaya.", kb([back("admin")]))
            return
        await q.answer("Unknown button!", show_alert=True)
    except Exception as e:
        log.exception("Button handler error")
        try:
            await q.answer("Error! Dobara try karo.", show_alert=True)
        except TelegramError:
            pass


# =====================================
# MESSAGE HANDLER
# =====================================

async def handle_message(update, context):
    try:
        msg = update.effective_message
        user = update.effective_user
        if not msg or not user:
            return
        if user.id in data.get("blocked", []):
            return
        add_user(user)
        txt = (msg.text or "").strip()
        if context.user_data.get("waiting_search"):
            context.user_data["waiting_search"] = False
            found = []
            for iid, item in data["items"].items():
                if txt.lower() in (item.get("name") or "").lower():
                    found.append((iid, item))
            rows = [
                [InlineKeyboardButton(
                    f"[{data['categories'].get(item_cat(iid, item), item_cat(iid, item))}] {item_name(iid, item)}",
                    callback_data="item:" + iid
                )]
                for iid, item in found[:50]
            ]
            rows.append(back("home"))
            await msg.reply_text("🔍 Search Results:", reply_markup=kb(rows))
            return
        if context.user_data.get("waiting_request"):
            context.user_data["waiting_request"] = False
            if not txt:
                await msg.reply_text("Naam text mein bhejo.")
                return
            request = {
                "id": uid(),
                "text": txt,
                "user": user.id,
                "date": datetime.now().isoformat(),
                "status": "Pending"
            }
            data["requests"].append(request)
            save()
            await msg.reply_text("✅ Request submit ho gayi! Status: Pending")
            if data.get("admin_id") and user.id != data.get("admin_id"):
                try:
                    await context.bot.send_message(
                        data["admin_id"],
                        f"📩 New Request:\n{txt}\nUser ID: {user.id}"
                    )
                except TelegramError:
                    pass
            return
        flow = context.user_data.get("flow")
        if not admin(user) or not flow:
            return
        step = flow.get("step")
        if step == "name":
            if not txt:
                await msg.reply_text("Naam text mein bhejo.")
                return
            key = make_key(flow["cat"], txt)
            existing = data["items"].get(key)
            flow["name"] = txt
            if existing:
                flow["iid"] = key
                flow["step"] = "quality_multi"
                await msg.reply_text(
                    f"✅ Ye content pehle se hai.\n\n"
                    f"Ab nayi Quality add karo (comma se): 480p, 720p, 1080p, 4K\n"
                    f"Ya 'all' likho."
                )
            else:
                flow["step"] = "desc"
                await msg.reply_text("📖 Story bhejo:")
            return
        if step == "desc":
            if not txt:
                await msg.reply_text("Story text bhejo.")
                return
            flow["desc"] = txt
            flow["step"] = "quality_multi"
            await msg.reply_text(
                "📺 Quality bhejo (ek ya zyada, comma se):\n"
                "Example: 480p, 720p, 1080p, 4K\nYa 'all' likho."
            )
            return
        if step == "quality_multi":
            raw = txt.lower().replace(" ", "")
            if raw == "all":
                qs = list(QUALITY_LIST)
            else:
                parts = [p.strip() for p in raw.split(",") if p.strip()]
                qs = []
                for p in parts:
                    if p in ("480", "720", "1080"):
                        p += "p"
                    if p.upper() == "4K":
                        p = "4K"
                    if p in QUALITY_LIST and p not in qs:
                        qs.append(p)
            if not qs:
                await msg.reply_text("❌ Valid quality bhejo (480p/720p/1080p/4K).")
                return
            flow["qualities"] = qs
            flow["step"] = "poster"
            await msg.reply_text("🖼 Poster bhejo ya skip likho:")
            return
        if step == "poster":
            cap = (msg.caption or "").strip().lower()
            txt2 = txt.lower().strip()
            if txt2 == "skip" or cap == "skip":
                poster = None
            elif msg.photo:
                poster = msg.photo[-1].file_id
            elif msg.document:
                poster = msg.document.file_id
            else:
                await msg.reply_text("Photo bhejo ya skip likho.")
                return
            key = make_key(flow["cat"], flow["name"])
            item = data["items"].get(key)
            if not item:
                item = {
                    "name": flow["name"],
                    "cat": flow["cat"],
                    "desc": flow.get("desc", ""),
                    "rating": "⭐ 9.0",
                    "poster": poster,
                    "qualities": {q: [] for q in QUALITY_LIST}
                }
                data["items"][key] = item
            else:
                if flow.get("desc"):
                    item["desc"] = flow["desc"]
                if poster:
                    item["poster"] = poster
            flow["iid"] = key
            flow["step"] = "pick_quality"
            save()
            rows = [[InlineKeyboardButton(x, callback_data=f"pickq:{x}")] for x in flow["qualities"]]
            await msg.reply_text(
                "✅ Details saved!\n\nAb kis quality ke episodes add karna hai?",
                reply_markup=kb(rows)
            )
            return
        if step == "add_ep_file":
            if txt.lower() == "done":
                iid = flow["iid"]
                quality = flow["quality"]
                item = get_item(iid)
                total = len(item["qualities"].get(quality, [])) if item else 0
                context.user_data.pop("flow", None)
                await msg.reply_text(
                    f"✅ Upload Complete!\n"
                    f"Drama: {item_name(iid, item)}\n"
                    f"Quality: {quality}\n"
                    f"Episodes: {total}",
                    reply_markup=kb([
                        [InlineKeyboardButton("🛠 Admin Panel", callback_data="admin")]
                    ])
                )
                return
            if msg.video:
                fid = msg.video.file_id
                kind = "video"
            elif msg.document:
                fid = msg.document.file_id
                kind = "document"
            else:
                await msg.reply_text("Video/document bhejo ya done likho.")
                return
            item = get_item(flow["iid"])
            if not item:
                await msg.reply_text("❌ Content nahi mila.")
                return
            if fid in all_episode_fids(item):
                await msg.reply_text("⚠️ Ye episode pehle se add hai. Duplicate skip.")
                return
            quality = flow["quality"]
            item["qualities"].setdefault(quality, [])
            item["qualities"][quality].append({"file_id": fid, "kind": kind})
            if not save():
                item["qualities"][quality].pop()
                await msg.reply_text("❌ Save error!")
                return
            total = len(item["qualities"][quality])
            await msg.reply_text(
                f"✅ Episode {total} saved ({quality})!\n"
                "Agla episode bhejo ya done likho."
            )
            return
        if step == "edit":
            iid = flow["iid"]
            if iid not in data["items"]:
                context.user_data.pop("flow", None)
                await msg.reply_text("❌ Content nahi mila.")
                return
            if not txt:
                await msg.reply_text("Story text mein bhejo.")
                return
            data["items"][iid]["desc"] = txt
            save()
            context.user_data.pop("flow", None)
            await msg.reply_text("✅ Story update ho gayi!")
            return
        if step == "newcat":
            try:
                code, name = [x.strip() for x in txt.split("|", 1)]
                if not code or not name:
                    raise ValueError()
                if code in data["categories"]:
                    await msg.reply_text("❌ Category already exists.")
                    return
                data["categories"][code] = name
                save()
                context.user_data.pop("flow", None)
                await msg.reply_text("✅ Category added!")
            except ValueError:
                await msg.reply_text("Format: code | Button Naam")
            return
        if step == "catdp":
            if not msg.photo:
                await msg.reply_text("Photo bhejo.")
                return
            cat = flow["cat"]
            poster = msg.photo[-1].file_id
            data.setdefault("category_dp", {})[cat] = poster
            save()
            context.user_data.pop("flow", None)
            await msg.reply_text("✅ Category DP set ho gayi!")
            return
        if step == "newch":
            channel = txt.strip()
            if "t.me/" in channel:
                channel = channel.split("t.me/")[-1]
                channel = channel.split("/")[0].split("?")[0]
            if not channel.startswith("@"):
                channel = "@" + channel
            try:
                member = await context.bot.get_chat_member(channel, context.bot.id)
                if member.status != "administrator":
                    await msg.reply_text("❌ Bot ko channel Admin banao.")
                    return
                if channel not in data["channels"]:
                    data["channels"].append(channel)
                save()
                context.user_data.pop("flow", None)
                await msg.reply_text("✅ Channel added!")
            except TelegramError:
                await msg.reply_text("❌ Channel verify nahi hua.")
            return
        if step == "time":
            try:
                seconds = int(txt)
                if not 1 <= seconds <= 86400:
                    raise ValueError()
                data["delete_time"] = seconds
                save()
                context.user_data.pop("flow", None)
                await msg.reply_text(f"✅ Delete time: {seconds} seconds")
            except ValueError:
                await msg.reply_text("❌ 1-86400 number bhejo.")
            return
        if step == "broadcast":
            context.user_data.pop("flow", None)
            success = 0
            failed = 0
            await msg.reply_text("📣 Broadcast starting...")
            if msg.photo:
                photo = msg.photo[-1].file_id
                caption = (msg.caption or txt or "")
                for user_id in list(data["users"]):
                    if user_id in data.get("blocked", []):
                        continue
                    try:
                        await context.bot.send_photo(user_id, photo, caption=caption)
                        success += 1
                    except TelegramError:
                        failed += 1
                    await asyncio.sleep(0.05)
            else:
                if not txt:
                    await msg.reply_text("Text ya photo bhejo.")
                    return
                for user_id in list(data["users"]):
                    if user_id in data.get("blocked", []):
                        continue
                    try:
                        await context.bot.send_message(user_id, "📣 Admin Message:\n\n" + txt)
                        success += 1
                    except TelegramError:
                        failed += 1
                    await asyncio.sleep(0.05)
            await msg.reply_text(
                f"✅ Broadcast complete!\nSuccess: {success}\nFailed: {failed}"
            )
            return
        if step == "block_user":
            try:
                target = int(txt)
                if target not in data["blocked"]:
                    data["blocked"].append(target)
                    save()
                context.user_data.pop("flow", None)
                await msg.reply_text(f"🚫 User {target} block ho gaya.")
            except ValueError:
                await msg.reply_text("❌ Valid user ID bhejo.")
            return
        if step == "unblock_user":
            try:
                target = int(txt)
                if target in data["blocked"]:
                    data["blocked"].remove(target)
                    save()
                context.user_data.pop("flow", None)
                await msg.reply_text(f"✅ User {target} unblock ho gaya.")
            except ValueError:
                await msg.reply_text("❌ Valid user ID bhejo.")
            return
        if step == "bot_photo":
            if not msg.photo:
                await msg.reply_text("Photo bhejo.")
                return
            data.setdefault("bot_profile", {})["photo"] = msg.photo[-1].file_id
            save()
            context.user_data.pop("flow", None)
            await msg.reply_text("✅ Bot profile photo saved!")
            return
        if step == "bot_about":
            if not txt:
                await msg.reply_text("About text bhejo.")
                return
            data.setdefault("bot_profile", {})["about"] = txt
            save()
            context.user_data.pop("flow", None)
            await msg.reply_text("✅ Bot about saved!")
            return
        if step == "import_data":
            try:
                new_data = json.loads(txt)
                if not isinstance(new_data, dict):
                    raise ValueError()
                base = default_data()
                for k, v in base.items():
                    new_data.setdefault(k, v)
                data.clear()
                data.update(new_data)
                save()
                context.user_data.pop("flow", None)
                await msg.reply_text("✅ Data import ho gaya!")
            except Exception:
                await msg.reply_text("❌ Invalid JSON. Dobara bhejo.")
            return
    except Exception as e:
        log.exception("Message error")
        try:
            await msg.reply_text("❌ Error aaya. Dobara try karo.")
        except Exception:
            pass


# =====================================
# PICK QUALITY CALLBACK
# =====================================

async def pick_quality_cb(update, context):
    q = update.callback_query
    d = q.data or ""
    try:
        await q.answer()
        if d.startswith("pickq:"):
            quality = d.split(":", 1)[1]
            flow = context.user_data.get("flow")
            if not flow or flow.get("step") != "pick_quality":
                await q.answer("Session expire, /start dabao.", show_alert=True)
                return
            flow["quality"] = quality
            flow["step"] = "add_ep_file"
            await render(
                q,
                f"📹 Ab {quality} ke episodes forward karo.\nDone likho to save.",
                kb([cancel_btn()])
            )
            return
    except Exception:
        log.exception("pick_quality_cb error")


# =====================================
# COMMANDS
# =====================================

async def start(update, context):
    try:
        user = update.effective_user
        if user.id in data.get("blocked", []):
            return
        add_user(user)
        if admin(user):
            data["admin_id"] = user.id
            save()
        await update.message.reply_text(
            "👋 Welcome to K-Drama Bot!\n\nApni category chuno:",
            reply_markup=main_menu(admin(user))
        )
    except Exception:
        log.exception("Start error")


async def admin_command(update, context):
    if not admin(update.effective_user):
        return
    data["admin_id"] = update.effective_user.id
    save()
    await update.message.reply_text("🛠 ADMIN PANEL", reply_markup=admin_menu())


async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text(
        "✅ Current operation cancelled.",
        reply_markup=main_menu(admin(update.effective_user))
    )


async def error_handler(update, context):
    log.error("Unhandled error", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("❌ Dobara try karo.")
    except Exception:
        pass


# =====================================
# RUN
# =====================================

def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("delete", delete_command))
    app.add_handler(CallbackQueryHandler(pick_quality_cb, pattern="^pickq:"))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))
    app.add_error_handler(error_handler)

    async def post_init(application):
        asyncio.create_task(daily_backup_loop(application))

    app.post_init = post_init
    print("K-Drama Bot Started!")
    print("Database: MongoDB")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
