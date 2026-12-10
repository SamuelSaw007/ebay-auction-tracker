"""Trello due-date reminders to the Telegram group. Called from bot.run_tick every minute.
Needs TRELLO_KEY + TRELLO_TOKEN (read-only is enough); boards, reminder times and @mentions are web Settings."""
import html, os, re, time
from datetime import datetime
import requests
import db

API = 'https://api.trello.com/1'
OVERDUE_FOR = 6 * 3600  # the "due now" message only goes out within 6 h of the due time (no flood of old cards)


def enabled():
    return bool(os.environ.get('TRELLO_KEY') and os.environ.get('TRELLO_TOKEN'))


def get(path, **params):
    r = requests.get(API + path, params={'key': os.environ['TRELLO_KEY'], 'token': os.environ['TRELLO_TOKEN'], **params},
                     timeout=20)
    if r.status_code in (401, 403):
        raise RuntimeError('Trello refused the key/token (check TRELLO_KEY and TRELLO_TOKEN in Vercel).')
    r.raise_for_status()
    return r.json()


def due_ts(s):
    """Trello due '2026-12-11T07:00:00.000Z' -> epoch seconds."""
    return int(datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp())


def mentions_map(text):
    """'samsaw=sam_tg, ravi_k = @ravi' -> {'samsaw': 'sam_tg', 'ravi_k': 'ravi'} (Trello username -> Telegram)."""
    pairs = (p.split('=', 1) for p in re.split(r'[,\n]', text or '') if '=' in p)
    return {a.strip().lstrip('@').lower(): b.strip().lstrip('@') for a, b in pairs if a.strip() and b.strip()}


def fetch_cards(wanted):
    """Open, not-completed cards with a due date, on the chosen boards (all open boards when `wanted` is empty),
    skipping cards in lists whose name contains "done"."""
    boards = get('/members/me/boards', filter='open', fields='name')
    pick = {w.strip().lower() for w in wanted if w.strip()}
    boards = [b for b in boards if not pick or b['name'].lower() in pick or b['id'].lower() in pick]
    cards = []
    for b in boards:
        done_lists = {l['id'] for l in get(f"/boards/{b['id']}/lists", fields='name') if 'done' in l['name'].lower()}
        for c in get(f"/boards/{b['id']}/cards", fields='name,due,dueComplete,shortUrl,idList',
                     members='true', member_fields='username,fullName'):
            if c.get('due') and not c.get('dueComplete') and c['idList'] not in done_lists:
                cards.append({**c, 'board': b['name'], 'due_ts': due_ts(c['due'])})
    return cards, len(boards)


def in_words(secs):
    m = max(1, round(secs / 60))
    if m >= 1440 - 30:
        d = round(m / 1440)
        return f'{d} day{"s" if d > 1 else ""}'
    if m >= 60:
        h = round(m / 60)
        return f'{h} hour{"s" if h > 1 else ""}'
    return f'{m} min'


def card_text(c, head, tg):
    who = ' '.join('@' + tg[m['username'].lower()] if m['username'].lower() in tg else html.escape(m['fullName'])
                   for m in c.get('members', []))
    return (f"{head}\n<b><a href=\"{html.escape(c['shortUrl'])}\">{html.escape(c['name'])}</a></b>\n"
            f"{html.escape(c['board'])} · due {datetime.fromtimestamp(c['due_ts'], db.KL):%a %d %b, %H:%M}"
            + (f'\nPIC: {who}' if who else ''))


def due_messages(cards, offsets, now, sent, tg):
    """-> [(card_id, due_ts, kind, text)] still to send. Per card only the nearest reminder goes out, so a card
    added 30 min before its due time gets one "due in 30 min", not a 1-day one too. `sent` = {(card, due, kind)}."""
    out = []
    for c in cards:
        due, cid = c['due_ts'], c['id']
        if now >= due:
            if now - due < OVERDUE_FOR and (cid, due, 'due') not in sent:
                out.append((cid, due, 'due', card_text(c, '🔔 <b>Trello: due now</b>', tg)))
            continue
        hit = [o for o in offsets if now >= due - o * 60 - 30]  # 30 s early rather than a minute late
        o = min(hit, default=None)
        if o is not None and (cid, due, f'{o}m') not in sent:
            out.append((cid, due, f'{o}m', card_text(c, f'⏰ <b>Trello: due in {in_words(due - now)}</b>', tg)))
    return out


def check(now, send):
    """One pass. Records what was sent so each reminder goes out once per due date (a new due date re-arms it)."""
    if not enabled():
        return
    try:
        cards, nboards = fetch_cards((db.setting('trello_boards') or '').split(','))
        offsets = db.parse_offsets(db.setting('trello_offsets'), allow_empty=True)
        sent = {(r['card_id'], r['due_ts'], r['kind']) for r in db.q('SELECT card_id, due_ts, kind FROM trello_sent')}
        for cid, due, kind, text in due_messages(cards, offsets, now, sent, mentions_map(db.setting('trello_mentions'))):
            send(text)
            # mark the larger (skipped) offsets too, so they never fire for this due date
            for k in [kind] + [f'{o}m' for o in offsets if kind != 'due' and o > int(kind[:-1])]:
                db.q('INSERT INTO trello_sent(card_id, due_ts, kind, sent_at) VALUES(?, ?, ?, ?)'
                     ' ON CONFLICT DO NOTHING', (cid, due, k, int(now)))
        db.set_setting('trello_status', f'ok · {nboards} board(s), {len(cards)} open card(s) with due dates · '
                                        f'{datetime.fromtimestamp(now, db.KL):%d %b %H:%M}')
    except Exception as e:
        db.set_setting('trello_status', f'error: {e}'[:300])
        raise
