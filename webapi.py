"""JSON API behind the Shapes web app (api/app.py on Vercel): password login -> signed token, then one op per
request. Task ops return the fresh task snapshot, eBay ops the fresh watchlist snapshot, so the browser reconciles."""
import hashlib, hmac, os, time
import bot, db, ebay, tasks, trello

TOKEN_DAYS = 30


def _key():
    # Changing APP_PASSWORD logs everyone out; CRON_SECRET keeps the key unguessable even if the password is weak.
    return (os.environ.get('APP_PASSWORD', '') + '|' + os.environ.get('CRON_SECRET', '')).encode()


def _sign(exp):
    return hmac.new(_key(), str(exp).encode(), hashlib.sha256).hexdigest()


def login(password, now=None):
    want = os.environ.get('APP_PASSWORD', '')
    if not want or not hmac.compare_digest((password or '').encode(), want.encode()):
        time.sleep(1)  # shortcut: slows guessing; no lockout. Add a per-IP counter in the DB if it's ever attacked.
        return None
    exp = int(now or time.time()) + TOKEN_DAYS * 86400
    return f'{exp}.{_sign(exp)}'


def valid(token, now=None):
    try:
        exp, sig = (token or '').split('.')
        return int(exp) > (now or time.time()) and hmac.compare_digest(sig, _sign(int(exp)))
    except ValueError:
        return False


def _i(v):
    return None if v in (None, '') else int(v)


def _pics(v):
    """[3, 5] -> "3,5" (None when empty)."""
    return ','.join(dict.fromkeys(str(int(i)) for i in (v or []))) or None


def _s(v, n):
    return None if v is None else str(v).strip()[:n]


def _task_fields(a):
    f = {}
    for k, conv in (('title', lambda v: _s(v, 300)), ('notes', lambda v: _s(v, 5000) or None), ('pics', _pics),
                    ('due_ts', _i), ('urgency', lambda v: min(3, max(0, int(v or 0)))), ('list_id', _i), ('project_id', _i)):
        if k in a:
            f[k] = conv(a[k])
    if 'title' in f and not f['title']:
        raise ValueError('A task needs a title.')
    return f


def _project_fields(a):
    f = {}
    for k, conv in (('name', lambda v: _s(v, 120)), ('color', lambda v: _s(v, 9)), ('deadline_ts', _i),
                    ('pics', _pics), ('notes', lambda v: _s(v, 2000) or None), ('archived', lambda v: int(bool(v)))):
        if k in a:
            f[k] = conv(a[k])
    if 'name' in f and not f['name']:
        raise ValueError('A project needs a name.')
    return f


# ---- eBay watchlist ----
def watch_snapshot():
    lt = db.setting('last_tick')
    return {'watches': db.active_watches(), 'ended': db.ended_watches(40), 'outbox': db.last_outbox(),
            'settings': {k: db.setting(k) for k in ('offsets', 'ack_offsets', 'repeat_min', 'chat_id', 'trello_boards',
                                                    'trello_offsets', 'trello_mentions', 'trello_status')},
            'trello_ready': trello.enabled(),
            'last_tick': int(lt) if lt else None, 'now': int(time.time())}


def preview(a):
    """Look up a link without saving. Returns the listing, or an error string."""
    try:
        it = ebay.lookup(_s(a.get('text'), 500) or '')
    except ValueError as e:
        return str(e)
    except Exception as e:
        return f'eBay lookup failed: {e}'
    err = ebay.problem(it) or ('This item is already on the watchlist.' if db.is_watched(it['item_id']) else None)
    return err or {'item': it}


def _max(a, price):
    """(max in listing currency, typed label) from {'max_amount', 'currency'}; (None, None) when no max."""
    amt = float(a['max_amount']) if a.get('max_amount') not in (None, '') else None
    if not amt or amt <= 0:
        return None, None
    return bot.to_listing_currency(amt, _s(a.get('currency'), 3) or None, price)


def add_watch(a):
    # Re-fetch server-side: the browser's copy of the listing is never trusted.
    try:
        it = ebay.fetch(_s(a['item_id'], 20), _s(a.get('marketplace'), 20) or 'EBAY_US')
    except ebay.NotFound:
        return 'Listing not found; it may have ended or been removed.'
    err = ebay.problem(it)
    if err:
        return err
    mx, typed = _max(a, it['price']) if it['auction'] else (None, None)
    p = ebay.price_value(it['price'])
    if mx and p is not None and p >= mx * bot.OVER:
        return f"The bid is already {it['price']}, {p / mx - 1:.0%} over that max; it would be removed straight away."
    return db.add_watch(it, 'web', time.time(), mx, typed) or 'This item is already on the watchlist.'


def set_max(a):
    w = db.watch(int(a['id']))
    if not w or not w['active'] or not w['auction']:
        return 'That auction is no longer on the watchlist.'
    mx, typed = _max(a, w['price'])
    db.set_max(w['id'], mx, typed)


def save_settings(a):
    try:
        vals = db.parse_offsets(_s(a.get('offsets'), 100) or '')
        ack = db.parse_offsets(_s(a.get('ack_offsets'), 100) or '', allow_empty=True)
    except ValueError as e:
        return str(e)
    if not set(ack) <= set(vals):
        return 'Every reminder that needs ✅ must also be in the reminder offsets.'
    rep = int(a.get('repeat_min') or 0)
    if not 1 <= rep <= 120:
        return 'Repeat interval must be 1–120 minutes.'
    db.set_setting('offsets', ','.join(map(str, vals)))
    db.set_setting('ack_offsets', ','.join(map(str, ack)))
    db.set_setting('repeat_min', rep)
    db.set_setting('chat_id', _s(a.get('chat_id'), 40) or '')
    db.ensure_alerts()


def save_trello(a):
    try:
        offs = db.parse_offsets(_s(a.get('trello_offsets'), 100) or '', allow_empty=True)
    except ValueError:
        return 'Reminder times must be whole minutes, e.g. 1440,60 (1 day and 1 hour before).'
    db.set_setting('trello_boards', _s(a.get('trello_boards'), 500) or '')
    db.set_setting('trello_offsets', ','.join(map(str, offs)))
    db.set_setting('trello_mentions', _s(a.get('trello_mentions'), 2000) or '')


WATCH_OPS = {
    'save_trello': save_trello,
    'watch_load': lambda a: None,
    'preview': preview,
    'add_watch': add_watch,
    'remove_watch': lambda a: db.deactivate(int(a['id'])),
    'set_max': set_max,
    'save_settings': save_settings,
    'test_message': lambda a: db.queue_test(),
}
# ---- notes: a group-chat style feed of notes and announcements (pinned ones show on top) ----
def notes():
    return db.q('SELECT * FROM (SELECT * FROM notes ORDER BY id DESC LIMIT 300) n ORDER BY id')  # shortcut: last 300 only


def add_note(a):
    text = _s(a.get('text'), 4000)
    if not text:
        return 'Write something first.'
    return db.q('INSERT INTO notes(author, text, pinned, created_at) VALUES(?, ?, ?, ?) RETURNING id',
                (_s(a.get('author'), 60) or None, text, int(bool(a.get('pinned'))), int(time.time())))[0]['id']


def edit_note(a):
    text = _s(a.get('text'), 4000)
    if not text:
        return 'A note cannot be empty; delete it instead.'
    if not db.q('UPDATE notes SET text=?, edited_at=? WHERE id=? RETURNING id', (text, int(time.time()), int(a['id']))):
        return 'That note was deleted.'


NOTE_OPS = {
    'notes_load': lambda a: None,
    'add_note': add_note,
    'edit_note': edit_note,
    'pin_note': lambda a: db.q('UPDATE notes SET pinned=? WHERE id=?', (int(bool(a.get('pinned'))), int(a['id']))) and None,
    'delete_note': lambda a: db.q('DELETE FROM notes WHERE id=?', (int(a['id']),)) and None,
}
READ_OPS = {  # read-only extras, returned as-is
    'calendar': lambda a: {'rows': db.auctions_between(int(a['start']), int(a['end']))},
    'alerts': lambda a: {'rows': db.alerts_view()},
}


# op -> function(args) returning a new id, an error string ("!..."), or None
OPS = {
    'add_task': lambda a: tasks.add_task(int(a['project_id']), int(a['list_id']), _s(a['title'], 300) or 'Untitled',
                                         by='web', pics=_pics(a.get('pics')), due_ts=_i(a.get('due_ts'))),
    'update_task': lambda a: tasks.update_task(int(a['id']), **_task_fields(a)),
    'move_task': lambda a: tasks.move_task(int(a['id']), int(a['list_id']), _i(a.get('before')), _i(a.get('after'))),
    'complete_task': lambda a: tasks.complete_task(int(a['id'])),
    'delete_task': lambda a: tasks.delete_task(int(a['id'])),
    'create_project': lambda a: tasks.create_project(**_project_fields(a)),
    'update_project': lambda a: tasks.update_project(int(a['id']), **_project_fields(a)),
    'delete_project': lambda a: tasks.delete_project(int(a['id'])),
    'reorder_projects': lambda a: tasks.reorder_projects([int(i) for i in a['ids']]),
    'save_people': lambda a: tasks.save_people([{'id': _i(p.get('id')), 'name': _s(p.get('name'), 60),
                                                 'tg_user': _s(p.get('tg_user'), 40)} for p in a['people']]),
    'load': lambda a: None,
}


def dispatch(body, now=None):
    """body: {'op', 'args', 'token'} -> (http status, json-able dict)."""
    op = body.get('op')
    if op == 'login':
        tok = login(body.get('password'), now)
        return (200, {'token': tok}) if tok else (401, {'error': 'Wrong password.'})
    if not valid(body.get('token'), now):
        return 401, {'error': 'Please log in again.'}
    fn = OPS.get(op) or WATCH_OPS.get(op) or READ_OPS.get(op) or NOTE_OPS.get(op)
    if not fn:
        return 400, {'error': f'Unknown action: {op}'}
    try:
        res = fn(body.get('args') or {})
    except (KeyError, TypeError, ValueError, IndexError) as e:
        return 400, {'error': str(e) if isinstance(e, ValueError) else f'Bad request ({type(e).__name__})'}
    if isinstance(res, str):  # refusals come back as a user-facing message
        return 400, {'error': res}
    if op in READ_OPS or op == 'preview':
        return 200, res
    if op in NOTE_OPS:
        return 200, {'id': res, 'notes': notes()}
    if op in WATCH_OPS:
        return 200, {'id': res, 'watch': watch_snapshot()}
    return 200, {'id': res, 'state': tasks.snapshot()}
