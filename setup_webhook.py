"""One-off setup, run locally with .env filled in:
    python setup_webhook.py https://<your-project>.vercel.app
Creates the database tables and points the Telegram bot at the Vercel webhook."""
import os, sys
import db, bot

if len(sys.argv) != 2 or not sys.argv[1].startswith('https://'):
    raise SystemExit(__doc__)
db.init()
print('tables ready')
url = sys.argv[1].rstrip('/') + '/api/telegram'
bot.tg('setWebhook', url=url, secret_token=os.environ['TELEGRAM_WEBHOOK_SECRET'],
       allowed_updates=['message', 'callback_query'], drop_pending_updates=True)
bot.tg('setMyCommands', commands=[  # the "/" menu in Telegram
    {'command': 'list', 'description': 'Show active watches'},
    {'command': 'remove', 'description': 'Remove a watch (pick from a list, or /remove <link>)'},
    {'command': 'ack', 'description': 'Acknowledge all outstanding reminders'},
    {'command': 'start', 'description': 'Help and this chat ID'}])
info = bot.tg('getWebhookInfo')
print('webhook:', info.get('url'), '| last error:', info.get('last_error_message', 'none'))
