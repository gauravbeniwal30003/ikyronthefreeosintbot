import asyncio
import html
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from io import BytesIO

import httpx
from fastapi import FastAPI, HTTPException, Request
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("kyron-osint-bot")

# ---------------- CONFIG ----------------
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable missing")

KYRON_API_KEY = os.getenv("KYRON_API_KEY", "tracexwebsiteofficial")
API_URL = "https://ikyron.site/KYRONAPI/index.php"

CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "@Kyronosint")
CHANNEL_URL = f"https://t.me/{CHANNEL_USERNAME.lstrip('@')}"

# Optional: private channel ke liye numeric chat id (e.g. -1001234567890).
# Agar set hai to getChatMember me yehi use hoga, warna CHANNEL_USERNAME.
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "").strip()
CHANNEL_ID = int(CHANNEL_ID_RAW) if CHANNEL_ID_RAW else None

PUBLIC_URL = (
    os.getenv("RENDER_EXTERNAL_URL")
    or os.getenv("PUBLIC_URL")
    or ""
).rstrip("/")
WEBHOOK_PATH = "/telegram/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

BOT_USERNAME = os.getenv("BOT_USERNAME", "")

# ---------------- TEXTS ----------------
ADVANCED_LINE = "🔎 Advanced / other lookups: ikyron.site"
AUTO_DELETE_LINE = "🗑 This message is deleted by auto delete feature after 1 min."
MUST_JOIN_LINE = f"🔐 Must join: {CHANNEL_USERNAME}"

FOOTER = f"\n\n{ADVANCED_LINE}\n{MUST_JOIN_LINE}\n{AUTO_DELETE_LINE}"

WRONG_FORMAT_TEXT = (
    "❌ Galat command.\n"
    "✅ Sahi format: <code>/number 9996660001</code>\n"
    "Example: <code>/number 9996660001</code>\n\n"
    "Sirf <code>/number</code> kaam karta hai."
    + FOOTER
)

FORCE_JOIN_TEXT = (
    f'⚠️ Pehle <a href="{CHANNEL_URL}">{CHANNEL_USERNAME}</a> join karo.\n'
    "Join ke baad sahi format me bhejo:\n"
    "<code>/number 9996660001</code>"
    + FOOTER
)


# ---------------- KEYBOARDS ----------------
def add_to_group_url() -> str:
    if BOT_USERNAME:
        return f"https://t.me/{BOT_USERNAME}?startgroup=true"
    return CHANNEL_URL


def main_keyboard(include_join: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if include_join:
        rows.append(
            [InlineKeyboardButton(f"✅ Join {CHANNEL_USERNAME}", url=CHANNEL_URL)]
        )
    rows.append(
        [InlineKeyboardButton("🌐 Advanced Lookups", url="https://ikyron.site")]
    )
    rows.append(
        [InlineKeyboardButton("➕ Add to Group (Free)", url=add_to_group_url())]
    )
    return InlineKeyboardMarkup(rows)


# ---------------- AUTO DELETE ----------------
_background_tasks: set[asyncio.Task] = set()


async def _delete_after(bot, chat_id: int, message_id: int, delay: int):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        logger.debug("Auto-delete failed: %s", exc)


def schedule_delete(bot, chat_id: int, message_id: int, delay: int = 60):
    task = asyncio.create_task(_delete_after(bot, chat_id, message_id, delay))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def send_expiring(
    message,
    text: str,
    *,
    bot,
    reply_markup=None,
    document: bytes | None = None,
    filename: str | None = None,
    delete_after: int = 60,
):
    if document is not None:
        sent = await message.reply_document(
            document=InputFile(BytesIO(document), filename=filename),
            caption=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    else:
        sent = await message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )

    schedule_delete(bot, sent.chat_id, sent.message_id, delete_after)
    return sent


# ---------------- FORCE JOIN ----------------
def _channel_target():
    """Private channel ke liye numeric id, warna username."""
    return CHANNEL_ID if CHANNEL_ID is not None else CHANNEL_USERNAME


async def is_member(bot, user_id: int) -> bool:
    target = _channel_target()
    try:
        member = await bot.get_chat_member(target, user_id)
    except Forbidden as exc:
        logger.error(
            "FORCE-JOIN PERMISSION ERROR: bot ko channel members dekhne ki "
            "permission nahi hai. Channel admin me bot ko 'Manage Chat' ON karo. "
            "target=%s user_id=%s error=%s",
            target, user_id, exc,
        )
        return False
    except BadRequest as exc:
        logger.error(
            "FORCE-JOIN BADREQUEST: channel target galat ho sakta hai ya channel "
            "private hai (private ke liye CHANNEL_ID env set karo). "
            "target=%s user_id=%s error=%s",
            target, user_id, exc,
        )
        return False
    except Exception as exc:
        logger.exception(
            "FORCE-JOIN UNKNOWN ERROR target=%s user_id=%s error=%s",
            target, user_id, exc,
        )
        return False

    status = member.status

    if status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        return True

    # RESTRICTED: sirf tab member maano jab is_member flag True ho
    if status == ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", False))

    # LEFT / KICKED
    return False


async def verify_bot_admin_rights(bot) -> None:
    """
    Startup par check karo ki bot channel me admin hai aur uske paas
    'can_manage_chat' permission hai. Render logs me saaf dikhega.
    """
    target = _channel_target()
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(target, me.id)
        status = member.status
        can_manage = bool(getattr(member, "can_manage_chat", False))
        logger.info(
            "Force-join check: target=%s bot_status=%s can_manage_chat=%s",
            target, status, can_manage,
        )
        if status not in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        ):
            logger.warning(
                "Bot channel me admin NAHI hai. Force-join kaam nahi karega. "
                "Bot ko %s channel me admin banao aur 'Manage Chat' ON karo.",
                CHANNEL_USERNAME,
            )
        elif not can_manage:
            logger.warning(
                "Bot admin hai lekin 'Manage Chat' permission OFF hai. "
                "Channel admin settings me 'Manage Chat' ON karo, warna "
                "getChatMember fail karega aur sab users 'not joined' dikhenge."
            )
    except Exception as exc:
        logger.exception(
            "Bot admin rights verify failed (target=%s): %s", target, exc
        )


# ---------------- API ----------------
async def fetch_number(number: str):
    headers = {
        "User-Agent": "KyronOSINTBot/1.0 (+https://ikyron.site)",
        "Accept": "application/json",
    }
    params = {"key": KYRON_API_KEY, "num": number}

    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers=headers,
    ) as client:
        response = await client.get(API_URL, params=params)
        response.raise_for_status()
        return response.json()


# ---------------- HANDLERS ----------------
async def number_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if not message or not user:
        return

    # 1) Force join check
    if not await is_member(context.bot, user.id):
        await send_expiring(
            message,
            FORCE_JOIN_TEXT,
            bot=context.bot,
            reply_markup=main_keyboard(include_join=True),
            delete_after=60,
        )
        return

    # 2) Format check
    args = context.args or []
    if len(args) != 1 or not re.fullmatch(r"\d{10,15}", args[0]):
        await send_expiring(
            message,
            WRONG_FORMAT_TEXT,
            bot=context.bot,
            reply_markup=main_keyboard(),
            delete_after=60,
        )
        return

    number = args[0]

    # 3) API call
    try:
        payload = await fetch_number(number)
    except Exception as exc:
        logger.exception("API request failed: %s", exc)
        error_text = (
            "❌ API se result nahi mila. Thodi der baad try karo.\n"
            f"Number: <code>{html.escape(number)}</code>"
            + FOOTER
        )
        await send_expiring(
            message,
            error_text,
            bot=context.bot,
            reply_markup=main_keyboard(),
            delete_after=60,
        )
        return

    # 4) JSON wrapper format
    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    safe_json = html.escape(json_text)

    header = f"<b>📞 Number:</b> <code>{html.escape(number)}</code>\n"
    code_block = f"<pre>{safe_json}</pre>"
    text = header + code_block + FOOTER

    if len(text) <= 3900:
        await send_expiring(
            message,
            text,
            bot=context.bot,
            reply_markup=main_keyboard(),
            delete_after=60,
        )
    else:
        caption = (
            header
            + "📦 JSON result file attached. Copy-paste ke liye file use karo."
            + FOOTER
        )
        await send_expiring(
            message,
            caption,
            bot=context.bot,
            reply_markup=main_keyboard(),
            document=json_text.encode("utf-8"),
            filename=f"kyron_{number}.json",
            delete_after=60,
        )


async def wrong_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message:
        return

    await send_expiring(
        message,
        WRONG_FORMAT_TEXT,
        bot=context.bot,
        reply_markup=main_keyboard(),
        delete_after=30,
    )


# ---------------- PTB APPLICATION ----------------
application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

application.add_handler(CommandHandler("number", number_command))
application.add_handler(MessageHandler(filters.COMMAND, wrong_command))


# ---------------- FASTAPI + WEBHOOK ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_USERNAME

    await application.initialize()
    await application.start()

    try:
        me = await application.bot.get_me()
        BOT_USERNAME = me.username or BOT_USERNAME
        logger.info("Bot started as @%s", BOT_USERNAME)

        # Force-join admin rights diagnostic
        await verify_bot_admin_rights(application.bot)

        try:
            await application.bot.set_my_commands(
                [BotCommand("number", "OSINT lookup: /number 9996660001")]
            )
        except Exception as exc:
            logger.warning("set_my_commands failed: %s", exc)

        if PUBLIC_URL:
            webhook_url = f"{PUBLIC_URL}{WEBHOOK_PATH}"
            await application.bot.set_webhook(
                url=webhook_url,
                secret_token=WEBHOOK_SECRET or None,
                drop_pending_updates=True,
                allowed_updates=["message"],
            )
            logger.info("Webhook registered: %s", webhook_url)
        else:
            logger.warning(
                "PUBLIC_URL / RENDER_EXTERNAL_URL missing. Webhook register nahi hua."
            )

    except Exception:
        logger.exception("Startup failed")
        await application.stop()
        await application.shutdown()
        raise

    yield

    try:
        await application.bot.delete_webhook(drop_pending_updates=False)
    except Exception as exc:
        logger.warning("delete_webhook failed: %s", exc)

    await application.stop()
    await application.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/")
@app.get("/healthz")
async def health():
    return {
        "status": "ok",
        "bot": BOT_USERNAME,
        "channel_target": str(_channel_target()),
    }


@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if header_secret != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Invalid secret token")

    try:
        data = await request.json()
        update = Update.de_json(data, application.bot)
        if update is not None:
            await application.process_update(update)
    except Exception:
        logger.exception("Webhook processing failed")

    return {"ok": True}
