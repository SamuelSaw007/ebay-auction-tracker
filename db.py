"""Shared SQLite layer for app.py (UI) and bot.py (the only sender). WAL so both processes can use it at once."""
import os, sqlite3, time
from contextlib import closing
from datetime import datetime, timedelta, timezone

PATH = os.environ.get('TRACKER_DB', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tracker.db'))
DEFAULTS = {'offsets': '60,15', 'repeat_min': '3', 'chat_id': '', 'tg_offset': '0'}
KL = timezone(timedelta(hours=8), 'MYT')  # Asia/Kuala_Lumpur has no DST; avoids needing tzdata on Windows

SCHEMA = """
CREATE TABLE IF NOT EXISTS watches(
  id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, marketplace TEXT, title TEXT, url TEXT, image_url TEXT,
  end_ts INTEGER NOT NULL, price TEXT, bids INTEGER, added_by TEXT, active INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_item ON watches(item_id) WHERE active=1;
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, watch_id INTEGER NOT NULL REFERENCES watches(id), offset_min INTEGER NOT NULL,
  fire_ts INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', acked_by TEXT, acked_at INTEGER,
  last_sent_ts INTEGER, send_count INTEGER NOT NULL DEFAULT 0, last_msg_id INTEGER,
  UNIQUE(watch_id, offset_min));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_at INTEGER NOT NULL,
  sent_at INTEGER, error TEXT);
"""


def conn():
    c = sqlite3.connect(PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def q(sql, args=()):
    with closing(conn()) as c, c:
        return [dict(r) for r in c.execute(sql, args)]


def x(sql, args=()):
    with closing(conn()) as c, c:
        return c.execute(sql, args).lastrowid


def init():
    with closing(conn()) as c:
        c.executescript(SCHEMA)


# ---- settings ----
def setting(key):
    r = q('SELECT value FROM settings WHERE key=?', (key,))
    return r[0]['value'] if r else DEFAULTS[key]


def set_setting(key, value):
    x('INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))


def parse_offsets(text):
    """'60, 15' -> [60, 15]; raises ValueError on junk or non-positive values."""
    try:
        vals = sorted({int(v) for v in text.split(',') if v.strip()}, reverse=True)
    except ValueError:
        vals = []
    if not vals or vals[-1] <= 0:
        raise ValueError('Offsets must be positive whole minutes, e.g. 60,15')
    return vals


# ---- watches ----
def alert_times(end_ts, offsets, now):
    """[(offset_min, fire_ts, status)]. A reminder whose time already passed when the watch is added is
    'expired' (missed) rather than fired late, so a watch added 20 min before the end gets only the 15m one."""
    return [(o, end_ts - o * 60, 'pending' if end_ts - o * 60 > now else 'expired') for o in offsets]


def ensure_alerts(now=None):
    """Give every active watch one alert per configured offset; drop pending alerts for removed offsets."""
    now = now or time.time()
    offs = parse_offsets(setting('offsets'))
    with closing(conn()) as c, c:
        for w in c.execute('SELECT id, end_ts FROM watches WHERE active=1').fetchall():
            c.executemany('INSERT OR IGNORE INTO alerts(watch_id, offset_min, fire_ts, status) VALUES(?, ?, ?, ?)',
                          [(w['id'], *a) for a in alert_times(w['end_ts'], offs, now)])
        c.execute(f"DELETE FROM alerts WHERE status='pending' AND offset_min NOT IN ({','.join('?' * len(offs))})", offs)


def add_watch(it, added_by, now=None):
    """Returns the new watch id, or None if this item is already actively watched."""
    now = int(now or time.time())
    try:
        wid = x('INSERT INTO watches(item_id, marketplace, title, url, image_url, end_ts, price, bids, added_by, created_at)'
                ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (it['item_id'], it['marketplace'], it['title'], it['url'], it['image_url'], it['end_ts'],
                 it['price'], it['bids'], added_by, now))
    except sqlite3.IntegrityError:
        return None
    ensure_alerts(now)
    return wid


def update_watch(wid, it):
    x('UPDATE watches SET title=?, image_url=?, end_ts=?, price=?, bids=? WHERE id=?',
      (it['title'], it['image_url'], it['end_ts'], it['price'], it['bids'], wid))


def deactivate(wid):
    """Removed, ended or gone: stop all reminders for it."""
    with closing(conn()) as c, c:
        c.execute('UPDATE watches SET active=0 WHERE id=?', (wid,))
        c.execute("UPDATE alerts SET status='expired' WHERE watch_id=? AND status IN ('pending', 'sent')", (wid,))


def watch(wid):
    r = q('SELECT * FROM watches WHERE id=?', (wid,))
    return r[0] if r else None


def is_watched(item_id):
    return bool(q('SELECT 1 FROM watches WHERE item_id=? AND active=1', (item_id,)))


def active_watches():
    return q('SELECT * FROM watches WHERE active=1 ORDER BY end_ts')


def ended_watches(limit=50):
    return q('SELECT * FROM watches WHERE active=0 ORDER BY end_ts DESC LIMIT ?', (limit,))


# ---- alerts ----
def mark_sent(alert_id, now, msg_id):
    x("UPDATE alerts SET status='sent', last_sent_ts=?, send_count=send_count+1, last_msg_id=?"
      " WHERE id=? AND status IN ('pending', 'sent')", (int(now), msg_id, alert_id))


def ack(who, now, alert_id=None):
    """Ack one sent alert (button) or every outstanding sent alert (/ack). Returns the rows that were acked."""
    where, args = ("id=? AND status='sent'", (alert_id,)) if alert_id else ("status='sent'", ())
    with closing(conn()) as c, c:
        rows = [dict(r) for r in c.execute(f'SELECT * FROM alerts WHERE {where}', args)]
        c.executemany("UPDATE alerts SET status='acked', acked_by=?, acked_at=? WHERE id=?",
                      [(who, int(now), r['id']) for r in rows])
    return rows


def alerts_view(limit=300):
    return q('SELECT w.title, w.url, w.end_ts, w.active, a.* FROM alerts a JOIN watches w ON w.id=a.watch_id'
             ' ORDER BY w.active DESC, w.end_ts, a.offset_min DESC LIMIT ?', (limit,))


# ---- outbox (test messages from the UI) ----
def queue_test(now=None):
    return x('INSERT INTO outbox(text, created_at) VALUES(?, ?)',
             ('✅ Test message from the eBay auction tracker.', int(now or time.time())))


def last_outbox():
    r = q('SELECT * FROM outbox ORDER BY id DESC LIMIT 1')
    return r[0] if r else None


# ---- formatting shared by UI and bot ----
def fmt_kl(ts):
    return datetime.fromtimestamp(ts, KL).strftime('%a %d %b %Y, %H:%M:%S MYT')


def left(end_ts, now=None):
    s = int(end_ts - (now or time.time()))
    if s <= 0:
        return 'ended'
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f'{d}d {h}h {m}m' if d else f'{h}h {m:02d}m {s % 60:02d}s'
