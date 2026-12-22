import asyncio
import hmac
import logging
import os
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from telegram import BotCommand, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format='%(asctime)s | %(levelname)s | %(name)s | %(message)s')
for name in ('httpx', 'httpcore', 'telegram.request'):
    logging.getLogger(name).setLevel(logging.CRITICAL)
logger = logging.getLogger('render-bot')
TOKEN = os.environ['TELEGRAM_BOT_TOKEN'].strip()
SECRET = os.environ['WEBHOOK_SECRET'].strip()
PUBLIC_URL = (os.getenv('RENDER_EXTERNAL_URL') or os.getenv('PUBLIC_URL') or '').rstrip('/')
PATH = '/telegram/webhook'
if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', SECRET):
    raise RuntimeError('Invalid WEBHOOK_SECRET')
if not PUBLIC_URL.startswith('https://'):
    raise RuntimeError('An HTTPS public URL is required')

queue = asyncio.Queue(maxsize=256)
application = Application.builder().token(TOKEN).updater(None).update_queue(queue).build()

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text('Bot is online! Use /ping to test the connection or /number to validate a number format.')

async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text('Pong! Webhook is working.')

async def number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_message:
        return
    valid = len(context.args) == 1 and bool(re.fullmatch(r'\+?[0-9]{10,15}', context.args[0]))
    await update.effective_message.reply_text('Number format accepted. No personal-data lookup is performed.' if valid else 'Usage: /number followed by 10–15 digits.')

async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_message:
        await update.effective_message.reply_text('Use /start, /ping or /number.')

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error('Handler failed: %s; update_id=%s', type(context.error).__name__, getattr(update, 'update_id', None))

for command, handler in [('start', start), ('help', start), ('ping', ping), ('number', number)]:
    application.add_handler(CommandHandler(command, handler))
application.add_handler(MessageHandler(filters.COMMAND, unknown))
application.add_error_handler(on_error)

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with application:
        await application.start()
        try:
            await application.bot.set_my_commands([BotCommand('start', 'Start bot'), BotCommand('ping', 'Test webhook'), BotCommand('number', 'Validate number format')])
            await application.bot.set_webhook(url=PUBLIC_URL + PATH, secret_token=SECRET, allowed_updates=['message'], drop_pending_updates=False)
            info = await application.bot.get_webhook_info()
            logger.info('Webhook configured: %s; pending=%s; last_error_date=%s', info.url == PUBLIC_URL + PATH, info.pending_update_count, info.last_error_date)
            yield
        finally:
            # Do not delete the shared webhook on rolling deployments.
            await application.stop()

app = FastAPI(lifespan=lifespan)

@app.api_route('/', methods=['GET', 'HEAD'])
@app.api_route('/healthz', methods=['GET', 'HEAD'])
async def health():
    return {'status': 'ok' if application.running else 'starting'}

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
