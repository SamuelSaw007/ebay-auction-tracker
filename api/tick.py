"""Vercel function: called every minute by cron-job.org with header `Authorization: Bearer <CRON_SECRET>`."""
import os, sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not bot.authorized(self.headers.get('Authorization', '').removeprefix('Bearer '), 'CRON_SECRET'):
            return self._reply(403, 'forbidden')
        try:
            self._reply(200, bot.run_tick())
        except Exception as e:
            bot.log.exception('tick failed')
            self._reply(500, f'error: {type(e).__name__}')  # cron-job.org shows failures in its history

    do_POST = do_GET

    def _reply(self, code, text):
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain')
        self.end_headers()
        self.wfile.write(text.encode())
