"""Vercel function: JSON API for the Shapes web app (public/). POST {op, args, token}."""
import json, logging, os, sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import webapi

log = logging.getLogger('app')


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n > 200_000:
                return self._reply(413, {'error': 'Request too large.'})
            code, out = webapi.dispatch(json.loads(self.rfile.read(n) or b'{}'))
        except json.JSONDecodeError:
            code, out = 400, {'error': 'Bad JSON.'}
        except Exception as e:
            log.exception('app api failed')
            code, out = 500, {'error': f'Server error ({type(e).__name__}); the change may not have saved.'}
        self._reply(code, out)

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
