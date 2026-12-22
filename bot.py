import asyncio
import hmac
import html
import json
import logging
import os
import re
import sqlite3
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
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)s | %(name)s | %(message)s',
)
for name in ('httpx', 'httpcore', 'telegram.request'):
    logging.getLogger(name).setLevel(logging.CRITICAL)
logger = logging.getLogger('render-bot')

# ---------------- CONFIG ----------------
TOKEN = os.environ['TELEGRAM_BOT_TOKEN'].strip()
SECRET = os.environ['WEBHOOK_SECRET'].strip()
PUBLIC_URL = (os.getenv('RENDER_EXTERNAL_URL') or os.getenv('PUBLIC_URL') or '').rstrip('/')
PATH = '/telegram/webhook'
if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', SECRET):
    raise RuntimeError('Invalid WEBHOOK_SECRET')
if not PUBLIC_URL.startswith('https://'):
    raise RuntimeError('An HTTPS public URL is required')

KYRON_API_KEY = os.getenv('KYRON_API_KEY', 'tracexwebsiteofficial')
API_URL = 'https://ikyron.site/KYRONAPI/index.php'

CHANNEL_USERNAME = os.getenv('CHANNEL_USERNAME', '@Kyronosint')
CHANNEL_URL = 'https://t.me/' + CHANNEL_USERNAME.lstrip('@')

_channel_id_raw = os.getenv('CHANNEL_ID', '-1005787122857').strip()
CHANNEL_ID = int(_channel_id_raw) if _channel_id_raw else None

BOT_USERNAME = ''

# ---------------- LOCAL DB (SQLite) ----------------
# Render free tier: /tmp is ephemeral; use persistent disk path if you have one.
DATABASE_PATH = os.getenv('DATABASE_PATH', '/tmp/kyron_verified.db')

_verified_cache: set = set()          # in-memory fast path
_db_lock = asyncio.Lock()


def _init_db() -> None:
    """Create table if not exists. Called once on startup."""
    try:
        os.makedirs(os.path.dirname(DATABASE_PATH) or '.', exist_ok=True)
        conn = sqlite3.connect(DATABASE_PATH, timeout=10)
        try:
            conn.execute(
                'CREATE TABLE IF NOT EXISTS verified_users ('
                ' user_id INTEGER PRIMARY KEY,'
                ' verified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP'
                ')'
            )
            conn.commit()
        finally:
            conn.close()
        logger.info('DB ready: %s', DATABASE_PATH)
    except Exception as exc:
        logger.exception('DB init failed (%s): %s', DATABASE_PATH, exc)


def _load_verified_ids() -> set:
    try:
        conn = sqlite3.connect(DATABASE_PATH, timeout=10)
        try:
            return {row[0] for row in conn.execute('SELECT user_id FROM verified_users')}
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('DB load failed: %s', exc)
        return set()


def _persist_verified_id(user_id: int) -> None:
    try:
        conn = sqlite3.connect(DATABASE_PATH, timeout=10)
        try:
            conn.execute(
                'INSERT OR IGNORE INTO verified_users (user_id) VALUES (?)',
                (user_id,),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('DB persist failed for user %s: %s', user_id, exc)


async def mark_verified(user_id: int) -> None:
    """Add to cache + DB (idempotent)."""
    async with _db_lock:
        if user_id in _verified_cache:
            return
        _verified_cache.add(user_id)
        # DB write is blocking but tiny; wrap in to_thread
        await asyncio.to_thread(_persist_verified_id, user_id)


def is_verified_cached(user_id: int) -> bool:
    return user_id in _verified_cache


# ---------------- TEXTS ----------------
ADVANCED_LINE = '🔎 Advanced / other lookups: ikyron.site'
AUTO_DELETE_LINE = '🗑 This message is deleted by auto delete feature after 1 min.'
MUST_JOIN_LINE = f'🔐 Must join: {CHANNEL_USERNAME}'
FOOTER = f'\n\n{ADVANCED_LINE}\n{MUST_JOIN_LINE}\n{AUTO_DELETE_LINE}'

WRONG_FORMAT_TEXT = (
    '❌ Galat command.\n'
    '✅ Sahi format: <code>/number 9996660001</code>\n\n'
    'Sirf <code>/number</code> kaam karta hai.'
    + FOOTER
)

FORCE_JOIN_TEXT = (
    f'⚠️ Pehle <a href="{CHANNEL_URL}">{CHANNEL_USERNAME}</a> join karo.\n'
    'Join ke baad neeche <b>Verify</b> button dabao.\n'
    'Phir bhejo: <code>/number 9996660001</code>'
    + FOOTER
)

VERIFIED_TEXT = (
    '✅ Verified! Ab aap use kar sakte ho:\n'
    '<code>/number 9996660001</code>'
    + FOOTER
)

# ---------------- PTB APPLICATION ----------------
queue = asyncio.Queue(maxsize=256)
application = Application.builder().token(TOKEN).updater(None).update_queue(queue).build()


# ---------------- KEYBOARDS ----------------
def add_to_group_url() -> str:
    if BOT_USERNAME:
        return f'https://t.me/{BOT_USERNAME}?startgroup=true'
    return CHANNEL_URL


def main_keyboard(include_join: bool = False, include_verify: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if include_join:
        rows.append([InlineKeyboardButton(f'✅ Join {CHANNEL_USERNAME}', url=CHANNEL_URL)])
    if include_verify:
        rows.append([InlineKeyboardButton('🔄 Verify', callback_data='verify_join')])
    rows.append([InlineKeyboardButton('🌐 Advanced Lookups', url='https://ikyron.site')])
    rows.append([InlineKeyboardButton('➕ Add to Group (Free)', url=add_to_group_url())])
    return InlineKeyboardMarkup(rows)


# ---------------- AUTO DELETE ----------------
_background_tasks: set = set()


async def _delete_after(bot, chat_id, message_id, delay):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        logger.debug('Auto-delete failed: %s', exc)


def schedule_delete(bot, chat_id, message_id, delay=60):
    task = asyncio.create_task(_delete_after(bot, chat_id, message_id, delay))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def send_expiring(
    message, text, *, bot, reply_markup=None,
    document=None, filename=None, delete_after=60,
):
    if document is not None:
        sent = await message.reply_document(
            document=InputFile(BytesIO(document), filename=filename),
            caption=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup,
        )
    else:
        sent = await message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=reply_markup,
        )
    schedule_delete(bot, sent.chat_id, sent.message_id, delete_after)
    return sent


# ---------------- FORCE JOIN ----------------
def _channel_target():
    return CHANNEL_ID if CHANNEL_ID is not None else CHANNEL_USERNAME


async def is_member(bot, user_id: int) -> bool:
    """
    Returns True if user was previously verified (cache/DB) OR is a member now.
    On a successful live check, marks user as verified so future calls skip API.
    """
    # 1) Cache / DB fast path
    if is_verified_cached(user_id):
        return True

    # 2) Live check
    target = _channel_target()
    try:
        member = await bot.get_chat_member(target, user_id)
    except Forbidden as exc:
        logger.error(
            'FORCE-JOIN PERMISSION ERROR: Manage Chat missing. target=%s err=%s',
            target, exc,
        )
        return False
    except BadRequest as exc:
        logger.error(
            'FORCE-JOIN BADREQUEST: target galat ya private channel. target=%s err=%s',
            target, exc,
        )
        return False
    except Exception as exc:
        logger.exception('FORCE-JOIN UNKNOWN ERROR target=%s err=%s', target, exc)
        return False

    status = member.status
    is_member_now = False
    if status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        is_member_now = True
    elif status == ChatMemberStatus.RESTRICTED:
        is_member_now = bool(getattr(member, 'is_member', False))

    if is_member_now:
        await mark_verified(user_id)
        logger.info(
            'User %s verified via live check (status=%s)', user_id, status
        )
        return True

    return False


async def verify_bot_admin_rights(bot):
    target = _channel_target()
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(target, me.id)
        can_manage = bool(getattr(member, 'can_manage_chat', False))
        logger.info(
            'Force-join: target=%s bot_status=%s can_manage_chat=%s',
            target, member.status, can_manage,
        )
        if member.status not in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        ):
            logger.warning('Bot channel me admin NAHI hai. Force-join kaam nahi karega.')
        elif not can_manage:
            logger.warning(
                'Bot admin hai lekin Manage Chat permission OFF hai — '
                'getChatMember fail karega aur sab users "not joined" dikhenge.'
            )
    except Exception as exc:
        logger.exception('Bot admin rights verify failed: %s', exc)


# ---------------- API ----------------
async def fetch_number(number: str):
    headers = {
        'User-Agent': 'KyronOSINTBot/1.0 (+https://ikyron.site)',
        'Accept': 'application/json',
    }
    params = {'key': KYRON_API_KEY, 'num': number}
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=True, headers=headers,
    ) as client:
        response = await client.get(API_URL, params=params)
        response.raise_for_status()
        return response.json()


# ---------------- HANDLERS ----------------
async def number_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    # 1) Force join (cache → API)
    if not await is_member(context.bot, user.id):
        await send_expiring(
            message, FORCE_JOIN_TEXT, bot=context.bot,
            reply_markup=main_keyboard(include_join=True, include_verify=True),
            delete_after=60,
        )
        return

    # 2) Format check
    args = context.args or []
    if len(args) != 1 or not re.fullmatch(r'\d{10,15}', args[0]):
        await send_expiring(
            message, WRONG_FORMAT_TEXT, bot=context.bot,
            reply_markup=main_keyboard(), delete_after=60,
        )
        return

    number = args[0]

    # 3) API call
    try:
        payload = await fetch_number(number)
    except Exception as exc:
        logger.exception('API request failed: %s', exc)
        await send_expiring(
            message,
            '❌ API se result nahi mila. Thodi der baad try karo.\n'
            f'Number: <code>{html.escape(number)}</code>' + FOOTER,
            bot=context.bot, reply_markup=main_keyboard(), delete_after=60,
        )
        return

    # 4) JSON wrapper
    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    header = f'<b>📞 Number:</b> <code>{html.escape(number)}</code>\n'
    text = header + f'<pre>{html.escape(json_text)}</pre>' + FOOTER

    if len(text) <= 3900:
        await send_expiring(
            message, text, bot=context.bot,
            reply_markup=main_keyboard(), delete_after=60,
        )
    else:
        caption = header + '📦 JSON result file attached.' + FOOTER
        await send_expiring(
            message, caption, bot=context.bot,
            reply_markup=main_keyboard(),
            document=json_text.encode('utf-8'),
            filename=f'kyron_{number}.json',
            delete_after=60,
        )


async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not query.message:
        await query.answer()
        return

    if await is_member(context.bot, user.id):
        try:
            await query.edit_message_text(
                VERIFIED_TEXT, parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
        except BadRequest:
            pass
        await query.answer('✅ Verified!')
        schedule_delete(context.bot, query.message.chat_id,
                        query.message.message_id, 60)
    else:
        await query.answer(
            f'❌ Abhi bhi {CHANNEL_USERNAME} join nahi kiya. '
            'Pehle join karo, phir Verify dabao.',
            show_alert=True,
        )


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message:
        return
    await send_expiring(
        message, WRONG_FORMAT_TEXT, bot=context.bot,
        reply_markup=main_keyboard(), delete_after=30,
    )


async def on_error(update, context):
    logger.error(
        'Handler failed: %s; update_id=%s',
        type(context.error).__name__,
        getattr(update, 'update_id', None),
    )


application.add_handler(CommandHandler('number', number_handler))
application.add_handler(CallbackQueryHandler(verify_callback, pattern='^verify_join$'))
application.add_handler(MessageHandler(filters.COMMAND, unknown_command))
application.add_error_handler(on_error)


# ---------------- FASTAPI + WEBHOOK ----------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_USERNAME

    # Init DB + load verified users
    _init_db()
    _verified_cache.update(_load_verified_ids())
    logger.info('Verified users loaded from DB: %d', len(_verified_cache))

    async with application:
        await application.start()
        try:
            me = await application.bot.get_me()
            BOT_USERNAME = me.username or ''
            logger.info('Bot started as @%s', BOT_USERNAME)

            await verify_bot_admin_rights(application.bot)

            await application.bot.set_my_commands(
                [BotCommand('number', 'OSINT lookup: /number 9996660001')]
            )
            await application.bot.set_webhook(
                url=PUBLIC_URL + PATH,
                secret_token=SECRET,
                allowed_updates=['message', 'callback_query'],
                drop_pending_updates=False,
            )
            info = await application.bot.get_webhook_info()
            logger.info(
                'Webhook configured: %s; pending=%s; last_error_date=%s',
                info.url == PUBLIC_URL + PATH,
                info.pending_update_count,
                info.last_error_date,
            )
            yield
        finally:
            await application.stop()


app = FastAPI(lifespan=lifespan)


@app.api_route('/', methods=['GET', 'HEAD'])
@app.api_route('/healthz', methods=['GET', 'HEAD'])
async def health():
    return {
        'status': 'ok' if application.running else 'starting',
        'bot': BOT_USERNAME,
        'channel_target': str(_channel_target()),
        'verified_users_cached': len(_verified_cache),
        'db_path': DATABASE_PATH,
    }


@app.post(PATH)
async def webhook(request: Request):
    supplied = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not hmac.compare_digest(supplied.encode(), SECRET.encode()):
        logger.warning('Webhook rejected: secret mismatch')
        raise HTTPException(403, 'Invalid webhook secret')

    try:
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get('update_id'), int):
            raise ValueError('Invalid update')
        update = Update.de_json(data, application.bot)
        if update is None:
            raise ValueError('Empty update')
    except Exception:
        raise HTTPException(400, 'Invalid update') from None

    if not application.running:
        raise HTTPException(503, 'Bot not ready')
    try:
        application.update_queue.put_nowait(update)
    except asyncio.QueueFull:
        raise HTTPException(503, 'Queue full') from None

    logger.info('Webhook accepted: update_id=%s', update.update_id)
    return {'ok': True}
