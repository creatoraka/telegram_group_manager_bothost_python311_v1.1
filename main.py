import os
import json
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, Update
from aiogram.exceptions import TelegramAPIError
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("telegram-group-mcp")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
MCP_API_TOKEN = os.getenv("MCP_API_TOKEN", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")

if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the hosting environment.")
if not MCP_API_TOKEN:
    raise RuntimeError("Set MCP_API_TOKEN in the hosting environment.")
if not WEBHOOK_URL:
    raise RuntimeError("Set WEBHOOK_URL to the public HTTPS address of this app.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
mcp = FastMCP("Telegram Group Manager", stateless_http=True)

db: Optional[aiosqlite.Connection] = None


async def db_exec(sql: str, params=()):
    assert db is not None
    await db.execute(sql, params)
    await db.commit()


async def db_one(sql: str, params=()):
    assert db is not None
    cur = await db.execute(sql, params)
    return await cur.fetchone()


async def db_all(sql: str, params=()):
    assert db is not None
    cur = await db.execute(sql, params)
    return await cur.fetchall()


async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript("""
    CREATE TABLE IF NOT EXISTS groups_seen (
        chat_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        chat_type TEXT NOT NULL DEFAULT '',
        owner_id INTEGER,
        is_selected INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS members (
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        username TEXT,
        full_name TEXT NOT NULL DEFAULT '',
        last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(chat_id, user_id)
    );
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        user_id INTEGER,
        username TEXT,
        full_name TEXT,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS pending_actions (
        code TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_by INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    """)
    await db.commit()


async def remember_group_and_user(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        return
    await db_exec(
        """INSERT INTO groups_seen(chat_id,title,chat_type)
           VALUES(?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, chat_type=excluded.chat_type""",
        (message.chat.id, message.chat.title or "", message.chat.type),
    )
    if message.from_user:
        u = message.from_user
        full_name = " ".join(x for x in [u.first_name, u.last_name] if x)
        await db_exec(
            """INSERT INTO members(chat_id,user_id,username,full_name,last_seen)
               VALUES(?,?,?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(chat_id,user_id) DO UPDATE SET
                 username=excluded.username, full_name=excluded.full_name,
                 last_seen=CURRENT_TIMESTAMP""",
            (message.chat.id, u.id, u.username, full_name),
        )
    body = message.text or message.caption or ""
    if body:
        await db_exec(
            """INSERT INTO messages(chat_id,message_id,user_id,username,full_name,text)
               VALUES(?,?,?,?,?,?)""",
            (
                message.chat.id, message.message_id,
                message.from_user.id if message.from_user else None,
                message.from_user.username if message.from_user else None,
                " ".join(x for x in [message.from_user.first_name, message.from_user.last_name] if x)
                    if message.from_user else None,
                body[:4000],
            ),
        )


async def selected_group():
    row = await db_one("SELECT * FROM groups_seen WHERE is_selected=1 LIMIT 1")
    if not row:
        raise ValueError("Группа ещё не выбрана. Сначала вызови list_groups, затем select_group.")
    if not row["owner_id"]:
        raise ValueError("Группа не привязана владельцем. Добавь бота в группу и выполни /bind от имени владельца.")
    try:
        owner = await bot.get_chat_member(row["chat_id"], row["owner_id"])
    except TelegramAPIError as e:
        raise ValueError(f"Не удалось проверить владельца группы: {e}") from e
    if owner.status != "creator":
        raise ValueError("Сохранённый владелец больше не является создателем этой группы.")
    return row


async def bot_permissions(chat_id: int, required: str):
    """Check that the bot currently has the Telegram permission needed for an action."""
    me = await bot.get_me()
    member = await bot.get_chat_member(chat_id, me.id)
    if member.status == "creator":
        return
    if member.status != "administrator":
        raise ValueError("Бот должен быть администратором этой группы.")
    if not getattr(member, required, False):
        human = {
            "can_change_info": "Изменение информации о группе",
            "can_pin_messages": "Закрепление сообщений",
            "can_manage_topics": "Управление темами",
            "can_restrict_members": "Блокировка участников",
        }.get(required, required)
        raise ValueError(f"У бота нет права: {human}.")


async def stage_action(action: str, payload: dict, description: str) -> str:
    """Queue every change for explicit approval by the Telegram group creator."""
    row = await selected_group()
    await db_exec("DELETE FROM pending_actions WHERE created_at < datetime('now', '-15 minutes')")
    code = secrets.token_hex(4).upper()
    await db_exec(
        "INSERT INTO pending_actions(code,chat_id,action,payload,created_by) VALUES(?,?,?,?,?)",
        (code, row["chat_id"], action, json.dumps(payload, ensure_ascii=False), row["owner_id"]),
    )
    try:
        await bot.send_message(
            row["chat_id"],
            f"Запрошено действие от ChatGPT: {description}\n"
            f"Владелец группы может подтвердить его командой /approve {code} или отменить /deny {code}.",
        )
    except TelegramAPIError as e:
        await db_exec("DELETE FROM pending_actions WHERE code=?", (code,))
        raise ValueError(f"Не удалось отправить запрос на подтверждение в группу: {e}") from e
    return f"Действие подготовлено, но ещё не выполнено. Владелец должен подтвердить его в Telegram командой /approve {code}."


async def execute_pending(chat_id: int, action: str, payload: dict):
    if action == "send_message":
        await bot.send_message(chat_id, payload["text"])
    elif action == "edit_title":
        await bot_permissions(chat_id, "can_change_info")
        await bot.set_chat_title(chat_id, payload["title"])
        await db_exec("UPDATE groups_seen SET title=? WHERE chat_id=?", (payload["title"], chat_id))
    elif action == "edit_description":
        await bot_permissions(chat_id, "can_change_info")
        await bot.set_chat_description(chat_id, payload["description"])
    elif action == "create_topic":
        await bot_permissions(chat_id, "can_manage_topics")
        info = await bot.get_chat(chat_id)
        if info.type != "supergroup":
            raise ValueError("Темы доступны только в супергруппах.")
        await bot.create_forum_topic(chat_id, name=payload["title"], icon_color=payload["icon_color"])
    elif action == "rename_topic":
        await bot_permissions(chat_id, "can_manage_topics")
        await bot.edit_forum_topic(chat_id, payload["message_thread_id"], name=payload["title"])
    elif action == "pin_message":
        await bot_permissions(chat_id, "can_pin_messages")
        sent = await bot.send_message(chat_id, payload["text"])
        await bot.pin_chat_message(chat_id, sent.message_id)
    elif action == "ban_member":
        await bot_permissions(chat_id, "can_restrict_members")
        await bot.ban_chat_member(chat_id, payload["user_id"], revoke_messages=payload["revoke_messages"])
    else:
        raise ValueError("Неизвестный тип действия.")


async def approve_pending(message: Message, code: str, approve: bool):
    if message.chat.type not in ("group", "supergroup") or not message.from_user:
        return
    creator = await bot.get_chat_member(message.chat.id, message.from_user.id)
    if creator.status != "creator":
        await message.reply("Подтверждать действия может только создатель-владелец группы.")
        return
    pending = await db_one(
        "SELECT * FROM pending_actions WHERE code=? AND chat_id=? AND created_at >= datetime('now', '-15 minutes')",
        (code.upper(), message.chat.id),
    )
    if not pending:
        await message.reply("Запрос не найден или уже обработан.")
        return
    if pending["created_by"] != message.from_user.id:
        await message.reply("Подтверждение отклонено: запрос связан с другим владельцем.")
        return
    if not approve:
        await db_exec("DELETE FROM pending_actions WHERE code=?", (code.upper(),))
        await message.reply("Запрос отменён владельцем.")
        return
    try:
        await execute_pending(message.chat.id, pending["action"], json.loads(pending["payload"]))
        await db_exec("DELETE FROM pending_actions WHERE code=?", (code.upper(),))
        await message.reply("Подтверждено. Действие выполнено.")
    except Exception as e:
        log.exception("Approved action failed")
        await message.reply(f"Не удалось выполнить действие: {str(e)[:700]}")


@dp.message(Command("approve"))
async def approve_command(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.reply("Использование: /approve КОД")
        return
    await approve_pending(message, parts[1].strip(), True)


@dp.message(Command("deny"))
async def deny_command(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.reply("Использование: /deny КОД")
        return
    await approve_pending(message, parts[1].strip(), False)


async def bind_group(message: Message):
    if not message.from_user:
        return
    admins = await bot.get_chat_administrators(message.chat.id)
    creator = next((a.user for a in admins if a.status == "creator"), None)
    if not creator or creator.id != message.from_user.id:
        await message.reply("Привязать группу может только её создатель-владелец.")
        return
    await db_exec(
        """INSERT INTO groups_seen(chat_id,title,chat_type,owner_id)
           VALUES(?,?,?,?)
           ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,
             chat_type=excluded.chat_type, owner_id=excluded.owner_id""",
        (message.chat.id, message.chat.title or "", message.chat.type, creator.id),
    )
    await message.reply(
        "Группа привязана к владельцу. В ChatGPT вызови list_groups, затем select_group. "
        "Изменения от ChatGPT подтверждай здесь командой /approve КОД; отмена — /deny КОД."
    )


@dp.message(Command("bind"))
async def bind_command(message: Message):
    await remember_group_and_user(message)
    await bind_group(message)


@dp.message()
async def incoming_message(message: Message):
    # The bot only records updates delivered by Telegram. ChatGPT performs
    # reasoning when the user invokes this MCP plugin; no separate model API is used.
    await remember_group_and_user(message)


@mcp.tool()
async def list_groups() -> list[dict]:
    """Показать группы, в которых бот уже видел сообщения, и статус привязки владельца."""
    rows = await db_all(
        "SELECT chat_id,title,chat_type,owner_id,is_selected FROM groups_seen ORDER BY title"
    )
    return [
        {
            "chat_id": r["chat_id"],
            "title": r["title"],
            "type": r["chat_type"],
            "owner_bound": bool(r["owner_id"]),
            "selected": bool(r["is_selected"]),
        } for r in rows
    ]


@mcp.tool()
async def select_group(chat_id: int) -> str:
    """Выбрать для управления группу, предварительно привязанную её владельцем через /bind."""
    row = await db_one("SELECT owner_id,title FROM groups_seen WHERE chat_id=?", (chat_id,))
    if not row:
        return "Группа не найдена. Добавь бота в неё и отправь сообщение или /bind."
    if not row["owner_id"]:
        return "Сначала владелец группы должен выполнить /bind в самой группе."
    try:
        member = await bot.get_chat_member(chat_id, row["owner_id"])
        if member.status != "creator":
            return "Проверка не пройдена: сохранённый владелец уже не создатель группы."
    except TelegramAPIError as e:
        return f"Не удалось проверить группу: {e}"
    await db_exec("UPDATE groups_seen SET is_selected=0")
    await db_exec("UPDATE groups_seen SET is_selected=1 WHERE chat_id=?", (chat_id,))
    return f"Выбрана группа «{row['title']}» ({chat_id})."


@mcp.tool()
async def get_group_status() -> dict:
    """Получить выбранную группу, сведения о боте и его текущих правах."""
    row = await selected_group()
    me = await bot.get_me()
    bot_member = await bot.get_chat_member(row["chat_id"], me.id)
    return {
        "group_id": row["chat_id"],
        "group_title": row["title"],
        "bot_username": me.username,
        "bot_status": bot_member.status,
        "bot_permissions": {
            "can_change_info": getattr(bot_member, "can_change_info", False),
            "can_pin_messages": getattr(bot_member, "can_pin_messages", False),
            "can_manage_topics": getattr(bot_member, "can_manage_topics", False),
            "can_restrict_members": getattr(bot_member, "can_restrict_members", False),
        },
    }


@mcp.tool()
async def get_recent_messages(limit: int = 20) -> list[dict]:
    """Прочитать последние сообщения выбранной группы, которые бот получил после установки."""
    row = await selected_group()
    limit = max(1, min(int(limit), 100))
    rows = await db_all(
        """SELECT message_id,user_id,username,full_name,text,created_at
           FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?""",
        (row["chat_id"], limit),
    )
    return [dict(r) for r in reversed(rows)]


@mcp.tool()
async def list_known_members(query: str = "") -> list[dict]:
    """Найти участников по имени или @username среди тех, чьи сообщения бот уже видел."""
    row = await selected_group()
    q = f"%{query.lstrip('@').lower()}%"
    rows = await db_all(
        """SELECT user_id,username,full_name,last_seen FROM members
           WHERE chat_id=? AND (?='' OR lower(coalesce(username,'')) LIKE ?
           OR lower(full_name) LIKE ?) ORDER BY full_name LIMIT 50""",
        (row["chat_id"], query, q, q),
    )
    return [dict(r) for r in rows]


@mcp.tool()
async def send_group_message(text: str) -> str:
    """Подготовить отправку сообщения; выполнение требует подтверждения владельца в Telegram."""
    return await stage_action("send_message", {"text": text[:4000]}, "отправить сообщение")


@mcp.tool()
async def edit_group_title(title: str) -> str:
    """Подготовить изменение названия существующей группы."""
    await selected_group()
    return await stage_action("edit_title", {"title": title[:128]}, "изменить название группы")


@mcp.tool()
async def edit_group_description(description: str) -> str:
    """Подготовить изменение описания существующей группы."""
    await selected_group()
    return await stage_action("edit_description", {"description": description[:255]}, "изменить описание группы")


@mcp.tool()
async def create_group_topic(title: str, icon_color: int = 7322096) -> str:
    """Подготовить создание темы внутри существующей супергруппы (не новой группы)."""
    await selected_group()
    allowed_colors = {7322096, 16766590, 13338331, 9367192, 16749490, 16478047}
    if icon_color not in allowed_colors:
        return f"Недопустимый цвет значка. Допустимые значения: {sorted(allowed_colors)}"
    return await stage_action("create_topic", {"title": title[:128], "icon_color": icon_color}, f"создать тему «{title[:128]}»")


@mcp.tool()
async def rename_group_topic(message_thread_id: int, title: str) -> str:
    """Подготовить переименование существующей темы."""
    await selected_group()
    return await stage_action("rename_topic", {"message_thread_id": message_thread_id, "title": title[:128]}, f"переименовать тему в «{title[:128]}»")


@mcp.tool()
async def pin_group_message(text: str) -> str:
    """Подготовить отправку и закрепление сообщения."""
    await selected_group()
    return await stage_action("pin_message", {"text": text[:4000]}, "отправить и закрепить сообщение")


@mcp.tool()
async def ban_group_member(user_id: int, revoke_messages: bool = False) -> str:
    """Подготовить блокировку участника по Telegram user ID."""
    await selected_group()
    return await stage_action("ban_member", {"user_id": user_id, "revoke_messages": revoke_messages}, f"заблокировать участника с ID {user_id}")


@mcp.tool()
async def resolve_member(username_or_name: str) -> list[dict]:
    """Найти участника выбранной группы по @username или имени среди известных боту участников."""
    row = await selected_group()
    term = username_or_name.strip().lstrip("@").lower()
    if not term:
        return []
    rows = await db_all(
        """SELECT user_id, username, full_name, last_seen FROM members
           WHERE chat_id=? AND (lower(coalesce(username,''))=? OR lower(full_name) LIKE ?)
           ORDER BY last_seen DESC LIMIT 20""",
        (row["chat_id"], term, f"%{term}%"),
    )
    return [dict(r) for r in rows]


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await bot.set_webhook(
        f"{WEBHOOK_URL}/telegram/webhook",
        secret_token=WEBHOOK_SECRET or None,
        allowed_updates=dp.resolve_used_update_types(),
    )
    log.info("Telegram webhook configured; MCP endpoint is /mcp")
    yield
    await bot.delete_webhook()
    if db:
        await db.close()
    await bot.session.close()


app = FastAPI(title="Telegram Group Manager", lifespan=lifespan)


@app.middleware("http")
async def protect_mcp(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        auth = request.headers.get("authorization", "")
        expected = f"Bearer {MCP_API_TOKEN}"
        if not secrets.compare_digest(auth, expected):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/health")
async def health():
    return {"ok": True, "service": "telegram-group-manager"}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secrets.compare_digest(received, WEBHOOK_SECRET):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


app.mount("/mcp", mcp.streamable_http_app())
