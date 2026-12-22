import asyncio
import hmac
import html
import json
import logging
import os
import re
import time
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

# ============================================================
# HARDCODED CONFIG  (no env needed except TOKEN & SECRET & URL)
# ============================================================
TOKEN = os.environ['TELEGRAM_BOT_TOKEN'].strip()
SECRET = os.environ['WEBHOOK_SECRET'].strip()
PUBLIC_URL = (os.getenv('RENDER_EXTERNAL_URL') or os.getenv('PUBLIC_URL') or '').rstrip('/')
PATH = '/telegram/webhook'

if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', SECRET):
    raise RuntimeError('Invalid WEBHOOK_SECRET')
if not PUBLIC_URL.startswith('https://'):
    raise RuntimeError('An HTTPS public URL is required')

# HARDCODED constants — change only if channel or API moves
CHANNEL_ID = -1005787122857
CHANNEL_USERNAME = '@Kyronosint'
CHANNEL_URL = 'https://t.me/Kyronosint'
KYRON_API_KEY = 'tracexwebsiteofficial'
API_URL = 'https://ikyron.site/KYRONAPI/index.php'

# Persistence — hardcoded file path
VERIFIED_FILE = '/tmp/kyron_verified.json'
GRACE_SECONDS = 300   # 5 min grace period after verify

BOT_USERNAME = ''

# ============================================================
# SIMPLE JSON PERSISTENCE  (no locks, no sqlite, no async issues)
# ============================================================
VERIFIED_USERS: set = set()
VERIFIED_AT: dict = {}   # user_id -> timestamp (grace period)


def _load_verified_from_disk() -> set:
    """Read verified list from JSON file. Safe on missing/corrupt file."""
    try:
        if not os.path.exists(VERIFIED_FILE):
            return set()
        with open(VERIFIED_FILE, 'r') as f:
            data = json.load(f)
        users = data.get('users', [])
        return set(int(u) for u in users)
    except Exception as exc:
        logger.warning('DB load failed: %s', exc)
        return set()


def _save_verified_to_disk() -> None:
    try:
        os.makedirs(os.path.dirname(VERIFIED_FILE) or '/tmp', exist_ok=True)
        tmp = VERIFIED_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'users': sorted(VERIFIED_USERS)}, f)
        os.replace(tmp, VERIFIED_FILE)
    except Exception as exc:
        logger.warning('DB save failed: %s', exc)


def is_verified(user_id: int) -> bool:
    """
    Bulletproof check:
    1. in-memory set
    2. fresh read from disk (in case process restarted or cache stale)
    3. grace period
    """
    if user_id in VERIFIED_USERS:
        return True
    # Reload from disk — cheap, catches restart/cache miss
    disk = _load_verified_from_disk()
    if disk:
        VERIFIED_USERS.update(disk)
    if user_id in VERIFIED_USERS:
        return True
    # Grace period — if verified recently, allow even if disk lost
    ts = VERIFIED_AT.get(user_id)
    if ts and (time.time() - ts) < GRACE_SECONDS:
        return True
    return False


def mark_verified(user_id: int) -> None:
    """Add to memory + disk + grace timestamp. Idempotent."""
    VERIFIED_AT[user_id] = time.time()
    if user_id in VERIFIED_USERS:
        return
    VERIFIED_USERS.add(user_id)
    _save_verified_to_disk()
    logger.info('User %s marked verified (total=%d)', user_id, len(VERIFIED_USERS))


# ============================================================
# TEXTS
# ============================================================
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
    'Join ke baad neeche <b>Verify</b> button dabao, ya <code>/verify</code> bhejo.\n'
    'Phir bhejo: <code>/number 9996660001</code>'
    + FOOTER
)

VERIFIED_TEXT = (
    '✅ Verified! Ab aap use kar sakte ho:\n'
    '<code>/number 9996660001</code>'
    + FOOTER
)

# ============================================================
# PTB APPLICATION
# ============================================================
queue = asyncio.Queue(maxsize=256)
application = Application.builder().token(TOKEN).updater(None).update_queue(queue).build()


# ============================================================
# KEYBOARDS
# ============================================================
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


# ============================================================
# AUTO DELETE
# ============================================================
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


# ============================================================
# FORCE JOIN  (hardcoded CHANNEL_ID + triple-check)
# ============================================================
async def is_member_live(bot, user_id: int) -> bool:
    """Live API check against hardcoded CHANNEL_ID."""
    try:
        member = await bot.get_chat_member(CHANNEL_ID, user_id)
    except Forbidden as exc:
        logger.error('FORCE-JOIN FORBIDDEN: %s', exc)
        return False
    except BadRequest as exc:
        logger.error('FORCE-JOIN BADREQUEST: %s', exc)
        return False
    except Exception as exc:
        logger.exception('FORCE-JOIN UNKNOWN: %s', exc)
        return False

    status = member.status
    if status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        return True
    if status == ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, 'is_member', False))
    return False


async def is_member_verified(bot, user_id: int) -> bool:
    """
    Bulletproof combined check:
    1. Cache / disk / grace → allow
    2. Live API → if member now, cache + allow
    """
    if is_verified(user_id):
        return True

    if await is_member_live(bot, user_id):
        mark_verified(user_id)
        logger.info('User %s verified via live check', user_id)
        return True

    return False


async def verify_bot_admin_rights(bot):
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(CHANNEL_ID, me.id)
        can_manage = bool(getattr(member, 'can_manage_chat', False))
        logger.info(
            'Force-join: target=%s bot_status=%s can_manage_chat=%s',
            CHANNEL_ID, member.status, can_manage,
        )
    except Exception as exc:
        logger.exception('Bot admin rights verify failed: %s', exc)


# ============================================================
# API
# ============================================================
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


# ============================================================
# HANDLERS
# ============================================================
async def number_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    logger.info(
        'number_handler: user_id=%s chat_id=%s chat_type=%s args=%s in_cache=%s',
        user.id, message.chat_id, message.chat.type,
        context.args, user.id in VERIFIED_USERS,
    )

    # 1) Force join
    if not await is_member_verified(context.bot, user.id):
        logger.info('Force-join triggered: user_id=%s', user.id)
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

    # 3) API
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
    """Verify button click."""
    query = update.callback_query
    user = query.from_user
    if not query.message:
        await query.answer()
        return

    logger.info(
        'verify_callback: user_id=%s in_cache=%s',
        user.id, user.id in VERIFIED_USERS,
    )

    if await is_member_verified(context.bot, user.id):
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


async def verify_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manual /verify command backup."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    logger.info(
        'verify_command: user_id=%s in_cache=%s',
        user.id, user.id in VERIFIED_USERS,
    )

    if await is_member_verified(context.bot, user.id):
        await send_expiring(
            message, VERIFIED_TEXT, bot=context.bot,
            reply_markup=main_keyboard(), delete_after=30,
        )
    else:
        await send_expiring(
            message, FORCE_JOIN_TEXT, bot=context.bot,
            reply_markup=main_keyboard(include_join=True, include_verify=True),
            delete_after=60,
        )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Debug: show current verify state (remove later if desired)."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return
    in_mem = user.id in VERIFIED_USERS
    on_disk = user.id in _load_verified_from_disk()
    live = await is_member_live(context.bot, user.id)
    text = (
        f'<b>Status for</b> <code>{user.id}</code>\n'
        f'In memory: <b>{in_mem}</b>\n'
        f'On disk: <b>{on_disk}</b>\n'
        f'Live API: <b>{live}</b>\n'
        f'Total verified: <b>{len(VERIFIED_USERS)}</b>'
    )
    await send_expiring(
        message, text, bot=context.bot,
        reply_markup=main_keyboard(), delete_after=30,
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
application.add_handler(CommandHandler('verify', verify_command))
application.add_handler(CommandHandler('status', status_command))
application.add_handler(CallbackQueryHandler(verify_callback, pattern='^verify_join$'))
application.add_handler(MessageHandler(filters.COMMAND, unknown_command))
application.add_error_handler(on_error)


# ============================================================
# FASTAPI + WEBHOOK
# ============================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    global BOT_USERNAME

    # Load verified users from disk
    initial = _load_verified_from_disk()
    VERIFIED_USERS.update(initial)
    logger.info('Verified users loaded from disk: %d', len(VERIFIED_USERS))

    async with application:
        await application.start()
        try:
            me = await application.bot.get_me()
            BOT_USERNAME = me.username or ''
            logger.info('Bot started as @%s', BOT_USERNAME)

            await verify_bot_admin_rights(application.bot)

            await application.bot.set_my_commands(
                [
                    BotCommand('number', 'OSINT lookup: /number 9996660001'),
                    BotCommand('verify', 'Verify channel join'),
                ]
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
        'channel_id': CHANNEL_ID,
        'verified_cached': len(VERIFIED_USERS),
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
