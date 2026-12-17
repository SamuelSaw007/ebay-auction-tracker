"""Trello due-date reminders to the Telegram group. Called from bot.run_tick every minute.
Needs TRELLO_KEY + TRELLO_TOKEN (read-only is enough); boards, reminder times and @mentions are web Settings."""
import html, os, re, time
from datetime import datetime
import requests
import db

API = 'https://api.trello.com/1'
SUMMARY_HOUR, SUMMARY_SPAN = 8, 3 * 86400  # 8am MYT: cards due in the next 3 days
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
        lists = {l['id']: l['name'] for l in get(f"/boards/{b['id']}/lists", fields='name')}
        for c in get(f"/boards/{b['id']}/cards", fields='name,due,dueComplete,shortUrl,idList',
                     members='true', member_fields='username,fullName'):
            # a card in an archived list isn't in `lists`; it still reminds, as before
            name = lists.get(c['idList'], '(archived list)')
            if c.get('due') and not c.get('dueComplete') and 'done' not in name.lower():
                cards.append({**c, 'list': name, 'due_ts': due_ts(c['due'])})
    return cards, len(boards)


def card_text(c, head, tg):
    who = ', '.join('@' + tg[m['username'].lower()] if m['username'].lower() in tg else html.escape(m['fullName'])
                    for m in c.get('members', []))
    return (f"{head}\nList: {html.escape(c['list'])}\n"
            f"Task: <a href=\"{html.escape(c['shortUrl'])}\">{html.escape(c['name'])}</a>\n"
            f"Due Date: {datetime.fromtimestamp(c['due_ts'], db.KL):%a %d %b %Y, %H:%M}\n"
            f"PIC: {who or 'None'}")


def due_messages(cards, offsets, now, sent, tg):
    """-> [(card_id, due_ts, kind, text)] still to send. Per card only the nearest reminder goes out, so a card
    added 30 min before its due time gets one message, not a 1-day one too. `sent` = {(card, due, kind)}."""
    out = []
    for c in cards:
        due, cid = c['due_ts'], c['id']
        if now >= due:
            if now - due < OVERDUE_FOR and (cid, due, 'due') not in sent:
                out.append((cid, due, 'due', card_text(c, '🔔 <b>Trello: Due Now</b>', tg)))
            continue
        hit = [o for o in offsets if now >= due - o * 60 - 30]  # 30 s early rather than a minute late
        o = min(hit, default=None)
        if o is not None and (cid, due, f'{o}m') not in sent:
            out.append((cid, due, f'{o}m', card_text(c, '⏰ <b>Trello: Deadline Coming Up</b>', tg)))
    return out


def morning_summary(cards, now, send, tg):
    """Once a day in the 8am MYT hour: cards due within 3 days, soonest first. Nothing due = no message."""
    t = datetime.fromtimestamp(now, db.KL)
    if t.hour != SUMMARY_HOUR or db.setting('trello_digest_day') == t.date().isoformat():
        return
    db.set_setting('trello_digest_day', t.date().isoformat())  # one summary only, even if the send fails
    soon = sorted((c for c in cards if now < c['due_ts'] <= now + SUMMARY_SPAN), key=lambda c: c['due_ts'])
    if soon:
        # shortcut: lists 20 cards (Telegram caps a message at 4096 chars), split into several messages if that's ever hit
        more = f'\n\n+{len(soon) - 20} more in Trello' if len(soon) > 20 else ''
        send(f'☀️ <b>Trello: Tasks Due in the Next 3 Days ({len(soon)})</b>\n\n' + '\n\n'.join(
            card_text(c, f"<b>{db.left(c['due_ts'], now)} left</b>", tg) for c in soon[:20]) + more)


def check(now, send):
    """One pass. Records what was sent so each reminder goes out once per due date (a new due date re-arms it)."""
    if not enabled():
        return
    try:
        cards, nboards = fetch_cards((db.setting('trello_boards') or '').split(','))
        offsets = db.parse_offsets(db.setting('trello_offsets'), allow_empty=True)
        sent = {(r['card_id'], r['due_ts'], r['kind']) for r in db.q('SELECT card_id, due_ts, kind FROM trello_sent')}
        tg = mentions_map(db.setting('trello_mentions'))
        morning_summary(cards, now, send, tg)
        for cid, due, kind, text in due_messages(cards, offsets, now, sent, tg):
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
