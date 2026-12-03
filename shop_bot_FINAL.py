import os
import sqlite3
import html
from urllib.parse import urlparse
from datetime import datetime, timezone, timedelta
from functools import wraps

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    BotCommand,
    BotCommandScopeChat,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ============================================================
# CONFIG
# ============================================================

TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "bot.db")
VERSION = "V2.2 FINAL"

if not TOKEN:
    raise SystemExit("BOT_TOKEN is not set.")
if not OWNER_ID:
    raise SystemExit("OWNER_ID is not set.")

# ============================================================
# DATABASE
# ============================================================

def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA foreign_keys=ON")
    try:
        c.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    return c


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    c = db()

    c.executescript("""
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS admins(
        user_id INTEGER PRIMARY KEY,
        role TEXT NOT NULL DEFAULT 'manager',
        expires_at TEXT
    );

    CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        blocked INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_seen TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS packs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        price REAL NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        image_file_id TEXT NOT NULL,
        demo_url TEXT NOT NULL DEFAULT '',
        delivery_url TEXT NOT NULL DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        pack_id INTEGER NOT NULL,
        amount REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        payment_ref TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );
    """)

    # --------------------------------------------------------
    # V1 -> V2 DATABASE MIGRATION
    # CREATE TABLE IF NOT EXISTS does NOT add new columns to
    # an existing SQLite table, so explicitly add V2 columns.
    # --------------------------------------------------------
    user_cols = {
        row["name"]
        for row in c.execute("PRAGMA table_info(users)").fetchall()
    }
    if "last_seen" not in user_cols:
        c.execute(
            "ALTER TABLE users ADD COLUMN last_seen TEXT NOT NULL DEFAULT ''"
        )
        c.execute(
            "UPDATE users SET last_seen=created_at WHERE last_seen=''"
        )

    pack_cols = {
        row["name"]
        for row in c.execute("PRAGMA table_info(packs)").fetchall()
    }
    if "created_at" not in pack_cols:
        c.execute(
            "ALTER TABLE packs ADD COLUMN created_at TEXT NOT NULL DEFAULT ''"
        )
        c.execute(
            "UPDATE packs SET created_at=? WHERE created_at=''",
            (now_iso(),),
        )

    defaults = {
        "start_text": "👋 Welcome!\n\nChoose a product below.",
        "start_image_file_id": "",
        "upi": "",
        "qr_file_id": "",
        "maintenance": "0",
    }

    for k, v in defaults.items():
        c.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            (k, v),
        )

    c.commit()
    c.close()


def gs(key):
    c = db()
    r = c.execute(
        "SELECT value FROM settings WHERE key=?",
        (key,),
    ).fetchone()
    c.close()
    return r["value"] if r else ""


def ss(key, value):
    c = db()
    c.execute("""
        INSERT INTO settings(key,value)
        VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """, (key, value))
    c.commit()
    c.close()


# ============================================================
# ROLES / PERMISSIONS
# ============================================================

ROLES = {
    "manager": {
        "products",
        "payments",
        "users",
        "broadcast",
        "settings",
        "stats",
    },
    "support": {
        "payments",
        "users",
        "stats",
    },
}


def is_owner(uid):
    return uid == OWNER_ID


def admin_row(uid):
    c = db()
    r = c.execute(
        "SELECT * FROM admins WHERE user_id=?",
        (uid,),
    ).fetchone()
    c.close()
    return r


def is_admin(uid):
    if is_owner(uid):
        return True

    r = admin_row(uid)
    if not r:
        return False

    if not r["expires_at"]:
        return True

    try:
        return datetime.fromisoformat(r["expires_at"]) > datetime.now(timezone.utc)
    except ValueError:
        return False


def can(uid, section):
    if is_owner(uid):
        return True

    r = admin_row(uid)
    if not r or not is_admin(uid):
        return False

    return section in ROLES.get(r["role"], set())


def admin_only(fn):
    @wraps(fn)
    async def wrapper(update, ctx):
        uid = update.effective_user.id

        if not is_admin(uid):
            if update.callback_query:
                await update.callback_query.answer(
                    "Admin access only.",
                    show_alert=True,
                )
            elif update.message:
                await update.message.reply_text("⛔ Admin access only.")
            return

        return await fn(update, ctx)

    return wrapper


# ============================================================
# USER UI
# ============================================================

def user_keyboard():
    return ReplyKeyboardMarkup(
        [
            ["🛍 Products", "📦 My Orders"],
            ["ℹ️ Help"],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def packs_kb():
    c = db()
    rows = c.execute("""
        SELECT id,name,price
        FROM packs
        WHERE active=1
        ORDER BY id DESC
    """).fetchall()
    c.close()

    buttons = [
        [
            InlineKeyboardButton(
                f"{r['name']} — ₹{r['price']:g}",
                callback_data=f"pack:{r['id']}",
            )
        ]
        for r in rows
    ]

    if not buttons:
        buttons = [[
            InlineKeyboardButton(
                "No products available",
                callback_data="noop",
            )
        ]]

    buttons.append([
        InlineKeyboardButton("❌ Close", callback_data="close")
    ])

    return InlineKeyboardMarkup(buttons)


async def send_start(chat_id, ctx):
    text = gs("start_text") or "Welcome!"
    image = gs("start_image_file_id")

    if image:
        try:
            await ctx.bot.send_photo(
                chat_id,
                image,
                caption=text,
                reply_markup=packs_kb(),
            )
        except Exception:
            await ctx.bot.send_message(
                chat_id,
                text,
                reply_markup=packs_kb(),
            )
    else:
        await ctx.bot.send_message(
            chat_id,
            text,
            reply_markup=packs_kb(),
        )


def save_user(user):
    c = db()
    c.execute("""
        INSERT INTO users(
            user_id,username,first_name,created_at,last_seen
        )
        VALUES(?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            first_name=excluded.first_name,
            last_seen=excluded.last_seen
    """, (
        user.id,
        user.username or "",
        user.first_name or "",
        now_iso(),
        now_iso(),
    ))
    c.commit()
    c.close()


def user_blocked(uid):
    c = db()
    r = c.execute(
        "SELECT blocked FROM users WHERE user_id=?",
        (uid,),
    ).fetchone()
    c.close()
    return bool(r and r["blocked"])


def valid_url(value):
    value = (value or "").strip()
    if not value:
        return False
    try:
        scheme = urlparse(value).scheme.lower()
        return scheme in {"http", "https", "tg"}
    except Exception:
        return False


def user_allowed(uid):
    if is_admin(uid):
        return True
    if user_blocked(uid):
        return False
    return gs("maintenance") != "1"


def user_denial_reason(uid):
    if user_blocked(uid):
        return "⛔ You are blocked."
    if gs("maintenance") == "1" and not is_admin(uid):
        return "🔧 Bot is temporarily under maintenance. Please try again later."
    return ""


async def set_admin_commands_for(chat_id, enabled=True, bot=None):
    if bot is None:
        return
    default_commands = [
        BotCommand("start", "Open shop"),
        BotCommand("products", "Browse products"),
        BotCommand("orders", "My orders"),
        BotCommand("help", "Help"),
    ]
    admin_commands = default_commands + [
        BotCommand("admin", "Open admin panel"),
    ]
    try:
        await bot.set_my_commands(
            admin_commands if enabled else default_commands,
            scope=BotCommandScopeChat(chat_id=chat_id),
        )
    except Exception:
        pass


# ============================================================
# START / USER COMMANDS
# ============================================================

async def start(update, ctx):
    save_user(update.effective_user)

    denial = user_denial_reason(update.effective_user.id)
    if denial:
        await update.message.reply_text(denial)
        return
        return

    await update.message.reply_text(
        "Use the menu below 👇",
        reply_markup=user_keyboard(),
    )
    await send_start(update.effective_chat.id, ctx)


async def products_cmd(update, ctx):
    save_user(update.effective_user)

    denial = user_denial_reason(update.effective_user.id)
    if denial:
        await update.message.reply_text(denial)
        return

    await update.message.reply_text(
        "🛍 Choose a product:",
        reply_markup=packs_kb(),
    )


async def orders_cmd(update, ctx):
    save_user(update.effective_user)
    uid = update.effective_user.id

    denial = user_denial_reason(uid)
    if denial:
        await update.message.reply_text(denial)
        return

    c = db()
    rows = c.execute("""
        SELECT o.id,o.amount,o.status,o.payment_ref,
               p.name
        FROM orders o
        JOIN packs p ON p.id=o.pack_id
        WHERE o.user_id=?
        ORDER BY o.id DESC
        LIMIT 20
    """, (uid,)).fetchall()
    c.close()

    if not rows:
        await update.message.reply_text("📦 You have no orders.")
        return

    text = "📦 Your Orders\n\n"

    for r in rows:
        text += (
            f"#{r['id']} — {r['name']}\n"
            f"Amount: ₹{r['amount']:g}\n"
            f"Status: {r['status']}\n"
            f"UTR: {r['payment_ref'] or '-'}\n\n"
        )

    await update.message.reply_text(text)


async def help_cmd(update, ctx):
    denial = user_denial_reason(update.effective_user.id)
    if denial:
        await update.message.reply_text(denial)
        return

    await update.message.reply_text(
        "ℹ️ Help\n\n"
        "🛍 Products — browse products\n"
        "📦 My Orders — see your orders\n"
        "💳 Payment — pay the exact amount and send UTR/reference\n\n"
        "For support, contact the administrator."
    )


# ============================================================
# USER CALLBACKS
# ============================================================

async def user_cb(update, ctx):
    q = update.callback_query
    await q.answer()
    d = q.data

    if not is_admin(update.effective_user.id):
        denial = user_denial_reason(update.effective_user.id)
        if denial:
            await q.message.reply_text(denial)
            return

    if d == "noop":
        return

    if d == "close":
        try:
            await q.message.delete()
        except Exception:
            pass
        return

    if d == "cancel":
        ctx.user_data.pop("pending_pack", None)
        await q.message.reply_text("❌ Cancelled.")
        return

    if d == "back":
        await send_start(q.message.chat_id, ctx)
        return

    if d.startswith("pack:"):
        pid = int(d.split(":")[1])

        c = db()
        p = c.execute("""
            SELECT *
            FROM packs
            WHERE id=? AND active=1
        """, (pid,)).fetchone()
        c.close()

        if not p:
            await q.message.reply_text("❌ Product unavailable.")
            return

        buttons = []

        if p["demo_url"]:
            buttons.append([
                InlineKeyboardButton(
                    "🔗 Demo",
                    url=p["demo_url"],
                )
            ])

        buttons.append([
            InlineKeyboardButton(
                "💳 Buy Now",
                callback_data=f"buy:{pid}",
            )
        ])

        buttons.append([
            InlineKeyboardButton(
                "⬅️ Back",
                callback_data="back",
            )
        ])

        caption = (
            f"📦 {p['name']}\n\n"
            f"{p['description']}\n\n"
            f"💰 Price: ₹{p['price']:g}"
        )

        try:
            await q.message.reply_photo(
                p["image_file_id"],
                caption=caption,
                reply_markup=InlineKeyboardMarkup(buttons),
            )
        except Exception:
            await q.message.reply_text(
                caption,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=InlineKeyboardMarkup(buttons),
            )

        return

    if d.startswith("buy:"):
        pid = int(d.split(":")[1])

        c = db()
        p = c.execute("""
            SELECT *
            FROM packs
            WHERE id=? AND active=1
        """, (pid,)).fetchone()
        c.close()

        if not p:
            await q.message.reply_text("❌ Product unavailable.")
            return

        ctx.user_data["pending_pack"] = pid

        text = (
            f"💳 Payment for {p['name']}\n\n"
            f"Amount: ₹{p['price']:g}\n"
            f"UPI: {gs('upi') or 'Not configured'}\n\n"
            "Pay the exact amount and send your UTR/reference."
        )

        qr = gs("qr_file_id")

        if qr:
            await q.message.reply_photo(
                qr,
                caption=text,
            )
        else:
            await q.message.reply_text(text)

        await q.message.reply_text(
            "After payment, send the UTR/reference.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "❌ Cancel",
                        callback_data="cancel",
                    )
                ]
            ]),
        )


# ============================================================
# PAYMENT INPUT
# ============================================================

async def payment_input(update, ctx):
    if "pending_pack" not in ctx.user_data:
        return False

    if not update.message.text:
        await update.message.reply_text(
            "Please send the UTR/reference as text."
        )
        return True

    ref = update.message.text.strip()

    if len(ref) < 3:
        await update.message.reply_text(
            "❌ Please send a valid UTR/reference."
        )
        return True

    pid = ctx.user_data.pop("pending_pack")

    c = db()

    p = c.execute("""
        SELECT *
        FROM packs
        WHERE id=? AND active=1
    """, (pid,)).fetchone()

    if not p:
        c.close()
        await update.message.reply_text("❌ Product unavailable.")
        return True

    cur = c.execute("""
        INSERT INTO orders(
            user_id,pack_id,amount,payment_ref,created_at
        )
        VALUES(?,?,?,?,?)
    """, (
        update.effective_user.id,
        pid,
        p["price"],
        ref,
        now_iso(),
    ))

    oid = cur.lastrowid
    c.commit()
    c.close()

    await update.message.reply_text(
        f"🧾 Order #{oid} submitted.\nWaiting for payment approval."
    )

    admin_buttons = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Approve",
                callback_data=f"approve:{oid}",
            ),
            InlineKeyboardButton(
                "❌ Reject",
                callback_data=f"reject:{oid}",
            ),
        ]
    ])

    await ctx.bot.send_message(
        OWNER_ID,
        (
            "🧾 NEW PAYMENT\n\n"
            f"Order: #{oid}\n"
            f"User: {update.effective_user.id}\n"
            f"Username: @{update.effective_user.username or '-'}\n"
            f"Product: {p['name']}\n"
            f"Amount: ₹{p['price']:g}\n"
            f"UTR: {ref}"
        ),
        reply_markup=admin_buttons,
    )

    return True


# ============================================================
# ADMIN PANEL
# ============================================================

def admin_panel(uid):
    buttons = []

    if can(uid, "products"):
        buttons.append([
            InlineKeyboardButton(
                "📦 Products",
                callback_data="adm:products",
            ),
            InlineKeyboardButton(
                "💳 Orders",
                callback_data="adm:payments",
            ),
        ])

    if can(uid, "settings"):
        buttons.append([
            InlineKeyboardButton(
                "🖼 Start Settings",
                callback_data="adm:start",
            ),
            InlineKeyboardButton(
                "💰 Payment Settings",
                callback_data="adm:payment",
            ),
        ])

    if can(uid, "users"):
        buttons.append([
            InlineKeyboardButton(
                "👥 Users",
                callback_data="adm:users",
            )
        ])

    if can(uid, "broadcast"):
        buttons.append([
            InlineKeyboardButton(
                "📢 Broadcast",
                callback_data="adm:broadcast",
            )
        ])

    if can(uid, "stats"):
        buttons.append([
            InlineKeyboardButton(
                "📊 Stats",
                callback_data="adm:stats",
            )
        ])

    if is_owner(uid):
        buttons.append([
            InlineKeyboardButton(
                "👨‍💼 Admins",
                callback_data="adm:admins",
            ),
            InlineKeyboardButton(
                "🔧 Maintenance",
                callback_data="adm:maintenance",
            ),
        ])

    return InlineKeyboardMarkup(buttons)


@admin_only
async def admin(update, ctx):
    await update.message.reply_text(
        "⚙️ ADMIN CONTROL PANEL",
        reply_markup=admin_panel(update.effective_user.id),
    )


# ============================================================
# ADMIN CALLBACKS
# ============================================================

@admin_only
async def admin_cb(update, ctx):
    q = update.callback_query
    await q.answer()
    d = q.data
    uid = update.effective_user.id

    if d == "adm:panel":
        await q.edit_message_text(
            "⚙️ ADMIN CONTROL PANEL",
            reply_markup=admin_panel(uid),
        )
        return

    # ---------------- PRODUCTS ----------------

    if d == "adm:products":
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        c = db()
        rows = c.execute("""
            SELECT id,name,price,active
            FROM packs
            ORDER BY id DESC
        """).fetchall()
        c.close()

        text = "📦 PRODUCTS\n\n"

        if rows:
            for r in rows:
                text += (
                    f"#{r['id']} — {r['name']}\n"
                    f"₹{r['price']:g} — "
                    f"{'🟢 ON' if r['active'] else '🔴 OFF'}\n\n"
                )
        else:
            text += "No products yet."

        buttons = [[
            InlineKeyboardButton(
                "➕ Add Product",
                callback_data="addpack",
            )
        ]]

        for r in rows:
            buttons.append([
                InlineKeyboardButton(
                    f"✏️ Edit #{r['id']}",
                    callback_data=f"edit:{r['id']}",
                ),
                InlineKeyboardButton(
                    "🗑 Disable",
                    callback_data=f"del:{r['id']}",
                ),
            ])

            buttons.append([
                InlineKeyboardButton(
                    "🔴 Turn OFF" if r["active"] else "🟢 Turn ON",
                    callback_data=f"toggle:{r['id']}",
                )
            ])

        buttons.append([
            InlineKeyboardButton(
                "⬅️ Panel",
                callback_data="adm:panel",
            )
        ])

        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if d.startswith("toggle:"):
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        pid = int(d.split(":")[1])

        c = db()
        r = c.execute(
            "SELECT active FROM packs WHERE id=?",
            (pid,),
        ).fetchone()

        if not r:
            c.close()
            await q.answer(
                "Product not found.",
                show_alert=True,
            )
            return

        new_status = 0 if r["active"] else 1

        c.execute(
            "UPDATE packs SET active=? WHERE id=?",
            (new_status, pid),
        )
        c.commit()

        rows = c.execute("""
            SELECT id,name,price,active
            FROM packs
            ORDER BY id DESC
        """).fetchall()

        c.close()

        text = "📦 PRODUCTS\n\n"

        for x in rows:
            text += (
                f"#{x['id']} — {x['name']}\n"
                f"₹{x['price']:g} — "
                f"{'🟢 ON' if x['active'] else '🔴 OFF'}\n\n"
            )

        buttons = [[
            InlineKeyboardButton(
                "➕ Add Product",
                callback_data="addpack",
            )
        ]]

        for x in rows:
            buttons.append([
                InlineKeyboardButton(
                    f"✏️ Edit #{x['id']}",
                    callback_data=f"edit:{x['id']}",
                ),
                InlineKeyboardButton(
                    "🗑 Disable",
                    callback_data=f"del:{x['id']}",
                ),
            ])
            buttons.append([
                InlineKeyboardButton(
                    "🔴 Turn OFF" if x["active"] else "🟢 Turn ON",
                    callback_data=f"toggle:{x['id']}",
                )
            ])

        buttons.append([
            InlineKeyboardButton(
                "⬅️ Panel",
                callback_data="adm:panel",
            )
        ])

        await q.answer(
            "🟢 Product enabled."
            if new_status
            else "🔴 Product disabled."
        )

        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if d.startswith("del:"):
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        pid = int(d.split(":")[1])

        await q.edit_message_text(
            f"Disable product #{pid}?\n\n"
            "It will disappear from the user product list.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "✅ Confirm",
                        callback_data=f"delconfirm:{pid}",
                    ),
                    InlineKeyboardButton(
                        "❌ Cancel",
                        callback_data="adm:products",
                    ),
                ]
            ]),
        )
        return

    if d.startswith("delconfirm:"):
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        pid = int(d.split(":")[1])

        c = db()
        c.execute(
            "UPDATE packs SET active=0 WHERE id=?",
            (pid,),
        )
        c.commit()
        c.close()

        await q.answer("🔴 Product disabled.")
        await q.edit_message_text(
            "✅ Product disabled.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "📦 Products",
                        callback_data="adm:products",
                    )
                ]
            ]),
        )
        return

    if d.startswith("edit:"):
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        pid = int(d.split(":")[1])
        ctx.user_data["edit_pid"] = pid

        buttons = [
            [
                InlineKeyboardButton(
                    "Name",
                    callback_data="ef:name",
                ),
                InlineKeyboardButton(
                    "Price",
                    callback_data="ef:price",
                ),
            ],
            [
                InlineKeyboardButton(
                    "Description",
                    callback_data="ef:desc",
                ),
                InlineKeyboardButton(
                    "Image",
                    callback_data="ef:image",
                ),
            ],
            [
                InlineKeyboardButton(
                    "Demo URL",
                    callback_data="ef:demo",
                ),
                InlineKeyboardButton(
                    "Delivery URL",
                    callback_data="ef:delivery",
                ),
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Products",
                    callback_data="adm:products",
                )
            ],
        ]

        await q.edit_message_text(
            f"✏️ Edit Product #{pid}",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if d.startswith("ef:"):
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        field = d.split(":")[1]
        ctx.user_data["admin_action"] = f"edit_{field}"

        prompts = {
            "name": "Send new product name.",
            "price": "Send new price.",
            "desc": "Send new description.",
            "image": "Send new product image.",
            "demo": "Send demo URL or /clear.",
            "delivery": "Send delivery URL or /clear.",
        }

        await q.message.reply_text(prompts[field])
        return

    if d == "addpack":
        if not can(uid, "products"):
            await q.answer("No permission.", show_alert=True)
            return

        ctx.user_data["pack"] = {}
        ctx.user_data["admin_action"] = "pack_name"

        await q.message.reply_text(
            "➕ ADD PRODUCT\n\n"
            "1/6 Send product name."
        )
        return

    # ---------------- SETTINGS ----------------

    if d == "adm:start":
        if not can(uid, "settings"):
            await q.answer("No permission.", show_alert=True)
            return

        await q.edit_message_text(
            "🖼 START SETTINGS\n\n"
            f"Text: {gs('start_text')}\n\n"
            f"Image: {'SET' if gs('start_image_file_id') else 'NOT SET'}",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "📝 Change Text",
                        callback_data="set:starttext",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🖼 Change Image",
                        callback_data="set:startimage",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Panel",
                        callback_data="adm:panel",
                    )
                ],
            ]),
        )
        return

    if d == "adm:payment":
        if not can(uid, "settings"):
            await q.answer("No permission.", show_alert=True)
            return

        await q.edit_message_text(
            "💰 PAYMENT SETTINGS\n\n"
            f"UPI: {gs('upi') or 'NOT SET'}\n"
            f"QR: {'SET' if gs('qr_file_id') else 'NOT SET'}",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "💰 Change UPI",
                        callback_data="set:upi",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🖼 Change QR",
                        callback_data="set:qr",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Panel",
                        callback_data="adm:panel",
                    )
                ],
            ]),
        )
        return

    if d.startswith("set:"):
        if not can(uid, "settings"):
            await q.answer("No permission.", show_alert=True)
            return

        key = d.split(":")[1]

        mapping = {
            "starttext": "start_text",
            "startimage": "start_image",
            "upi": "upi",
            "qr": "qr",
        }

        action = mapping[key]
        ctx.user_data["admin_action"] = action

        prompts = {
            "start_text": "Send new start message.",
            "start_image": "Send new start image.",
            "upi": "Send UPI ID.",
            "qr": "Send QR image.",
        }

        await q.message.reply_text(prompts[action])
        return

    # ---------------- USERS ----------------

    if d == "adm:users":
        if not can(uid, "users"):
            await q.answer("No permission.", show_alert=True)
            return

        c = db()

        total = c.execute(
            "SELECT COUNT(*) c FROM users"
        ).fetchone()["c"]

        rows = c.execute("""
            SELECT user_id,username,blocked
            FROM users
            ORDER BY last_seen DESC
            LIMIT 30
        """).fetchall()

        c.close()

        text = f"👥 USERS: {total}\n\n"

        for r in rows:
            text += (
                f"{r['user_id']} | "
                f"@{r['username'] or '-'} | "
                f"{'🔴 BLOCKED' if r['blocked'] else '🟢 ACTIVE'}\n"
            )

        buttons = []

        for r in rows:
            buttons.append([
                InlineKeyboardButton(
                    (
                        "🔓 Unblock "
                        if r["blocked"]
                        else "🚫 Block "
                    ) + str(r["user_id"]),
                    callback_data=f"user:{r['user_id']}",
                )
            ])

        buttons.append([
            InlineKeyboardButton(
                "🔎 Search User",
                callback_data="searchuser",
            )
        ])

        buttons.append([
            InlineKeyboardButton(
                "⬅️ Panel",
                callback_data="adm:panel",
            )
        ])

        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if d == "searchuser":
        if not can(uid, "users"):
            await q.answer("No permission.", show_alert=True)
            return

        ctx.user_data["admin_action"] = "search_user"
        await q.message.reply_text(
            "Send numeric Telegram user ID."
        )
        return

    if d.startswith("user:"):
        if not can(uid, "users"):
            await q.answer("No permission.", show_alert=True)
            return

        tid = int(d.split(":")[1])

        if tid == OWNER_ID:
            await q.answer(
                "Owner cannot be blocked.",
                show_alert=True,
            )
            return

        c = db()
        r = c.execute(
            "SELECT blocked FROM users WHERE user_id=?",
            (tid,),
        ).fetchone()

        if not r:
            c.close()
            await q.answer(
                "User not found.",
                show_alert=True,
            )
            return

        new_status = 0 if r["blocked"] else 1

        c.execute(
            "UPDATE users SET blocked=? WHERE user_id=?",
            (new_status, tid),
        )
        c.commit()
        c.close()

        await q.answer(
            "🔓 User unblocked."
            if not new_status
            else "🚫 User blocked."
        )
        return

    # ---------------- ORDERS ----------------

    if d == "adm:payments":
        if not can(uid, "payments"):
            await q.answer("No permission.", show_alert=True)
            return

        c = db()

        rows = c.execute("""
            SELECT
                o.id,
                o.user_id,
                o.amount,
                o.status,
                o.payment_ref,
                p.name
            FROM orders o
            JOIN packs p ON p.id=o.pack_id
            ORDER BY o.id DESC
            LIMIT 30
        """).fetchall()

        c.close()

        text = "💳 ORDERS\n\n"

        if not rows:
            text += "No orders."
        else:
            for r in rows:
                text += (
                    f"#{r['id']} | {r['status']}\n"
                    f"User: {r['user_id']}\n"
                    f"Product: {r['name']}\n"
                    f"Amount: ₹{r['amount']:g}\n"
                    f"UTR: {r['payment_ref'] or '-'}\n\n"
                )

        buttons = []
        for r in rows:
            if r["status"] == "pending":
                buttons.append([
                    InlineKeyboardButton(
                        f"✅ Approve #{r['id']}",
                        callback_data=f"approve:{r['id']}",
                    ),
                    InlineKeyboardButton(
                        f"❌ Reject #{r['id']}",
                        callback_data=f"reject:{r['id']}",
                    ),
                ])

        buttons.append([
            InlineKeyboardButton(
                "🔄 Refresh",
                callback_data="adm:payments",
            ),
            InlineKeyboardButton(
                "⬅️ Panel",
                callback_data="adm:panel",
            ),
        ])

        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    # ---------------- STATS ----------------

    if d == "adm:stats":
        if not can(uid, "stats"):
            await q.answer("No permission.", show_alert=True)
            return

        c = db()

        users = c.execute(
            "SELECT COUNT(*) c FROM users"
        ).fetchone()["c"]

        orders = c.execute(
            "SELECT COUNT(*) c FROM orders"
        ).fetchone()["c"]

        pending = c.execute("""
            SELECT COUNT(*) c
            FROM orders
            WHERE status='pending'
        """).fetchone()["c"]

        approved = c.execute("""
            SELECT COUNT(*) c
            FROM orders
            WHERE status='approved'
        """).fetchone()["c"]

        revenue = c.execute("""
            SELECT COALESCE(SUM(amount),0) s
            FROM orders
            WHERE status='approved'
        """).fetchone()["s"]

        products = c.execute("""
            SELECT COUNT(*) c
            FROM packs
            WHERE active=1
        """).fetchone()["c"]

        c.close()

        await q.edit_message_text(
            "📊 BOT STATS\n\n"
            f"👥 Users: {users}\n"
            f"📦 Active Products: {products}\n"
            f"🧾 Orders: {orders}\n"
            f"⏳ Pending: {pending}\n"
            f"✅ Approved: {approved}\n"
            f"💰 Revenue: ₹{revenue:g}",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "⬅️ Panel",
                        callback_data="adm:panel",
                    )
                ]
            ]),
        )
        return

    # ---------------- BROADCAST ----------------

    if d == "adm:broadcast":
        if not can(uid, "broadcast"):
            await q.answer("No permission.", show_alert=True)
            return

        ctx.user_data["admin_action"] = "broadcast"

        await q.message.reply_text(
            "📢 Send the broadcast message.\n"
            "Text or image + caption is supported."
        )
        return

    # ---------------- ADMINS ----------------

    if d == "adm:admins":
        if not is_owner(uid):
            await q.answer("Owner only.", show_alert=True)
            return

        c = db()
        rows = c.execute("""
            SELECT user_id,role,expires_at
            FROM admins
            ORDER BY user_id
        """).fetchall()
        c.close()

        text = "👨‍💼 ADMINS\n\n"

        if rows:
            for r in rows:
                text += (
                    f"ID: {r['user_id']}\n"
                    f"Role: {r['role']}\n"
                    f"Expires: {r['expires_at'] or 'Never'}\n\n"
                )
        else:
            text += "No additional admins."

        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "➕ Add Admin",
                        callback_data="admin:add",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⏳ Extend Admin",
                        callback_data="admin:extend",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "❌ Remove Admin",
                        callback_data="admin:remove",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Panel",
                        callback_data="adm:panel",
                    )
                ],
            ]),
        )
        return

    if d.startswith("admin:"):
        if not is_owner(uid):
            await q.answer("Owner only.", show_alert=True)
            return

        action = d.split(":")[1]
        ctx.user_data["admin_action"] = f"admin_{action}"

        prompts = {
            "add": (
                "Format:\n"
                "ID role days\n\n"
                "Example:\n"
                "123456789 manager 30\n\n"
                "Roles: manager / support"
            ),
            "extend": (
                "Format:\n"
                "ID days\n\n"
                "Example:\n"
                "123456789 30"
            ),
            "remove": "Send numeric Telegram ID.",
        }

        await q.message.reply_text(prompts[action])
        return

    # ---------------- MAINTENANCE ----------------

    if d == "adm:maintenance":
        if not is_owner(uid):
            await q.answer("Owner only.", show_alert=True)
            return

        current = gs("maintenance") == "1"
        new_value = "0" if current else "1"
        ss("maintenance", new_value)

        await q.answer(
            "🔧 Maintenance ON"
            if new_value == "1"
            else "🟢 Maintenance OFF"
        )

        await q.edit_message_text(
            "🔧 MAINTENANCE\n\n"
            f"Status: {'🔴 ON' if new_value == '1' else '🟢 OFF'}\n\n"
            "When ON, normal users cannot use the bot.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "⬅️ Panel",
                        callback_data="adm:panel",
                    )
                ]
            ]),
        )
        return

    # ---------------- APPROVE / REJECT ----------------

    if d.startswith(("approve:", "reject:")):
        if not can(uid, "payments"):
            await q.answer("No permission.", show_alert=True)
            return

        oid = int(d.split(":")[1])
        status = (
            "approved"
            if d.startswith("approve:")
            else "rejected"
        )

        c = db()

        order = c.execute("""
            SELECT
                o.*,
                p.name,
                p.delivery_url
            FROM orders o
            JOIN packs p ON p.id=o.pack_id
            WHERE o.id=?
        """, (oid,)).fetchone()

        if not order:
            c.close()
            await q.answer(
                "Order not found.",
                show_alert=True,
            )
            return

        if order["status"] != "pending":
            c.close()
            await q.answer(
                f"Already {order['status']}.",
                show_alert=True,
            )
            return

        c.execute(
            "UPDATE orders SET status=? WHERE id=?",
            (status, oid),
        )
        c.commit()
        c.close()

        if status == "approved":
            msg = (
                f"✅ Order #{oid} approved!\n\n"
                f"📦 Product: {order['name']}\n\n"
                "Delivery:\n"
                f"{order['delivery_url'] or 'Delivery link is not configured.'}"
            )
        else:
            msg = f"❌ Order #{oid} rejected."

        try:
            await ctx.bot.send_message(
                order["user_id"],
                msg,
            )
        except Exception:
            pass

        await q.edit_message_text(
            f"Order #{oid}: {status}"
        )
        return


# ============================================================
# ADMIN TEXT / PHOTO INPUT
# ============================================================

async def admin_input(update, ctx):
    uid = update.effective_user.id

    if not is_admin(uid):
        return False

    action = ctx.user_data.get("admin_action")

    if not action:
        return False

    # ---------------- BROADCAST ----------------

    if action == "broadcast":
        if not can(uid, "broadcast"):
            return True

        c = db()
        users = c.execute("""
            SELECT user_id
            FROM users
            WHERE blocked=0
        """).fetchall()
        c.close()

        sent = 0
        failed = 0

        for r in users:
            try:
                if update.message.photo:
                    await ctx.bot.send_photo(
                        r["user_id"],
                        update.message.photo[-1].file_id,
                        caption=update.message.caption or "",
                    )
                elif update.message.text:
                    await ctx.bot.send_message(
                        r["user_id"],
                        update.message.text,
                    )
                else:
                    continue

                sent += 1
            except Exception:
                failed += 1

        ctx.user_data.pop("admin_action", None)

        await update.message.reply_text(
            "📢 Broadcast finished.\n\n"
            f"Sent: {sent}\n"
            f"Failed: {failed}"
        )

        return True

    # ---------------- START / PAYMENT SETTINGS ----------------

    if action == "start_text":
        if not can(uid, "settings"):
            return True

        if not update.message.text:
            await update.message.reply_text("Send text.")
            return True

        ss("start_text", update.message.text)
        ctx.user_data.pop("admin_action", None)

        await update.message.reply_text(
            "✅ Start message updated."
        )
        return True

    if action == "start_image":
        if not can(uid, "settings"):
            return True

        if not update.message.photo:
            await update.message.reply_text(
                "Send an image."
            )
            return True

        ss(
            "start_image_file_id",
            update.message.photo[-1].file_id,
        )
        ctx.user_data.pop("admin_action", None)

        await update.message.reply_text(
            "✅ Start image updated."
        )
        return True

    if action == "upi":
        if not can(uid, "settings"):
            return True

        if not update.message.text:
            await update.message.reply_text(
                "Send UPI ID."
            )
            return True

        ss("upi", update.message.text.strip())
        ctx.user_data.pop("admin_action", None)

        await update.message.reply_text(
            "✅ UPI updated."
        )
        return True

    if action == "qr":
        if not can(uid, "settings"):
            return True

        if not update.message.photo:
            await update.message.reply_text(
                "Send QR image."
            )
            return True

        ss(
            "qr_file_id",
            update.message.photo[-1].file_id,
        )
        ctx.user_data.pop("admin_action", None)

        await update.message.reply_text(
            "✅ QR updated."
        )
        return True

    # ---------------- ADMIN MANAGEMENT ----------------

    if action.startswith("admin_"):
        if not is_owner(uid):
            return True

        parts = (update.message.text or "").split()
        typ = action[6:]

        if typ == "remove":
            if len(parts) != 1:
                await update.message.reply_text(
                    "Send numeric ID."
                )
                return True

            try:
                tid = int(parts[0])
            except ValueError:
                await update.message.reply_text(
                    "Invalid ID."
                )
                return True

            c = db()
            c.execute(
                "DELETE FROM admins WHERE user_id=?",
                (tid,),
            )
            c.commit()
            c.close()

            ctx.user_data.pop("admin_action", None)

            await set_admin_commands_for(
                tid,
                enabled=False,
                bot=ctx.bot,
            )

            await update.message.reply_text(
                "✅ Admin removed."
            )
            return True

        if typ == "add":
            if len(parts) != 3:
                await update.message.reply_text(
                    "Format: ID role days"
                )
                return True

            try:
                tid = int(parts[0])
                days = int(parts[2])
            except ValueError:
                await update.message.reply_text(
                    "Invalid ID/days."
                )
                return True

            role = parts[1].lower()

            if role not in ROLES or days < 1:
                await update.message.reply_text(
                    "Role must be manager/support and days >= 1."
                )
                return True

            exp = (
                datetime.now(timezone.utc)
                + timedelta(days=days)
            )

            c = db()
            c.execute("""
                INSERT OR REPLACE INTO admins(
                    user_id,role,expires_at
                )
                VALUES(?,?,?)
            """, (
                tid,
                role,
                exp.isoformat(),
            ))
            c.commit()
            c.close()

            ctx.user_data.pop("admin_action", None)

            await set_admin_commands_for(
                tid,
                enabled=True,
                bot=ctx.bot,
            )

            await update.message.reply_text(
                f"✅ Admin added.\nExpires: {exp.isoformat()}"
            )
            return True

        if typ == "extend":
            if len(parts) != 2:
                await update.message.reply_text(
                    "Format: ID days"
                )
                return True

            try:
                tid = int(parts[0])
                days = int(parts[1])
            except ValueError:
                await update.message.reply_text(
                    "Invalid ID/days."
                )
                return True

            c = db()
            r = c.execute("""
                SELECT expires_at
                FROM admins
                WHERE user_id=?
            """, (tid,)).fetchone()

            if not r:
                c.close()
                await update.message.reply_text(
                    "Admin not found."
                )
                return True

            base = datetime.now(timezone.utc)

            if r["expires_at"]:
                try:
                    old = datetime.fromisoformat(
                        r["expires_at"]
                    )
                    base = max(base, old)
                except ValueError:
                    pass

            exp = base + timedelta(days=days)

            c.execute("""
                UPDATE admins
                SET expires_at=?
                WHERE user_id=?
            """, (exp.isoformat(), tid))

            c.commit()
            c.close()

            ctx.user_data.pop("admin_action", None)

            await update.message.reply_text(
                f"✅ Extended until {exp.isoformat()}."
            )
            return True

    # ---------------- SEARCH USER ----------------

    if action == "search_user":
        if not can(uid, "users"):
            return True

        try:
            tid = int(
                update.message.text.strip()
            )
        except (ValueError, AttributeError):
            await update.message.reply_text(
                "Send numeric ID."
            )
            return True

        c = db()

        user = c.execute("""
            SELECT *
            FROM users
            WHERE user_id=?
        """, (tid,)).fetchone()

        orders = c.execute("""
            SELECT
                o.id,
                o.amount,
                o.status,
                p.name
            FROM orders o
            JOIN packs p ON p.id=o.pack_id
            WHERE o.user_id=?
            ORDER BY o.id DESC
        """, (tid,)).fetchall()

        c.close()

        if not user:
            await update.message.reply_text(
                "❌ User not found."
            )
        else:
            text = (
                "👤 USER\n\n"
                f"ID: {user['user_id']}\n"
                f"Username: @{user['username'] or '-'}\n"
                f"Name: {user['first_name'] or '-'}\n"
                f"Status: "
                f"{'BLOCKED' if user['blocked'] else 'ACTIVE'}\n"
                f"Orders: {len(orders)}\n\n"
            )

            for o in orders[:15]:
                text += (
                    f"#{o['id']} | "
                    f"{o['name']} | "
                    f"₹{o['amount']:g} | "
                    f"{o['status']}\n"
                )

            await update.message.reply_text(text)

        ctx.user_data.pop("admin_action", None)
        return True

    # ---------------- EDIT PRODUCT ----------------

    if action.startswith("edit_"):
        if not can(uid, "products"):
            return True

        pid = ctx.user_data.get("edit_pid")

        if not pid:
            return True

        field = action[5:]

        if field == "image":
            if not update.message.photo:
                await update.message.reply_text(
                    "Send image."
                )
                return True

            value = update.message.photo[-1].file_id

        elif field == "price":
            try:
                value = float(
                    update.message.text.strip()
                )
            except (ValueError, AttributeError):
                await update.message.reply_text(
                    "Send numeric price."
                )
                return True

            if value < 0:
                await update.message.reply_text(
                    "Price cannot be negative."
                )
                return True

        else:
            value = update.message.text or ""
            value = value.strip()

            if value == "/clear":
                value = ""

            if field == "name" and (not value or len(value) > 100):
                await update.message.reply_text(
                    "Name must be 1-100 characters, or /clear."
                )
                return True

            if field in {"demo", "delivery"} and value and not valid_url(value):
                await update.message.reply_text(
                    "Send a valid http/https URL, or /clear."
                )
                return True

        columns = {
            "name": "name",
            "price": "price",
            "desc": "description",
            "image": "image_file_id",
            "demo": "demo_url",
            "delivery": "delivery_url",
        }

        column = columns[field]

        c = db()
        c.execute(
            f"UPDATE packs SET {column}=? WHERE id=?",
            (value, pid),
        )
        c.commit()
        c.close()

        ctx.user_data.pop("admin_action", None)
        ctx.user_data.pop("edit_pid", None)

        await update.message.reply_text(
            "✅ Product updated."
        )
        return True

    # ---------------- ADD PRODUCT ----------------

    if action.startswith("pack_"):
        if not can(uid, "products"):
            return True

        p = ctx.user_data.setdefault(
            "pack",
            {},
        )

        if action == "pack_name":
            if not update.message.text or not update.message.text.strip():
                await update.message.reply_text(
                    "Send a valid product name."
                )
                return True

            name = update.message.text.strip()
            if len(name) > 100:
                await update.message.reply_text(
                    "Product name must be 100 characters or less."
                )
                return True

            p["name"] = name
            ctx.user_data["admin_action"] = "pack_price"

            await update.message.reply_text(
                "2/6 Send price."
            )
            return True

        if action == "pack_price":
            try:
                price = float(
                    update.message.text.strip()
                )
            except (ValueError, AttributeError):
                await update.message.reply_text(
                    "Enter numeric price."
                )
                return True

            if price < 0:
                await update.message.reply_text(
                    "Price cannot be negative."
                )
                return True

            p["price"] = price
            ctx.user_data["admin_action"] = "pack_desc"

            await update.message.reply_text(
                "3/6 Send description."
            )
            return True

        if action == "pack_desc":
            if not update.message.text:
                await update.message.reply_text(
                    "Send a description, or send /skip."
                )
                return True

            p["description"] = (
                "" if update.message.text.strip() == "/skip"
                else update.message.text.strip()
            )

            ctx.user_data["admin_action"] = "pack_image"

            await update.message.reply_text(
                "4/6 Send product image."
            )
            return True

        if action == "pack_image":
            if not update.message.photo:
                await update.message.reply_text(
                    "Send an image."
                )
                return True

            p["image_file_id"] = (
                update.message.photo[-1].file_id
            )

            ctx.user_data["admin_action"] = "pack_demo"

            await update.message.reply_text(
                "5/6 Send demo URL or /skip."
            )
            return True

        if action == "pack_demo":
            t = (update.message.text or "").strip()

            if t != "/skip" and not valid_url(t):
                await update.message.reply_text(
                    "Send a valid http/https URL, or /skip."
                )
                return True

            p["demo_url"] = "" if t == "/skip" else t
            ctx.user_data["admin_action"] = "pack_delivery"

            await update.message.reply_text(
                "6/6 Send delivery URL or /skip."
            )
            return True

        if action == "pack_delivery":
            t = (update.message.text or "").strip()

            if t != "/skip" and not valid_url(t):
                await update.message.reply_text(
                    "Send a valid http/https URL, or /skip."
                )
                return True

            p["delivery_url"] = "" if t == "/skip" else t

            try:
                c = db()

                c.execute("""
                    INSERT INTO packs(
                        name,
                        price,
                        description,
                        image_file_id,
                        demo_url,
                        delivery_url,
                        active,
                        created_at
                    )
                    VALUES(?,?,?,?,?,?,1,?)
                """, (
                    p["name"],
                    p["price"],
                    p["description"],
                    p["image_file_id"],
                    p["demo_url"],
                    p["delivery_url"],
                    now_iso(),
                ))

                c.commit()
                c.close()

            except Exception as e:
                try:
                    c.close()
                except Exception:
                    pass

                await update.message.reply_text(
                    "❌ Product save failed.\n\n"
                    f"Database error: {e}"
                )
                return True

            ctx.user_data.pop("admin_action", None)
            ctx.user_data.pop("pack", None)

            await update.message.reply_text(
                "✅ Product added successfully."
            )
            return True

    return False


# ============================================================
# WORKFLOW COMMANDS
# ============================================================

async def workflow_command(update, ctx):
    """Handle /skip and /clear inside admin workflows."""
    uid = update.effective_user.id
    if not is_admin(uid):
        return

    action = ctx.user_data.get("admin_action")
    command = (update.message.text or "").split()[0].lower().split("@")[0]

    if command not in {"/skip", "/clear"}:
        return

    if command == "/skip" and action == "pack_desc":
        ctx.user_data.setdefault("pack", {})["description"] = ""
        ctx.user_data["admin_action"] = "pack_image"
        await update.message.reply_text(
            "4/6 Send product image."
        )
        return

    if command == "/skip" and action == "pack_demo":
        ctx.user_data.setdefault("pack", {})["demo_url"] = ""
        ctx.user_data["admin_action"] = "pack_delivery"
        await update.message.reply_text(
            "6/6 Send delivery URL or /skip."
        )
        return

    if command == "/skip" and action == "pack_delivery":
        p = ctx.user_data.setdefault("pack", {})
        if not p.get("name") or "price" not in p or "image_file_id" not in p:
            await update.message.reply_text(
                "Product data is incomplete. Start again from /admin → Products → Add Product."
            )
            ctx.user_data.pop("admin_action", None)
            ctx.user_data.pop("pack", None)
            return

        try:
            c = db()
            c.execute("""
                INSERT INTO packs(
                    name,price,description,image_file_id,
                    demo_url,delivery_url,active,created_at
                )
                VALUES(?,?,?,?,?,?,1,?)
            """, (
                p["name"], p["price"], p.get("description", ""),
                p["image_file_id"], p.get("demo_url", ""),
                "", now_iso(),
            ))
            c.commit()
            c.close()
        except Exception as e:
            try:
                c.close()
            except Exception:
                pass
            await update.message.reply_text(
                f"❌ Product save failed:\n{e}"
            )
            return

        ctx.user_data.pop("admin_action", None)
        ctx.user_data.pop("pack", None)
        await update.message.reply_text(
            "✅ Product added successfully."
        )
        return

    if command == "/clear" and action in {"edit_demo", "edit_delivery"}:
        pid = ctx.user_data.get("edit_pid")
        field = "demo_url" if action == "edit_demo" else "delivery_url"
        if not pid:
            await update.message.reply_text("Edit session expired. Open the product again.")
            return

        c = db()
        c.execute(f"UPDATE packs SET {field}='' WHERE id=?", (pid,))
        c.commit()
        c.close()

        ctx.user_data.pop("admin_action", None)
        ctx.user_data.pop("edit_pid", None)
        await update.message.reply_text("✅ Product updated.")
        return

    await update.message.reply_text(
        "That command is not valid for the current step."
    )


# ============================================================
# ROUTER
# ============================================================

async def text_router(update, ctx):
    if not update.message:
        return

    uid = update.effective_user.id

    # Admin workflow gets priority.
    if is_admin(uid):
        if await admin_input(update, ctx):
            return

    # User keyboard buttons.
    if update.message.text == "🛍 Products":
        await products_cmd(update, ctx)
        return

    if update.message.text == "📦 My Orders":
        await orders_cmd(update, ctx)
        return

    if update.message.text == "ℹ️ Help":
        await help_cmd(update, ctx)
        return

    # Payment UTR input.
    if not user_blocked(uid):
        if await payment_input(update, ctx):
            return


# ============================================================
# COMMAND MENU
# ============================================================

async def setup_commands(app):
    default_commands = [
        BotCommand("start", "Open shop"),
        BotCommand("products", "Browse products"),
        BotCommand("orders", "My orders"),
        BotCommand("help", "Help"),
    ]

    admin_commands = [
        BotCommand("start", "Open shop"),
        BotCommand("admin", "Open admin panel"),
        BotCommand("products", "Browse products"),
        BotCommand("orders", "My orders"),
        BotCommand("help", "Help"),
    ]

    await app.bot.set_my_commands(default_commands)

    # Owner-specific command menu.
    await app.bot.set_my_commands(
        admin_commands,
        scope=BotCommandScopeChat(chat_id=OWNER_ID),
    )


# ============================================================
# ERROR HANDLER
# ============================================================

async def error_handler(update, ctx):
    # Keep the process alive and send a concise error to the owner.
    try:
        print(f"Unhandled exception: {ctx.error!r}")
    except Exception:
        pass

    try:
        await ctx.bot.send_message(
            OWNER_ID,
            "⚠️ Bot error:\n"
            f"{type(ctx.error).__name__}: {ctx.error}"
        )
    except Exception:
        pass


# ============================================================
# MAIN
# ============================================================

def main():
    init_db()

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(setup_commands)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )
    app.add_handler(
        CommandHandler("products", products_cmd)
    )
    app.add_handler(
        CommandHandler("orders", orders_cmd)
    )
    app.add_handler(
        CommandHandler("help", help_cmd)
    )
    app.add_handler(
        CommandHandler("admin", admin)
    )
    app.add_handler(
        CommandHandler("skip", workflow_command)
    )
    app.add_handler(
        CommandHandler("clear", workflow_command)
    )

    # Admin callbacks MUST be registered before user callbacks.
    app.add_handler(
        CallbackQueryHandler(
            admin_cb,
            pattern=(
                r"^(adm:|set:|addpack$|admin:|"
                r"approve:|reject:|edit:|del:|"
                r"delconfirm:|toggle:|ef:|user:|"
                r"searchuser$)"
            ),
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            user_cb,
            pattern=r"^(pack:|buy:|back$|cancel$|close$|noop$)",
        )
    )

    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.PHOTO) & ~filters.COMMAND,
            text_router,
        )
    )

    app.add_error_handler(error_handler)

    print(f"Bot running... {VERSION}")
    app.run_polling()


if __name__ == "__main__":
    main()
