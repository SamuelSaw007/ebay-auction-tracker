"""Run the web app locally: python local_server.py, then open http://localhost:8622.
Uses .env like everything else (so it talks to the live database unless DATABASE_URL is blank)."""
import json, os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import db, webapi

PUBLIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'public')


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=PUBLIC, **k)

    def do_POST(self):
        if self.path != '/api/app':
            return self.send_error(404)
        code, out = webapi.dispatch(json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}'))
        data = json.dumps(out, default=str).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == '__main__':
    db.init()
    print('http://localhost:8622')
    ThreadingHTTPServer(('127.0.0.1', 8622), Handler).serve_forever()
