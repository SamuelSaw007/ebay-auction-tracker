"""Vercel function: Telegram webhook. Telegram POSTs every message / button tap here."""
import json, os, sys, time
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not bot.authorized(self.headers.get('X-Telegram-Bot-Api-Secret-Token'), 'TELEGRAM_WEBHOOK_SECRET'):
            return self._reply(403, 'forbidden')
        try:
            bot.handle(json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0))), time.time())
        except Exception:
            bot.log.exception('update failed')  # still 200, or Telegram re-sends the same update forever
        self._reply(200, 'ok')

    def _reply(self, code, text):
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(text.encode())
